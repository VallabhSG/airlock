import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from airlock import reconciler, worker
from airlock.crm import ADAPTERS, FakeCrm
from airlock.migrate import MIGRATIONS, migrate

ROOT = Path(__file__).parents[2]
# main before slice 3: the code that built and filled the databases slice 3 upgrades. A commit, not `main`, so
# it stays slice 2's code once this branch is merged.
SLICE_2 = "c9614da8797f685d4d83365166a13b5d9d795343"
A = {"tenant_id": "tenant-a"}
REP = {"user_id": "rep-7", "role": "rep"}

# What makes up a schema, each row a tuple, compared as sets so that column order does not count.
SCHEMA = {
    "columns": "SELECT table_name, column_name, data_type, is_nullable, column_default"
               " FROM information_schema.columns WHERE table_schema = 'public'",
    "constraints": "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint"
                   " WHERE connamespace = 'public'::regnamespace",
    "indexes": "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'",
    "triggers": "SELECT tgrelid::regclass::text, tgname, pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal",
}


def schema(url: str) -> dict:
    with psycopg.connect(url) as conn:
        return {what: set(conn.execute(query).fetchall()) for what, query in SCHEMA.items()}


def on_main(path: str) -> str:
    """The file as it is on main: what a database built from main ran."""
    shown = subprocess.run(["git", "show", f"main:{path}"], cwd=ROOT, capture_output=True, text=True, check=False)
    if shown.returncode:
        pytest.skip(f"cannot read {path} from main: {shown.stderr.strip()}")
    return shown.stdout


