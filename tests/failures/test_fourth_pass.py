"""Fourth pass: attacks on the slice 4 code (budget windows and reservation rows, the bounded wait, tenant pauses,
alarms, migrations). One test or more per finding in docs/FINDINGS.md, "Fourth pass (slice 4 code)", numbered in
severity order (U1 to U9).

Tests marked `pending("slice 4 fix: ...")` fail against commit 36dcaf4 for the reason their finding names; they are
the Builder's targets. The unmarked tests at the end are attacks that held; they pin that behaviour.
"""

import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from adversary import (
    NEW_DATE, Crash, action, approved, at_once, backdate_attempts, crash_once, drain, give_budget, lease_runs_out,
    make_due, pending, post, reconciler_run, writes,
)
from airlock import alarms, budget, reaper, worker
from airlock.api import app
from airlock.crm import ADAPTERS, CrmError, FakeCrm
from airlock.db import connect
from airlock.migrate import MIGRATIONS, migrate

A = {"tenant_id": "tenant-a", "crm": "fake"}
OPS = {"user_id": "ops-1"}


def note(client, make_proposal, record_id, **overrides) -> str:
    """A note on `record_id`: low risk, so `approved` at once, and no queue read."""
    return approved(client, make_proposal, None, kind="create_note", record_id=record_id, **overrides)


def calls_since(crm, mark: int) -> int:
    return len(crm.calls) - mark


# U1 (budget overrun, ruling 1): a reservation whose claim ended without a release stops counting, so the calls the
# dead worker made are handed out again in the same window. The ruling: they count as used until the window ends.
# The limit is one action's worth, so any unit given back is a call over it: an update reserves 2 (re-read and write),
# a note 1 (its write; U9). A note is never re-read, so only an update can die after its read.
@pytest.mark.parametrize("kind, dies_after, limit", [("update_close_date", "write", 2), ("update_close_date", "read", 2),
                                                      ("create_note", "write", 1)],
                         ids=["update-write", "update-read", "note-write"])
def test_u1_a_worker_that_dies_after_its_calls_does_not_give_its_units_back(
        kind, dies_after, limit, db, client, crm, make_proposal, monkeypatch):
    for record in ("deal-1", "deal-2"):
        approved(client, make_proposal, db, kind=kind, record_id=record)  # an update's queue read: before the window
    give_budget(db, "tenant-a", crm, limit=limit)  # a fresh window, nothing used
    mark = len(crm.calls)
    monkeypatch.setattr(crm, dies_after, crash_once([], getattr(crm, dies_after), after=True))
    try:
        worker.run_once(crm=crm)  # takes one of them, makes its calls, dies before budget.release()
    except Crash:
        pass
    died_after = calls_since(crm, mark)
    dead = db.execute("SELECT id FROM actions WHERE state = 'claimed'").fetchone()["id"]

    lease_runs_out(db, dead)
    reaper.run_once()  # after the write: `unknown`; after the read: back to `approved`, and claimed again below
    make_due(db)
    drain(crm)

    assert calls_since(crm, mark) <= limit, (
        f"{calls_since(crm, mark)} CRM calls in one window on a limit of {limit} ({died_after} by the dead worker)")


# U1, the same hole for a holder with no lease. Ruling 1 names a claim's lease; the reconciler and the approval queue
# hold units for HOLD_SECONDS instead, and a process that dies after its call gives them back the same way. This
# contradicts tests/integration/test_budget.py::test_a_reservation_never_given_back_stops_counting_when_it_expires.
def test_u1_a_reconciler_that_dies_after_its_read_back_does_not_give_its_units_back(
        db, client, crm, make_proposal, monkeypatch):
    first = note(client, make_proposal, "deal-1")
    crm.fail_before_apply = "unknown"  # the write never landed; the worker cannot tell
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    assert action(db, first)["state"] == "unknown"
    backdate_attempts(db, first)
    give_budget(db, "tenant-a", crm, limit=2)  # a fresh window of two
    note(client, make_proposal, "deal-2")
    mark = len(crm.calls)

    def dies(*args, **kwargs):  # the process is gone after its read-back: nothing runs, not even settle()'s `finally`
        raise Crash()
    release = budget.release
    monkeypatch.setattr(budget, "release", dies)
    try:
        reconciler_run()  # the marker search and the read: two calls, its transaction commits, then it dies
    except Crash:
        pass
    monkeypatch.setattr(budget, "release", release)
    db.execute("UPDATE budget_reservations SET expires_at = now()")  # HOLD_SECONDS have passed
    make_due(db)
    drain(crm)

    assert calls_since(crm, mark) <= 2, f"{calls_since(crm, mark)} CRM calls in one window on a limit of 2"


