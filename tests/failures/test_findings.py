"""One or more tests per finding in docs/FINDINGS.md (F1 to F15).

Most are `pending`: they fail against the design as written and pass once its fix lands. A strict xfail
that starts passing fails the run; then check the finding is really closed and remove the marker.
"""

from datetime import timedelta

import pytest

from adversary import (
    APPROVE_BODY, LATE_APPROVAL, NEW_DATE, REP_DATE, Crash, action, approve_sql, approved, attempts, audit,
    backdate_attempts, decide, drain, expire_lease, give_budget, kill_other_backends, lease_runs_out, make_due, post,
    reconciler_run, request_undo, writes,
)
from airlock import reaper, worker
from airlock.crm import CrmError
from airlock.transitions import CLAIM_CAP


def hook_once(real, then):
    """Wrap a CRM method: the first call runs `real`, then `then()`, then returns real's result."""
    fired = []

    def step(*args, **kwargs):
        result = real(*args, **kwargs)
        if not fired:
            fired.append(1)
            then()
        return result
    step.fired = fired
    return step


# F1: a worker whose lease expired must not send.
def test_f1_worker_does_not_send_after_its_lease_expired(db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db)
    read = hook_once(crm.read, lambda: expire_lease(db, action_id))  # the worker stalls past its lease at step 5
    monkeypatch.setattr(crm, "read", read)
    try:
        worker.run_once(crm=crm)
    except Exception:
        pass  # a fenced worker may raise; what matters is what it sent
    assert read.fired, "the worker never re-read the record"
    assert writes(crm) == [], "a worker sent after its lease expired"


def test_f1_zombie_worker_does_not_write_a_second_time(db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db)

    def meanwhile():  # W1 stalls after its re-read: the reaper takes the action back and W2 writes it
        expire_lease(db, action_id)
        reaper.run_once()
        worker.run_once(crm=crm)

    read = hook_once(crm.read, meanwhile)
    monkeypatch.setattr(crm, "read", read)
    try:
        worker.run_once(crm=crm)  # W1
    except Exception:
        pass
    assert read.fired
    assert action(db, action_id)["state"] == "written"
    assert len(crm.applied) == 1, "one idempotency key, two CRM writes"


