"""Approvals (design step 2): who may decide, what an approval records, and the approval queue."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from airlock import approvals, reaper, worker
from airlock.actions import Refused
from airlock.api import HOST_KEY_HEADER, app
from airlock.crm import ADAPTERS, FakeCrm

NEW = "2027-02-15"
REP = {"user_id": "rep-7", "role": "rep"}
MANAGER = {"user_id": "mgr-1", "role": "manager"}
A = {"tenant_id": "tenant-a"}  # every host call names its tenant (T2)


def propose(client, make_proposal, kind="update_close_date", payload=None, **overrides) -> dict:
    payload = payload or {"close_date": NEW}
    return client.post("/actions", json=make_proposal(kind=kind, payload=payload, read_version=1, **overrides)).json()


def state(db, action_id) -> str:
    return db.execute("SELECT state FROM actions WHERE id = %s", (action_id,)).fetchone()["state"]


def approval(db, action_id) -> dict:
    return db.execute("SELECT * FROM approvals WHERE action_id = %s", (action_id,)).fetchone()


def last_audit(db, action_id) -> dict:
    return db.execute("SELECT * FROM audit_log WHERE action_id = %s ORDER BY id DESC LIMIT 1", (action_id,)).fetchone()


def test_approval_records_who_when_role_and_the_diff_and_evidence_shown(db, client, crm, make_proposal):
    action = propose(client, make_proposal)
    client.get("/approvals/pending", params=A)  # the approver is shown the diff

    resp = client.post(f"/actions/{action['id']}/approve", params=A, json=REP)

    assert (resp.status_code, resp.json()["state"]) == (200, "approved")
    a = approval(db, action["id"])
    assert (a["decision"], a["decided_by"], a["decided_role"], a["read_version"]) == ("approved", "rep-7", "rep", 1)
    assert a["decided_at"] is not None
    assert (a["diff"], a["before_version"]) == ({"close_date": {"before": "2027-01-31", "after": NEW}}, 1)
    assert a["evidence"] == {"source": "email:msg-1", "quote": "Can we do Thursday instead?"}
    row = last_audit(db, action["id"])
    assert (row["actor"], row["event"], row["from_state"], row["to_state"], row["detail"]) == (
        "user:rep-7", "approved", "pending_approval", "approved", {"role": "rep"})


def test_approval_starts_the_approved_deadline(db, client, crm, make_proposal):
    """FINDINGS, second pass: approving must not keep the 72 h approval deadline."""
    action = propose(client, make_proposal)
    client.get("/approvals/pending", params=A)
    client.post(f"/actions/{action['id']}/approve", params=A, json=REP)
    deadline = db.execute("SELECT deadline_at FROM actions WHERE id = %s", (action["id"],)).fetchone()["deadline_at"]
    assert deadline == last_audit(db, action["id"])["at"] + timedelta(hours=24)  # from the approval, on the db clock


def test_an_approval_that_waited_for_the_row_lock_past_the_deadline_is_refused(
        db, client, crm, make_proposal, wait_until_blocked):
    """The deadline is compared with the clock once the row is locked, not with now(), the call's start."""
    action = propose(client, make_proposal)
    client.get("/approvals/pending", params=A)
    deadline = db.execute("UPDATE actions SET deadline_at = clock_timestamp() + interval '1 second' WHERE id = %s"
                          " RETURNING deadline_at", (action["id"],)).fetchone()["deadline_at"]

    with ThreadPoolExecutor(1) as pool:
        with db.transaction():
            db.execute("SELECT 1 FROM actions WHERE id = %s FOR UPDATE", (action["id"],))  # another call holds the row
            approving = pool.submit(approvals.decide, action["id"], "tenant-a", "approved", "rep-7", "rep")
            assert wait_until_blocked() < deadline  # the approval began before the deadline...
            time.sleep(1.2)  # ...and gets the row after it; the holder changes nothing
        with pytest.raises(Refused) as refused:
            approving.result()

    assert (refused.value.status, refused.value.detail) == (409, {"reason": "approval_expired"})
    assert state(db, action["id"]) == "pending_approval"


def test_a_rep_cannot_approve_an_amount_change_and_a_manager_can(db, client, crm, make_proposal):
    action = propose(client, make_proposal, kind="update_amount", payload={"amount": "60000.00"})
    client.get("/approvals/pending", params=A)

    refused = client.post(f"/actions/{action['id']}/approve", params=A, json=REP)
    assert (refused.status_code, refused.json()["detail"]) == (403, {"reason": "role_not_allowed"})
    assert state(db, action["id"]) == "pending_approval"

    assert client.post(f"/actions/{action['id']}/approve", params=A, json=MANAGER).status_code == 200


