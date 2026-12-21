"""Reconciler (design step 9): settles `unknown` actions by reading the record back.

    uv run python -m airlock.reconciler
"""

import logging
import time

import psycopg

from airlock import audit, budget
from airlock.actions import crm_change
from airlock.crm import ADAPTERS, CrmAdapter, CrmError, CrmRecord, NoReservation, Reservation, register_adapters
from airlock.db import connect, require_pool
from airlock.transitions import record_outcome

log = logging.getLogger("airlock.reconciler")

POLL_SECONDS = 5.0
SEARCH_BACKOFF = 60  # seconds before a note search that could not finish is tried again, doubled after each such miss
SEARCH_BACKOFF_CAP = 3600


def run_once(*, crm: CrmAdapter | None = None) -> dict[str, str]:
    """Try to settle every `unknown` action. Returns {action_id: new_state} for those it settled.

    `crm` overrides the adapter looked up from the action's (tenant_id, crm).
    """
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, tenant_id, crm FROM actions WHERE state = 'unknown' ORDER BY next_run_at"
        ).fetchall()
    settled = {}
    for row in rows:
        try:
            state = settle(row["id"], crm or ADAPTERS[(row["tenant_id"], row["crm"])])
        except Exception:
            # S3: one bad read-back (or a missing adapter) must not stop the run for the others. This row
            # stays `unknown`, is logged and tried again every run, and its deadline is the backstop.
            log.exception("could not settle action %s; it stays unknown", row["id"])
            continue
        if state:
            settled[str(row["id"])] = state
    return settled


def settle(action_id, crm: CrmAdapter) -> str | None:
    """Settle one action through the same outcome function as the worker's step 8 (F13).
    Returns the new state, or None if it is not time yet, or the row is busy or moved."""
    held = []  # (action, reservation) for each reservation made below
    try:
        with connect() as conn, conn.transaction():
            return _settle(conn, action_id, crm, held)
    finally:
        # After our transaction, never inside it, and also after an error (S3): this row is tried again every run,
        # and each try would otherwise hold another unit until it expired.
        for action, reservation in held:
            budget.release(action, reservation)


def _settle(conn: psycopg.Connection, action_id, crm: CrmAdapter, held: list) -> str | None:
    # Hold the row lock until we commit, so the reaper and other reconcilers skip it meanwhile.
    # Past its deadline the row is the reaper's: it goes to needs_human, not back into the queue.
    # Before its next_run_at it is waiting out a search that could not finish (back_off).
    action = conn.execute(
        "SELECT * FROM actions WHERE id = %s AND state = 'unknown' AND deadline_at > now() AND next_run_at <= now()"
        " FOR UPDATE SKIP LOCKED", (action_id,)
    ).fetchone()
    if action is None:
        return None
    # F2, S1: the wait the sending worker stored at its intent (its send window, transport timeout and
    # settle delay), not ours: our settings may be shorter than the sender's.
    attempt = conn.execute(
        "SELECT *, started_at + settle_wait <= now() AS settled"
        " FROM attempts WHERE action_id = %s ORDER BY number DESC LIMIT 1",
        (action_id,),
    ).fetchone()
    if not attempt["settled"]:
        return None

    # F12: our read-back counts like any other call: one unit here, and a note's second only if it needs it.
    reservation = reserve_one(action, held)
    if reservation is None:
        return None
    edited = None
    try:
        outcome, answer = read_back(conn, action, attempt, crm, reservation, held)
        if outcome == "ok" and attempt["expected_version"] is not None:
            # F5, T1 (ADR 0002): did anyone else change a field we wrote since step 5? The adapter answers from the
            # read-back it just made, with no call; it cannot say whether that edit came before ours or after.
            edited = crm.changed_by_others(action["record_id"], crm_change(action), attempt["expected_version"],
                                           answer, reservation)
    except CrmError as e:
        # A 429 or an auth error stops the tenant's other calls too, committed with this settle's transaction.
        budget.pause_on(action, e, actor="reconciler", conn=conn)
        if e.read_class() != "permanent":  # S4: a 5xx or timeout on a read is retryable
            return None  # try again next run; the `unknown` deadline is the backstop
        outcome, answer = "gone", None  # F10: the record was deleted (404)
    except NoReservation:
        # Only a note search pages; every other read-back makes the calls it reserved. Its next page cannot be paid
        # for: try later, not every run.
        back_off(conn, action, attempt)
        return None
    if outcome is None:
        return None  # no budget for a note's second call; try again next run

    moved = record_outcome(conn, action, attempt, outcome, actor="reconciler", settled_by="reconcile",
                           answer=answer, edited=edited)
    return moved["state"] if moved else None


