"""Approvals (design step 2): a person approves or rejects a pending action, and the queue they decide from.

The approval record itself is opened with the action (actions.open_approval). Who the approver is and what
role they hold come from the host application, which Airlock trusts (DESIGN.md, Limits); the API lets only
the host application call these (api.host_only).
"""

import logging

from psycopg.types.json import Jsonb

from airlock import budget
from airlock.actions import Refused
from airlock.crm import ADAPTERS, CrmError
from airlock.db import connect
from airlock.transitions import move

log = logging.getLogger("airlock.approvals")

ROLES = ("rep", "manager")  # in rising order: a manager may also decide what needs the rep


def decide(action_id, tenant_id: str, decision: str, user_id: str, role: str) -> dict:
    """Approve or reject a pending action of `tenant_id`. `decision` is 'approved' or 'rejected'. Returns the
    action row.

    Raises Refused: 404 no such action in this tenant (T2); 409 not pending (`not_pending_approval`) or past
    its deadline (`approval_expired`: the reaper rejects it, F10); 403 the role is below the one required;
    409 `diff_not_shown`, an approval before the queue showed the diff with its before values (T3). A
    rejection needs no diff: refusing is always safe.
    The approval holds the record's read_version: if the record has moved since, the worker's step 5
    finds it and the action ends `stale`, so an approval of an old diff is void (case 15).
    """
    with connect() as conn, conn.transaction():
        action = conn.execute("SELECT * FROM actions WHERE id = %s AND tenant_id = %s FOR UPDATE",
                              (action_id, tenant_id)).fetchone()
        if action is None:
            raise Refused(404, "not_found")
        if action["state"] != "pending_approval":
            raise Refused(409, "not_pending_approval")
        # The clock as it is now that the row is locked: now() is when this transaction began, and the locking
        # statement computed its columns before it waited for the lock.
        if conn.execute("SELECT %s <= clock_timestamp() AS expired", (action["deadline_at"],)).fetchone()["expired"]:
            raise Refused(409, "approval_expired")
        approval = conn.execute("SELECT required_role, shown_at FROM approvals WHERE action_id = %s",
                                (action_id,)).fetchone()
        if ROLES.index(role) < ROLES.index(approval["required_role"]):
            raise Refused(403, "role_not_allowed")
        if decision == "approved" and approval["shown_at"] is None:
            raise Refused(409, "diff_not_shown")
        # The diff and evidence shown are already on the approval; this adds who decided, as what, and when.
        conn.execute("UPDATE approvals SET decision = %s, decided_by = %s, decided_role = %s, decided_at = now()"
                     " WHERE action_id = %s", (decision, user_id, role, action_id))
        return move(conn, action, decision, actor=f"user:{user_id}", event=decision, role=role)


QUEUE = """
    SELECT p.id AS approval_id, a.id AS action_id, a.tenant_id, a.crm, a.kind, a.record_id, a.parent_action_id,
           p.required_role, p.read_version, p.before_version, p.diff, p.evidence, p.expires_at
      FROM approvals p JOIN actions a ON a.id = p.action_id
     WHERE a.tenant_id = %s AND a.state = 'pending_approval' AND a.deadline_at > now()
     ORDER BY a.created_at
"""


def pending(tenant_id: str) -> list[dict]:
    """GET /approvals/pending: one tenant's actions awaiting a decision (T2), oldest first, with the diff and
    evidence to show.

    A diff whose before values are not known yet is read from the CRM first (read_before). Each diff
    returned with its before values is marked shown, which approving requires (T3).
    """
    with connect() as conn:
        items = conn.execute(QUEUE, (tenant_id,)).fetchall()
    for item in items:
        if item["before_version"] is None:
            read_before(item)
    shown = [item["approval_id"] for item in items if item["before_version"] is not None]
    if shown:
        with connect() as conn:
            conn.execute("UPDATE approvals SET shown_at = now() WHERE id = ANY(%s) AND shown_at IS NULL", (shown,))
    return items


def read_before(item: dict) -> None:
    """Read the record once, with a reservation like any CRM call (F12), and keep its values as the diff's
    "before", with the version they were read at. The value at a given version never changes, so it is not
    read again. A before_version other than read_version means the record moved since the agent read it;
    approving is then void at step 5. With no adapter here, no budget, or an error, the before stays
    unknown and the next showing tries again.
    """
    # ponytail: one CRM read per unread item, in the request; move it to a background job if the queue is long.
    crm = ADAPTERS.get((item["tenant_id"], item["crm"]))
    if crm is None:
        return
    action = reservation = None
    try:
        with connect() as conn, conn.transaction():
            # Claim the read before paying for it: lock the action, as decide() and the reaper do, and hold it until
            # the before is stored. SKIP LOCKED: another viewer (API process or request) that finds it being read, or
            # being decided, makes no call and shows what is stored (still unread, so not yet shown).
            action = conn.execute("SELECT * FROM actions WHERE id = %s AND tenant_id = %s FOR UPDATE SKIP LOCKED",
                                  (item["action_id"], item["tenant_id"])).fetchone()
            # The queue was listed before this: since then the approval may have been decided, rejected at its
            # deadline, reached its deadline, or been read by another viewer. Compared with the clock now, not now().
            unread = action is not None and action["state"] == "pending_approval" and conn.execute(
                "SELECT before_version IS NULL AND %s > clock_timestamp() AS unread FROM approvals WHERE id = %s",
                (action["deadline_at"], item["approval_id"])).fetchone()["unread"]
            reservation = budget.reserve(action, units=1) if unread else None
            if reservation is not None:
                try:
                    record = crm.read(item["record_id"], reservation)
                except Exception as e:  # one bad read must not break the page (S3)
                    log.warning("could not read the before values for action %s: %s", item["action_id"], e)
                    if isinstance(e, CrmError):  # in this transaction, which holds the action's row (lock order)
                        budget.pause_on(action, e, actor="api", conn=conn)
                else:
                    diff = {field: {"before": record.fields.get(field), "after": d["after"]}
                            for field, d in item["diff"].items()}
                    conn.execute("UPDATE approvals SET diff = %s, before_version = %s WHERE id = %s",
                                 (Jsonb(diff), record.version_for(item["diff"]), item["approval_id"]))
            item.update(conn.execute("SELECT diff, before_version FROM approvals WHERE id = %s",
                                     (item["approval_id"],)).fetchone())
    finally:
        if reservation is not None:  # after our transaction, never inside it
            budget.release(action, reservation)
