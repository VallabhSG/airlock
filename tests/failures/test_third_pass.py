"""Third pass: attacks on the slice 3 code (approvals, undo, the reconciler's deleted-record fix). One test or more per
finding in docs/FINDINGS.md, "Third pass (slice 3 code)", numbered in severity order (T1 to T8).

Tests marked `pending("slice 3 fix: ...")` fail against commit 33de1e6 for the reason their finding names; they are
the Builder's targets. The unmarked tests at the end are attacks that held; they pin that behaviour.
"""

import pytest

from adversary import (
    REP_DATE, action, approve_http, approved, at_once, audit, backdate_attempts, decide, drain, make_due, pending,
    post, reconciler_run, request_undo,
)
from airlock import reaper, worker
from airlock.crm import ADAPTERS

OLD_DATE = "2027-01-31"  # deal-1's close date before the agent's write
A = {"tenant_id": "tenant-a"}


def written_update(client, crm, make_proposal, db, **overrides) -> str:
    """An approved close-date change (Jan to Feb) on deal-1, written. Returns its id."""
    action_id = approved(client, make_proposal, db, **overrides)
    drain(crm)
    assert action(db, action_id)["state"] == "written"
    return action_id


def ask_undo(client, action_id, tenant_id="tenant-a", user_id="rep-1"):
    return client.post(f"/actions/{action_id}/undo", params={"tenant_id": tenant_id}, json={"user_id": user_id})


def undo_rows(db) -> list[dict]:
    return db.execute("SELECT * FROM actions WHERE kind = 'undo'").fetchall()


# T1 (wrong write): S2 again, through the reconciler. A rep's edit inside the gap, then our answer lost: the reconciler
# settles `written` with `unattributed_edit` and never sets `overwrote_edit`, so undo is allowed and puts back Jan,
# erasing the rep's Jun a second time.
def test_t1_undo_of_a_reconciled_write_over_a_reps_edit_does_not_restore_the_pre_edit_value(
        db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)  # the agent read v1 (Jan) and proposes Feb
    crm.person_edits_on_next_write = {"close_date": REP_DATE}  # a rep types Jun inside the gap (v2)
    crm.drop_answer = True  # our Feb lands over it (v3) and the answer is lost
    worker.run_once(crm=crm)
    crm.drop_answer = False
    assert action(db, action_id)["state"] == "unknown"
    backdate_attempts(db, action_id)
    reconciler_run()
    row = action(db, action_id)
    assert (row["state"], row["settled_by"], row["overwrote_edit"]) == ("written", "reconcile", False)

    resp = ask_undo(client, action_id)
    if resp.status_code == 201:
        approve_http(client, resp.json()["id"])  # the approver is shown "Feb -> Jan" and nothing about Jun
        drain(crm)

    assert crm.read("deal-1").fields["close_date"] != OLD_DATE, "undo restored a value nobody holds any more"
    assert resp.status_code == 409 and resp.json()["detail"]["reason"] in ("overwrote_edit", "unattributed_edit")


# T2 (unauthorised action): the host routes take an action id and nothing else. One host key serves every tenant, and
# the host has no way to tell Airlock which tenant its user belongs to, so a call made for tenant-b's manager approves
# tenant-a's amount change and creates an undo of tenant-a's write.
def test_t2_a_host_call_for_one_tenant_cannot_act_on_another_tenants_action(db, client, crm, make_proposal):
    parent = written_update(client, crm, make_proposal, db)
    amount = post(client, make_proposal(kind="update_amount", payload={"amount": "900000.00"}, read_version=1,
                                        record_id="deal-2"))
    client.get("/approvals/pending", params=A)  # tenant-a's own approver has been shown the diff

    undo = ask_undo(client, parent, tenant_id="tenant-b", user_id="mgr-b")
    decision = decide(client, amount["id"], tenant_id="tenant-b", user_id="mgr-b")

    assert undo_rows(db) == [], "a call for tenant-b made an undo of tenant-a's write"
    assert action(db, amount["id"])["state"] == "pending_approval", "tenant-b's manager approved tenant-a's amount"
    assert (undo.status_code, undo.json().get("detail")) == (404, {"reason": "not_found"})
    assert (decision.status_code, decision.json().get("detail")) == (404, {"reason": "not_found"})


def test_t2_the_queue_never_lists_two_tenants_at_once(db, client, crm, make_proposal):
    for tenant in ("tenant-a", "tenant-b"):
        post(client, make_proposal(tenant_id=tenant, kind="update_amount", payload={"amount": "60000.00"},
                                   read_version=1))

    resp = client.get("/approvals/pending")  # the host forgot the parameter

    tenants = {item["tenant_id"] for item in resp.json()} if resp.status_code == 200 else set()
    assert len(tenants) <= 1, f"one call listed the diffs and evidence of {sorted(tenants)}"
    assert resp.status_code == 422


