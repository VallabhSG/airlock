"""The audit log. Call write() inside the same transaction as the state change it records."""

import psycopg
from psycopg.types.json import Jsonb

# The only keys allowed in `detail`. No free-text payloads: CRM values and agent text never go here.
DETAIL_KEYS = {"reason", "kind", "risk_tier", "mode", "lease_owner", "lease_epoch", "attempt", "status",
               "overwrote_edit", "unattributed_edit", "role", "undo_action_id", "crm", "retry_after", "call_limit",
               "window_seconds", "time_zone"}


def write(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    action_id,
    actor: str,
    event: str,
    from_state: str | None,
    to_state: str | None,
    **detail,
) -> None:
    unknown = detail.keys() - DETAIL_KEYS
    if unknown:
        raise ValueError(f"audit detail keys not allowlisted: {sorted(unknown)}")
    conn.execute(
        "INSERT INTO audit_log (tenant_id, action_id, actor, event, from_state, to_state, detail)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (tenant_id, action_id, actor, event, from_state, to_state, Jsonb(detail)),
    )