def test_an_agent_without_the_host_key_cannot_decide_undo_or_see_the_queue(db, client, make_proposal, monkeypatch):
    action = propose(client, make_proposal)
    agent = TestClient(app)  # agents are never given the host key
    forged = TestClient(app, headers={HOST_KEY_HEADER: "guess"})

    for caller in (agent, forged):
        for verb in ("approve", "reject"):
            resp = caller.post(f"/actions/{action['id']}/{verb}", json=MANAGER)
            assert (resp.status_code, resp.json()["detail"]) == (403, {"reason": "host_key_required"})
        assert caller.post(f"/actions/{action['id']}/undo", json={}).status_code == 403
        assert caller.get("/approvals/pending").status_code == 403

    monkeypatch.delenv("AIRLOCK_HOST_KEY")  # no key configured: the host routes are closed to everyone
    assert client.post(f"/actions/{action['id']}/approve", params=A, json=MANAGER).status_code == 403
    assert state(db, action["id"]) == "pending_approval"


def test_reject_ends_the_action_and_records_the_decision(db, client, crm, make_proposal):
    action = propose(client, make_proposal)

    resp = client.post(f"/actions/{action['id']}/reject", params=A, json=REP)

    assert (resp.status_code, resp.json()["state"]) == (200, "rejected")
    assert (approval(db, action["id"])["decision"], approval(db, action["id"])["decided_by"]) == ("rejected", "rep-7")
    row = last_audit(db, action["id"])
    assert (row["actor"], row["event"], row["from_state"], row["to_state"]) == (
        "user:rep-7", "rejected", "pending_approval", "rejected")
    assert worker.run_once(crm=crm) is None and crm.calls == []


def test_a_decided_or_missing_action_cannot_be_decided(client, crm, make_proposal):
    action = propose(client, make_proposal)
    client.get("/approvals/pending", params=A)
    client.post(f"/actions/{action['id']}/approve", params=A, json=REP)

    again = client.post(f"/actions/{action['id']}/reject", params=A, json=REP)
    assert (again.status_code, again.json()["detail"]) == (409, {"reason": "not_pending_approval"})
    missing = client.post("/actions/00000000-0000-0000-0000-000000000000/approve", params=A, json=REP)
    assert missing.status_code == 404


def test_queue_lists_pending_actions_with_diff_and_evidence_and_reads_the_crm_once(db, client, crm, make_proposal):
    action = propose(client, make_proposal)
    client.post("/actions", json=make_proposal())  # a note: approved at once, never in the queue

    [item] = client.get("/approvals/pending", params=A).json()
    assert (item["action_id"], item["kind"], item["record_id"], item["required_role"]) == (
        action["id"], "update_close_date", "deal-1", "rep")
    assert (item["diff"], item["read_version"], item["before_version"]) == (
        {"close_date": {"before": "2027-01-31", "after": NEW}}, 1, 1)
    assert item["evidence"] == {"source": "email:msg-1", "quote": "Can we do Thursday instead?"}

    client.get("/approvals/pending", params=A)
    assert crm.calls == [("read", "deal-1")]  # the value at read_version never changes, so it is kept
    assert client.get("/approvals/pending", params={"tenant_id": "tenant-b"}).json() == []


def test_queue_reads_are_budgeted(db, client, crm, make_proposal):
    """F12: the approval page's CRM read needs a reservation like any other call."""
    db.execute("UPDATE budget_ledger SET call_limit = 0")
    propose(client, make_proposal)

    [item] = client.get("/approvals/pending", params=A).json()

    assert (item["diff"], item["before_version"]) == ({"close_date": {"before": None, "after": NEW}}, None)
    assert crm.calls == []


def make_adapters() -> dict:
    """What AIRLOCK_ADAPTERS points at in the test below."""
    return {("tenant-z", "fake"): FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}})}


def test_the_api_process_registers_its_adapters_at_startup(db, make_proposal, monkeypatch):
    """T3: outside tests nothing else fills ADAPTERS in the API process, and without an adapter the queue
    cannot show a before value, so nothing could be approved."""
    monkeypatch.setenv("AIRLOCK_HOST_KEY", "k")
    monkeypatch.setenv("AIRLOCK_ADAPTERS", f"{__name__}:make_adapters")
    db.execute("INSERT INTO budget_ledger (tenant_id, crm, window_start, window_seconds, call_limit)"
               " VALUES ('tenant-z', 'fake', now(), 3600, 1000)")
    saved = dict(ADAPTERS)
    try:
        with TestClient(app, headers={HOST_KEY_HEADER: "k"}) as host:  # `with` runs the app's startup
            action = host.post("/actions", json=make_proposal(
                tenant_id="tenant-z", kind="update_close_date", payload={"close_date": NEW}, read_version=1)).json()
            [item] = host.get("/approvals/pending", params={"tenant_id": "tenant-z"}).json()
            approved = host.post(f"/actions/{action['id']}/approve", params={"tenant_id": "tenant-z"}, json=REP)
    finally:
        ADAPTERS.clear()
        ADAPTERS.update(saved)
    assert (item["diff"], item["before_version"]) == ({"close_date": {"before": "2027-01-31", "after": NEW}}, 1)
    assert approved.status_code == 200


