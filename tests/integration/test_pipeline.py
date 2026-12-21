"""The write pipeline (design steps 4 to 9) against the FakeCrm."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from airlock import reaper, reconciler, worker
from airlock.crm import ADAPTERS, FakeCrm, Reservation
from airlock.db import connect
from airlock.transitions import CLAIM_CAP, record_outcome

NEW, REP = "2027-02-15", "2027-06-30"
SHOWN = [("read", "deal-1")]  # the approval queue's read of the before values, before any worker call (T3)


def approved_update(client, db, make_proposal, record="deal-1", **overrides) -> str:
    """Propose a close-date change, open the queue (so the diff is shown, T3), and approve it."""
    body = make_proposal(kind="update_close_date", payload={"close_date": NEW}, read_version=1, record_id=record)
    body |= overrides
    action_id = client.post("/actions", json=body).json()["id"]
    tenant = {"tenant_id": body["tenant_id"]}
    client.get("/approvals/pending", params=tenant)
    resp = client.post(f"/actions/{action_id}/approve", params=tenant, json={"user_id": "rep-1", "role": "rep"})
    assert resp.status_code == 200, resp.text
    return action_id


def row(db, action_id) -> dict:
    return db.execute("SELECT * FROM actions WHERE id = %s", (action_id,)).fetchone()


def attempts(db, action_id) -> list[dict]:
    return db.execute("SELECT * FROM attempts WHERE action_id = %s ORDER BY number", (action_id,)).fetchall()


def settle_now(db) -> dict:
    """Run the reconciler as if the settle delay had passed."""
    db.execute("UPDATE attempts SET started_at = started_at - interval '1 hour'")
    return reconciler.run_once()


def test_update_is_written_once_with_its_undo_record(db, client, crm, make_proposal):
    action_id = approved_update(client, db, make_proposal)
    assert worker.run_once(crm=crm) == action_id

    r, [a] = row(db, action_id), attempts(db, action_id)
    assert (r["state"], r["settled_by"], r["overwrote_edit"]) == ("written", "worker", False)
    assert (a["phase"], a["outcome"], a["crm_version_after"], a["lease_epoch"]) == ("finished", "ok", 2, 1)
    assert (a["before_value"], a["after_value"]) == ({"close_date": "2027-01-31"}, {"close_date": NEW})
    assert crm.calls == SHOWN + [("read", "deal-1"), ("write", "deal-1")]
    events = [e["event"] for e in db.execute("SELECT event FROM audit_log WHERE action_id = %s ORDER BY id", (action_id,))]
    assert events == ["proposed", "approved", "claimed", "ok"]


def test_note_carries_the_action_id_as_its_marker(db, client, crm, make_proposal):
    action_id = client.post("/actions", json=make_proposal()).json()["id"]
    worker.run_once(crm=crm)
    assert row(db, action_id)["state"] == "written"
    assert crm.find_marker("deal-1", action_id, Reservation(1))["body"]


def test_edit_inside_the_gap_is_written_and_flagged(db, client, crm, make_proposal):
    """F5 as draft 2 words it: no conditional write, so flag the overwrite for review; undo needs `written`."""
    action_id = approved_update(client, db, make_proposal)
    crm.person_edits_on_next_write = {"close_date": REP}
    worker.run_once(crm=crm)
    r = row(db, action_id)
    assert (r["state"], r["overwrote_edit"]) == ("written", True)


def test_conditional_write_refuses_an_edit_inside_the_gap(db, client, make_proposal, crm):
    crm.conditional_writes = True
    action_id = approved_update(client, db, make_proposal)
    crm.person_edits_on_next_write = {"close_date": REP}
    worker.run_once(crm=crm)
    assert row(db, action_id)["state"] == "stale"
    assert crm.read("deal-1").fields["close_date"] == REP


def test_late_landing_write_is_settled_by_the_reconciler_after_the_settle_delay(db, client, crm, make_proposal):
    action_id = approved_update(client, db, make_proposal)
    crm.apply_after_timeout = True
    worker.run_once(crm=crm)
    assert row(db, action_id)["state"] == "unknown"

    assert reconciler.run_once() == {}  # F2: too early, the request may still be in flight
    crm.land_late_writes()
    assert settle_now(db) == {action_id: "written"}

    r, [a] = row(db, action_id), attempts(db, action_id)
    assert (r["settled_by"], r["overwrote_edit"], a["outcome"], a["crm_version_after"]) == ("reconcile", False, "ok", 2)
    assert a["before_value"] == {"close_date": "2027-01-31"}  # F13: the undo record survives reconcile
    assert len(crm.applied) == 1


def test_502_after_apply_is_unknown_then_written_by_reconcile(db, client, crm, make_proposal):
    action_id = approved_update(client, db, make_proposal)
    crm.error_after_apply = 502
    worker.run_once(crm=crm)
    assert row(db, action_id)["state"] == "unknown"  # F3
    assert settle_now(db) == {action_id: "written"}
    assert len(crm.applied) == 1


def test_reconcile_on_a_deleted_record_needs_a_human(db, client, crm, make_proposal):
    action_id = approved_update(client, db, make_proposal)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    crm.delete("deal-1")
    assert settle_now(db) == {action_id: "needs_human"}
    assert attempts(db, action_id)[0]["outcome"] == "unknown"


def test_reconcile_of_an_unfound_note_on_a_deleted_record_needs_a_human(db, client, crm, make_proposal):
    """Review of slice 2: a missing marker on a deleted record is `gone`, not requeued to fail at the re-read."""
    action_id = client.post("/actions", json=make_proposal()).json()["id"]
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    crm.delete("deal-1")

    assert settle_now(db) == {action_id: "needs_human"}
    assert crm.calls[-2:] == [("find_marker", action_id), ("read", "deal-1")]
    assert attempts(db, action_id)[0]["outcome"] == "unknown"


def test_retryable_write_backs_off_and_the_next_claim_writes(db, client, crm, make_proposal):
    action_id = approved_update(client, db, make_proposal)
    crm.fail_before_apply = "retryable"  # provably not sent, e.g. a connect error
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    later = db.execute("SELECT next_run_at > now() AS later FROM actions WHERE id = %s", (action_id,)).fetchone()
    assert row(db, action_id)["state"] == "approved" and later["later"]  # backoff
    assert attempts(db, action_id)[0]["outcome"] == "retryable"

    db.execute("UPDATE actions SET next_run_at = now()")
    worker.run_once(crm=crm)
    assert row(db, action_id)["state"] == "written"
    assert [a["outcome"] for a in attempts(db, action_id)] == ["retryable", "ok"]


def test_no_budget_means_no_call(db, client, crm, make_proposal):
    action_id = approved_update(client, db, make_proposal)
    db.execute("UPDATE budget_ledger SET call_limit = used + 1")  # one unit left; the worker needs two
    worker.run_once(crm=crm)
    assert (row(db, action_id)["state"], crm.calls) == ("approved", SHOWN)


def test_lease_too_short_to_cover_the_send_sends_nothing(db, client, crm, make_proposal):
    """F1's timing rule, enforced at the intent: lease left must exceed the send timeout plus a margin.
    run_once() refuses such a lease up front, so claim and process directly to reach the fence."""
    action_id = approved_update(client, db, make_proposal)
    with connect() as conn:
        action = worker.claim(conn, worker_id="w1", lease_seconds=crm.timeout)
    worker.process_claimed(action, crm)
    assert crm.calls == SHOWN + [("read", "deal-1")]
    assert (row(db, action_id)["state"], attempts(db, action_id)) == ("claimed", [])


def test_intent_measures_the_lease_left_after_waiting_for_the_row_lock(
        db, client, crm, make_proposal, wait_until_blocked):
    """F1: the lease left is measured with the row locked. Measured before a wait for the lock, it is as old as the wait."""
    action_id = approved_update(client, db, make_proposal)
    with connect() as conn:
        action = worker.claim(conn, worker_id="w1", lease_seconds=60)
    # Enough to cover the send (timeout 2 s + margin 1 s) now, but not after a 2 s wait.
    db.execute("UPDATE actions SET lease_expires_at = clock_timestamp() + interval '4 seconds' WHERE id = %s",
               (action_id,))

    with ThreadPoolExecutor(1) as pool:
        with db.transaction():
            # Another call holds the row and changes nothing (a host's approve or undo of this id, refused).
            db.execute("SELECT 1 FROM actions WHERE id = %s FOR UPDATE", (action_id,))
            processing = pool.submit(worker.process_claimed, action, crm)
            wait_until_blocked()  # at the intent: steps 4 and 5 are done
            time.sleep(2)
        processing.result()

    assert crm.calls == SHOWN + [("read", "deal-1")]  # no write
    assert (row(db, action_id)["state"], attempts(db, action_id)) == ("claimed", [])


def test_reconciler_reserves_a_notes_second_unit_only_when_its_marker_is_missing(db, client, crm, make_proposal):
    """F12: a note's read-back is a marker search, then, only if the marker is missing, a read of the record. With
    one unit left a found note settles; a missing one waits for the unit its read needs."""
    found = client.post("/actions", json=make_proposal()).json()["id"]
    unsent = client.post("/actions", json=make_proposal(record_id="deal-2")).json()["id"]
    crm.drop_answer = True  # `found` lands; its answer is lost
    worker.run_once(crm=crm)
    crm.drop_answer, crm.fail_before_apply = False, "unknown"  # `unsent` never reaches the CRM
    worker.run_once(crm=crm)
    db.execute("UPDATE attempts SET started_at = started_at - interval '1 hour'")  # past the settle wait
    db.execute("UPDATE budget_ledger SET call_limit = 1, used = 0")

    assert reconciler.settle(found, crm) == "written"
    db.execute("UPDATE budget_ledger SET call_limit = 2")  # one unit: the search, and none for the read
    assert reconciler.settle(unsent, crm) is None

    assert crm.calls[-2:] == [("find_marker", found), ("find_marker", unsent)]
    assert (row(db, unsent)["state"], db.execute(
        "SELECT used FROM budget_ledger WHERE tenant_id = 'tenant-a'").fetchone()["used"]) == ("unknown", 2)


def test_a_notes_missed_marker_is_not_searched_again(db, client, crm, make_proposal):
    """With one unit free per run, the first run's unit goes to the search, which misses, and the read waits. The miss
    is kept on the attempt, so the next run spends its unit on the read and settles, instead of searching again."""
    action_id = client.post("/actions", json=make_proposal()).json()["id"]
    crm.fail_before_apply = "unknown"  # never reaches the CRM
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    db.execute("UPDATE attempts SET started_at = started_at - interval '1 hour'")  # past the settle wait
    db.execute("UPDATE budget_ledger SET call_limit = 0, used = 0")
    calls = len(crm.calls)

    for _ in range(2):
        db.execute("UPDATE budget_ledger SET call_limit = used + 1")  # one free unit for this run
        reconciler.run_once()

    assert row(db, action_id)["state"] == "approved"
    assert crm.calls[calls:] == [("find_marker", action_id), ("read", "deal-1")]


def test_worker_refuses_a_lease_that_breaks_the_timing_rule(db, client, crm, make_proposal):
    """S1: lease > re-read timeout + send window + send timeout + margin, checked before anything is claimed."""
    action_id = approved_update(client, db, make_proposal)
    too_short = 2 * crm.timeout + worker.SEND_WINDOW + worker.FENCE_MARGIN
    with pytest.raises(ValueError, match="lease"):
        worker.run_once(crm=crm, lease_seconds=too_short)
    assert (row(db, action_id)["state"], crm.calls) == ("approved", SHOWN)
    worker.check_timing(crm, worker.LEASE_SECONDS)  # the defaults hold


def test_worker_past_its_send_window_sends_nothing_and_requeues_it_at_once(db, client, crm, make_proposal, monkeypatch):
    """S1: a worker that stalls past the send window after its intent sends nothing, and knows it. It finishes the
    attempt as not sent and puts the action back in the queue, with its audit row, instead of leaving it `claimed` for
    the lease, the reaper and the reconciler's settle wait. The claim counts. The retry writes once."""
    action_id = approved_update(client, db, make_proposal)
    window = worker.SEND_WINDOW
    monkeypatch.setattr(worker, "SEND_WINDOW", 0.0)  # any time at all after the intent is past the window
    worker.run_once(crm=crm)
    assert crm.calls == SHOWN + [("read", "deal-1")]
    r = db.execute("SELECT state, claim_count, lease_owner, next_run_at > now() AS backed_off FROM actions"
                   " WHERE id = %s", (action_id,)).fetchone()
    assert r == {"state": "approved", "claim_count": 1, "lease_owner": None, "backed_off": True}
    assert [(a["phase"], a["outcome"]) for a in attempts(db, action_id)] == [("finished", "retryable")]
    last = db.execute("SELECT event, from_state, to_state FROM audit_log WHERE action_id = %s ORDER BY id DESC",
                      (action_id,)).fetchone()
    assert last == {"event": "not_sent", "from_state": "claimed", "to_state": "approved"}

    monkeypatch.setattr(worker, "SEND_WINDOW", window)
    db.execute("UPDATE actions SET next_run_at = now()")  # its backoff has passed
    worker.run_once(crm=crm)
    assert row(db, action_id)["state"] == "written"
    assert [a["outcome"] for a in attempts(db, action_id)] == ["retryable", "ok"]
    assert len(crm.applied) == 1


