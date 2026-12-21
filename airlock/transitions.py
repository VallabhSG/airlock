"""Moving an action between states. Every move is a compare-and-set on row_version with its audit row,
in the caller's transaction, so a decision made on an old read changes nothing (F6)."""

import psycopg

from airlock import audit
from airlock.crm import CrmRecord

# How long an action may wait in each waiting state before the reaper ends the wait (F10).
DEADLINES = {
    "pending_approval": 72 * 3600,
    "approved": 24 * 3600,  # a retry does not reset it (S5)
    "unknown": 24 * 3600,
}
CLAIM_CAP = 5  # F9: an action claimed this many times without finishing fails


def move(conn: psycopg.Connection, action: dict, to_state: str, *, actor: str, event: str,
         run_in: float = 0.0, settled_by: str | None = None, overwrote_edit: bool = False,
         uncount_claim: bool = False, **detail) -> dict | None:
    """Move `action` (a row as read) to `to_state` and audit it. Returns the new row, or None if the
    row changed since it was read; then nothing is written and the caller must stop.

    Leaving `claimed` clears the lease (the schema requires it). An approval starts the `approved`
    deadline. Entering `unknown` starts its own deadline and keeps the `approved` one aside; going back
    to `approved` puts that one back, so a retry never resets it (S5). Other moves keep the deadline.
    Times are offsets from the database clock (F7): `run_in` seconds sets next_run_at.
    `uncount_claim` takes back the claim that led here: a release for lack of budget was not a try (F9).
    """
    # In SET, `state` and the other columns on the right-hand side are the row's values before this UPDATE.
    row = conn.execute(
        """
        UPDATE actions
           SET state = %(to_state)s,
               row_version = row_version + 1,
               lease_owner = NULL,
               lease_expires_at = NULL,
               next_run_at = now() + make_interval(secs => %(run_in)s),
               deadline_at = CASE
                   WHEN %(to_state)s = 'unknown' THEN now() + make_interval(secs => %(unknown_wait)s)
                   WHEN %(to_state)s = 'approved' AND state = 'pending_approval'
                       THEN now() + make_interval(secs => %(approved_wait)s)
                   WHEN %(to_state)s = 'approved' THEN coalesce(approved_deadline_at, deadline_at)
                   ELSE deadline_at END,
               approved_deadline_at = CASE WHEN %(to_state)s = 'unknown' THEN deadline_at
                                           ELSE approved_deadline_at END,
               settled_by = coalesce(%(settled_by)s, settled_by),
               overwrote_edit = overwrote_edit OR %(overwrote_edit)s,
               claim_count = claim_count - %(uncount)s
         WHERE id = %(id)s AND row_version = %(row_version)s
        RETURNING *
        """,
        {"to_state": to_state, "run_in": run_in, "settled_by": settled_by, "overwrote_edit": overwrote_edit,
         "uncount": int(uncount_claim),
         "unknown_wait": DEADLINES["unknown"], "approved_wait": DEADLINES["approved"],
         "id": action["id"], "row_version": action["row_version"]},
    ).fetchone()
    if row is None:
        return None
    if overwrote_edit:
        detail["overwrote_edit"] = True  # S6: the append-only log says a person's value was overwritten
    audit.write(conn, tenant_id=action["tenant_id"], action_id=action["id"], actor=actor, event=event,
                from_state=action["state"], to_state=to_state, **detail)
    return row


def requeue(conn: psycopg.Connection, action: dict, *, actor: str, event: str, run_in: float = 0.0,
            **detail) -> dict | None:
    """Back to `approved` for another try, or to `failed` once it has been claimed CLAIM_CAP times (F9)."""
    if action["claim_count"] >= CLAIM_CAP:
        return move(conn, action, "failed", actor=actor, event=event, reason="claim_cap", **detail)
    return move(conn, action, "approved", actor=actor, event=event, run_in=run_in, **detail)


