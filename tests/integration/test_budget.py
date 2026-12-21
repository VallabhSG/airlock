"""The budget (design step 4, guarantee 5): the ledger's window, reservation rows, the bounded wait, tenant pauses."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from airlock import budget, worker
from airlock.api import app
from airlock.crm import ADAPTERS, CrmError, FakeCrm
from airlock.db import connect

NEW = "2027-02-15"
A = {"tenant_id": "tenant-a"}
OPS = {"user_id": "ops-1"}
BUDGET = {"tenant_id": "tenant-a", "crm": "fake"}
TEN = OPS | {"call_limit": 10, "window_seconds": 3600}


def ledger(db, tenant_id="tenant-a", call_limit=1000, used=0) -> None:
    """The tenant's ledger row, a fresh one-hour window from now."""
    db.execute("INSERT INTO budget_ledger (tenant_id, crm, window_start, window_seconds, call_limit, used)"
               " VALUES (%s, 'fake', now(), 3600, %s, %s)"
               " ON CONFLICT (tenant_id, crm) DO UPDATE SET window_start = now(), window_seconds = 3600,"
               " call_limit = EXCLUDED.call_limit, used = EXCLUDED.used", (tenant_id, call_limit, used))


def used(db, tenant_id="tenant-a") -> int:
    return db.execute("SELECT used FROM budget_ledger WHERE tenant_id = %s", (tenant_id,)).fetchone()["used"]


def row(db, action_id) -> dict:
    return db.execute("SELECT * FROM actions WHERE id = %s", (action_id,)).fetchone()


def due(db, action_id) -> bool:
    return db.execute("SELECT next_run_at <= now() AS due FROM actions WHERE id = %s", (action_id,)).fetchone()["due"]


def note(client, make_proposal, **overrides) -> str:
    """A note: low risk, so `approved` at once."""
    return client.post("/actions", json=make_proposal(**overrides)).json()["id"]


def approved_update(client, make_proposal) -> str:
    action_id = client.post("/actions", json=make_proposal(
        kind="update_close_date", payload={"close_date": NEW}, read_version=1)).json()["id"]
    client.get("/approvals/pending", params=A)  # the before is read (one unit) and shown
    assert client.post(f"/actions/{action_id}/approve", params=A, json={"user_id": "rep-1", "role": "rep"}).status_code == 200
    return action_id


def test_a_tenant_with_no_ledger_row_is_refused_at_propose(db, client, make_proposal):
    """U4: it would never be served, so the agent is told at once, not left to the action's deadline."""
    resp = client.post("/actions", json=make_proposal(tenant_id="tenant-n"))

    assert (resp.status_code, resp.json()["detail"]) == (409, {"reason": "no_budget"})
    assert db.execute("SELECT count(*) AS n FROM actions").fetchone()["n"] == 0
    [refused] = db.execute("SELECT * FROM audit_log").fetchall()
    assert (refused["tenant_id"], refused["action_id"], refused["event"], refused["detail"]) == (
        "tenant-n", None, "refused", {"reason": "no_budget", "kind": "create_note", "crm": "fake"})


def test_a_tenant_whose_ledger_row_is_gone_is_not_served(db, client, make_proposal, monkeypatch):
    """Fails closed: no ledger row (here deleted by hand after the proposals), no call. The worker does not claim the
    tenant's work (so the claim cap cannot fail it), the queue cannot read a before, and the deadline ends the wait."""
    crm = FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}})
    monkeypatch.setitem(ADAPTERS, ("tenant-n", "fake"), crm)
    ledger(db, "tenant-n")
    action_id = note(client, make_proposal, tenant_id="tenant-n")
    client.post("/actions", json=make_proposal(tenant_id="tenant-n", kind="update_close_date",
                                               payload={"close_date": NEW}, read_version=1))
    db.execute("DELETE FROM budget_ledger WHERE tenant_id = 'tenant-n'")

    assert worker.run_once() is None
    [item] = client.get("/approvals/pending", params={"tenant_id": "tenant-n"}).json()

    assert (row(db, action_id)["state"], row(db, action_id)["claim_count"]) == ("approved", 0)
    assert (item["before_version"], crm.calls) == (None, [])