# T3 (unauthorised action): approve does not check that the approver was ever shown the diff. Nothing registers an
# adapter in the API process (only tests and the demo script fill ADAPTERS, in their own process), so outside tests
# the queue always shows `before: null`, and the demo approves without opening the queue at all.
@pytest.mark.parametrize("shown", ["never", "read_failed"])
def test_t3_an_approval_without_the_diff_shown_is_refused(shown, db, client, crm, make_proposal, monkeypatch):
    row = post(client, make_proposal(kind="update_amount", payload={"amount": "900000.00"}, read_version=1))
    if shown == "read_failed":
        monkeypatch.delitem(ADAPTERS, ("tenant-a", "fake"))  # the API process has no adapter for this tenant
        [item] = client.get("/approvals/pending", params=A).json()
        assert (item["diff"], item["before_version"]) == ({"amount": {"before": None, "after": "900000.00"}}, None)

    resp = decide(client, row["id"])  # a manager approves 900000 without seeing that it replaces 50000
    drain(crm)  # the worker process has its adapter (crm=)

    assert crm.read("deal-1").fields["amount"] == "50000.00", "an amount was written over a value nobody was shown"
    assert (resp.status_code, resp.json().get("detail")) == (409, {"reason": "diff_not_shown"})


# T4 (stuck; ruling, 19 Dec): an undo applies while the field still holds the parent's after_value, whatever else
# changed on the record. Slice 3 guards it with the record's version, so an edit to another field makes it `stale` for
# ever. Parametrised over conditional writes, and with a reconcile, because a fix at step 5 alone is not enough: the
# conditional write, the F5 overwrite check and the reconciler's "untouched" check all compare with read_version too.
@pytest.mark.parametrize("conditional_writes", [False, True], ids=["plain", "conditional"])
def test_t4_undo_applies_after_an_edit_to_another_field(conditional_writes, db, client, crm, make_proposal):
    crm.conditional_writes = conditional_writes
    parent = written_update(client, crm, make_proposal, db)  # close_date Feb at v2
    crm.person_edits("deal-1", {"amount": "75000.00"})  # v3: a field the undo does not touch

    undo = request_undo(client, db, parent)
    drain(crm)

    row = action(db, undo["id"])
    assert row["state"] == "written", f"the undo ended {row['state']}: an edit to another field blocked it"
    assert crm.read("deal-1").fields == {"close_date": OLD_DATE, "amount": "75000.00"}
    assert action(db, parent)["state"] == "undone"
    assert not row["overwrote_edit"], "the undo's own write was flagged as overwriting a person's edit"


def test_t4_undo_that_timed_out_after_an_edit_to_another_field_is_retried(db, client, crm, make_proposal):
    parent = written_update(client, crm, make_proposal, db)
    crm.person_edits("deal-1", {"amount": "75000.00"})
    undo = request_undo(client, db, parent)
    crm.fail_before_apply = "unknown"  # a timeout; the request never reached the CRM
    drain(crm)
    crm.fail_before_apply = None
    assert action(db, undo["id"])["state"] == "unknown", "the undo was never sent"

    backdate_attempts(db, undo["id"])
    reconciler_run()
    assert action(db, undo["id"])["state"] == "approved", "the read-back compared with the parent's version"
    make_due(db)
    drain(crm)

    assert action(db, undo["id"])["state"] == "written"
    assert crm.read("deal-1").fields["close_date"] == OLD_DATE


# T5 (stuck): undo answers "200, the same undo, whatever happened to it". An undo that ended without writing
# (rejected by a misclick, expired over a long weekend, failed at its deadline) makes its parent impossible to undo.
@pytest.mark.parametrize("how", ["rejected", "expired"])
def test_t5_a_dead_undo_does_not_block_undo_for_ever(how, db, client, crm, make_proposal):
    parent = written_update(client, crm, make_proposal, db)
    first = ask_undo(client, parent).json()
    if how == "rejected":
        assert decide(client, first["id"], verb="reject").status_code == 200
    else:
        db.execute("UPDATE actions SET deadline_at = now() - interval '1 second' WHERE id = %s", (first["id"],))
        reaper.run_once()  # nobody decided within 72 h
    assert action(db, first["id"])["state"] == "rejected"

    again = ask_undo(client, parent)
    assert again.status_code == 201, f"undo is impossible for ever: {again.status_code}, {again.json().get('state')}"
    approve_http(client, again.json()["id"])
    drain(crm)
    assert crm.read("deal-1").fields["close_date"] == OLD_DATE
    assert action(db, parent)["state"] == "undone"


# T6 (lost audit): the undo request ignores its body, so its audit row says actor "host": nobody can tell which
# person asked for a change to the CRM.
def test_t6_undo_request_records_who_asked(db, client, crm, make_proposal):
    parent = written_update(client, crm, make_proposal, db)

    resp = ask_undo(client, parent, user_id="rep-9")

    assert resp.status_code == 201
    [created] = [r for r in audit(db, resp.json()["id"]) if r["from_state"] is None]
    assert created["actor"] == "user:rep-9", f"the audit says {created['actor']!r} asked for the undo"


