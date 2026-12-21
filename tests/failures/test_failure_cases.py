"""The 18 "Failure cases to test" from docs/DESIGN.md (draft 2), in order.

Unmarked tests pass against slice 2. Tests marked `pending` name the slice that makes them pass; they are
strict, so the run fails the moment one starts passing.
"""

import importlib.util
import uuid

import pytest

from adversary import (
    APPROVE_BODY, NEW_DATE, REP_DATE, Crash, action, approved, assert_audit_chain, at_once, attempts,
    audit, backdate_attempts, crash_once, decide, drain, expire_lease, give_budget, kill_other_backends, make_due,
    post, reconciler_run, request_undo, writes,
)
from airlock import reaper, worker
from airlock.actions import Proposal, propose
from airlock.crm import FakeCrm
from airlock.db import connect


# 1
def test_case_01_same_proposal_sent_twice_at_once_makes_one_action(db, make_proposal):
    body = make_proposal()
    results = at_once(10, lambda _: propose(Proposal(**body)))

    assert len({str(row["id"]) for row, _ in results}) == 1
    assert sum(created for _, created in results) == 1
    assert db.execute("SELECT count(*) AS n FROM actions").fetchone()["n"] == 1
    events = [r["event"] for r in audit(db, results[0][0]["id"])]
    assert len(events) == len(set(events)), f"duplicate proposals wrote audit rows: {events}"


def test_case_01_duplicate_over_http_returns_the_existing_action(client, make_proposal):
    body = make_proposal()
    first, second = client.post("/actions", json=body), client.post("/actions", json=body)
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json()["id"] == second.json()["id"]


# 2
def test_case_02_two_workers_race_for_one_action_and_one_claims_it(db, client, crm, make_proposal):
    approved(client, make_proposal, db, kind="create_note")
    results = at_once(10, lambda _: worker.run_once(crm=crm))

    assert len([r for r in results if r is not None]) == 1
    assert len(writes(crm)) <= 1


# 3
def test_case_03_crash_after_claim_before_intent_is_requeued_by_reaper(db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db, kind="create_note")
    fired = []
    monkeypatch.setattr(worker, "process_claimed", crash_once(fired, worker.process_claimed))
    try:
        worker.run_once(crm=crm)
    except Crash:
        pass
    assert fired and action(db, action_id)["state"] == "claimed"

    assert action_id not in reaper.run_once(), "reaper took back a lease that had not expired"
    expire_lease(db, action_id)
    assert reaper.run_once() == {action_id: "approved"}

    row = action(db, action_id)
    assert (row["state"], row["lease_owner"], row["lease_expires_at"]) == ("approved", None, None)
    assert writes(crm) == []
    assert_audit_chain(db, action_id)


# 4
def test_case_04_reaper_sends_a_claim_with_a_sending_attempt_to_unknown(db, client, crm, make_proposal, monkeypatch):
    """Slice-1 half of case 4: the reaper and the claim query, with the intent row written by hand."""
    action_id = approved(client, make_proposal, db, kind="create_note")
    monkeypatch.setattr(worker, "process_claimed", crash_once([], worker.process_claimed))
    try:
        worker.run_once(crm=crm)
    except Crash:
        pass
    db.execute("INSERT INTO attempts (action_id, number, phase) VALUES (%s, 1, 'sending')", (action_id,))
    expire_lease(db, action_id)

    assert reaper.run_once() == {action_id: "unknown"}
    drain(crm)
    assert action(db, action_id)["state"] == "unknown"
    assert writes(crm) == []


def test_case_04_crash_after_intent_is_unknown_and_never_resent(db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db)
    sent = []
    monkeypatch.setattr(crm, "write", crash_once(sent, crm.write))
    try:
        worker.run_once(crm=crm)
    except Crash:
        pass
    assert sent, "the worker never reached the CRM write"
    assert [a["phase"] for a in attempts(db, action_id)] == ["sending"]

    expire_lease(db, action_id)
    assert reaper.run_once() == {action_id: "unknown"}
    drain(crm)
    assert action(db, action_id)["state"] == "unknown"
    assert len(sent) == 1 and crm.applied == []