@pytest.fixture
def new_database(database_url):
    """new_database() -> the URL of a new, empty database on the test server, dropped after the test."""
    names = []

    def make() -> str:
        names.append(f"{conninfo_to_dict(database_url)['dbname']}_{len(names) + 1}")
        with psycopg.connect(database_url, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {names[-1]} WITH (FORCE)")
            admin.execute(f"CREATE DATABASE {names[-1]}")
        return make_conninfo(database_url, dbname=names[-1])
    yield make
    with psycopg.connect(database_url, autocommit=True) as admin:
        for name in names:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def test_migrations_apply_once(database_url):
    assert migrate(database_url) == []  # the session fixture already applied them


def test_a_database_built_from_main_migrates_to_the_schema_of_a_new_one(new_database):
    """Migrations are append-only: a database built from main (its 0001 applied and recorded by main's runner, which
    kept no checksum) is brought up to date in place by the files added since."""
    old = new_database()
    with psycopg.connect(old, autocommit=True) as conn:
        conn.execute(on_main("airlock/migrations/0001_schema.sql"))
        conn.execute("CREATE TABLE schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        conn.execute("INSERT INTO schema_migrations (name) VALUES ('0001_schema.sql')")
    fresh = new_database()

    migrate(old)
    migrate(fresh)

    assert schema(old) == schema(fresh)
    with psycopg.connect(old) as conn:  # the row main's runner wrote has its checksum now
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE checksum IS NULL").fetchone() == (0,)


# Run with slice 2's package on sys.path: builds and fills a database the way main's code did, and prints the
# action ids and the CRM's records (version, fields) as JSON.
FILL_WITH_SLICE_2 = """
import json, sys
import airlock
from airlock import worker
from airlock.actions import Proposal, propose
from airlock.crm import FakeCrm
from airlock.db import connect
from airlock.migrate import migrate
from airlock.transitions import move

assert airlock.__file__.startswith(sys.path[0]), airlock.__file__  # slice 2's package, not this branch's
RECORDS = ("deal-1", "deal-2", "deal-3", "deal-4")
migrate()
crm = FakeCrm(records={r: {"close_date": "2027-01-31", "amount": "50000.00"} for r in RECORDS})

def proposed(record, field, value):
    row, _ = propose(Proposal(tenant_id="tenant-a", idempotency_key=record, kind=f"update_{field}", schema_version=1,
                              record_id=record, payload={field: value}, read_version=1,
                              evidence={"source": "email:msg-1", "quote": "Can we push it out?"}))
    return str(row["id"])

def approved_and_run(action_id):  # main had no approve route; its demo script approved like this
    with connect() as conn, conn.transaction():
        move(conn, conn.execute("SELECT * FROM actions WHERE id = %s", (action_id,)).fetchone(), "approved",
             actor="demo-approver", event="approved")
    worker.run_once(crm=crm)

ids = {"close_date": proposed("deal-1", "close_date", "2027-02-28"), "amount": proposed("deal-2", "amount", "60000.00"),
       "written": proposed("deal-3", "close_date", "2027-02-28"), "unknown": proposed("deal-4", "amount", "70000.00")}
approved_and_run(ids["written"])
crm.apply_after_timeout = True  # our client gives up; the write never lands
approved_and_run(ids["unknown"])
print(json.dumps({"ids": ids, "records": {r: [crm.read(r).version, crm.read(r).fields] for r in RECORDS}}))
"""


def run_old_code(commit: str, script: str, url: str, workdir: Path) -> str:
    """Run `script` against `url` with the airlock package as it was at `commit`, extracted from git into `workdir`.
    Returns what it printed."""
    archive = subprocess.run(["git", "archive", commit, "airlock"], cwd=ROOT, capture_output=True, check=False)
    if archive.returncode:
        pytest.skip(f"cannot read {commit} from git: {archive.stderr.decode().strip()}")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(workdir, filter="data")
    (workdir / "fill.py").write_text(script)
    run = subprocess.run([sys.executable, "fill.py"], cwd=workdir, env=os.environ | {"DATABASE_URL": url},
                         capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    return run.stdout


def fill_with_slice_2(url: str, workdir: Path) -> dict:
    return json.loads(run_old_code(SLICE_2, FILL_WITH_SLICE_2, url, workdir))


# main before slice 4: slice 3's code, which built the databases 0004 upgrades. A commit, not `main`, so it stays
# slice 3's code once this branch is merged.
SLICE_3 = "6b368ed8e3197485ce70d4970c458bd61a14e4fa"
# Migrates with slice 3's runner (which records checksums), and proposes a note for a tenant with no ledger row,
# which slice 3 served with no limit.
FILL_WITH_SLICE_3 = """
import sys
import airlock
from airlock.actions import Proposal, propose
from airlock.migrate import migrate

assert airlock.__file__.startswith(sys.path[0]), airlock.__file__  # slice 3's package, not this branch's
migrate()
propose(Proposal(tenant_id="tenant-s3", idempotency_key="k-1", kind="create_note", schema_version=1,
                 record_id="deal-1", payload={"body": "Logged before the upgrade."},
                 evidence={"source": "email:msg-1", "quote": "Noted."}))
"""


def test_a_database_built_by_slice_3_migrates_to_the_schema_of_a_new_one(new_database, tmp_path):
    old, fresh = new_database(), new_database()
    run_old_code(SLICE_3, FILL_WITH_SLICE_3, old, tmp_path)

    assert migrate(old) == ["0004_budget_windows_and_pauses.sql", "0005_edit_in_gap.sql"]
    migrate(fresh)

    assert schema(old) == schema(fresh)


# main after slice 4: the code that built the databases 0005 upgrades. A commit, not `main`, as above.
SLICE_4 = "0d9b8b0"
# Writes two updates with slice 4's worker: one clean, one with a person's edit landing just before it (overwrote_edit).
FILL_WITH_SLICE_4 = """
import json, sys
import airlock
from airlock import budget, worker
from airlock.actions import Proposal, propose
from airlock.crm import FakeCrm
from airlock.db import connect
from airlock.migrate import migrate
from airlock.transitions import move

assert airlock.__file__.startswith(sys.path[0]), airlock.__file__  # slice 4's package, not this branch's
migrate()
budget.set_budget("tenant-a", "fake", "ops-1", 1000, 3600)
crm = FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}, "deal-2": {"close_date": "2027-01-31"}})

def written(record, person_edits=None):
    row, _ = propose(Proposal(tenant_id="tenant-a", idempotency_key=record, kind="update_close_date", schema_version=1,
                              record_id=record, payload={"close_date": "2027-02-28"}, read_version=1,
                              evidence={"source": "email:msg-1", "quote": "Can we push it out?"}))
    with connect() as conn, conn.transaction():
        move(conn, conn.execute("SELECT * FROM actions WHERE id = %s", (row["id"],)).fetchone(), "approved",
             actor="demo-approver", event="approved")
    crm.person_edits_on_next_write = person_edits
    worker.run_once(crm=crm)
    return str(row["id"])

print(json.dumps({"clean": written("deal-1"), "gap": written("deal-2", {"close_date": "2027-06-30"})}))
"""


def test_writes_slice_4_made_keep_their_undo_answer_after_the_upgrade(new_database, client, monkeypatch, tmp_path):
    """0005 fills in edit_in_gap for the updates already written, by the rule slice 4 applied (the version our write
    left is the one step 5 accepted plus one), so undo answers for them exactly as it did before the upgrade."""
    old = new_database()
    ids = json.loads(run_old_code(SLICE_4, FILL_WITH_SLICE_4, old, tmp_path))

    assert migrate(old) == ["0005_edit_in_gap.sql"]

    with psycopg.connect(old) as conn:
        rows = dict(conn.execute("SELECT action_id::text, edit_in_gap FROM attempts WHERE outcome = 'ok'").fetchall())
    assert rows == {ids["clean"]: False, ids["gap"]: True}
    monkeypatch.setenv("DATABASE_URL", old)
    undo = {"params": A, "json": {"user_id": "rep-7"}}
    assert client.post(f"/actions/{ids['clean']}/undo", **undo).status_code == 201
    gap = client.post(f"/actions/{ids['gap']}/undo", **undo)
    assert (gap.status_code, gap.json()["detail"]) == (409, {"reason": "overwrote_edit"})


def test_a_tenant_slice_3_served_keeps_running_after_the_upgrade(new_database, tmp_path, monkeypatch):
    """Slice 3 gave a tenant with no ledger row no limit; slice 4 serves no tenant without one (fails closed). 0004
    gives each tenant that already has actions an explicit row with that same no limit, so the upgrade stops nobody."""
    old = new_database()
    run_old_code(SLICE_3, FILL_WITH_SLICE_3, old, tmp_path)
    migrate(old)
    monkeypatch.setenv("DATABASE_URL", old)
    crm = FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}})

    assert worker.run_once(crm=crm) is not None

    with psycopg.connect(old) as conn:
        assert conn.execute("SELECT state FROM actions").fetchone() == ("written",)
        assert conn.execute("SELECT tenant_id, call_limit FROM budget_ledger").fetchall() == [("tenant-s3", 2147483647)]


