"""Helpers for the Adversary's failure tests (tests/failures/).

Written against docs/INTERFACES.md (slice 2) and docs/DESIGN.md draft 2. Each assumption below covers a piece
that INTERFACES.md does not pin down yet. When a slice lands and one of them proves wrong, fix it here.

- APPROVE_BODY: the body of POST /actions/{id}/approve (slice 3). It answers 200 with the action row; an approval
  after the deadline is refused with LATE_APPROVAL. An approval of an old diff is accepted and made void by step 5.
- POST /actions/{id}/undo (slice 3) answers like POST /actions: 201 with the new undo action (key_source 'system',
  parent_action_id set), 200 with the same row on a repeat. Its guard ("the field still equals after_value") runs at
  its own step 5, so an undo over a changed field ends `stale`.
- Third pass (T2, T3, T6): every host call names its tenant as the query parameter `tenant_id` (slice 3 ignores it,
  so these helpers work before and after T2); an approver is shown the queue before approving (T3); an undo request
  says who asked, body {"user_id"} (T6; slice 3 ignores the body).
- Slice 4 fails closed: a tenant with no ledger row is never served. The `db` fixture gives tenant-a one; any other
  tenant that should be served gets one from give_budget(), which also resets tenant-a's.
- Fourth pass (U4, ruling 2): an operator sets a tenant's budget with PUT /budget?tenant_id=&crm= (host), body
  {"user_id", "call_limit", "window_seconds"}: 200, the ledger row made or changed, and an audit row in the same
  transaction (event `budget_set`, action_id null, actor `user:<user_id>`, detail with `crm`). A tenant with no ledger
  row is refused at propose (409 or 422, reason `no_budget`, audited as `refused`), or accepted and reported by the
  next alarms.check() (kind `no_budget`), or moved to `needs_human`. The Builder adopts these shapes or tells me.
"""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

APPROVE_BODY = {"role": "rep", "user_id": "rep-1"}
LATE_APPROVAL = (409, {"reason": "approval_expired"})  # (status, detail) for an approval after the deadline
NEW_DATE = "2027-02-15"  # the close date the agent proposes; deal-1 starts at 2027-01-31
REP_DATE = "2027-06-30"  # the close date a person types


def pending(why: str):
    """Expected to fail until `why` lands. Strict: once it passes, the run fails until the marker comes off.

    Only an AssertionError (the behaviour is wrong) or NotImplementedError (the reconciler stub) counts as
    the expected failure. Anything else, such as a TypeError from a changed signature, is reported as a failure.
    """
    return pytest.mark.xfail(strict=True, raises=(AssertionError, NotImplementedError), reason=why)


class Crash(BaseException):
    """The worker process dies here. A BaseException, so `except Exception` in the code under test does not catch it."""


def crash_once(fired: list, real=None, after=False):
    """A stand-in for a step: the first call crashes (before or after the real step runs), later calls pass through."""
    def step(*args, **kwargs):
        if fired:
            return real(*args, **kwargs)
        fired.append(1)
        if after:
            real(*args, **kwargs)
        raise Crash()
    return step


# --- Reading state ---

def action(db, action_id) -> dict:
    return db.execute("SELECT * FROM actions WHERE id = %s", (action_id,)).fetchone()


def attempts(db, action_id) -> list[dict]:
    return db.execute("SELECT * FROM attempts WHERE action_id = %s ORDER BY number", (action_id,)).fetchall()


def audit(db, action_id) -> list[dict]:
    return db.execute("SELECT * FROM audit_log WHERE action_id = %s ORDER BY id", (action_id,)).fetchall()


def writes(crm) -> list:
    return [c for c in crm.calls if c[0] == "write"]


def assert_audit_chain(db, action_id) -> None:
    """Every state change has its audit row: the rows link from_state to the previous to_state, end to end."""
    rows = [r for r in audit(db, action_id) if r["to_state"] is not None]
    assert rows, "no audit rows at all"
    assert rows[0]["from_state"] is None, f"first audit row starts mid-life: {rows[0]['event']}"
    for prev, cur in zip(rows, rows[1:]):
        assert cur["from_state"] == prev["to_state"], (
            f"audit gap: {prev['event']} ended in {prev['to_state']}, next row {cur['event']} starts from {cur['from_state']}")
    assert rows[-1]["to_state"] == action(db, action_id)["state"], "last audit row does not match the action's state"


# --- Making actions ---