def test_units_a_worker_did_not_spend_come_back(db, client, crm, make_proposal):
    """Step 4 reserves the re-read and the write. An action that goes stale at the re-read made one call: the ledger
    counts one, and the write's unit is free again."""
    action_id = approved_update(client, make_proposal)
    crm.person_edits("deal-1", {"close_date": "2027-06-30"})  # the record moved: stale at step 5
    before = used(db)

    worker.run_once(crm=crm)

    assert row(db, action_id)["state"] == "stale"
    assert used(db) - before == 1
    assert db.execute("SELECT count(*) AS n FROM budget_reservations").fetchone()["n"] == 0


def test_a_new_window_starts_fresh(db, client, crm, make_proposal):
    ledger(db, call_limit=2, used=2)
    db.execute("UPDATE budget_ledger SET window_start = now() - interval '1 hour 1 second'")  # that window is over
    action_id = note(client, make_proposal)

    worker.run_once(crm=crm)

    assert row(db, action_id)["state"] == "written"
    fresh = db.execute("SELECT used, now() - window_start < interval '1 minute' AS new FROM budget_ledger"
                       " WHERE tenant_id = 'tenant-a'").fetchone()
    assert (fresh["used"], fresh["new"]) == (1, True)  # this window's write only (a note is not re-read, U9)


def test_a_release_for_lack_of_budget_waits_for_the_window_to_refill(db, client, crm, make_proposal):
    """F9 ruling: a release for lack of budget is not a try. It does not count toward the claim cap, and the action
    comes back when the window refills, not after a short backoff (one claim per window, not one per second)."""
    ledger(db, call_limit=0)
    action_id = note(client, make_proposal)

    worker.run_once(crm=crm)

    r = row(db, action_id)
    refill = db.execute("SELECT window_start + make_interval(secs => window_seconds) AS at FROM budget_ledger"
                        " WHERE tenant_id = 'tenant-a'").fetchone()
    assert (r["state"], r["claim_count"], r["next_run_at"]) == ("approved", 0, refill["at"])
    last = db.execute("SELECT event FROM audit_log WHERE action_id = %s ORDER BY id DESC LIMIT 1", (action_id,))
    assert (last.fetchone()["event"], crm.calls) == ("no_budget", [])


def test_a_new_window_keeps_the_schedule_of_the_first(db, client, make_proposal):
    """After an idle spell the next window starts a whole number of windows after the last one began, not whenever the
    ledger is next touched, so the boundaries stay on one fixed schedule (a first step to a CRM's own reset, U3)."""
    db.execute("UPDATE budget_ledger SET window_start = now() - interval '2 hours 30 minutes'"
               " WHERE tenant_id = 'tenant-a'")
    before = db.execute("SELECT window_start FROM budget_ledger WHERE tenant_id = 'tenant-a'").fetchone()["window_start"]

    assert budget.reserve(row(db, note(client, make_proposal)), 1)

    after = db.execute("SELECT window_start FROM budget_ledger WHERE tenant_id = 'tenant-a'").fetchone()["window_start"]
    assert after - before == timedelta(hours=2)


def test_a_claim_whose_lease_is_over_gets_no_reservation(db, client, make_proposal):
    """Its hold would be dead when made: in a window that began after the lease ended, the next reservation drops it
    uncharged while its holder still makes its call. The lease is compared with the clock read once the lock is held."""
    note(client, make_proposal)
    claimed = worker.claim(db, worker_id="w-1", lease_seconds=60)
    db.execute("UPDATE actions SET lease_expires_at = now() - interval '1 second' WHERE id = %s", (claimed["id"],))

    assert budget.reserve(row(db, claimed["id"]), 1) is None
    assert db.execute("SELECT count(*) AS n FROM budget_reservations").fetchone()["n"] == 0


def test_a_worker_whose_lease_is_over_makes_no_call(db, client, crm, make_proposal):
    """It stalled past its lease before the re-read: no read, nothing held, and the action is left to the reaper."""
    action_id = approved_update(client, make_proposal)
    claimed = worker.claim(db, worker_id="w-1", lease_seconds=60)
    calls = len(crm.calls)

    worker.process_claimed(claimed, crm, lease_ends=time.monotonic())

    assert (len(crm.calls) - calls, row(db, action_id)["state"]) == (0, "claimed")
    assert db.execute("SELECT count(*) AS n FROM budget_reservations").fetchone()["n"] == 0