# Each outcome of an attempt: where the action goes, and what the attempt row records.
# Where nobody can know what the CRM did, the attempt stays `unknown` (F14).
OUTCOMES = {
    "ok": ("written", "ok"),
    "unknown": ("unknown", "unknown"),
    "retryable": ("approved", "retryable"),  # provably not sent
    "not_sent": ("approved", "retryable"),  # the worker decided not to send (S1): provably not sent either
    "not_applied": ("approved", "not_applied"),  # reconciler, after the settle delay (F2)
    "permanent": ("failed", "permanent"),
    "auth": ("failed", "auth"),
    "stale": ("stale", "stale"),  # a conditional write refused it
    "indeterminate": ("stale", "unknown"),  # reconciler: a third value; ours may have landed and been overwritten
    "gone": ("needs_human", "unknown"),  # reconciler: the record was deleted (F10)
}


def record_outcome(conn: psycopg.Connection, action: dict, attempt: dict, outcome: str, *, actor: str,
                   settled_by: str, answer: CrmRecord | None = None, run_in: float = 0.0,
                   edited: bool | None = None, **detail) -> dict | None:
    """Design step 8. The worker calls it after its write; the reconciler calls it to settle an
    `unknown` (F13), so a reconciled write ends exactly like a confirmed one.

    Finishes the attempt and moves the action, in the caller's transaction. A written attempt keeps
    before_value and after_value (stored at intent): that pair is the undo record. A written undo moves
    its parent to `undone` here too. Returns the new action row, or None if the action moved since it
    was read (F6): then nothing is written.

    `edited` is the adapter's changed_by_others() for a written update: whether a write other than ours changed a
    field we wrote after the version step 5 accepted (read_version, or for an undo the version its field guard
    passed, T4). None means nobody could say (the check failed), which counts as an edit that cannot be ruled out.
    """
    to_state, attempt_outcome = OUTCOMES[outcome]
    # The version of the fields written (after_value is the change), which an undo takes as its read_version.
    version_after = answer.version_for(attempt["after_value"] or {}) if answer else None
    # F5: without a conditional write, check afterwards (ADR 0002). Stored on the attempt as edit_in_gap, which the
    # undo guard reads (T1): true, or not ruled out, and a person picks the value. NULL unless a written update.
    gap = (edited is not False) if outcome == "ok" and attempt["expected_version"] is not None else None
    # Only the worker's check, whose window ends at our write's own answer, shows the other edit came before ours. A
    # read-back cannot tell before from after, and a check that failed says nothing: recorded as unattributed.
    overwrote = edited is True and settled_by == "worker"
    if gap and not overwrote:
        detail["unattributed_edit"] = True

    common = dict(actor=actor, event=outcome, attempt=attempt["number"], **detail)
    if to_state == "approved":
        moved = requeue(conn, action, run_in=run_in, **common)
    else:
        moved = move(conn, action, to_state, settled_by=settled_by if to_state == "written" else None,
                     overwrote_edit=overwrote, **common)
    if moved is None:
        return None

    # finished_at is the clock now, not now(): this is the end of the caller's transaction, which for the reconciler
    # began before its read-back. alarms.check() counts a write in the window it committed in by this time.
    conn.execute(
        "UPDATE attempts SET phase = 'finished', outcome = %s, crm_version_after = %s, edit_in_gap = %s,"
        "                    finished_at = clock_timestamp()"
        " WHERE id = %s",
        (attempt_outcome, version_after, gap, attempt["id"]),
    )
    if to_state == "written" and action["kind"] == "undo":
        parent = conn.execute("SELECT * FROM actions WHERE id = %s FOR UPDATE",
                              (action["parent_action_id"],)).fetchone()
        if parent["state"] == "written":  # a parent is undone once, even if it has had more than one undo (T5)
            move(conn, parent, "undone", actor=actor, event="undone", undo_action_id=str(action["id"]))
    return moved