def test_rows_main_wrote_are_served_after_the_upgrade(new_database, client, monkeypatch, tmp_path):
    """A database built and filled by main's code, then migrated. Its pending actions are in the queue with the
    role the tier rule gives, and approvable once shown; its write can be undone; its `unknown` settles."""
    old = new_database()
    made = fill_with_slice_2(old, tmp_path)
    ids = made["ids"]
    crm = FakeCrm(records={r: {"close_date": "2027-01-31", "amount": "50000.00"} for r in made["records"]})
    crm.person_edits("deal-3", {"close_date": "2027-02-28"})  # main's one write: the same CRM, in this process
    assert {r: [crm.read(r).version, crm.read(r).fields] for r in made["records"]} == made["records"]
    monkeypatch.setitem(ADAPTERS, ("tenant-a", "fake"), crm)
    monkeypatch.setenv("DATABASE_URL", old)

    migrate(old)

    # Not shown yet, so not approvable, like an action proposed today (T3).
    resp = client.post(f"/actions/{ids['close_date']}/approve", params=A, json=REP)
    assert (resp.status_code, resp.json()["detail"]) == (409, {"reason": "diff_not_shown"})
    queue = client.get("/approvals/pending", params=A).json()
    assert [(i["action_id"], i["required_role"], i["diff"], i["before_version"]) for i in queue] == [
        (ids["close_date"], "rep", {"close_date": {"before": "2027-01-31", "after": "2027-02-28"}}, 1),
        (ids["amount"], "manager", {"amount": {"before": "50000.00", "after": "60000.00"}}, 1)]
    assert client.post(f"/actions/{ids['amount']}/approve", params=A, json=REP).status_code == 403
    assert client.post(f"/actions/{ids['close_date']}/approve", params=A, json=REP).json()["state"] == "approved"

    undo = client.post(f"/actions/{ids['written']}/undo", params=A, json={"user_id": "rep-7"})
    assert undo.status_code == 201
    client.get("/approvals/pending", params=A)
    client.post(f"/actions/{undo.json()['id']}/approve", params=A, json=REP)
    while worker.run_once(crm=crm):  # the approved close date, then the undo
        pass
    assert crm.read("deal-3").fields["close_date"] == "2027-01-31"
    assert client.get(f"/actions/{ids['written']}", params=A).json()["state"] == "undone"

    with psycopg.connect(old) as conn:  # as if the settle delay had passed
        conn.execute("UPDATE attempts SET started_at = started_at - interval '1 hour'")
    # The record is at the version the write expected, so the write never landed: back to the queue, not `stale`.
    assert reconciler.run_once(crm=crm) == {ids["unknown"]: "approved"}


