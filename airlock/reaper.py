"""Reaper: owns every clock in the state machine.

- An expired `claimed` lease goes back to `approved` only if it has no `sending` attempt. With one,
  the CRM call may have gone out, so it becomes `unknown` for the reconciler.
- A wait past its `deadline_at` ends: pending_approval -> rejected, approved -> failed,
  unknown -> needs_human (F10), closing its open attempt as `unknown` (S7).

    uv run python -m airlock.reaper
"""

import logging
import time

from airlock.db import connect
from airlock.transitions import move, requeue

log = logging.getLogger("airlock.reaper")

LOCK_ID = 7_301  # pg advisory lock key: one reaper at a time, to save work (ADR 0001)
POLL_SECONDS = 5.0
AT_DEADLINE = {"pending_approval": "rejected", "approved": "failed", "unknown": "needs_human"}


def run_once() -> dict[str, str]:
    """Returns {action_id: new_state}; {} if another reaper holds the lock."""
    moved = {}
    with connect() as conn, conn.transaction():
        if not conn.execute("SELECT pg_try_advisory_xact_lock(%s) AS ok", (LOCK_ID,)).fetchone()["ok"]:
            return moved

        # Lock the rows first, then decide (F1). A worker's intent statement also locks the row, so
        # its intent either committed before our lock (we see the attempt below) or it waits for us,
        # finds row_version moved, and sends nothing.
        expired = conn.execute(
            "SELECT * FROM actions WHERE state = 'claimed' AND lease_expires_at <= now() FOR UPDATE SKIP LOCKED"
        ).fetchall()
        sending = {
            r["action_id"]
            for r in conn.execute(
                "SELECT action_id FROM attempts WHERE action_id = ANY(%s) AND phase = 'sending'",
                ([a["id"] for a in expired],),
            )
        }
        for a in expired:
            if a["id"] in sending:
                row = move(conn, a, "unknown", actor="reaper", event="lease_expired", lease_owner=a["lease_owner"])
            else:
                row = requeue(conn, a, actor="reaper", event="lease_expired", lease_owner=a["lease_owner"])
            moved[str(a["id"])] = row["state"]

        overdue = conn.execute(
            "SELECT * FROM actions WHERE state = ANY(%s) AND deadline_at <= now() FOR UPDATE SKIP LOCKED",
            (list(AT_DEADLINE),),
        ).fetchall()
        for a in overdue:
            row = move(conn, a, AT_DEADLINE[a["state"]], actor="reaper", event="deadline_passed")
            if a["state"] == "unknown":
                # S7: the wait is over, so the attempt is too; its outcome stays unknown (F14).
                conn.execute("UPDATE attempts SET phase = 'finished', outcome = 'unknown', finished_at = now()"
                             " WHERE action_id = %s AND phase = 'sending'", (a["id"],))
            moved[str(a["id"])] = row["state"]
    return moved


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    while True:
        try:
            for action_id, state in run_once().items():
                log.info("%s -> %s", action_id, state)
        except Exception:
            log.exception("run_once failed")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
