"""Worker: claim one approved action under a lease (design step 3), then run steps 4 to 8 on it.

    uv run python -m airlock.worker
"""

import logging
import math
import os
import random
import socket
import time
import uuid

import psycopg
from psycopg.types.json import Jsonb

from airlock import audit, budget
from airlock.actions import crm_change
from airlock.crm import ADAPTERS, CHECK_CALLS, CrmAdapter, CrmError, CrmRecord, Reservation, register_adapters
from airlock.db import connect
from airlock.transitions import move, record_outcome, requeue

log = logging.getLogger("airlock.worker")

LEASE_SECONDS = 60.0  # timing rule: see check_timing()
FENCE_MARGIN = 1.0  # lease that must be left after the send, to commit the outcome
SEND_WINDOW = 5.0  # S1: the send starts within this many seconds of the intent, or not at all
BUDGET_WAIT = 1.0  # step 4: how long to wait for a unit another caller may give back before releasing the action
POLL_SECONDS = 1.0


def send_time(crm: CrmAdapter) -> float:
    """The longest step 7 takes: the write and then the adapter's check for an edit in the gap (ADR 0002; no call on
    FakeCrm, one on HubSpot), each within the adapter's hard timeout."""
    return crm.timeout * (1 + CHECK_CALLS[crm.name])


def check_timing(crm: CrmAdapter, lease_seconds: float) -> None:
    """The timing rule: the lease covers the budget wait, the re-read, the send window, the send (and the check
    after it) and the margin to commit the outcome. Raises ValueError otherwise, so a misconfigured worker refuses
    to start."""
    needed = BUDGET_WAIT + crm.timeout + SEND_WINDOW + send_time(crm) + FENCE_MARGIN
    if lease_seconds <= needed:
        raise ValueError(f"lease {lease_seconds} s must be over {needed} s for adapter {crm.name!r}")


def run_once(*, crm: CrmAdapter | None = None, lease_seconds: float = LEASE_SECONDS) -> str | None:
    """Claim one due action and process it. Returns its id, or None if nothing was due.

    Without `crm`, it claims only actions whose (tenant_id, crm) has an adapter in ADAPTERS, and uses
    that one. `crm` is a test override: that adapter serves any action, whatever its tenant.
    Raises ValueError, before claiming, if the lease breaks the timing rule for an adapter it may use.
    """
    for adapter in [crm] if crm else ADAPTERS.values():
        check_timing(adapter, lease_seconds)
    # A fresh owner per claim, so an old lease can never be mistaken for a new one.
    worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    # Started before the claim, so our idea of when the lease ends is never later than the database's (F7).
    started = time.monotonic()
    with connect() as conn:
        action = claim(conn, worker_id=worker_id, lease_seconds=lease_seconds,
                       served=None if crm else list(ADAPTERS))
    if action is None:
        return None
    process_claimed(action, crm or ADAPTERS[(action["tenant_id"], action["crm"])], lease_ends=started + lease_seconds)
    return str(action["id"])