def test_reserve_waits_briefly_for_units_another_caller_gives_back(db, client, make_proposal):
    ledger(db, call_limit=2)
    first, second = (row(db, note(client, make_proposal, record_id=r)) for r in ("deal-1", "deal-2"))
    held = budget.reserve(first, 2)

    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(budget.reserve, second, 2, wait=5.0)
        time.sleep(0.3)
        budget.release(first, held)  # its caller made no call: both units come back
        assert waiting.result(timeout=5) is not None


def test_reserve_waits_only_a_bounded_time_and_only_when_waiting_can_help(db, client, make_proposal):
    ledger(db, call_limit=2)
    first, second = (row(db, note(client, make_proposal, record_id=r)) for r in ("deal-1", "deal-2"))
    assert budget.reserve(first, 2)  # held, and not given back while we wait

    started = time.monotonic()
    assert budget.reserve(second, 1, wait=0.3) is None
    assert 0.3 <= time.monotonic() - started < 1.0

    ledger(db, call_limit=2, used=2)  # the window is spent: no unit can come back before it refills
    started = time.monotonic()
    assert budget.reserve(second, 1, wait=5.0) is None
    assert time.monotonic() - started < 1.0


@pytest.mark.parametrize("ends", ["expired", "claimed_again"])
def test_a_reservation_never_given_back_counts_as_spent_until_its_window_ends(ends, db, client, make_proposal):
    """U1: its holder (a worker, the reconciler, the approval queue) may have made its calls and died before giving the
    units back. Once the row is dead, by its expiry or by a new claim of its action, its units count as used for the
    rest of the window, and not after it (F11)."""
    ledger(db, call_limit=1)
    first, second = (row(db, note(client, make_proposal, record_id=r)) for r in ("deal-1", "deal-2"))
    assert budget.reserve(first, 1)  # never given back

    if ends == "expired":
        db.execute("UPDATE budget_reservations SET expires_at = now()")
    else:
        db.execute("UPDATE actions SET lease_epoch = lease_epoch + 1 WHERE id = %s", (first["id"],))

    assert budget.reserve(second, 1) is None
    assert (used(db), db.execute("SELECT count(*) AS n FROM budget_reservations").fetchone()["n"]) == (1, 0)
    db.execute("UPDATE budget_ledger SET window_start = window_start - interval '1 hour'")  # that window is over
    assert budget.reserve(second, 1) is not None


def test_a_release_counts_held_units_as_reserve_does(db, client, crm, make_proposal, monkeypatch):
    """Step 4 found the units held by another caller. Before the release, that hold died and the window rolled over:
    reserve() drops a hold that died before the window began (F11), so the release must too, and make the action due
    now rather than a whole window later."""
    ledger(db, call_limit=2)
    action_id = note(client, make_proposal)
    holder = row(db, note(client, make_proposal, record_id="deal-2"))
    db.execute("UPDATE actions SET next_run_at = now() + interval '1 hour' WHERE id = %s", (holder["id"],))
    assert budget.reserve(holder, 2)  # never given back
    real_reserve = budget.reserve

    def reserve_then_the_hold_dies_and_the_window_rolls_over(*args, **kwargs):
        reservation = real_reserve(*args, **kwargs)
        db.execute("UPDATE budget_reservations SET expires_at = now() - interval '1 minute'")
        db.execute("UPDATE budget_ledger SET window_start = now() - interval '1 hour 30 seconds'")
        return reservation

    monkeypatch.setattr(budget, "reserve", reserve_then_the_hold_dies_and_the_window_rolls_over)
    worker.run_once(crm=crm)

    assert (row(db, action_id)["state"], due(db, action_id)) == ("approved", True)


def test_a_dead_reservation_from_an_earlier_window_is_dropped(db, client, make_proposal):
    """F11: a row that died before the current window began counted in its own; it takes nothing from this one."""
    ledger(db, call_limit=1)
    first, second = (row(db, note(client, make_proposal, record_id=r)) for r in ("deal-1", "deal-2"))
    assert budget.reserve(first, 1)
    db.execute("UPDATE budget_reservations SET expires_at = now() - interval '2 hours'")
    db.execute("UPDATE budget_ledger SET window_start = now() - interval '30 minutes'")  # one that began after it

    assert budget.reserve(second, 1) is not None


