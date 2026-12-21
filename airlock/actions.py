"""Creating actions: an agent's proposal (design step 1) and a person's undo. Each is validated, inserted in
its first real state, audited and, if it needs a decision, given its approval record. One transaction."""

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

import psycopg
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from airlock import audit
from airlock.crm import RECORD_IDS
from airlock.db import connect
from airlock.transitions import DEADLINES


class Evidence(BaseModel):
    source: str = Field(min_length=1, max_length=200)  # e.g. "email:<message id>"
    quote: str = Field(min_length=1, max_length=2000)  # the line the agent acted on


class Proposal(BaseModel):
    """What an agent sends. The payload is checked separately, against the schema for (kind, schema_version)."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: str = Field(min_length=1, max_length=100)
    crm: Literal["fake", "hubspot"] = "fake"  # an adapter's name (crm.CHECK_CALLS); HubSpot: ADR 0002
    idempotency_key: str = Field(min_length=1, max_length=200)
    kind: str = Field(min_length=1, max_length=100)
    schema_version: int
    record_id: str = Field(min_length=1, max_length=200)
    payload: dict
    read_version: int | None = None
    evidence: Evidence
    mode: Literal["dry_run", "live"] = "live"


class Refused(Exception):
    """A request Airlock refuses, with its HTTP status and a reason: 422 invalid, 409 conflict, 403, 404."""

    def __init__(self, status: int, reason: str, existing_id=None):
        super().__init__(reason)
        self.status = status
        self.detail = {"reason": reason} | ({"existing_id": str(existing_id)} if existing_id else {})


# --- Payload schemas, one per (kind, schema_version) ---

class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoteV1(_Payload):
    body: str = Field(min_length=1, max_length=5000)


class CloseDateV1(_Payload):
    close_date: date


class AmountV1(_Payload):
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)  # never a float for money


@dataclass(frozen=True)
class KindSpec:
    payload: type[BaseModel]
    is_create: bool  # a create has no prior version, so no read_version; it changes no field


KINDS = {
    ("create_note", 1): KindSpec(NoteV1, is_create=True),
    ("update_close_date", 1): KindSpec(CloseDateV1, is_create=False),
    ("update_amount", 1): KindSpec(AmountV1, is_create=False),
}

# --- Risk tiers (design step 2) ---

TIERS = ("low", "medium", "high")
FIELD_TIERS = {"close_date": "medium", "amount": "high"}  # the CRM fields a change may touch
REQUIRED_ROLE = {"medium": "rep", "high": "manager"}  # low passes through


def risk_tier(fields) -> str:
    """The highest tier among the CRM fields a change touches. No field (a note) is low; a field with no
    rule here is high, so a new field needs a manager until someone decides otherwise."""
    return max((FIELD_TIERS.get(field, "high") for field in fields), key=TIERS.index, default="low")


def first_state(mode: str, tier: str) -> str:
    """Where a valid action starts, per the state machine in the design."""
    if mode == "dry_run":
        return "simulated"  # stored, never sent
    return "approved" if tier == "low" else "pending_approval"


def check(p: Proposal) -> tuple[dict, str]:
    """Returns (payload to store, risk tier), or raises Refused(422) and nothing is stored."""
    spec = KINDS.get((p.kind, p.schema_version))
    if spec is None:
        raise Refused(422, "unknown_kind")
    try:
        payload = spec.payload.model_validate(p.payload).model_dump(mode="json")
    except ValidationError:
        raise Refused(422, "invalid_payload") from None
    if spec.is_create and p.read_version is not None:
        raise Refused(422, "unexpected_read_version")
    if not spec.is_create and p.read_version is None:
        raise Refused(422, "missing_read_version")
    if p.crm in RECORD_IDS and not RECORD_IDS[p.crm].fullmatch(p.record_id):
        raise Refused(422, "invalid_record_id")  # not an id this CRM issues: another path, or another name for one
    return payload, risk_tier([] if spec.is_create else payload)  # an update's payload keys are CRM fields


def payload_hash(*what) -> str:
    """F8: what makes two actions with one key "the same": crm, kind, schema_version, record, payload,
    read_version and mode. Evidence is left out: it is the why, not the what."""
    return hashlib.sha256(json.dumps(what, sort_keys=True).encode()).hexdigest()


# --- Inserting ---

INSERT = """
    INSERT INTO actions (tenant_id, crm, key_source, idempotency_key, payload_hash, kind, schema_version, record_id,
                         payload, read_version, evidence_source, evidence_quote, risk_tier, mode, state,
                         parent_action_id, deadline_at)
    VALUES (%(tenant_id)s, %(crm)s, %(key_source)s, %(idempotency_key)s, %(payload_hash)s, %(kind)s,
            %(schema_version)s, %(record_id)s, %(payload)s, %(read_version)s, %(evidence_source)s,
            %(evidence_quote)s, %(risk_tier)s, %(mode)s, %(state)s, %(parent_action_id)s,
            now() + make_interval(secs => %(deadline)s))
    ON CONFLICT (tenant_id, key_source, idempotency_key) DO NOTHING
    RETURNING *