# U2 (budget overrun): the pause is checked at the claim and at the reservation, never again. A worker that reserved
# before the pause still sends: into a 429, or with credentials the CRM has just refused. The pause lands between the
# worker's reservation and its write: inside an update's re-read, or, for a note (never re-read, U9), just after step 4.
@pytest.mark.parametrize("kind", ["update_close_date", "create_note"])
def test_u2_no_write_goes_out_after_the_tenant_is_paused(kind, db, client, crm, make_proposal, monkeypatch):
    first = approved(client, make_proposal, db, kind=kind, record_id="deal-1")

    def credentials_revoked():  # meanwhile another worker's call for this tenant got a 401, and paused the tenant
        crm.unauthorized = True
        budget.pause_on(action(db, first), CrmError("auth", status=401), actor="worker:other")

    def then_revoke(real):
        def step(*args, **kwargs):
            result = real(*args, **kwargs)
            credentials_revoked()
            return result
        return step

    if kind == "update_close_date":
        monkeypatch.setattr(crm, "read", then_revoke(crm.read))
    else:
        monkeypatch.setattr(budget, "reserve", then_revoke(budget.reserve))
    worker.run_once(crm=crm)

    assert writes(crm) == [], "a write went to the CRM of a paused tenant"
    state = action(db, first)["state"]
    assert state == "approved", f"an action never meant to be sent ended {state}, not waiting for the operator"


# U3 (budget overrun, design): a fixed window lets the whole limit through at the end of one window and again at the
# start of the next. A CRM whose window is not Airlock's (Salesforce counts a rolling 24 h) sees twice its limit.
@pending("documented limit until each real adapter aligns the window to its CRM (DESIGN.md, Limits): a fixed window admits up to twice its limit across a boundary")
def test_u3_no_stretch_of_one_window_admits_more_than_the_limit(db, client, make_proposal):
    give_budget(db, "tenant-a", None, limit=2)
    db.execute("UPDATE budget_ledger SET window_start = now() - interval '3599 seconds'")  # one second of it left
    first = action(db, note(client, make_proposal, "deal-1"))
    second = action(db, note(client, make_proposal, "deal-2"))

    spent = budget.reserve(first, 2)
    spent.spend()  # two calls, in the last second of the window
    spent.spend()
    budget.release(first, spent)
    db.execute("UPDATE budget_ledger SET window_start = window_start - interval '2 seconds'")  # two seconds later

    assert budget.reserve(second, 2) is None, "four calls within about two seconds on a limit of two an hour"


# U4 (stuck action, ruling 2): nothing in Airlock creates a ledger row. A tenant that had no actions when 0004 ran
# (every tenant onboarded since) is never served, and nothing says why: its notes wait 24 h and fail, and its updates
# can never be shown (the queue cannot reserve the read), so cannot be approved, and are rejected after 72 h.
def test_u4_an_operator_gives_a_new_tenant_a_budget_through_a_host_route(db, client, make_proposal, monkeypatch):
    crm = FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}})
    monkeypatch.setitem(ADAPTERS, ("tenant-new", "fake"), crm)
    where = {"tenant_id": "tenant-new", "crm": "fake"}
    body = {"user_id": "ops-1", "call_limit": 100, "window_seconds": 3600}

    resp = client.put("/budget", params=where, json=body)

    assert resp.status_code == 200, f"no host route sets a tenant's budget: {resp.status_code} {resp.text}"
    ledger = db.execute("SELECT call_limit, window_seconds FROM budget_ledger WHERE tenant_id = 'tenant-new'").fetchone()
    assert ledger == {"call_limit": 100, "window_seconds": 3600}
    [row] = db.execute("SELECT * FROM audit_log WHERE tenant_id = 'tenant-new' AND action_id IS NULL").fetchall()
    assert (row["event"], row["actor"], row["detail"].get("crm")) == ("budget_set", "user:ops-1", "fake")
    agent = TestClient(app).put("/budget", params=where, json=body | {"call_limit": 10**6}).status_code
    assert agent == 403, f"an agent's PUT /budget answered {agent}, not 403"
    assert client.put("/budget", params=where, json=body | {"call_limit": 1}).status_code == 422, (
        "a limit below one update's reservation (2) was accepted: it would serve no update")
    waiting = post(client, make_proposal(tenant_id="tenant-new"))["id"]  # now served
    assert worker.run_once() == waiting and action(db, waiting)["state"] == "written"


