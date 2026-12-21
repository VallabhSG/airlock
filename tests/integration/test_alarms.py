"""alarms.check() (design case 16): a tenant and CRM that had work to do in the last window and wrote nothing."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from airlock import alarms, reconciler, worker


def note(client, make_proposal, **overrides) -> str:
    return client.post("/actions", json=make_proposal(**overrides)).json()["id"]


def due_for_two_hours(db, action_id) -> None:
    db.execute("UPDATE actions SET created_at = now() - interval '2 hours', next_run_at = now() - interval '2 hours'"
               " WHERE id = %s", (action_id,))


def test_an_idle_tenant_raises_no_alarm(db, client, make_proposal):
    """Nothing tried in the window and nothing due all of it: a decision still pending, and work that only just
    became due (no worker has run yet)."""
    pending = make_proposal(kind="update_close_date", payload={"close_date": "2027-02-15"}, read_version=1)
    client.post("/actions", json=pending)
    db.execute("UPDATE actions SET created_at = now() - interval '2 hours'")
    note(client, make_proposal, record_id="deal-2")

    assert alarms.check() == []


def test_a_tenant_that_tried_and_wrote_nothing_raises_an_alarm_that_is_recorded(db, client, crm, make_proposal):
    """Zero errors: tenant-a's work was claimed and released for lack of budget, and nothing was written."""
    db.execute("UPDATE budget_ledger SET call_limit = 0 WHERE tenant_id = 'tenant-a'")
    note(client, make_proposal)
    worker.run_once(crm=crm)  # claimed, then released: no budget

    raised = alarms.check()

    assert raised == [{"tenant_id": "tenant-a", "crm": "fake", "kind": "no_successes"}]
    [row] = db.execute("SELECT * FROM audit_log WHERE event = 'alarm'").fetchall()
    assert (row["tenant_id"], row["action_id"], row["actor"], row["detail"]) == (
        "tenant-a", None, "alarms", {"crm": "fake", "kind": "no_successes"})


def test_work_that_fails_just_after_a_check_raises_the_next_one(db, client, crm, make_proposal):
    """Claimed before one check, so in flight then, and released just after it: the next check, whose window begins
    after the claim, still sees it end without a write."""
    note(client, make_proposal)
    claimed = worker.claim(db, worker_id="w-1", lease_seconds=60)
    assert alarms.check() == []  # in flight: not failed yet (U8)
    time.sleep(1.0)
    db.execute("UPDATE budget_ledger SET call_limit = 0 WHERE tenant_id = 'tenant-a'")
    worker.process_claimed(claimed, crm)  # released for lack of budget: it ends without a write

    assert alarms.check(window_seconds=0.5) == [{"tenant_id": "tenant-a", "crm": "fake", "kind": "no_successes"}]


def test_a_try_that_ends_in_a_long_transaction_after_a_check_raises_the_next_one(db, client, crm, make_proposal,
                                                                                 monkeypatch):
    """The reconciler's transaction begins, its read-back is slow, and a check runs meanwhile: the action is `unknown`,
    in flight. The read-back then finds the record gone (`needs_human`: a try that ended without a write), and its audit
    row commits carrying the time its transaction began, before that check. The next check, a whole window later,
    still sees it: tries that ended are looked for a margin further back than the window."""
    action_id = note(client, make_proposal)
    crm.fail_before_apply = "unknown"  # the write never landed, and the worker cannot tell
    worker.run_once(crm=crm)
    db.execute("UPDATE attempts SET started_at = now() - interval '1 hour'")  # past its settle wait
    crm.delete("deal-1")
    searching, answer = threading.Event(), threading.Event()
    real_find_marker = crm.find_marker

    def slow_find_marker(record, key, reservation):
        searching.set()
        answer.wait(5)
        return real_find_marker(record, key, reservation)

    monkeypatch.setattr(crm, "find_marker", slow_find_marker)
    with ThreadPoolExecutor(1) as pool:
        settling = pool.submit(reconciler.settle, action_id, crm)
        assert searching.wait(5)
        assert alarms.check(window_seconds=1) == []  # in flight: not failed yet (U8)
        checked = time.monotonic()
        answer.set()
        assert settling.result(timeout=5) == "needs_human"
    time.sleep(max(0.0, checked + 1.2 - time.monotonic()))  # the next window: it begins after the first check

    assert alarms.check(window_seconds=1) == [{"tenant_id": "tenant-a", "crm": "fake", "kind": "no_successes"}]


def test_a_write_whose_transaction_began_before_the_window_is_a_success_in_it(db, client, crm, make_proposal,
                                                                             monkeypatch):
    """The reconciler's transaction begins before the window and commits a write inside it; another try fails in the
    same window. Something was written in the window, so no alarm, although the write's audit row carries its
    transaction's start, before the window."""
    settled = note(client, make_proposal)
    crm.drop_answer = True  # the write lands and its answer is lost: `unknown`
    worker.run_once(crm=crm)
    crm.drop_answer = False
    db.execute("UPDATE attempts SET started_at = now() - interval '1 hour'")  # past its settle wait
    searching, answer = threading.Event(), threading.Event()
    real_find_marker = crm.find_marker

    def slow_find_marker(record, key, reservation):
        searching.set()
        answer.wait(5)
        return real_find_marker(record, key, reservation)

    monkeypatch.setattr(crm, "find_marker", slow_find_marker)
    with ThreadPoolExecutor(1) as pool:
        settling = pool.submit(reconciler.settle, settled, crm)
        assert searching.wait(5)
        time.sleep(1.2)  # the window checked below (1 s) begins after the reconciler's transaction did
        answer.set()
        assert settling.result(timeout=5) == "written"
    note(client, make_proposal, record_id="deal-2")
    crm.fail_before_apply = "permanent"
    worker.run_once(crm=crm)  # another try fails in the same window

    assert alarms.check(window_seconds=1) == []


def test_a_write_before_the_window_does_not_cover_a_failure_in_it(db, client, crm, make_proposal):
    """The margin adds evidence of failures that committed late; it never lends the window an earlier success."""
    note(client, make_proposal)
    worker.run_once(crm=crm)  # written
    time.sleep(1.2)  # before the window checked below (1 s) began
    note(client, make_proposal, record_id="deal-2")
    crm.fail_before_apply = "permanent"
    worker.run_once(crm=crm)

    assert alarms.check(window_seconds=1) == [{"tenant_id": "tenant-a", "crm": "fake", "kind": "no_successes"}]


def test_a_tenant_that_wrote_in_the_window_raises_none(db, client, crm, make_proposal):
    written = note(client, make_proposal)
    worker.run_once(crm=crm)
    waiting = note(client, make_proposal, record_id="deal-2")
    due_for_two_hours(db, waiting)

    assert alarms.check() == []
    assert db.execute("SELECT state FROM actions WHERE id = %s", (written,)).fetchone()["state"] == "written"