"""


def create(conn: psycopg.Connection, *, actor: str, event: str, before: dict | None = None, **values) -> dict | None:
    """Insert an action in its first real state with that state's deadline, audit it, and open its approval
    if it needs one, in the caller's transaction. Returns None if its key is taken (nothing is written).

    `before` is the value each field holds at read_version, when Airlock already knows it (an undo).
    """
    row = conn.execute(INSERT, values | {"deadline": DEADLINES.get(values["state"])}).fetchone()
    if row is None:
        return None
    audit.write(conn, tenant_id=row["tenant_id"], action_id=row["id"], actor=actor, event=event,
                from_state=None, to_state=row["state"], risk_tier=row["risk_tier"], mode=row["mode"])
    if row["state"] == "pending_approval":
        open_approval(conn, row, before)
    return row


def open_approval(conn: psycopg.Connection, action: dict, before: dict | None) -> None:
    """The approval record: who must decide, by when, and the diff and evidence they are shown. Without
    `before`, the queue reads it from the CRM the first time it is shown (approvals.pending)."""
    diff = {field: {"before": (before or {}).get(field), "after": value} for field, value in action["payload"].items()}
    # An undo has no evidence: its reason is its parent_action_id.
    evidence = None if action["kind"] == "undo" else Jsonb(
        {"source": action["evidence_source"], "quote": action["evidence_quote"]})
    conn.execute(
        "INSERT INTO approvals (action_id, required_role, read_version, diff, before_version, evidence, expires_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (action["id"], REQUIRED_ROLE[action["risk_tier"]], action["read_version"], Jsonb(diff),
         action["read_version"] if before else None, evidence, action["deadline_at"]),
    )


# --- The two ways an action is made ---

def propose(p: Proposal) -> tuple[dict, bool]:
    """Insert the action, or return the existing one for this (tenant, key). Returns (row, created).

    Raises Refused: 422 if invalid; 409 `no_budget` if the tenant has no budget on this CRM, or
    `key_reused_with_different_body` if the key was used before for a different proposal.
    """
    try:
        payload, tier = check(p)
    except Refused as e:
        # Never a kind we do not know: that is agent text.
        known = {"kind": p.kind} if any(kind == p.kind for kind, _ in KINDS) else {}
        record_refusal(p.tenant_id, e.detail["reason"], **known)
        raise
    with connect() as conn:
        budgeted = conn.execute("SELECT 1 FROM budget_ledger WHERE tenant_id = %s AND crm = %s",
                                (p.tenant_id, p.crm)).fetchone()
    if budgeted is None:
        # U4: a tenant with no budget on this CRM is never served (budget.py). Say so now, not at the deadline.
        record_refusal(p.tenant_id, "no_budget", kind=p.kind, crm=p.crm)
        raise Refused(409, "no_budget")
    digest = payload_hash(p.crm, p.kind, p.schema_version, p.record_id, payload, p.read_version, p.mode)

    with connect() as conn, conn.transaction():
        # Committed straight into its first real state, never "proposed" (F10). An agent's key is always
        # key_source 'agent'; only undo() inserts 'system' (F15).
        row = create(conn, actor="api", event="proposed",
                     tenant_id=p.tenant_id, crm=p.crm, key_source="agent", idempotency_key=p.idempotency_key,
                     payload_hash=digest, kind=p.kind, schema_version=p.schema_version, record_id=p.record_id,
                     payload=Jsonb(payload), read_version=p.read_version, evidence_source=p.evidence.source,
                     evidence_quote=p.evidence.quote, risk_tier=tier, mode=p.mode,
                     state=first_state(p.mode, tier), parent_action_id=None)
        if row is None:
            # A repeat. ON CONFLICT waited for the first insert to commit, and under READ COMMITTED
            # this new statement sees it. No state changed, so nothing to audit.
            existing = conn.execute(
                "SELECT * FROM actions WHERE tenant_id = %s AND key_source = 'agent' AND idempotency_key = %s",
                (p.tenant_id, p.idempotency_key),
            ).fetchone()
            if existing["payload_hash"] != digest:
                raise Refused(409, "key_reused_with_different_body", existing_id=existing["id"])  # F8
            return existing, False
    return row, True


def record_refusal(tenant_id: str, reason: str, **known) -> None:
    """The audit row for a refused proposal: no action row, so action_id is null. The reason and, from
    propose(), a known kind; never the payload or other agent text."""
    with connect() as conn:
        audit.write(conn, tenant_id=tenant_id, action_id=None, actor="api", event="refused",
                    from_state=None, to_state=None, reason=reason, **known)


DEAD = ("rejected", "stale", "failed")  # an undo that ended without writing (T5)


def undo(parent_id, tenant_id: str, user_id: str) -> tuple[dict, bool]:
    """POST /actions/{id}/undo: a new action that puts back what the parent's write replaced.
    Returns (row, created). Asking again returns the same undo while it is live or done; after one that
    ended without writing, a new one is made (T5), unless it may have written after all. Raises Refused (404, 409).

    Its key is the system's (F15). It goes through the same pipeline as any update: its tier comes from
    the fields it writes, and step 5 refuses it as `stale` unless each field still holds what the parent
    wrote (case 9, T4).
    """
    with connect() as conn, conn.transaction():
        # Locked, so two requests at once make one undo, and the parent cannot move while we look. Another
        # tenant's action is not found, so its existence is never confirmed (T2).
        parent = conn.execute("SELECT * FROM actions WHERE id = %s AND tenant_id = %s FOR UPDATE",
                              (parent_id, tenant_id)).fetchone()
        if parent is None:
            raise Refused(404, "not_found")
        undos = conn.execute("SELECT * FROM actions WHERE tenant_id = %s AND key_source = 'system'"
                             " AND parent_action_id = %s", (tenant_id, parent["id"])).fetchall()
        # At most one is not dead: a new one is made only when all the others are.
        live = [u for u in undos if u["state"] not in DEAD]
        if live:
            return live[0], False
        # A dead undo with an attempt whose outcome is unknown (it ended `stale` as indeterminate, F14) may have
        # written: another undo could write the old value again over a person's. A person checks the record.
        maybe_written = conn.execute(
            "SELECT 1 FROM attempts WHERE action_id = ANY(%s) AND (phase = 'sending' OR outcome = 'unknown')",
            ([u["id"] for u in undos],)).fetchone()
        if maybe_written:
            raise Refused(409, "undo_outcome_unknown")
        if parent["state"] != "written":
            raise Refused(409, "not_written")
        written = conn.execute("SELECT * FROM attempts WHERE action_id = %s AND outcome = 'ok'",
                               (parent["id"],)).fetchone()
        if written["before_value"] is None:
            raise Refused(409, "not_undoable")  # a create: nothing to put back, and adapters cannot delete
        if written["edit_in_gap"] is not False:
            # S2, T1: something else wrote a field we wrote between our step 5 and our write, or that could not be
            # ruled out (the adapter's answer, ADR 0002), so before_value may predate a person's edit: a value nobody
            # holds now. Whoever settled the write (the worker's answer or the reconciler's read-back), a person
            # picks the value.
            raise Refused(409, "overwrote_edit")

        payload, read_version = written["before_value"], written["crm_version_after"]
        tier = risk_tier(payload)
        key = f"undo:{parent['id']}" + (f":{len(undos) + 1}" if undos else "")
        row = create(conn, actor=f"user:{user_id}", event="undo_requested", before=written["after_value"],
                     tenant_id=parent["tenant_id"], crm=parent["crm"], key_source="system", idempotency_key=key,
                     payload_hash=payload_hash(parent["crm"], "undo", 1, parent["record_id"], payload,
                                               read_version, "live"),
                     kind="undo", schema_version=1, record_id=parent["record_id"], payload=Jsonb(payload),
                     read_version=read_version, evidence_source=None, evidence_quote=None, risk_tier=tier,
                     mode="live", state=first_state("live", tier), parent_action_id=parent["id"])
    return row, True


def crm_change(action: dict) -> dict:
    """What to send to the CRM for this action. A note carries a marker (our action id, unique and
    never chosen by an agent) so the reconciler can search for it."""
    if action["kind"] == "create_note":
        return {"note": {"body": action["payload"]["body"], "marker": str(action["id"])}}
    return dict(action["payload"])  # updates and undos: the payload's keys are CRM fields