# F2: reconcile must not requeue an unknown while the original request could still land.
def test_f2_unknown_is_not_requeued_before_settle_delay(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    assert action(db, action_id)["state"] == "unknown"

    reconciler_run()  # immediately: the CRM may still be processing the request
    assert action(db, action_id)["state"] == "unknown"


# F3: a 5xx after the request left is unknown, not retryable.
@pytest.mark.parametrize("kind", ["update_close_date", "create_note"])
def test_f3_5xx_after_apply_is_unknown_not_retryable(kind, db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db, kind=kind)
    real, fired = crm.write, []

    def applied_then_502(*args, **kwargs):
        result = real(*args, **kwargs)
        if fired:
            return result
        fired.append(1)
        raise CrmError("retryable", status=502)  # a gateway's answer; the CRM behind it applied the write

    monkeypatch.setattr(crm, "write", applied_then_502)
    drain(crm)
    make_due(db)
    drain(crm)

    assert fired
    assert len(crm.applied) == 1, "the write was sent twice"
    assert action(db, action_id)["state"] in ("unknown", "written"), "our own write was mistaken for a person's"


# F4: one in-flight action per record.
def test_f4_second_action_on_record_not_claimed_while_first_in_flight(db, client, crm, make_proposal, monkeypatch):
    first = approved(client, make_proposal, db)
    second = post(client, make_proposal(kind="update_close_date", payload={"close_date": REP_DATE}, read_version=1))

    def meanwhile():  # between the first action's re-read and its write, the second runs end to end
        approve_sql(db, second["id"])
        worker.run_once(crm=crm)

    read = hook_once(crm.read, meanwhile)
    monkeypatch.setattr(crm, "read", read)
    worker.run_once(crm=crm)
    drain(crm)

    assert read.fired, "the worker never re-read the record"
    assert len(crm.applied) == 1, "two actions on one record both wrote, each over a value it never saw"
    assert {action(db, first)["state"], action(db, second["id"])["state"]} == {"written", "stale"}


def test_f4_no_claim_on_record_with_unknown_action(db, client, crm, make_proposal):
    first = approved(client, make_proposal, db)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    assert action(db, first)["state"] == "unknown"

    second = approved(client, make_proposal, db, payload={"close_date": REP_DATE})
    drain(crm)

    assert crm.applied == [], "wrote to a record whose earlier write may still land"
    assert action(db, second)["state"] == "approved"


# F5 (draft 2): an edit inside the step 5 to step 7 gap leaves the action `written` (undo needs that state),
# flagged `overwrote_edit` for the review list, with an audit row that says so.
def test_f5_edit_inside_gap_is_not_silently_written(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    crm.person_edits_on_next_write = {"close_date": REP_DATE}  # lands after our re-read, before our write

    drain(crm)

    row = action(db, action_id)
    assert (row["state"], row["overwrote_edit"]) == ("written", True)


def test_f5_overwrite_flag_has_an_audit_row(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    crm.person_edits_on_next_write = {"close_date": REP_DATE}

    drain(crm)

    assert action(db, action_id)["overwrote_edit"]
    rows = audit(db, action_id)
    assert any(r["event"] == "overwrote_edit" or r["detail"].get("overwrote_edit") for r in rows), (
        f"no audit row records the overwrite: {[(r['event'], r['detail']) for r in rows]}")


# F6: a reconcile decision must be bound to the attempt it read.
def test_f6_stale_reconcile_decision_is_refused_after_a_new_attempt(db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)  # attempt 1: unknown, not applied
    assert action(db, action_id)["state"] == "unknown"
    crm.fail_before_apply = None
    backdate_attempts(db, action_id)

    def meanwhile():  # R1 has read "untouched". Its connection (and any session lock) dies; R2 takes over.
        kill_other_backends(db)
        reconciler_run()  # R2: untouched -> approved
        crm.fail_before_apply = "unknown"
        worker.run_once(crm=crm)  # attempt 2: unknown again
        crm.fail_before_apply = None

    read = hook_once(crm.read, meanwhile)
    monkeypatch.setattr(crm, "read", read)
    try:
        reconciler_run()  # R1 resumes with its stale read-back
    except NotImplementedError:
        raise
    except Exception:
        pass  # R1 dying with its connection is the safe outcome
    assert read.fired
    assert len(attempts(db, action_id)) == 2
    assert action(db, action_id)["state"] == "unknown", "R1 requeued attempt 2 on the strength of attempt 1's read"


# F7: lease times come from the database clock. Holds in slice 1 (worker.claim uses now()).
def test_f7_lease_expiry_set_by_database_clock(db, client, make_proposal):
    action_id = approved(client, make_proposal, db, kind="create_note")
    row = worker.claim(db, worker_id="w-f7", lease_seconds=30)
    claim_row = [r for r in audit(db, action_id) if r["event"] == "claimed"][-1]

    # audit_log.at defaults to now(), the claim transaction's start time.
    assert row["lease_expires_at"] == claim_row["at"] + timedelta(seconds=30)


# F8: same key, different payload or mode.
def key_reused(first: dict) -> tuple:
    return 409, {"reason": "key_reused_with_different_body", "existing_id": first["id"]}


def test_f8_same_key_different_payload_is_refused(client, make_proposal):
    body = make_proposal(kind="update_close_date", payload={"close_date": NEW_DATE}, read_version=1)
    first = post(client, body)
    body["payload"] = {"close_date": REP_DATE}

    resp = client.post("/actions", json=body)
    assert (resp.status_code, resp.json()["detail"]) == key_reused(first)


def test_f8_dry_run_then_live_same_key_is_refused(client, make_proposal):
    body = make_proposal(mode="dry_run")
    first = post(client, body)
    assert first["state"] == "simulated"
    body["mode"] = "live"

    resp = client.post("/actions", json=body)
    assert (resp.status_code, resp.json()["detail"]) == key_reused(first), "the live proposal silently got the dry run"


# F9: claims that never become attempts are still bounded.
def test_f9_poison_action_fails_after_bounded_claims(db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db, kind="create_note")

    def crash(*args, **kwargs):
        raise Crash()
    monkeypatch.setattr(worker, "process_claimed", crash)

    for _ in range(10):
        try:
            if worker.run_once(crm=crm) is None:
                break
        except Crash:
            pass
        expire_lease(db, action_id)
        reaper.run_once()
        make_due(db)

    assert action(db, action_id)["state"] == "failed"


# Ruling (19 Dec): a clean release for lack of budget does not count toward the claim cap; deadline_at bounds the wait.
def test_f9_release_for_lack_of_budget_does_not_count_toward_the_cap(db, client, crm, make_proposal):
    give_budget(db, "tenant-a", crm, limit=0)
    action_id = approved(client, make_proposal, db, kind="create_note")

    for _ in range(CLAIM_CAP + 1):
        worker.run_once(crm=crm)
        make_due(db)

    row = action(db, action_id)
    assert row["state"] == "approved", "released for lack of budget, then failed at the claim cap"
    # The state alone would pass even if every release counted: only requeue() checks the cap, and the release does
    # not go through it. A counted release fails the action at its first real retry.
    assert row["claim_count"] == 0, f"{row['claim_count']} releases for lack of budget were counted toward the cap"
    assert crm.calls == []


# F10: waiting states have an owner and a deadline.
def test_f10_late_approval_is_refused_and_swept(db, client, make_proposal):
    row = post(client, make_proposal(kind="update_close_date", payload={"close_date": NEW_DATE}, read_version=1))
    db.execute("UPDATE actions SET deadline_at = now() - interval '1 minute' WHERE id = %s", (row["id"],))
    db.execute("UPDATE approvals SET expires_at = now() - interval '1 minute' WHERE action_id = %s", (row["id"],))

    resp = decide(client, row["id"], role=APPROVE_BODY["role"], user_id=APPROVE_BODY["user_id"])
    reaper.run_once()

    assert (resp.status_code, resp.json()["detail"]) == LATE_APPROVAL
    assert action(db, row["id"])["state"] == "rejected"


def test_f10_unknown_on_deleted_record_does_not_hang(db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    assert action(db, action_id)["state"] == "unknown"
    backdate_attempts(db, action_id)

    def deleted(*args, **kwargs):
        raise CrmError("permanent", status=404)
    monkeypatch.setattr(crm, "read", deleted)
    reconciler_run()
    reaper.run_once()

    assert action(db, action_id)["state"] != "unknown"


@pytest.mark.parametrize("override, first_state", [
    ({}, "approved"),
    ({"kind": "update_close_date", "payload": {"close_date": NEW_DATE}, "read_version": 1}, "pending_approval"),
    ({"kind": "update_amount", "payload": {"amount": "60000.00"}, "read_version": 1}, "pending_approval"),
    ({"mode": "dry_run"}, "simulated"),
    ({"kind": "no_such_kind"}, None),  # draft 2: 422 and no row
], ids=["note", "close_date", "amount", "dry_run", "invalid"])
def test_f10_propose_never_leaves_a_row_in_proposed(override, first_state, db, client, make_proposal):
    resp = client.post("/actions", json=make_proposal(**override))
    states = [r["state"] for r in db.execute("SELECT state FROM actions")]

    if first_state is None:
        assert (resp.status_code, resp.json()["detail"]) == (422, {"reason": "unknown_kind"})
        assert states == []
    else:
        assert resp.status_code == 201, resp.text
        assert states == [first_state]


# F11: a crashed worker's budget reservation does not leak for ever. Ruling 1 of pass 4: inside its window it counts as
# used (the worker may have made its calls before it died, U1); the next window starts without it.
def test_f11_crashed_reservation_is_released(db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db)
    give_budget(db, "tenant-a", crm, limit=2)  # one action's worth: re-read plus write (after the queue's read)
    real, fired = crm.read, []

    def crash_on_first_read(*args, **kwargs):  # after reserve (step 4), at the re-read (step 5)
        if not fired:
            fired.append(1)
            raise Crash()
        return real(*args, **kwargs)
    monkeypatch.setattr(crm, "read", crash_on_first_read)
    try:
        worker.run_once(crm=crm)
    except Crash:
        pass
    assert fired

    lease_runs_out(db, action_id)
    reaper.run_once()
    # A whole window passes: the ledger's window and the dead hold's end both move back one window, so the hold died in
    # the window before this one (moving only the ledger would leave the hold dying in the current window, where it
    # rightly still counts).
    db.execute(
        "UPDATE budget_reservations r SET expires_at = r.expires_at - make_interval(secs => l.window_seconds)"
        " FROM budget_ledger l WHERE l.tenant_id = r.tenant_id AND l.crm = r.crm"
    )
    db.execute("UPDATE budget_ledger SET window_start = window_start - make_interval(secs => window_seconds)")  # over
    make_due(db)
    drain(crm)
    assert action(db, action_id)["state"] == "written", "the dead claim's units outlived its window"


# F12: every CRM call is budgeted, including the reconciler's.
def test_f12_reconciler_read_back_counts_against_budget(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    give_budget(db, "tenant-a", crm, limit=2)  # after the approval queue's read
    shown = len(crm.calls)
    crm.drop_answer = True
    worker.run_once(crm=crm)  # re-read + write: the window is spent
    crm.drop_answer = False
    assert action(db, action_id)["state"] == "unknown"
    backdate_attempts(db, action_id)

    reconciler_run()
    assert len(crm.calls) - shown <= 2, f"{len(crm.calls) - shown} CRM calls on a budget of 2"


# F13: a write settled by reconcile can still be undone. Slice 2 keeps the undo record; slice 3 builds undo.
def test_f13_reconciled_write_can_be_undone(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    crm.drop_answer = True
    worker.run_once(crm=crm)
    crm.drop_answer = False
    backdate_attempts(db, action_id)
    reconciler_run()
    assert action(db, action_id)["state"] == "written"

    request_undo(client, db, action_id)
    drain(crm)

    assert crm.read("deal-1").fields["close_date"] == "2027-01-31"
    assert action(db, action_id)["state"] == "undone"


# F14: "we wrote, then a person overwrote" is not "we never wrote".
def test_f14_reconcile_does_not_claim_unwritten_when_indeterminate(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    crm.drop_answer = True
    worker.run_once(crm=crm)  # our value lands; the answer is lost
    crm.drop_answer = False
    crm.person_edits("deal-1", {"close_date": REP_DATE})
    backdate_attempts(db, action_id)

    reconciler_run()

    assert action(db, action_id)["state"] == "stale"
    assert attempts(db, action_id)[-1]["outcome"] == "unknown", "the audit now says the write never happened"


# F15 (draft 2): key_source is part of the unique key. An agent's `undo:<id>` key is an ordinary agent key:
# it neither blocks the system undo of <id> nor becomes it.
def test_f15_undo_shaped_agent_key_does_not_block_a_system_key(db, client, make_proposal):
    parent = post(client, make_proposal())
    squat = client.post("/actions", json=make_proposal(idempotency_key=f"undo:{parent['id']}"))
    assert squat.status_code == 201 and squat.json()["key_source"] == "agent"

    claim_system = client.post("/actions", json=make_proposal(key_source="system"))
    assert claim_system.status_code == 422, "an agent chose key_source"

    # The same tenant and key with key_source 'system' still fits the unique index.
    db.execute(
        "INSERT INTO actions (tenant_id, crm, key_source, idempotency_key, payload_hash, kind, schema_version,"
        " record_id, payload, risk_tier, mode, state, parent_action_id)"
        " VALUES ('tenant-a', 'fake', 'system', %s, 'h', 'undo', 1, 'deal-1', '{}', 'low', 'live', 'simulated', %s)",
        (f"undo:{parent['id']}", parent["id"]),
    )


def test_f15_agent_cannot_squat_an_undo_key(db, client, crm, make_proposal):
    parent = approved(client, make_proposal, db)
    drain(crm)
    squat = post(client, make_proposal(idempotency_key=f"undo:{parent}"))

    undo = request_undo(client, db, parent)
    drain(crm)

    assert undo["id"] != squat["id"], "the agent's action was returned as the undo"
    assert (undo["key_source"], str(undo["parent_action_id"])) == ("system", parent)
    assert crm.read("deal-1").fields["close_date"] == "2027-01-31"
    assert action(db, parent)["state"] == "undone"