def claim(conn: psycopg.Connection, *, worker_id: str, lease_seconds: float,
          served: list[tuple[str, str]] | None = None) -> dict | None:
    """Take the oldest due `approved` row whose record has nothing in flight, mark it `claimed` with
    a lease, audit, commit.

    `served` limits it to rows whose (tenant_id, crm) is in the list, so a worker never claims an
    action it has no adapter for; None takes any row. Nor does it claim for a tenant that has no
    ledger row (the budget fails closed) or is paused: nothing could be sent for it.
    SKIP LOCKED lets many workers run this at once: each skips rows another is claiming instead of
    waiting for them. Lease times come from the database clock, so workers' clocks do not matter.
    """
    try:
        with conn.transaction():
            action = conn.execute(
                """
                UPDATE actions
                   SET state = 'claimed',
                       lease_owner = %(owner)s,
                       lease_epoch = lease_epoch + 1,
                       lease_expires_at = now() + make_interval(secs => %(secs)s),
                       claim_count = claim_count + 1,
                       row_version = row_version + 1
                 WHERE id = (SELECT a.id FROM actions a
                              WHERE a.state = 'approved' AND a.next_run_at <= now() AND a.deadline_at > now()
                                AND (%(any)s OR (a.tenant_id, a.crm) IN
                                         (SELECT * FROM unnest(%(tenants)s::text[], %(crms)s::text[])))
                                AND NOT EXISTS (SELECT 1 FROM actions b  -- F4: one in flight per record
                                                 WHERE b.tenant_id = a.tenant_id AND b.crm = a.crm
                                                   AND b.record_id = a.record_id
                                                   AND b.state IN ('claimed', 'unknown'))
                                AND EXISTS (SELECT 1 FROM budget_ledger l  -- a budget, and not paused (case 12, 13)
                                             WHERE l.tenant_id = a.tenant_id AND l.crm = a.crm
                                               AND (l.paused_until IS NULL OR l.paused_until <= now()))
                              ORDER BY a.next_run_at
                              LIMIT 1
                              FOR UPDATE SKIP LOCKED)
                RETURNING *
                """,
                {"owner": worker_id, "secs": lease_seconds, "any": served is None,
                 "tenants": [t for t, _ in served or []], "crms": [c for _, c in served or []]},
            ).fetchone()
            if action is not None:
                audit.write(conn, tenant_id=action["tenant_id"], action_id=action["id"], actor=f"worker:{worker_id}",
                            event="claimed", from_state="approved", to_state="claimed",
                            lease_owner=worker_id, lease_epoch=action["lease_epoch"])
    except psycopg.errors.UniqueViolation:
        # F4: another worker claimed a different action on the same record a moment ago, and the
        # partial unique index refused ours. Nothing changed; the next poll tries again.
        return None
    return action


def units(action: dict) -> int:
    """What step 4 reserves: one unit per CRM call, the write and, unless the action is a note, the re-read (U9) and
    the adapter's check for an edit in the gap after the write (crm.CHECK_CALLS: none on FakeCrm, one on HubSpot)."""
    return 1 if action["read_version"] is None else 2 + CHECK_CALLS[action["crm"]]


def process_claimed(action: dict, crm: CrmAdapter, *, lease_ends: float = math.inf) -> None:
    """Design steps 4 to 8 for one claimed action. `lease_ends` is our lease's end on the monotonic clock."""
    actor = f"worker:{action['lease_owner']}"

    # Step 4: budget, after a short wait at most.
    reservation = budget.reserve(action, units=units(action), wait=BUDGET_WAIT)
    # The next call (the re-read, or a note's write) must end inside our lease. A worker that stalled past that makes no
    # call and leaves the action to the reaper; reserve() has already refused a lease the database clock says is over.
    if time.monotonic() > lease_ends - crm.timeout:
        if reservation is not None:
            budget.release(action, reservation)  # nothing spent: every unit comes back
        return
    if reservation is None:
        # Not a try (F9 ruling): back to `approved` until the tenant can be served (the window refills, or the pause
        # that stopped it ends, U5), without counting the claim. Its deadline_at still bounds the whole wait. When,
        # and the move, under the tenant's lock: a PUT /budget or an unpause meanwhile either came first (refill_in
        # sees it: due now if the budget is free now) or waits for this commit and then wakes the action.
        with connect() as conn, conn.transaction():
            if still_ours(conn, action):
                move(conn, action, "approved", actor=actor, event="no_budget",
                     run_in=budget.refill_in(conn, action, units(action)), uncount_claim=True)
        return
    steps_5_to_8(action, crm, reservation, actor=actor, lease_ends=lease_ends)
    # Given back when the steps return, not in a `finally`: a worker that dies runs no `finally`, so after a crash it is
    # the reservation's tie to this claim that ends it, counting its units as used until its window ends (U1, F11),
    # and that is what the tests exercise.
    budget.release(action, reservation)