def test_reserve_never_hands_out_more_than_the_limit(db, client, make_proposal):
    """Guarantee 5 under contention: the tenant's advisory lock serializes reservations; no constraint backs it up
    (0004 dropped within_limit), so this is the check."""
    ledger(db, call_limit=10)
    action = row(db, note(client, make_proposal))

    with ThreadPoolExecutor(20) as pool:
        got = list(pool.map(lambda _: budget.reserve(action, 1), range(20)))

    assert sum(r is not None for r in got) == 10


def test_a_429_pauses_the_tenant_for_retry_after_and_the_audit_log_says_so(db, client, crm, make_proposal):
    action_id = note(client, make_proposal)
    crm.rate_limited = True  # 429, retry_after 1 s

    worker.run_once(crm=crm)

    paused = db.execute("SELECT paused_until - now() AS left FROM budget_ledger WHERE tenant_id = 'tenant-a'").fetchone()
    assert timedelta(0) < paused["left"] <= timedelta(seconds=1)
    [audit] = db.execute("SELECT * FROM audit_log WHERE event = 'paused'").fetchall()
    assert (audit["tenant_id"], audit["action_id"], audit["detail"]) == (
        "tenant-a", None, {"crm": "fake", "status": 429, "retry_after": 1.0})
    assert audit["actor"].startswith("worker:")
    assert row(db, action_id)["state"] == "approved"


def test_an_auth_error_pauses_the_tenant_until_an_operator_lifts_it(db, client, crm, make_proposal):
    first, second = note(client, make_proposal), note(client, make_proposal, record_id="deal-2")
    crm.unauthorized = True

    worker.run_once(crm=crm)
    crm.unauthorized = False  # the credentials are fixed, but nobody has said so
    assert worker.run_once(crm=crm) is None

    resp = client.post("/budget/unpause", params={"tenant_id": "tenant-a", "crm": "fake"}, json=OPS)
    assert resp.status_code == 200, resp.text
    worker.run_once(crm=crm)

    assert (row(db, first)["state"], row(db, second)["state"]) == ("failed", "written")
    rows = db.execute("SELECT actor, event, detail FROM audit_log WHERE action_id IS NULL ORDER BY id").fetchall()
    assert [(r["event"], r["detail"]) for r in rows] == [
        ("paused", {"crm": "fake", "status": 401}), ("unpaused", {"crm": "fake"})]
    assert rows[1]["actor"] == "user:ops-1"


def test_lifting_a_pause_is_for_the_host_and_needs_one(db, client):
    unpause = {"params": {"tenant_id": "tenant-a", "crm": "fake"}, "json": OPS}

    assert TestClient(app).post("/budget/unpause", **unpause).status_code == 403  # an agent has no host key
    resp = client.post("/budget/unpause", **unpause)
    assert (resp.status_code, resp.json()["detail"]) == (409, {"reason": "not_paused"})
    resp = client.post("/budget/unpause", params={"tenant_id": "tenant-x", "crm": "fake"}, json=OPS)
    assert (resp.status_code, resp.json()["detail"]) == (404, {"reason": "not_found"})
    assert db.execute("SELECT count(*) AS n FROM audit_log").fetchone()["n"] == 0


def test_an_operator_sets_a_tenants_budget_and_the_tenant_is_served(db, client, make_proposal, monkeypatch):
    """U4: PUT /budget makes the row, audited in the same transaction. Changing it later keeps what was used in its
    window. It is for the host, and a limit too small for one update is refused."""
    monkeypatch.setitem(ADAPTERS, ("tenant-n", "fake"), FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}}))
    where = {"tenant_id": "tenant-n", "crm": "fake"}
    first, second = ({"user_id": "ops-1", "call_limit": n, "window_seconds": w} for n, w in ((10, 60), (5, 3600)))

    assert TestClient(app).put("/budget", params=where, json=first).status_code == 403  # an agent has no host key
    assert client.put("/budget", params=where, json=first | {"call_limit": 1}).status_code == 422
    resp = client.put("/budget", params=where, json=first)
    assert (resp.status_code, resp.json()) == (200, where | {"call_limit": 10, "window_seconds": 60})
    action_id = note(client, make_proposal, tenant_id="tenant-n")
    assert worker.run_once() == action_id and row(db, action_id)["state"] == "written"
    assert client.put("/budget", params=where, json=second).status_code == 200

    ledger_row = db.execute("SELECT call_limit, window_seconds, used FROM budget_ledger WHERE tenant_id = 'tenant-n'")
    assert ledger_row.fetchone() == {"call_limit": 5, "window_seconds": 3600, "used": 1}
    rows = db.execute("SELECT actor, event, detail FROM audit_log WHERE action_id IS NULL ORDER BY id").fetchall()
    assert [(r["actor"], r["event"], r["detail"]) for r in rows] == [
        ("user:ops-1", "budget_set", {"crm": "fake", "call_limit": 10, "window_seconds": 60}),
        ("user:ops-1", "budget_set", {"crm": "fake", "call_limit": 5, "window_seconds": 3600})]