def test_a_worker_that_sent_nothing_at_the_claim_cap_fails_the_action(db, client, crm, make_proposal, monkeypatch):
    """Not sending is a try: at the claim cap the requeue fails the action, as any other try's would (F9)."""
    action_id = approved_update(client, db, make_proposal)
    db.execute("UPDATE actions SET claim_count = %s WHERE id = %s", (CLAIM_CAP - 1, action_id))
    monkeypatch.setattr(worker, "SEND_WINDOW", 0.0)
    worker.run_once(crm=crm)
    assert (row(db, action_id)["state"], crm.applied) == ("failed", [])


def test_reconciler_waits_for_the_send_window_too(db, client, crm, make_proposal):
    """S1: not before started_at + send window + timeout + settle delay."""
    action_id = approved_update(client, db, make_proposal)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    wait = worker.SEND_WINDOW + crm.timeout + crm.settle_delay
    db.execute("UPDATE attempts SET started_at = now() - make_interval(secs => %s)", (wait - 1,))
    assert reconciler.run_once() == {}
    db.execute("UPDATE attempts SET started_at = now() - make_interval(secs => %s)", (wait + 1,))
    assert reconciler.run_once() == {action_id: "approved"}


def test_reconciler_logs_a_row_it_cannot_settle_and_goes_on(db, client, crm, make_proposal, monkeypatch, caplog):
    """S3: an action whose adapter is missing is logged on every run, stays `unknown`, and raises nothing."""
    action_id = approved_update(client, db, make_proposal)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    monkeypatch.delitem(ADAPTERS, ("tenant-a", crm.name))
    assert settle_now(db) == {}
    assert row(db, action_id)["state"] == "unknown"
    assert any(action_id in r.getMessage() for r in caplog.records if r.levelname == "ERROR")