def steps_5_to_8(action: dict, crm: CrmAdapter, reservation: Reservation, *, actor: str, lease_ends: float) -> None:
    """Each database step is a compare-and-set on the row_version we last saw. If the action moved meanwhile (our
    lease expired and the reaper took it, another worker claimed it), the step changes nothing and we stop."""
    # Step 5, for an update or an undo. A note is not re-read (U9): it has no read_version and no before value, so
    # nothing in the answer would be used, and its write answers a deleted record, a 401 or a 429 as a read would.
    change = crm_change(action)
    current = None
    if action["read_version"] is not None:
        current = reread(action, crm, reservation, actor=actor)
        if current is None:
            return
    # The version we accept here, not read_version, is what the conditional write expects and what step 8 and
    # the reconciler compare with: for an undo the two differ after an edit to another field (T4). It is the version
    # of the fields we write (CrmRecord.version_for), as at the re-read.
    expected_version = None if current is None else current.version_for(change)

    # Step 6: record intent, fenced (F1): lock the row, then check that nobody moved it and that our lease covers
    # the send. The lock comes first because a statement that waits for a lock read the clock before the wait;
    # and clock_timestamp(), because now() is when the transaction began.
    before = None if current is None else {field: current.stored(field) for field in change}  # the undo record
    # S1: the send window starts here, before the transaction that stamps the attempt's started_at,
    # so on our clock it never ends later than started_at + SEND_WINDOW, which the reconciler waits for.
    intent_at = time.monotonic()
    with connect() as conn, conn.transaction():
        if not still_ours(conn, action):
            return  # another worker or the reaper has it: send nothing
        # U2: another call may have paused the tenant (a 429 or a 401) since step 4. Then send nothing: back to
        # `approved`, not counted, as step 4 releases, and until the pause ends; the re-read's unit stays spent.
        # Checked under the tenant's lock, as step 4's release is, so an unpause cannot slip in before the move.
        if budget.paused(conn, action):
            move(conn, action, "approved", actor=actor, event="no_budget", reason="paused",
                 run_in=budget.refill_in(conn, action, units(action)), uncount_claim=True)
            return
        action = conn.execute(
            """
            UPDATE actions SET row_version = row_version + 1
             WHERE id = %s AND row_version = %s
               AND lease_expires_at > clock_timestamp() + make_interval(secs => %s)
            RETURNING *
            """,
            (action["id"], action["row_version"], send_time(crm) + FENCE_MARGIN),
        ).fetchone()
        if action is None:
            return  # our lease is gone or too short to cover the send: send nothing
        # F2, S1: the reconciler reads back only after started_at + settle_wait. The wait is ours, fixed
        # now, so a reconciler configured shorter cannot read back while this send may still land.
        attempt = conn.execute(
            """
            INSERT INTO attempts (action_id, number, lease_epoch, phase, before_value, after_value,
                                  expected_version, settle_wait)
            VALUES (%s, (SELECT count(*) + 1 FROM attempts WHERE action_id = %s), %s, 'sending', %s, %s, %s,
                    make_interval(secs => %s))
            RETURNING *
            """,
            (action["id"], action["id"], action["lease_epoch"], Jsonb(before) if before else None, Jsonb(change),
             expected_version, SEND_WINDOW + crm.timeout + crm.settle_delay),
        ).fetchone()

    # Step 7: write, starting within the send window and with lease left for the whole call (S1).
    # A worker that stalled past either sends nothing, and knows it: it finishes the attempt as not sent and requeues
    # the action (backoff, claim cap, audit), fenced like step 8, instead of leaving it to the lease, the reaper and the
    # reconciler's settle wait. If the action moved meanwhile (the reaper took it), this changes nothing.
    if time.monotonic() > min(intent_at + SEND_WINDOW, lease_ends - send_time(crm)):
        log.warning("action %s: too late to send (send window or lease); nothing sent, requeued", action["id"])
        with connect() as conn, conn.transaction():
            record_outcome(conn, action, attempt, "not_sent", actor=actor, settled_by="worker",
                           run_in=backoff(action["claim_count"]))
        return
    # The adapter's hard timeout bounds the call. Only an answer we can trust says "not sent";
    # anything else that may have left is `unknown`.
    answer, run_in, status, error, edited = None, 0.0, None, None, None
    try:
        answer = crm.write(action["record_id"], change, expected_version, reservation)
        outcome = "ok"
    except CrmError as e:
        # F3: a 5xx can follow an applied write, whatever class the adapter gave it.
        outcome = "unknown" if (e.status or 0) >= 500 else e.error_class
        run_in, status, error = backoff(action["claim_count"], e.retry_after), e.status, e
    except Exception:
        log.exception("write to %s failed unexpectedly", action["record_id"])
        outcome = "unknown"  # the bytes may have left
    # F5: did a write other than ours change a field we wrote since step 5 (ADR 0002)? The write stands either way;
    # without an answer, an edit in the gap cannot be ruled out (record_outcome), so undo is refused.
    if outcome == "ok" and expected_version is not None:
        try:
            edited = crm.changed_by_others(action["record_id"], change, expected_version, answer, reservation)
        except CrmError as e:
            error = e  # its pause (a 429, an auth error) commits with the outcome below
        except Exception:
            log.exception("checking %s for an edit in the gap failed", action["record_id"])

    # Step 8: record the outcome, fenced the same way, and in the same transaction the pause a 429 or an auth error
    # calls for (a crash between two commits would keep the outcome and lose the pause).
    with connect() as conn, conn.transaction():
        if record_outcome(conn, action, attempt, outcome, actor=actor, settled_by="worker", answer=answer,
                          run_in=run_in, status=status, edited=edited) is None:
            log.warning("action %s moved during its write; the reconciler will settle it", action["id"])
        if error:
            budget.pause_on(action, error, actor=actor, conn=conn)