@pytest.mark.parametrize("hold", ["live", "dead"])
def test_a_shorter_window_still_counts_the_calls_already_spent(hold, db, client, make_proposal):
    """Shortening the window to less than the time already gone in it must not roll over to a fresh one: until the new
    window ends, the tenant gets its limit less what it spent, counting a reservation's units, live or dead."""
    ledger(db, call_limit=10, used=4)
    db.execute("UPDATE budget_ledger SET window_start = now() - interval '30 minutes' WHERE tenant_id = 'tenant-a'")
    holder, action = (row(db, note(client, make_proposal, record_id=r)) for r in ("deal-1", "deal-2"))
    assert budget.reserve(holder, 2)  # never given back
    if hold == "dead":
        db.execute("UPDATE budget_reservations SET expires_at = now()")  # died before the change, not yet counted

    assert client.put("/budget", params=BUDGET, json=OPS | {"call_limit": 10, "window_seconds": 60}).status_code == 200

    assert sum(budget.reserve(action, 1) is not None for _ in range(10)) == 4  # 10, less 4 used and 2 held


def test_a_worker_that_reserved_before_a_pause_sends_nothing(db, client, crm, make_proposal, monkeypatch):
    """U2: the tenant is paused (another call got a 401) between step 4's reservation and the write. Step 6 sees it
    with the row locked: nothing is sent, and the action waits for the operator, uncounted, instead of failing."""
    action_id = approved_update(client, make_proposal)
    real_read = crm.read

    def read_then_another_call_gets_a_401(record, reservation):
        current = real_read(record, reservation)
        budget.pause_on(row(db, action_id), CrmError("auth", status=401), actor="worker:other")
        return current

    monkeypatch.setattr(crm, "read", read_then_another_call_gets_a_401)
    worker.run_once(crm=crm)

    r = row(db, action_id)
    assert ([c for c in crm.calls if c[0] == "write"], r["state"], r["claim_count"]) == ([], "approved", 0)
    assert db.execute("SELECT count(*) AS n FROM attempts").fetchone()["n"] == 0
    assert used(db) == 2  # the queue's read and the re-read; the write's unit came back
    monkeypatch.setattr(crm, "read", real_read)
    assert client.post("/budget/unpause", params={"tenant_id": "tenant-a", "crm": "fake"}, json=OPS).status_code == 200
    assert worker.run_once(crm=crm) == action_id and row(db, action_id)["state"] == "written"


def test_lifting_a_429_early_wakes_what_it_held_back_and_not_what_waits_for_its_window(db, client, crm, make_proposal):
    """U5: an action released because of a 429 waits for the pause's end, which an operator may bring forward. One
    waiting for its window to refill stays where it is: claimed now, it could not be served."""
    held, spent = note(client, make_proposal), note(client, make_proposal, record_id="deal-2")
    db.execute("UPDATE actions SET next_run_at = now() + interval '1 hour' WHERE id = %s", (spent,))
    claimed = worker.claim(db, worker_id="w-1", lease_seconds=60)
    budget.pause_on(row(db, held), CrmError("retryable", status=429, retry_after=600), actor="worker:other")
    worker.process_claimed(claimed, crm)
    wait = db.execute("SELECT next_run_at - now() AS left FROM actions WHERE id = %s", (held,)).fetchone()["left"]
    assert timedelta(minutes=9) < wait <= timedelta(minutes=10)

    assert client.post("/budget/unpause", params={"tenant_id": "tenant-a", "crm": "fake"}, json=OPS).status_code == 200

    due = db.execute("SELECT id::text, next_run_at <= now() AS due FROM actions ORDER BY created_at").fetchall()
    assert [(r["id"], r["due"]) for r in due] == [(held, True), (spent, False)]