def test_an_outcome_decided_on_an_old_row_changes_nothing(db, client, crm, make_proposal):
    """F6: a reconciler that read the row before a newer attempt cannot apply its decision to it."""
    action_id = approved_update(client, db, make_proposal)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    old_row, old_attempt = row(db, action_id), attempts(db, action_id)[0]
    db.execute("UPDATE actions SET row_version = row_version + 1 WHERE id = %s", (action_id,))  # someone moved it

    with connect() as conn, conn.transaction():
        assert record_outcome(conn, old_row, old_attempt, "not_applied", actor="r1", settled_by="reconcile") is None
    assert row(db, action_id)["state"] == "unknown"
    assert attempts(db, action_id)[0]["outcome"] == "unknown"


def test_each_tenant_reads_and_writes_its_own_crm(db, client, make_proposal, monkeypatch):
    """Two tenants, one CRM type, the same record id: each tenant has its own CRM account, and both the
    worker and the reconciler reach the right one."""
    crms = {t: FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}}) for t in ("tenant-a", "tenant-b")}
    for tenant, fake in crms.items():
        monkeypatch.setitem(ADAPTERS, (tenant, fake.name), fake)
    other = "2027-03-01"
    a = approved_update(client, db, make_proposal)
    b = approved_update(client, db, make_proposal, tenant_id="tenant-b", payload={"close_date": other})
    crms["tenant-b"].drop_answer = True  # b's write lands, its answer is lost: the reconciler settles it

    assert worker.run_once() == a and worker.run_once() == b
    assert (row(db, a)["state"], row(db, b)["state"]) == ("written", "unknown")
    assert settle_now(db) == {b: "written"}
    assert crms["tenant-a"].applied == [("deal-1", {"close_date": NEW}, 2)]
    assert crms["tenant-b"].applied == [("deal-1", {"close_date": other}, 2)]


