"""The claim and the reaper, with no CRM call: claims are made with worker.claim() directly."""

import threading

from airlock import reaper, worker
from airlock.db import connect
from airlock.transitions import CLAIM_CAP


def propose_note(client, make_proposal, record="deal-1") -> str:
    return client.post("/actions", json=make_proposal(record_id=record)).json()["id"]


def row(db, action_id) -> dict:
    return db.execute("SELECT * FROM actions WHERE id = %s", (action_id,)).fetchone()


def claim(db, owner="w1", lease_seconds=30) -> dict | None:
    return worker.claim(db, worker_id=owner, lease_seconds=lease_seconds)


def expire_lease(db, action_id) -> None:
    db.execute("UPDATE actions SET lease_expires_at = now() - interval '1 second' WHERE id = %s", (action_id,))


def test_claim_takes_a_lease_bumps_epoch_count_and_version_and_audits(db, client, make_proposal):
    action_id = propose_note(client, make_proposal)
    before = row(db, action_id)
    claimed = claim(db)
    assert (claimed["state"], claimed["lease_owner"]) == ("claimed", "w1")
    assert (claimed["lease_epoch"], claimed["claim_count"], claimed["row_version"]) == (
        before["lease_epoch"] + 1, before["claim_count"] + 1, before["row_version"] + 1)
    audit = db.execute("SELECT * FROM audit_log WHERE action_id = %s ORDER BY id DESC", (action_id,)).fetchone()
    assert (audit["from_state"], audit["to_state"], audit["detail"]) == (
        "approved", "claimed", {"lease_owner": "w1", "lease_epoch": 1})


def test_nothing_due_and_past_deadline_are_not_claimed(db, client, make_proposal):
    assert claim(db) is None
    later = propose_note(client, make_proposal)
    db.execute("UPDATE actions SET next_run_at = now() + interval '1 hour' WHERE id = %s", (later,))
    overdue = propose_note(client, make_proposal, record="deal-2")
    db.execute("UPDATE actions SET deadline_at = now() - interval '1 second' WHERE id = %s", (overdue,))
    assert claim(db) is None


def test_pending_and_simulated_are_never_claimed(db, client, make_proposal):
    client.post("/actions", json=make_proposal(mode="dry_run"))
    client.post("/actions", json=make_proposal(kind="update_amount", payload={"amount": "1.00"}, read_version=1))
    assert claim(db) is None


def test_oldest_due_is_claimed_first(db, client, make_proposal):
    propose_note(client, make_proposal)
    older = propose_note(client, make_proposal, record="deal-2")
    db.execute("UPDATE actions SET next_run_at = now() - interval '1 minute' WHERE id = %s", (older,))
    assert str(claim(db)["id"]) == older


def test_claim_skips_a_record_with_an_action_in_flight(db, client, make_proposal):
    first = propose_note(client, make_proposal)
    second = propose_note(client, make_proposal)  # same record
    other = propose_note(client, make_proposal, record="deal-2")
    assert str(claim(db)["id"]) == first
    assert str(claim(db)["id"]) == other  # F4: `second` waits, without blocking deal-2
    assert claim(db) is None
    assert row(db, second)["state"] == "approved"


def test_racing_workers_claim_each_action_once_and_one_per_record(db, client, make_proposal):
    ids = {propose_note(client, make_proposal, record=f"deal-{n}") for n in range(5)}
    ids.add(propose_note(client, make_proposal, record="deal-0"))  # a second action on deal-0
    claimed, start = [], threading.Barrier(20)

    def race(n):
        with connect() as conn:
            start.wait()
            action = worker.claim(conn, worker_id=f"w{n}", lease_seconds=30)
        if action:
            claimed.append(str(action["id"]))

    threads = [threading.Thread(target=race, args=(n,)) for n in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(claimed) == len(set(claimed)) == 5  # one per record; the race on deal-0 has one winner
    assert set(claimed) <= ids


def test_reaper_requeues_expired_claim_without_attempt(db, client, make_proposal):
    action_id = propose_note(client, make_proposal)
    claim(db)
    assert reaper.run_once() == {}  # lease still live
    expire_lease(db, action_id)
    assert reaper.run_once() == {action_id: "approved"}
    r = row(db, action_id)
    assert (r["state"], r["lease_owner"], r["lease_expires_at"]) == ("approved", None, None)
    assert str(claim(db)["id"]) == action_id  # claimable again


def test_reaper_marks_unknown_when_an_attempt_was_sending(db, client, make_proposal):
    action_id = propose_note(client, make_proposal)
    claim(db)
    db.execute("INSERT INTO attempts (action_id, number, phase) VALUES (%s, 1, 'sending')", (action_id,))
    expire_lease(db, action_id)
    assert reaper.run_once() == {action_id: "unknown"}
    assert claim(db) is None  # never re-sent blind
    r = row(db, action_id)
    assert r["deadline_at"] > r["created_at"]  # unknown has its own deadline
    audit = db.execute("SELECT * FROM audit_log WHERE action_id = %s ORDER BY id DESC", (action_id,)).fetchone()
    assert (audit["actor"], audit["from_state"], audit["to_state"]) == ("reaper", "claimed", "unknown")


def test_reaper_fails_an_action_at_the_claim_cap(db, client, make_proposal):
    action_id = propose_note(client, make_proposal)
    db.execute("UPDATE actions SET claim_count = %s WHERE id = %s", (CLAIM_CAP - 1, action_id))
    claim(db)
    expire_lease(db, action_id)
    assert reaper.run_once() == {action_id: "failed"}


def test_reaper_ends_every_wait_at_its_deadline(db, client, make_proposal):
    pending = client.post("/actions", json=make_proposal(
        kind="update_close_date", payload={"close_date": "2027-02-15"}, read_version=1)).json()["id"]
    approved = propose_note(client, make_proposal, record="deal-2")
    unknown = propose_note(client, make_proposal, record="deal-3")
    db.execute("UPDATE actions SET state = 'unknown' WHERE id = %s", (unknown,))
    db.execute("UPDATE actions SET deadline_at = now() - interval '1 second'")
    assert reaper.run_once() == {pending: "rejected", approved: "failed", unknown: "needs_human"}
    events = db.execute("SELECT DISTINCT event FROM audit_log WHERE actor = 'reaper'").fetchall()
    assert events == [{"event": "deadline_passed"}]


def test_only_one_reaper_runs_at_a_time(db):
    with connect() as other, other.transaction():
        other.execute("SELECT pg_advisory_xact_lock(%s)", (reaper.LOCK_ID,))
        assert reaper.run_once() == {}