def test_migrate_refuses_to_run_once_an_applied_migration_has_changed(new_database, tmp_path, monkeypatch):
    for path in MIGRATIONS.glob("*.sql"):
        shutil.copy(path, tmp_path)
    monkeypatch.setattr("airlock.migrate.MIGRATIONS", tmp_path)
    url = new_database()
    migrate(url)
    with open(tmp_path / "0001_schema.sql", "a") as f:
        f.write("-- an edit after it was applied\n")
    (tmp_path / "9999_later.sql").write_text("CREATE TABLE later ();")

    with pytest.raises(RuntimeError, match="0001_schema.sql has changed since it was applied"):
        migrate(url)
    with psycopg.connect(url) as conn:  # refused before applying anything
        assert conn.execute("SELECT to_regclass('later')").fetchone() == (None,)


def test_audit_log_is_append_only(db):
    db.execute("INSERT INTO audit_log (tenant_id, actor, event) VALUES ('t', 'test', 'e')")
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        db.execute("UPDATE audit_log SET event = 'changed'")
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        db.execute("DELETE FROM audit_log")


def test_claimed_row_must_have_a_lease(db, client, make_proposal):
    action_id = client.post("/actions", json=make_proposal()).json()["id"]
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE actions SET state = 'claimed' WHERE id = %s", (action_id,))


def test_only_one_action_per_record_in_flight(db, client, make_proposal):
    """F4 as a constraint: even if the claim query were wrong, the database refuses a second."""
    first = client.post("/actions", json=make_proposal()).json()["id"]
    second = client.post("/actions", json=make_proposal()).json()["id"]
    db.execute("UPDATE actions SET state = 'unknown' WHERE id = %s", (first,))
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.execute("UPDATE actions SET state = 'unknown' WHERE id = %s", (second,))


def test_a_waiting_state_must_have_a_deadline(db, client, make_proposal):
    action_id = client.post("/actions", json=make_proposal()).json()["id"]
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE actions SET deadline_at = NULL WHERE id = %s", (action_id,))


def test_only_one_open_attempt_per_action(db, client, make_proposal):
    action_id = client.post("/actions", json=make_proposal()).json()["id"]
    db.execute("INSERT INTO attempts (action_id, number, phase) VALUES (%s, 1, 'sending')", (action_id,))
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.execute("INSERT INTO attempts (action_id, number, phase) VALUES (%s, 2, 'sending')", (action_id,))