# Ruling 2's other half: a tenant with no budget is refused at propose (409 `no_budget`), stores nothing, and the
# refusal is audited like any other, with what was refused.
@pytest.mark.parametrize("kind", ["create_note", "update_close_date"])
def test_u4_a_tenant_with_no_budget_is_told_so_at_once(kind, db, client, make_proposal, monkeypatch):
    crm = FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}})
    monkeypatch.setitem(ADAPTERS, ("tenant-new", "fake"), crm)
    update = {"payload": {"close_date": NEW_DATE}, "read_version": 1} if kind == "update_close_date" else {}

    resp = client.post("/actions", json=make_proposal(tenant_id="tenant-new", kind=kind, **update))

    assert (resp.status_code, resp.json().get("detail")) == (409, {"reason": "no_budget"}), (
        f"a tenant with no budget got {resp.status_code} {resp.json().get('state', resp.text)}")
    assert db.execute("SELECT count(*) AS n FROM actions WHERE tenant_id = 'tenant-new'").fetchone()["n"] == 0
    refused = db.execute("SELECT action_id, event, detail FROM audit_log WHERE tenant_id = 'tenant-new'").fetchall()
    assert refused == [{"action_id": None, "event": "refused", "detail": {"reason": "no_budget", "kind": kind, "crm": "fake"}}]
    assert crm.calls == []


# U5 (stuck action): a release for lack of budget always waits for the window to refill, even when what stopped it was
# a pause. A 1 s 429 then holds the action for the rest of the window; with a daily window (HubSpot's daily limit) that
# is past its 24 h deadline, and it fails unsent. An auth pause the operator lifts still leaves it waiting the window.
@pytest.mark.parametrize("error", [CrmError("retryable", status=429, retry_after=1.0), CrmError("auth", status=401)],
                         ids=["429", "401"])
def test_u5_an_action_released_by_a_pause_waits_for_the_pause_not_the_window(error, db, client, crm, make_proposal):
    give_budget(db, "tenant-a", crm, window_seconds=24 * 3600)
    first = note(client, make_proposal, "deal-1")
    second = note(client, make_proposal, "deal-2")
    claimed = worker.claim(db, worker_id="w-1", lease_seconds=60)
    assert str(claimed["id"]) == first
    budget.pause_on(action(db, second), error, actor="worker:other")  # another worker's call, just after this claim

    worker.process_claimed(claimed, crm)  # step 4 finds the tenant paused: released, not counted
    assert action(db, first)["state"] == "approved"
    if error.status == 401:  # the operator fixes the credentials and lifts the pause
        assert client.post("/budget/unpause", params=A, json=OPS).status_code == 200

    wait = db.execute("SELECT next_run_at - now() AS left FROM actions WHERE id = %s", (first,)).fetchone()["left"]
    assert wait < timedelta(minutes=1), f"a pause of a second (or one lifted) holds the action back for {wait}"