def post(client, body) -> dict:
    resp = client.post("/actions", json=body)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def approve_sql(db, action_id) -> None:
    """Move a pending action to approved by SQL, with its audit row. Only for a test that must approve from inside a
    CRM hook, where the queue's own CRM read would get in the way (F4); everything else uses approve_http."""
    from airlock import audit as audit_log

    with db.transaction():
        row = db.execute(
            "UPDATE actions SET state = 'approved', next_run_at = now()"
            " WHERE id = %s AND state = 'pending_approval' RETURNING tenant_id",
            (action_id,),
        ).fetchone()
        assert row, "action was not pending_approval"
        audit_log.write(db, tenant_id=row["tenant_id"], action_id=action_id, actor="test", event="approved",
                        from_state="pending_approval", to_state="approved")


def decide(client, action_id, verb="approve", tenant_id="tenant-a", role="manager", user_id="mgr-1"):
    """POST /actions/{id}/approve (or reject) as the host, for `tenant_id`. A manager may decide every tier."""
    return client.post(f"/actions/{action_id}/{verb}", params={"tenant_id": tenant_id},
                       json={"user_id": user_id, "role": role})


def approve_http(client, action_id, tenant_id="tenant-a", **who) -> dict:
    """An approver opens the queue (so the diff is shown, T3), then approves. Asserts 200."""
    assert client.get("/approvals/pending", params={"tenant_id": tenant_id}).status_code == 200
    resp = decide(client, action_id, tenant_id=tenant_id, **who)
    assert resp.status_code == 200, resp.text
    return resp.json()


def approved(client, make_proposal, db, kind="update_close_date", **overrides) -> str:
    """Propose one live action and get it to `approved` through the approve endpoint. Returns its id."""
    if kind == "update_close_date":
        overrides.setdefault("payload", {"close_date": NEW_DATE})
        overrides.setdefault("read_version", 1)
    row = post(client, make_proposal(kind=kind, **overrides))
    if row["state"] == "pending_approval":
        approve_http(client, row["id"], tenant_id=row["tenant_id"])
    return row["id"]


def request_undo(client, db, action_id, status=201, tenant_id="tenant-a") -> dict:
    """POST /actions/{id}/undo, expecting `status`; approve the undo action if it waits for approval."""
    resp = client.post(f"/actions/{action_id}/undo", params={"tenant_id": tenant_id}, json={"user_id": "rep-1"})
    assert resp.status_code == status, resp.text
    row = resp.json()
    if row["state"] == "pending_approval":
        approve_http(client, row["id"], tenant_id=tenant_id)
    return row


# --- Moving time and the world ---

def expire_lease(db, action_id) -> None:
    db.execute("UPDATE actions SET lease_expires_at = now() - interval '1 second'"
               " WHERE id = %s AND state = 'claimed'", (action_id,))


def lease_runs_out(db, action_id) -> None:
    """The clock passes the end of the action's claim: its lease and the budget reservation made under it (which
    ends with the lease) are both over. expire_lease() moves the lease alone. The reservation ends now, not a second
    ago: a test runs inside a window that began less than a second ago, and the claim was made in it."""
    expire_lease(db, action_id)
    db.execute("UPDATE budget_reservations SET expires_at = now() WHERE action_id = %s", (action_id,))


def backdate_attempts(db, action_id, seconds=3600) -> None:
    """Push attempts into the past, so any settle delay the reconciler waits for has passed."""
    db.execute("UPDATE attempts SET started_at = started_at - make_interval(secs => %s) WHERE action_id = %s",
               (seconds, action_id))


def make_due(db) -> None:
    """Skip backoff: every approved action is due now."""
    db.execute("UPDATE actions SET next_run_at = now() WHERE state = 'approved'")


def give_budget(db, tenant_id, crm, limit=1000, window_seconds=3600) -> None:
    """The tenant's ledger row, as an operator sets it: a fresh window from now, nothing used."""
    db.execute(
        "INSERT INTO budget_ledger (tenant_id, crm, window_start, window_seconds, call_limit)"
        " VALUES (%s, %s, now(), %s, %s)"
        " ON CONFLICT (tenant_id, crm) DO UPDATE SET window_start = now(), window_seconds = EXCLUDED.window_seconds,"
        "                                            call_limit = EXCLUDED.call_limit, used = 0",
        (tenant_id, getattr(crm, "name", "fake"), window_seconds, limit),
    )


def kill_other_backends(db) -> int:
    """Terminate every other connection to the test database (a database restart, as seen by the workers)."""
    return len(db.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
        " WHERE datname = current_database() AND pid <> pg_backend_pid()"
    ).fetchall())


# --- Running things ---

def drain(crm, runs=20) -> None:
    """Run the worker until nothing is due."""
    from airlock import worker

    for _ in range(runs):
        if worker.run_once(crm=crm) is None:
            return


def reconciler_run():
    from airlock import reconciler

    return reconciler.run_once()


def at_once(n, fn) -> list:
    """Call fn(i) from n threads released together; return the results in order."""
    barrier = threading.Barrier(n)

    def go(i):
        barrier.wait()
        return fn(i)

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(go, range(n)))