def back_off(conn: psycopg.Connection, action: dict, attempt: dict) -> None:
    """The note search could not finish within its reservation (one page: more than a page of notes on the deal quote
    the marker). Tried every run, it would spend a unit every POLL_SECONDS until its deadline. So its next try is
    SEARCH_BACKOFF seconds away, doubled after each such miss (counted from this action's audit rows), at most
    SEARCH_BACKOFF_CAP, and audited. Not a claim and not an attempt, and the deadline stays: it still goes to a person
    then. In settle's transaction, which holds the row."""
    misses = conn.execute("SELECT count(*) AS n FROM audit_log WHERE action_id = %s AND event = 'search_unfinished'",
                          (action["id"],)).fetchone()["n"]
    wait = min(SEARCH_BACKOFF_CAP, SEARCH_BACKOFF * 2 ** misses)
    conn.execute("UPDATE actions SET next_run_at = clock_timestamp() + make_interval(secs => %s),"
                 "                   row_version = row_version + 1"
                 " WHERE id = %s AND row_version = %s", (wait, action["id"], action["row_version"]))
    audit.write(conn, tenant_id=action["tenant_id"], action_id=action["id"], actor="reconciler",
                event="search_unfinished", from_state="unknown", to_state="unknown", attempt=attempt["number"],
                retry_after=wait)


def reserve_one(action: dict, held: list) -> Reservation | None:
    reservation = budget.reserve(action, units=1)
    if reservation:
        held.append((action, reservation))
    return reservation


def read_back(conn: psycopg.Connection, action: dict, attempt: dict, crm: CrmAdapter,
              reservation: Reservation, held: list) -> tuple[str | None, CrmRecord | None]:
    """Decide what happened to the write: ok, not_applied, or indeterminate. None if a note's read finds no budget.
    `reservation` covers one call; a second is added to `held`."""
    change = crm_change(action)
    if "note" in change:
        # A create has no version to compare: search for its marker. The settle delay covers search lag, so a miss
        # is the answer: it is kept on the attempt (in settle's transaction), and a later run goes straight to the read.
        if not attempt["marker_missed"]:
            if crm.find_marker(action["record_id"], change["note"]["marker"], reservation):
                return "ok", None
            conn.execute("UPDATE attempts SET marker_missed = true WHERE id = %s", (attempt["id"],))
            reservation = reserve_one(action, held)
            if reservation is None:
                return None, None
        # Not there. Requeue only if the record still exists: a deleted one raises a 404 here and is `gone`,
        # the same as for an update, instead of going back to the queue to fail at the re-read.
        crm.read(action["record_id"], reservation)
        return "not_applied", None

    record = crm.read(action["record_id"], reservation)
    # Version first: an update to the value already stored matches on the field even if it never landed.
    # The version step 5 accepted, not read_version: for an undo they differ after an edit to another field (T4).
    # The fields' version, as step 5 took it: a note or an edit to another field since then is not a touch.
    if record.version_for(change) == attempt["expected_version"]:
        return "not_applied", None  # nobody has touched the record since step 5 read it
    if all(record.holds(field, value) for field, value in change.items()):
        return "ok", record  # our value is there (or a person typed the same value: we cannot tell)
    return "indeterminate", None  # F14: someone else wrote; ours may have landed first


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    register_adapters()
    if not ADAPTERS:  # as the worker: refuse to start rather than log a missing adapter for every row, every run
        raise SystemExit("no CRM adapter configured: nothing to read back")
    require_pool()  # each settle holds two connections at once
    while True:
        try:
            for action_id, state in run_once().items():
                log.info("%s -> %s", action_id, state)
        except Exception:
            log.exception("run_once failed")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