def reread(action: dict, crm: CrmAdapter, reservation: Reservation, *, actor: str) -> CrmRecord | None:
    """Step 5: read the record again and check it is still as the agent read it (an undo: as the parent wrote it).
    Returns the record, or None once the action has been moved (failed, requeued or stale): then stop."""
    # A read sends nothing, so any failure is safe to retry, except these two.
    try:
        current = crm.read(action["record_id"], reservation)
    except CrmError as e:
        error_class = e.read_class()  # S4: a 5xx or timeout on a read is retryable
        with connect() as conn, conn.transaction():
            if error_class in ("permanent", "auth"):
                move(conn, action, "failed", actor=actor, event=f"read_{error_class}", status=e.status)
            else:
                requeue(conn, action, actor=actor, event=f"read_{error_class}", status=e.status,
                        run_in=backoff(action["claim_count"], e.retry_after))
            # A 429 or an auth error stops the tenant's other calls too, committed with the move above.
            budget.pause_on(action, e, actor=actor, conn=conn)
        return None
    if action["kind"] == "undo":
        # T4: an undo's guard is on its fields, not the record: each must still hold what the parent wrote
        # (the approver saw "after_value -> before_value"). An edit to another field does not block it.
        guard = parent_wrote(action)
        if not all(current.holds(field, value) for field, value in guard.items()):
            with connect() as conn, conn.transaction():
                move(conn, action, "stale", actor=actor, event="field_changed")
            return None
    elif current.version_for(crm_change(action)) != action["read_version"]:  # the fields it writes, not the record
        with connect() as conn, conn.transaction():
            move(conn, action, "stale", actor=actor, event="version_changed")
        return None
    return current


def still_ours(conn: psycopg.Connection, action: dict) -> bool:
    """Lock the action's row if it is still as we last saw it (our claim). A worker whose claim has moved on locks
    nothing, so it never holds another's row while it waits for the tenant's lock (the lock order, budget.py)."""
    return conn.execute("SELECT 1 FROM actions WHERE id = %s AND row_version = %s FOR UPDATE",
                        (action["id"], action["row_version"])).fetchone() is not None


def parent_wrote(undo: dict) -> dict:
    """The fields and values the undo's parent wrote: its written attempt's after_value, which never changes."""
    with connect() as conn:
        return conn.execute("SELECT after_value FROM attempts WHERE action_id = %s AND outcome = 'ok'",
                            (undo["parent_action_id"],)).fetchone()["after_value"]


def backoff(claim_count: int, retry_after: float | None = None) -> float:
    """Seconds until the next try: doubles with each claim, with jitter, never less than the CRM asked."""
    return max(retry_after or 0.0, min(300, 2 ** claim_count) * random.uniform(0.5, 1.0))


def main() -> None:
    register_adapters()
    if not ADAPTERS:
        raise SystemExit("no CRM adapter configured: nothing to claim")
    logging.basicConfig(level=logging.INFO)
    for crm in ADAPTERS.values():
        check_timing(crm, LEASE_SECONDS)  # refuse to start, rather than log the same error every poll
    while True:
        try:
            if run_once() is None:
                time.sleep(POLL_SECONDS)
        except Exception:
            # A claimed action that blew up is left to its lease and the reaper.
            log.exception("run_once failed")
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