def test_lifting_an_auth_pause_that_followed_a_429_wakes_what_the_429_held_back(db, client, crm, make_proposal):
    """A 401 after a 429 replaces the 429's end with 'never', but what the 429 released still waits for that end."""
    held = note(client, make_proposal)
    claimed = worker.claim(db, worker_id="w-1", lease_seconds=60)
    budget.pause_on(row(db, held), CrmError("retryable", status=429, retry_after=600), actor="worker:other")
    worker.process_claimed(claimed, crm)  # released until the 429's end, ten minutes away
    budget.pause_on(row(db, held), CrmError("auth", status=401), actor="worker:other")

    assert client.post("/budget/unpause", params={"tenant_id": "tenant-a", "crm": "fake"}, json=OPS).status_code == 200

    assert db.execute("SELECT next_run_at <= now() AS due FROM actions WHERE id = %s", (held,)).fetchone()["due"]


@pytest.mark.parametrize("change", [{"call_limit": 10}, {"window_seconds": 60}], ids=["limit", "window"])
def test_a_new_budget_wakes_what_waits_for_the_old_one(change, db, client, crm, make_proposal):
    """An action released for lack of budget waits for its window to refill. An operator's new limit or window makes it
    due now, in the same transaction."""
    ledger(db, call_limit=2, used=2)  # the window is spent
    action_id = note(client, make_proposal)
    worker.run_once(crm=crm)  # released until the window refills, an hour away

    assert client.put("/budget", params=BUDGET, json=OPS | {"call_limit": 2, "window_seconds": 3600} | change
                      ).status_code == 200

    assert due(db, action_id)


def test_a_new_budget_set_during_a_429_is_served_once_the_pause_ends(db, client, crm, make_proposal):
    """Set while the tenant is paused, it still wakes what waits for the old window: the claim skips the tenant until
    the pause ends, then serves it. Left asleep, it would wait for the old window although its pause ended on its own."""
    ledger(db, call_limit=2, used=2)  # the window is spent
    action_id = note(client, make_proposal)
    claimed = worker.claim(db, worker_id="w-1", lease_seconds=60)
    budget.pause_on(row(db, action_id), CrmError("retryable", status=429, retry_after=600), actor="worker:other")
    worker.process_claimed(claimed, crm)  # released until the window refills, an hour away

    assert client.put("/budget", params=BUDGET, json=TEN).status_code == 200
    assert worker.run_once(crm=crm) is None  # paused
    db.execute("UPDATE budget_ledger SET paused_until = now() WHERE tenant_id = 'tenant-a'")  # the 429's pause ends

    assert worker.run_once(crm=crm) == action_id and row(db, action_id)["state"] == "written"


def test_a_new_budget_set_just_before_a_release_for_lack_of_one_is_seen(db, client, crm, make_proposal, monkeypatch):
    """Step 4 found no budget, and the operator's PUT /budget lands before the worker moves the action back: the release
    reads the ledger under the tenant's lock, finds the budget free now, and makes the action due now."""
    ledger(db, call_limit=0)
    action_id = note(client, make_proposal)
    real_reserve = budget.reserve

    def reserve_then_the_operator_sets_a_budget(*args, **kwargs):
        reservation = real_reserve(*args, **kwargs)
        budget.set_budget("tenant-a", "fake", "ops-1", call_limit=10, window_seconds=3600)
        return reservation

    monkeypatch.setattr(budget, "reserve", reserve_then_the_operator_sets_a_budget)
    worker.run_once(crm=crm)

    assert (row(db, action_id)["state"], due(db, action_id)) == ("approved", True)