# U6 (cosmetic, ruling 3): migrate adds schema_migrations.checksum and records missing checksums in autocommit, before
# it applies any file. A run that then fails leaves both behind, so the database is not as it was before that file.
def test_u6_a_failed_migration_run_changes_nothing(fresh_database, tmp_path, monkeypatch):
    url = fresh_database()
    with psycopg.connect(url, autocommit=True) as conn:  # built by main's runner: 0001 applied, no checksums kept
        conn.execute((MIGRATIONS / "0001_schema.sql").read_text())
        conn.execute("CREATE TABLE schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        conn.execute("INSERT INTO schema_migrations (name) VALUES ('0001_schema.sql')")
    shutil.copy(MIGRATIONS / "0001_schema.sql", tmp_path)
    (tmp_path / "0002_fails.sql").write_text("CREATE TABLE half_done (id int);\nSELECT 1 / 0;\n")
    monkeypatch.setattr("airlock.migrate.MIGRATIONS", tmp_path)
    before = snapshot(url)

    with pytest.raises(psycopg.errors.DivisionByZero):
        migrate(url)

    after = snapshot(url)
    assert after == before, f"left behind: {after['columns'] - before['columns']}, {after['bookkeeping']}"


# U7 (cosmetic): check() records every alarm it finds on every call, so two schedulers, a restart, or a check every
# few minutes record one window's alarm many times (and page as many times, once delivery exists).
def test_u7_one_window_is_alarmed_once(db, client, crm, make_proposal):
    db.execute("UPDATE budget_ledger SET call_limit = 0 WHERE tenant_id = 'tenant-a'")
    note(client, make_proposal, "deal-1")
    worker.run_once(crm=crm)  # claimed and released for lack of budget: work tried, nothing written

    at_once(2, lambda _: alarms.check())  # two schedulers at once
    alarms.check()  # and one more a minute later

    n = db.execute("SELECT count(*) AS n FROM audit_log WHERE event = 'alarm'").fetchone()["n"]
    assert n == 1, f"{n} alarm rows for one window"


# U8 (cosmetic): a claim still in flight counts as work that did not succeed. A quiet tenant whose one action of the
# hour is being written as check() runs alarms, though nothing has failed.
def test_u8_work_in_flight_raises_no_alarm(db, client, make_proposal):
    note(client, make_proposal, "deal-1")
    assert worker.claim(db, worker_id="w-1", lease_seconds=60)  # a worker is on it right now

    assert alarms.check() == []


# U9 (cosmetic, budget spent on a call whose answer is thrown away): step 5 re-reads the record for a note, but a note
# has no read_version and no before value, so nothing in the answer is used; a 404, 401 or 429 would come back from
# the write the same way. Every note costs two units of the tenant's budget for one write.
def test_u9_a_note_costs_one_call(db, client, crm, make_proposal):
    note(client, make_proposal, "deal-1")

    drain(crm)

    assert crm.calls == [("write", "deal-1")]


# --- Attacks that held ---

def test_twenty_workers_on_a_limit_of_ten_count_every_call_once(db, client, make_proposal):
    """Reservations, releases and returned units racing in one window: never more calls than the limit, `used` ends
    equal to the calls made (nothing counted twice, nothing given back twice), and no reservation is left."""
    crm = FakeCrm(records={f"deal-{i}": {"close_date": "2027-01-31"} for i in range(30)})
    crm.delay = 0.05  # calls overlap
    for i in range(5):
        crm.delete(f"deal-{i}")  # these fail at the re-read: one call, and the write's unit comes back
    give_budget(db, "tenant-a", crm, limit=10)
    for i in range(30):
        note(client, make_proposal, f"deal-{i}")
    stop = time.monotonic() + 2

    def loop(_):
        while time.monotonic() < stop:
            worker.run_once(crm=crm)

    at_once(20, loop)

    used = db.execute("SELECT used FROM budget_ledger WHERE tenant_id = 'tenant-a'").fetchone()["used"]
    left = db.execute("SELECT count(*) AS n FROM budget_reservations").fetchone()["n"]
    assert len(crm.calls) <= 10 and (used, left) == (len(crm.calls), 0)


def test_a_worker_waiting_for_budget_holds_no_lock(db, client, crm, make_proposal):
    """Step 4's bounded wait sleeps between tries: it holds neither the tenant's advisory lock nor the action's row."""
    give_budget(db, "tenant-a", crm, limit=2)
    first = note(client, make_proposal, "deal-1")
    held = budget.reserve(action(db, note(client, make_proposal, "deal-2")), 2)  # another caller holds the units

    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(worker.run_once, crm=crm)  # claims deal-1's note, then waits up to BUDGET_WAIT
        time.sleep(0.4)
        with connect() as conn, conn.transaction():
            conn.execute("SET LOCAL lock_timeout = '300ms'")
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('tenant-a'), hashtext('fake'))")
            assert conn.execute("SELECT state FROM actions WHERE id = %s FOR UPDATE NOWAIT", (first,)).fetchone() == {
                "state": "claimed"}
        assert waiting.result(timeout=5) == first
    budget.release(action(db, first), held)

    assert (action(db, first)["state"], crm.calls) == ("approved", [])