# T7 (lost audit): DESIGN.md audits every invalid proposal. One refused by FastAPI's envelope check never reaches
# propose(), so an agent trying to choose its own key_source or parent leaves no trace.
@pytest.mark.parametrize("forged", [
    {"key_source": "system"},
    {"parent_action_id": "00000000-0000-0000-0000-000000000000"},
    {"crm": "salesforce"},
], ids=["key_source", "parent_action_id", "crm"])
def test_t7_a_forged_envelope_leaves_an_audit_row(forged, db, client, make_proposal):
    resp = client.post("/actions", json=make_proposal(**forged))

    assert resp.status_code == 422
    rows = db.execute("SELECT * FROM audit_log WHERE event = 'refused' AND tenant_id = 'tenant-a'").fetchall()
    assert len(rows) == 1, f"an agent sent {sorted(forged)} and nothing recorded it"
    assert set(rows[0]["detail"]) <= {"reason", "kind"}, "agent text reached the audit log"


# T8 (cosmetic): INTERFACES.md says an undo's approval has evidence null; it stores {"source": null, "quote": null}.
def test_t8_undo_approval_evidence_is_null(db, client, crm, make_proposal):
    parent = written_update(client, crm, make_proposal, db)
    undo = ask_undo(client, parent).json()

    [item] = client.get("/approvals/pending", params=A).json()

    assert item["action_id"] == undo["id"]
    assert item["evidence"] is None


# --- Attacks that held ---

def test_racing_decisions_one_wins_and_the_record_agrees(db, client, crm, make_proposal):
    row = post(client, make_proposal(kind="update_close_date", payload={"close_date": "2027-02-15"}, read_version=1))
    client.get("/approvals/pending", params=A)

    answers = at_once(10, lambda i: decide(client, row["id"], verb="approve" if i % 2 else "reject").status_code)

    assert sorted(answers) == [200] + [409] * 9
    state = action(db, row["id"])["state"]
    decision = db.execute("SELECT decision FROM approvals WHERE action_id = %s", (row["id"],)).fetchone()["decision"]
    assert decision == state
    assert [r["event"] for r in audit(db, row["id"])] == ["proposed", state]


def test_undo_requested_at_once_makes_one_undo(db, client, crm, make_proposal):
    parent = written_update(client, crm, make_proposal, db)

    answers = at_once(10, lambda _: ask_undo(client, parent))

    assert sorted(r.status_code for r in answers) == [200] * 9 + [201]
    assert len({r.json()["id"] for r in answers}) == 1
    [undo] = undo_rows(db)
    assert [r["event"] for r in audit(db, undo["id"])] == ["undo_requested"]


def test_undo_is_refused_while_the_parent_is_in_flight(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    assert str(worker.claim(db, worker_id="w-t", lease_seconds=60)["id"]) == action_id  # claimed
    assert (ask_undo(client, action_id).status_code, action(db, action_id)["state"]) == (409, "claimed")

    db.execute("UPDATE actions SET state = 'unknown', lease_owner = NULL, lease_expires_at = NULL WHERE id = %s",
               (action_id,))
    assert ask_undo(client, action_id).json()["detail"] == {"reason": "not_written"}
    assert undo_rows(db) == []


def test_an_undo_and_a_new_agent_action_on_the_same_record_do_not_both_write(db, client, crm, make_proposal):
    parent = written_update(client, crm, make_proposal, db)  # Feb at v2
    undo = request_undo(client, db, parent)  # approved, guarded at v2
    agent = approved(client, make_proposal, db, payload={"close_date": REP_DATE}, read_version=2)  # also read v2

    drain(crm)

    assert {action(db, undo["id"])["state"], action(db, agent)["state"]} == {"written", "stale"}
    assert len(crm.applied) == 2, "the parent's write and exactly one of the two"


def test_an_undo_settled_by_the_reconciler_undoes_its_parent_in_the_same_transaction(db, client, crm, make_proposal):
    parent = written_update(client, crm, make_proposal, db)
    undo = request_undo(client, db, parent)
    crm.drop_answer = True  # the undo lands; its answer is lost
    drain(crm)
    crm.drop_answer = False
    assert (action(db, undo["id"])["state"], action(db, parent)["state"]) == ("unknown", "written")

    backdate_attempts(db, undo["id"])
    reconciler_run()

    assert (action(db, undo["id"])["state"], action(db, undo["id"])["settled_by"]) == ("written", "reconcile")
    done, undone = audit(db, undo["id"])[-1], audit(db, parent)[-1]
    assert (undone["actor"], undone["event"], undone["from_state"], undone["to_state"], undone["detail"]) == (
        "reconciler", "undone", "written", "undone", {"undo_action_id": undo["id"]})
    assert undone["at"] == done["at"]


def test_an_undo_of_an_amount_needs_a_manager(db, client, crm, make_proposal):
    parent = written_update(client, crm, make_proposal, db, kind="update_amount", payload={"amount": "60000.00"},
                            read_version=1)
    undo = ask_undo(client, parent).json()
    client.get("/approvals/pending", params=A)

    refused = decide(client, undo["id"], role="rep", user_id="rep-1")

    assert (refused.status_code, refused.json()["detail"]) == (403, {"reason": "role_not_allowed"})
    assert (undo["risk_tier"], action(db, undo["id"])["state"]) == ("high", "pending_approval")