@pytest.mark.parametrize("operator", ["set_budget", "unpause"])
def test_an_operator_call_during_a_release_waits_for_it_and_wakes_the_action(
        operator, db, client, crm, make_proposal, monkeypatch):
    """A release (step 4: no budget; step 6: paused, U2) decides when the action comes back and moves it under the
    tenant's lock. A PUT /budget or an unpause arriving between the two waits for the move to commit and then wakes it;
    without the lock it would run first, skip the still-`claimed` action, and leave it waiting for the old time."""
    action_id = note(client, make_proposal)
    if operator == "set_budget":
        ledger(db, call_limit=0)  # step 4 finds no budget
        operator_thread = threading.Thread(target=budget.set_budget, args=("tenant-a", "fake", "ops-1", 10, 3600))
    else:
        real_reserve = budget.reserve

        def reserve_then_another_call_gets_a_429(*args, **kwargs):
            reservation = real_reserve(*args, **kwargs)
            budget.pause_on(row(db, action_id), CrmError("retryable", status=429, retry_after=600), actor="worker:other")
            return reservation

        monkeypatch.setattr(budget, "reserve", reserve_then_another_call_gets_a_429)  # step 6 finds the tenant paused
        operator_thread = threading.Thread(target=budget.unpause, args=("tenant-a", "fake", "ops-1"))
    real_move = worker.move

    def move_once_the_operator_has_called(*args, **kwargs):
        operator_thread.start()
        operator_thread.join(timeout=0.5)  # done at once without the lock; with it, waiting for this transaction
        return real_move(*args, **kwargs)

    monkeypatch.setattr(worker, "move", move_once_the_operator_has_called)
    worker.run_once(crm=crm)
    operator_thread.join(timeout=5)

    assert (row(db, action_id)["state"], due(db, action_id), crm.calls) == ("approved", True, [])


def test_a_new_budget_wakes_an_action_another_transaction_holds_for_a_moment(db, client, crm, make_proposal):
    """A late approve or queue view on the waiting action holds its row as PUT /budget runs: the wake waits for it
    rather than skip the action and leave it waiting for the old window."""
    ledger(db, call_limit=0)
    action_id = note(client, make_proposal)
    worker.run_once(crm=crm)  # released until the window refills, an hour away
    operator_thread = threading.Thread(target=budget.set_budget, args=("tenant-a", "fake", "ops-1", 10, 3600))

    with connect() as other, other.transaction():
        other.execute("SELECT 1 FROM actions WHERE id = %s FOR UPDATE", (action_id,))
        operator_thread.start()
        operator_thread.join(timeout=0.5)
    operator_thread.join(timeout=5)

    assert due(db, action_id)


class Crash(Exception):
    """The process dies at this point."""


@pytest.mark.parametrize("failing_call", ["read", "write"])
def test_a_worker_that_dies_before_its_pause_commits_leaves_no_outcome_without_it(
        failing_call, db, client, crm, make_proposal, monkeypatch):
    """A 401 fails the action and pauses the tenant. Committed apart, a crash between the two would leave the action
    `failed` and the tenant unpaused, its other work still sent with refused credentials. Committed together, the crash
    leaves neither: the action stays `claimed`, and its lease and the reaper bring it back to be tried again."""
    action_id = approved_update(client, make_proposal) if failing_call == "read" else note(client, make_proposal)
    crm.unauthorized = True

    def dies(*args, **kwargs):
        raise Crash()

    monkeypatch.setattr(budget, "pause_on", dies)
    with pytest.raises(Crash):
        worker.run_once(crm=crm)

    paused = db.execute("SELECT paused_until IS NOT NULL AS p FROM budget_ledger WHERE tenant_id = 'tenant-a'")
    assert (row(db, action_id)["state"], paused.fetchone()["p"]) == ("claimed", False)


def test_a_release_during_a_pause_still_waits_for_a_spent_window(db, client, crm, make_proposal):
    """U5: the pause's end is when the action comes back only if its window has room for it then; claimed at the
    pause's end in a spent window, it could not be served."""
    ledger(db, call_limit=2, used=2)
    action_id = note(client, make_proposal)
    claimed = worker.claim(db, worker_id="w-1", lease_seconds=60)
    budget.pause_on(row(db, action_id), CrmError("retryable", status=429, retry_after=1.0), actor="worker:other")

    worker.process_claimed(claimed, crm)

    refill = db.execute("SELECT window_start + make_interval(secs => window_seconds) AS at FROM budget_ledger"
                        " WHERE tenant_id = 'tenant-a'").fetchone()
    assert (row(db, action_id)["state"], row(db, action_id)["next_run_at"]) == ("approved", refill["at"])