def test_reject_needs_no_diff_but_approve_does(db, client, make_proposal):
    """T3: refusing is always safe; approving waits until the queue has shown the before values."""
    first, second = propose(client, make_proposal), propose(client, make_proposal, record_id="deal-2")
    client.get("/approvals/pending", params=A)  # no adapter here: the before values cannot be read

    assert client.post(f"/actions/{first['id']}/reject", params=A, json=REP).status_code == 200
    refused = client.post(f"/actions/{second['id']}/approve", params=A, json=REP)
    assert (refused.status_code, refused.json()["detail"]) == (409, {"reason": "diff_not_shown"})
    assert approval(db, second["id"])["shown_at"] is None


def test_an_envelope_with_no_usable_tenant_is_refused_and_files_nothing(db, client, make_proposal):
    """T7: the refusal is filed under the proposal's tenant; with none (not JSON, or not a string), only the
    422 answers, and nothing breaks."""
    assert client.post("/actions", content=b"{not json", headers={"Content-Type": "application/json"}).status_code == 422
    assert client.post("/actions", json=make_proposal(tenant_id=7)).status_code == 422
    assert client.post("/actions", json=[1, 2]).status_code == 422
    assert db.execute("SELECT count(*) AS n FROM audit_log").fetchone()["n"] == 0


def test_two_viewers_reading_at_once_are_shown_the_diff_that_was_stored(db, client, crm, make_proposal):
    """Two queue views (two API processes) both list the before as unread. The first reads it; the record moves;
    the second finds it read once it gets to it, and is shown the stored diff without a read of its own."""
    propose(client, make_proposal)
    first, second = (db.execute(approvals.QUEUE, ("tenant-a",)).fetchone() for _ in range(2))

    approvals.read_before(first)
    crm.person_edits("deal-1", {"close_date": "2027-06-30"})  # v2
    approvals.read_before(second)

    assert (second["diff"], second["before_version"]) == (first["diff"], 1)
    assert approval(db, first["action_id"])["before_version"] == 1
    assert crm.calls == [("read", "deal-1")]  # the second viewer finds it read, and reuses it without a call


@pytest.mark.parametrize("swept", [False, True], ids=["past_deadline", "rejected_by_reaper"])
def test_the_queue_spends_nothing_on_an_approval_that_expired_after_it_was_listed(
        swept, db, client, crm, make_proposal):
    """F12, review of slice 3: the queue lists, then reads each unread before. An approval whose deadline passes in
    between (the reaper may or may not have rejected it yet) is not worth a budget unit or a CRM call."""
    action = propose(client, make_proposal)
    [item] = db.execute(approvals.QUEUE, ("tenant-a",)).fetchall()  # listed while still pending
    db.execute("UPDATE actions SET deadline_at = clock_timestamp() - interval '1 second' WHERE id = %s",
               (action["id"],))
    if swept:
        reaper.run_once()

    approvals.read_before(item)

    assert crm.calls == []
    assert db.execute("SELECT used FROM budget_ledger WHERE tenant_id = 'tenant-a'").fetchone()["used"] == 0
    assert approval(db, action["id"])["before_version"] is None


def test_two_queue_loads_at_once_read_an_unread_before_once(db, client, crm, make_proposal):
    """F12: one view claims the unread diff before paying for its read. A view that loads while that read is in
    flight makes no call and spends nothing, instead of paying for a read whose answer is thrown away."""
    propose(client, make_proposal)
    crm.delay = 0.5  # the first view's read is still in flight while the second view loads

    with ThreadPoolExecutor(1) as pool:
        loading = pool.submit(approvals.pending, "tenant-a")
        for _ in range(500):  # until the first view's read has reached the CRM
            if crm.calls:
                break
            time.sleep(0.01)
        approvals.pending("tenant-a")
        loading.result()

    assert crm.calls == [("read", "deal-1")]
    assert db.execute("SELECT used FROM budget_ledger WHERE tenant_id = 'tenant-a'").fetchone()["used"] == 1