def test_worker_claims_only_what_it_has_an_adapter_for(db, client, crm, make_proposal, monkeypatch):
    """tenant-b has no adapter: its action is never claimed, so the claim cap cannot fail it unsent.
    A worker or reconciler with no adapter at all refuses to start."""
    # The API needs tenant-b's adapter to show the diff; this worker has none. tenant-b has a budget (the db fixture
    # gives it one), so the adapter is the only reason not to claim.
    monkeypatch.setitem(ADAPTERS, ("tenant-b", "fake"), FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}}))
    orphan = approved_update(client, db, make_proposal, tenant_id="tenant-b")
    monkeypatch.delitem(ADAPTERS, ("tenant-b", "fake"))
    assert worker.run_once() is None
    assert (row(db, orphan)["state"], row(db, orphan)["claim_count"], crm.calls) == ("approved", 0, [])

    for key in list(ADAPTERS):
        monkeypatch.delitem(ADAPTERS, key)
    monkeypatch.setattr(worker, "run_once", lambda **_: pytest.fail("main() started with no adapter"))
    with pytest.raises(SystemExit):
        worker.main()
    monkeypatch.setattr(reconciler, "run_once", lambda **_: pytest.fail("main() started with no adapter"))
    with pytest.raises(SystemExit):
        reconciler.main()