def test_an_unpause_for_one_tenant_leaves_another_tenants_pause(db, client, crm, make_proposal):
    give_budget(db, "tenant-b", crm)
    budget.pause_on(action(db, note(client, make_proposal, "deal-1")), CrmError("auth", status=401), actor="test")

    resp = client.post("/budget/unpause", params={"tenant_id": "tenant-b", "crm": "fake"}, json=OPS)

    assert (resp.status_code, resp.json()["detail"]) == (409, {"reason": "not_paused"})
    assert db.execute("SELECT paused_until > now() AS p FROM budget_ledger WHERE tenant_id = 'tenant-a'").fetchone()["p"]


def test_a_migration_that_fails_part_way_leaves_none_of_its_statements(fresh_database, tmp_path, monkeypatch):
    """Ruling 3, the file itself: each file and its bookkeeping row are one transaction (Postgres DDL is transactional),
    so a file that fails after some of its statements ran leaves none of them, and is not recorded."""
    for path in MIGRATIONS.glob("*.sql"):
        shutil.copy(path, tmp_path)
    monkeypatch.setattr("airlock.migrate.MIGRATIONS", tmp_path)
    url = fresh_database()
    migrate(url)
    (tmp_path / "9999_half.sql").write_text(
        "CREATE TABLE half_done (id int);\n"
        "ALTER TABLE budget_ledger ADD COLUMN half_col int;\n"
        "INSERT INTO budget_ledger (tenant_id, crm, window_start, window_seconds, call_limit)"
        " VALUES ('t-half', 'fake', now(), 60, 1);\n"
        "SELECT 1 / 0;\n")
    before = snapshot(url)

    with pytest.raises(psycopg.errors.DivisionByZero):
        migrate(url)

    assert snapshot(url) == before


# --- Helpers ---

@pytest.fixture
def fresh_database(database_url):
    """fresh_database() -> the URL of a new, empty database on the test server, dropped after the test."""
    names = []

    def make() -> str:
        names.append(f"{conninfo_to_dict(database_url)['dbname']}_u{len(names) + 1}")
        with psycopg.connect(database_url, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {names[-1]} WITH (FORCE)")
            admin.execute(f"CREATE DATABASE {names[-1]}")
        return make_conninfo(database_url, dbname=names[-1])

    yield make
    with psycopg.connect(database_url, autocommit=True) as admin:
        for name in names:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def snapshot(url: str) -> dict:
    """Everything a migration run can change: the schema, the bookkeeping rows, and the ledger's rows."""
    with psycopg.connect(url) as conn:
        def rows(query):
            return set(conn.execute(query).fetchall())
        ledger = conn.execute("SELECT to_regclass('budget_ledger') IS NOT NULL").fetchone()[0]
        return {
            "columns": rows("SELECT table_name, column_name, data_type FROM information_schema.columns"
                            " WHERE table_schema = 'public'"),
            "constraints": rows("SELECT conrelid::regclass::text, conname FROM pg_constraint"
                                " WHERE connamespace = 'public'::regnamespace"),
            "indexes": rows("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"),
            "bookkeeping": rows("SELECT (to_jsonb(m) - 'applied_at')::text FROM schema_migrations m"),
            "ledger": rows("SELECT tenant_id FROM budget_ledger") if ledger else set(),
        }