# 5
@pytest.mark.parametrize("kind", ["update_close_date", "create_note"])
def test_case_05_answer_lost_after_apply_reconciles_to_written_without_second_write(
        kind, db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db, kind=kind)
    crm.drop_answer = True
    worker.run_once(crm=crm)
    crm.drop_answer = False
    assert action(db, action_id)["state"] == "unknown"

    backdate_attempts(db, action_id)
    reconciler_run()
    drain(crm)

    row = action(db, action_id)
    assert (row["state"], row["settled_by"]) == ("written", "reconcile")
    assert len(crm.applied) == 1


# 6
def test_case_06_timeout_without_apply_requeues_and_writes_once(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    assert action(db, action_id)["state"] == "unknown"

    backdate_attempts(db, action_id)  # past any settle delay (FINDINGS F2)
    reconciler_run()
    assert action(db, action_id)["state"] == "approved"
    make_due(db)
    drain(crm)

    assert action(db, action_id)["state"] == "written"
    assert len(crm.applied) == 1


# 7
def test_case_07_rep_edit_between_read_and_write_goes_stale(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)  # the agent read version 1
    crm.person_edits("deal-1", {"close_date": REP_DATE})  # version 2

    drain(crm)

    assert action(db, action_id)["state"] == "stale"
    assert writes(crm) == []
    assert crm.read("deal-1").fields["close_date"] == REP_DATE


# 8
def test_case_08_rep_edit_during_unknown_reconciles_to_stale(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    assert action(db, action_id)["state"] == "unknown"

    crm.person_edits("deal-1", {"close_date": REP_DATE})
    backdate_attempts(db, action_id)
    reconciler_run()
    make_due(db)
    drain(crm)

    assert action(db, action_id)["state"] == "stale"
    assert crm.applied == []
    assert crm.read("deal-1").fields["close_date"] == REP_DATE


# 9: the refusal is the undo action's own guard at its step 5 (the endpoint cannot see the CRM), so it ends `stale`.
def test_case_09_undo_after_rep_changed_field_again_is_refused(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    drain(crm)
    assert action(db, action_id)["state"] == "written"
    crm.person_edits("deal-1", {"close_date": REP_DATE})

    undo = request_undo(client, db, action_id)
    drain(crm)

    assert action(db, undo["id"])["state"] == "stale", "the undo's guard (field still equals after_value) let it through"
    assert len(crm.applied) == 1, "the undo was written over the rep's value"
    assert crm.read("deal-1").fields["close_date"] == REP_DATE
    assert action(db, action_id)["state"] == "written"


# 10
def test_case_10_undo_requested_twice_writes_once(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    drain(crm)
    assert action(db, action_id)["state"] == "written"

    first = request_undo(client, db, action_id, status=201)
    second = request_undo(client, db, action_id, status=200)
    assert first["id"] == second["id"]
    drain(crm)

    assert len(crm.applied) == 2, "expected the write and one undo"
    assert crm.read("deal-1").fields["close_date"] == "2027-01-31"
    assert action(db, action_id)["state"] == "undone"


# 11: one action per record, so twenty distinct records (draft 2, F4).
def test_case_11_twenty_workers_budget_of_ten_make_ten_calls_and_lose_nothing(db, client, make_proposal):
    crm = FakeCrm(records={f"deal-{i}": {"close_date": "2027-01-31"} for i in range(20)})
    give_budget(db, "tenant-a", crm, limit=10)
    ids = [approved(client, make_proposal, db, kind="create_note", record_id=f"deal-{i}") for i in range(20)]

    at_once(20, lambda _: worker.run_once(crm=crm))

    assert len(crm.calls) <= 10, f"{len(crm.calls)} CRM calls on a budget of 10"
    states = [action(db, i)["state"] for i in ids]
    assert states.count("written") >= 1
    assert states.count("written") + states.count("approved") == 20, f"actions lost: {states}"
    waiting = db.execute("SELECT count(*) AS n FROM actions WHERE state = 'approved' AND next_run_at > now()")
    assert waiting.fetchone()["n"] == states.count("approved"), "a waiting action has no next_run_at"


# 12
def test_case_12_429_pauses_the_tenant_and_other_tenants_keep_moving(db, client, crm, make_proposal):
    from airlock.crm import FakeCrm

    limited = FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}})
    limited.rate_limited = True
    give_budget(db, "tenant-a", limited)
    give_budget(db, "tenant-b", crm)
    a1 = approved(client, make_proposal, db, kind="create_note", tenant_id="tenant-a", record_id="deal-1")
    a2 = approved(client, make_proposal, db, kind="create_note", tenant_id="tenant-a", record_id="deal-1")
    b1 = approved(client, make_proposal, db, kind="create_note", tenant_id="tenant-b", record_id="deal-2")

    worker.run_once(crm=limited)  # takes a1, gets 429
    drain(crm)

    assert action(db, b1)["state"] == "written"
    assert all(record != "deal-1" for _, record in crm.calls), "tenant-a sent a call while paused"
    assert action(db, a1)["state"] == action(db, a2)["state"] == "approved"
    later = db.execute("SELECT next_run_at > now() AS later FROM actions WHERE id = %s", (a1,)).fetchone()
    assert later["later"], "the 429'd action has no backoff"
    # The pause itself (1 s, the fake's retry_after) may be over by now on a slow machine: its audit row is not.
    paused = db.execute("SELECT tenant_id, detail FROM audit_log WHERE event = 'paused'").fetchall()
    assert [(p["tenant_id"], p["detail"]["status"]) for p in paused] == [("tenant-a", 429)]


# 13
def test_case_13_401_stops_the_tenant_queue_and_nothing_is_retried(db, client, crm, make_proposal):
    give_budget(db, "tenant-a", crm)
    a1 = approved(client, make_proposal, db, kind="create_note")
    a2 = approved(client, make_proposal, db, kind="create_note")
    crm.unauthorized = True

    worker.run_once(crm=crm)
    calls = len(crm.calls)
    make_due(db)
    drain(crm)

    assert action(db, a1)["state"] == "failed"
    assert action(db, a2)["state"] == "approved"
    assert len(crm.calls) == calls, "a call was made after the 401"


# 14: draft 2, an invalid proposal is a 422 and no row.
@pytest.mark.parametrize("override, reason", [
    ({"kind": "delete_everything"}, "unknown_kind"),
    ({"kind": "update_close_date", "payload": {"close_date": "not a date"}, "read_version": 1}, "invalid_payload"),
], ids=["unknown_kind", "bad_payload"])
def test_case_14_invalid_proposal_is_refused_and_never_stored(override, reason, db, client, crm, make_proposal):
    resp = client.post("/actions", json=make_proposal(**override))
    drain(crm)

    assert (resp.status_code, resp.json()["detail"]) == (422, {"reason": reason})
    assert db.execute("SELECT count(*) AS n FROM actions").fetchone()["n"] == 0
    assert crm.calls == []


# 15: the approval is accepted, and void: step 5 sees the record moved past the diff the approver saw.
def test_case_15_approval_on_old_diff_is_void_once_record_moves(db, client, crm, make_proposal):
    row = post(client, make_proposal(kind="update_close_date", payload={"close_date": NEW_DATE}, read_version=1))
    assert row["state"] == "pending_approval"
    crm.person_edits("deal-1", {"close_date": REP_DATE})  # version 2: the record moved after the agent read it

    [item] = client.get("/approvals/pending", params={"tenant_id": "tenant-a"}).json()
    assert (item["read_version"], item["before_version"]) == (1, 2), "the queue does not show that the record moved"
    resp = decide(client, row["id"], role=APPROVE_BODY["role"], user_id=APPROVE_BODY["user_id"])
    assert resp.status_code == 200, resp.text
    drain(crm)

    assert action(db, row["id"])["state"] == "stale"
    assert writes(crm) == []


# 16
def test_case_16_window_with_zero_successes_raises_alarm_with_zero_errors(db, client, make_proposal):
    assert importlib.util.find_spec("airlock.alarms") is not None, "no airlock.alarms: nothing raises this alarm"
    from airlock import alarms

    for _ in range(3):
        approved(client, make_proposal, db, kind="create_note")
    db.execute("UPDATE actions SET created_at = now() - interval '2 hours', next_run_at = now() - interval '2 hours'")

    raised = alarms.check()
    assert any(a["tenant_id"] == "tenant-a" and a["kind"] == "no_successes" for a in raised)


# 17
@pytest.mark.parametrize("point", [
    "after_claim",
    "during_reread",
    "after_intent",
    "after_write",
])
def test_case_17_audit_chain_is_complete_after_a_crash_at_each_step(point, db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db)
    fired = []
    if point == "after_claim":
        monkeypatch.setattr(worker, "process_claimed", crash_once(fired, worker.process_claimed))
    elif point == "during_reread":
        monkeypatch.setattr(crm, "read", crash_once(fired, crm.read))
    elif point == "after_intent":
        monkeypatch.setattr(crm, "write", crash_once(fired, crm.write))
    else:
        monkeypatch.setattr(crm, "write", crash_once(fired, crm.write, after=True))

    try:
        worker.run_once(crm=crm)
    except Crash:
        pass
    assert fired, f"the crash point {point} was never reached"

    expire_lease(db, action_id)
    reaper.run_once()
    if action(db, action_id)["state"] == "unknown":
        backdate_attempts(db, action_id)
        reconciler_run()
    make_due(db)
    drain(crm)

    if point != "after_claim":
        assert action(db, action_id)["state"] == "written"
        assert len(crm.applied) == 1
    assert_audit_chain(db, action_id)


# 18
def test_case_18_database_down_between_claim_and_write_makes_no_crm_write(db, client, crm, make_proposal, monkeypatch):
    import os

    action_id = approved(client, make_proposal, db)
    up = os.environ["DATABASE_URL"]
    real_read, fired = crm.read, []

    def read_then_db_dies(record, reservation):  # CrmAdapter.read's signature
        result = real_read(record, reservation)
        if not fired:
            fired.append(1)
            kill_other_backends(db)
            monkeypatch.setenv("DATABASE_URL", "postgresql://airlock:airlock@127.0.0.1:1/down?connect_timeout=1")
        return result

    monkeypatch.setattr(crm, "read", read_then_db_dies)
    try:
        worker.run_once(crm=crm)
    except Exception:
        pass  # the worker may raise when the database is gone; what matters is what it sent
    monkeypatch.setenv("DATABASE_URL", up)
    assert fired, "the worker never re-read the record"
    assert writes(crm) == [], "the CRM was called without a committed intent"

    expire_lease(db, action_id)
    reaper.run_once()
    drain(crm)
    assert action(db, action_id)["state"] == "written"
    assert len(crm.applied) == 1


# Extra attack: two reapers at once each requeue an expired action exactly once. One record each (F4).
def test_two_reapers_at_once_requeue_each_action_once(db, client, crm, make_proposal):
    ids = [approved(client, make_proposal, db, kind="create_note", record_id=f"deal-{n}") for n in range(5)]
    for _ in ids:
        assert worker.claim(db, worker_id=f"w-{uuid.uuid4().hex[:6]}", lease_seconds=0)

    results = at_once(4, lambda _: reaper.run_once())

    merged = [k for r in results for k in r]
    assert sorted(merged) == sorted(ids)
    for i in ids:
        assert [r["event"] for r in audit(db, i)].count("lease_expired") == 1
        assert action(db, i)["state"] == "approved"


# F4 (draft 2): one action per record in flight. Five actions on one record, twenty racing claims.
def test_racing_workers_claim_one_action_per_record(db, client, make_proposal):
    ids = [approved(client, make_proposal, db, kind="create_note") for _ in range(5)]  # all on deal-1

    def claim(i):
        with connect() as conn:
            return worker.claim(conn, worker_id=f"w{i}", lease_seconds=30)

    claimed = [r for r in at_once(20, claim) if r]

    assert len(claimed) == 1
    rows = [action(db, i) for i in ids]
    assert [r["state"] for r in rows].count("claimed") == 1
    losers = [r for r in rows if r["state"] == "approved"]
    assert len(losers) == 4 and all(r["claim_count"] == 0 for r in losers), "a refused claim was counted"