def test_reconciler_waits_as_long_as_the_sending_worker_said(db, client, crm, make_proposal):
    """The wait is fixed at the intent from the sender's settings (5 s window + 2 s timeout + 30 s settle),
    so a reconciler configured shorter does not read back while the write may still land."""
    action_id = approved_update(client, db, make_proposal)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    crm.timeout, crm.settle_delay = 0.1, 0.0  # the reconciler's process is configured shorter

    db.execute("UPDATE attempts SET started_at = now() - interval '10 seconds'")
    assert reconciler.run_once() == {}
    db.execute("UPDATE attempts SET started_at = now() - interval '38 seconds'")
    assert reconciler.run_once() == {action_id: "approved"}


def test_reconcile_of_an_unsent_update_to_the_current_value_is_not_applied(db, client, crm, make_proposal):
    """The field already holds the proposed value, but the version has not moved: the write never landed."""
    action_id = approved_update(client, db, make_proposal, payload={"close_date": "2027-01-31"})
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None

    assert settle_now(db) == {action_id: "approved"}
    assert row(db, action_id)["overwrote_edit"] is False


def test_reconciled_write_with_a_later_edit_is_not_flagged_as_an_overwrite(db, client, crm, make_proposal):
    """Our write landed and its answer was lost; then a person edited another field. A read-back cannot
    tell whether that edit came before ours, so the gap is audited as unattributed, not as an overwrite."""
    action_id = approved_update(client, db, make_proposal)
    crm.drop_answer = True
    worker.run_once(crm=crm)
    crm.drop_answer = False
    crm.person_edits("deal-1", {"amount": "70000.00"})  # version 3

    assert settle_now(db) == {action_id: "written"}
    assert row(db, action_id)["overwrote_edit"] is False
    last = db.execute("SELECT detail FROM audit_log WHERE action_id = %s ORDER BY id DESC LIMIT 1",
                      (action_id,)).fetchone()
    assert last["detail"] == {"attempt": 1, "unattributed_edit": True}


def test_reconciler_leaves_an_overdue_unknown_to_the_reaper(db, client, crm, make_proposal):
    action_id = approved_update(client, db, make_proposal)
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    db.execute("UPDATE actions SET deadline_at = now() - interval '1 second' WHERE id = %s", (action_id,))
    calls = len(crm.calls)

    assert settle_now(db) == {}
    assert len(crm.calls) == calls  # not even a read-back
    assert reaper.run_once() == {action_id: "needs_human"}
