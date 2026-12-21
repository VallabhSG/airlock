"""Sixth pass: attacks on slice 7 (the connection pool in airlock/db.py, ADR 0003, and the worker's `not_sent` path).
One test per finding in docs/FINDINGS.md, "Sixth pass (connection pool)", numbered in severity order (W1 to W3).

Tests marked `pending("slice 7 fix: ...")` fail against 63e6521 for the reason their finding names. The unmarked tests
at the end are attacks that held; they pin that behaviour.

Local only. `Relay` is a TCP relay on 127.0.0.1 in front of the test database, so a test can make the server behind a
pooled connection stop answering without closing it.
"""

import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import suppress
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row, tuple_row
from psycopg_pool import PoolTimeout

from adversary import (
    action, approved, assert_audit_chain, attempts, backdate_attempts, drain, lease_runs_out, make_due, pending,
    reconciler_run,
)
from airlock import db as dbmod
from airlock import reaper, reconciler, worker
from airlock.db import connect, pool

FIX = "slice 7 fix: "
WAIT = 2.0  # AIRLOCK_POOL_WAIT in the tests that set their own pool


def own_pool(monkeypatch, name: str, size: int | None = None, wait: float | None = None) -> None:
    """The next connect() makes a pool of its own: DATABASE_URL (keeping tests/failures' lock and statement timeouts)
    with another application_name, and the size and wait given."""
    monkeypatch.setenv("DATABASE_URL", make_conninfo(os.environ["DATABASE_URL"], application_name=name))
    if size is not None:
        monkeypatch.setenv("AIRLOCK_POOL_SIZE", str(size))
    if wait is not None:
        monkeypatch.setenv("AIRLOCK_POOL_WAIT", str(wait))


def backend(conn) -> int:
    return conn.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]


def note(client, make_proposal, record_id="deal-1") -> str:
    """A note: low risk, so `approved` at once, no queue read and no re-read."""
    return approved(client, make_proposal, None, kind="create_note", record_id=record_id)


class Relay:
    """A TCP relay on 127.0.0.1 in front of the test database. `stop_answering()` makes every connection made through it
    so far go silent, as a server does that froze, lost power or was cut off by the network, or as an address does
    after a failover moved it: what the client sends is read and dropped, nothing comes back, and nothing is closed.
    Connections made after that are relayed as usual (the address now reaches a live server)."""

    def __init__(self, url: str):
        info = conninfo_to_dict(url)
        self.target = (info.get("host") or "localhost", int(info.get("port") or 5432))
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = make_conninfo(url, host="127.0.0.1", port=str(self.server.getsockname()[1]))
        self.pairs = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                inner, _ = self.server.accept()
            except OSError:
                return
            outer = socket.create_connection(self.target)
            silent = threading.Event()
            self.pairs.append((inner, outer, silent))
            for src, dst in ((inner, outer), (outer, inner)):
                threading.Thread(target=self._relay, args=(src, dst, silent), daemon=True).start()

    @staticmethod
    def _relay(src, dst, silent) -> None:
        while True:
            try:
                data = src.recv(65536)
            except OSError:
                return
            if not data:
                return
            if not silent.is_set():
                try:
                    dst.sendall(data)
                except OSError:
                    return

    def stop_answering(self) -> None:
        for _, _, silent in list(self.pairs):
            silent.set()

    def close(self) -> None:
        self.server.close()
        for inner, outer, _ in list(self.pairs):
            for s in (inner, outer):
                with suppress(OSError):
                    s.shutdown(socket.SHUT_RDWR)
                s.close()


@pytest.fixture
def relay(monkeypatch):
    """Everything this test's process does with the database goes through a Relay, in a pool of its own. Requested
    before `db`, so the `db` fixture's connection goes through it too."""
    relay = Relay(os.environ["DATABASE_URL"])
    monkeypatch.setenv("DATABASE_URL", relay.url)
    monkeypatch.setenv("AIRLOCK_POOL_WAIT", str(WAIT))
    yield relay
    relay.close()


# W1 (stuck action): the health check that guards every borrow has no time limit. A pooled connection whose server
# stops answering without closing (a host that died or was cut off, a failover that moved the address, a NAT or
# firewall that dropped an idle flow) hangs its next borrower inside the check: AIRLOCK_POOL_WAIT is only looked at
# between checks, so the wait lasts until TCP gives up: about 15 minutes on Linux for a host that went away, never for
# a server that froze while its host still answers. Before the pool every transaction
# opened a new connection, which after a failover reached the new server. Here the database moves while the worker's
# write is in flight: step 8 borrows an idle connection made before the move and waits on it, so the write that
# succeeded is not recorded by its worker; once the lease ends the reaper makes it `unknown`, and on HubSpot a
# reconciled update can never be undone (T1).
def test_w1_a_write_that_succeeded_is_recorded_when_the_database_stops_answering_old_connections(
        relay, db, client, crm, make_proposal, database_url, monkeypatch):
    action_id = note(client, make_proposal)
    write = crm.write

    def write_then_move(*args, **kwargs):
        answer = write(*args, **kwargs)
        stats = pool().get_stats
        give_up = time.monotonic() + 2
        while stats()["pool_available"] < stats()["pool_size"] - 1 and time.monotonic() < give_up:
            time.sleep(0.01)  # every connection but the `db` fixture's is back in the pool, reset
        relay.stop_answering()  # the database moved while the request was out
        return answer

    monkeypatch.setattr(crm, "write", write_then_move)

    def work():
        with suppress(Exception):  # once the relay closes, a hung borrow fails; the assertions below say what matters
            worker.run_once(crm=crm)

    run = threading.Thread(target=work, daemon=True)
    run.start()
    run.join(WAIT + 3)
    hung = run.is_alive()
    relay.close()  # lets a hung check fail, so the thread ends
    run.join(10)

    with psycopg.connect(database_url, row_factory=dict_row) as direct:  # not through the relay
        row = direct.execute("SELECT state, settled_by FROM actions WHERE id = %s", (action_id,)).fetchone()
    assert len(crm.applied) == 1
    assert not hung, (f"{WAIT + 3:.0f} s after its write the worker was still inside a borrow for step 8, though "
                      f"AIRLOCK_POOL_WAIT is {WAIT:.0f} s: the health check waits on a connection whose server is gone")
    assert (row["state"], row["settled_by"]) == ("written", "worker")


# W2 (stuck action, misconfiguration): the reconciler holds the action's row on one connection while it reserves budget
# on a second (ADR 0003). With AIRLOCK_POOL_SIZE=1, which INTERFACES rules out ("at least 2") but nothing enforces, every
# settle waits AIRLOCK_POOL_WAIT for a connection the pool can never lend, fails, is logged, and the row stays `unknown`:
# nothing is ever settled, and each action goes to a person at its 24 h deadline. The worker refuses to start on a lease
# that breaks its timing rule; the reconciler starts on a pool that cannot serve it. (The API's approval queue has the
# same nested borrow: on a pool of 1 no diff is ever shown, so no update can be approved.)
def test_w2_a_reconciler_on_a_pool_of_one_refuses_to_start_or_settles(db, client, crm, make_proposal, monkeypatch):
    action_id = note(client, make_proposal)
    crm.drop_answer = True  # applied, answer lost: `unknown`
    worker.run_once(crm=crm)
    crm.drop_answer = False
    backdate_attempts(db, action_id)
    assert action(db, action_id)["state"] == "unknown"

    own_pool(monkeypatch, "pool-of-one", size=1, wait=0.5)

    class OneRun(Exception):
        pass

    def stop(_seconds):
        raise OneRun

    monkeypatch.setattr(reconciler, "time", SimpleNamespace(sleep=stop))
    try:
        reconciler.main()
    except SystemExit:
        return  # refused to start, saying why
    except OneRun:
        pass
    assert action(db, action_id)["state"] == "written", (
        "the reconciler ran on a pool of one and settled nothing: each settle waited for a second connection")


# W3 (cosmetic, latent): the reset is DISCARD ALL, which resets the server's session. The psycopg Connection object is
# lent as it was given back, so what a borrower set on it reaches the next borrower: read_only (its next write fails),
# isolation_level, row_factory (rows come back as tuples). Nothing in Airlock sets these today; ADR 0003 says the reset
# makes isolation hold "for whatever comes next, by construction", which is true of the server side only.
def test_w3_what_a_borrower_sets_on_its_connection_object_never_reaches_the_next(database_url, monkeypatch):
    own_pool(monkeypatch, "client-side", size=1)  # one connection, so the next caller gets the same one
    with connect() as conn:
        conn.read_only = True
        conn.isolation_level = psycopg.IsolationLevel.SERIALIZABLE
        conn.row_factory = tuple_row
    with connect() as conn:
        assert (conn.read_only, conn.isolation_level, conn.row_factory) == (None, None, dict_row)
        with conn.transaction():
            conn.execute("CREATE TEMP TABLE written_by_the_next_borrower (x int)")


# --- Attacked and held ---

def test_a_pool_timeout_at_any_borrow_of_a_worker_run_is_a_crash_at_that_step(db, client, crm, make_proposal,
                                                                               monkeypatch):
    """ADR 0003: a PoolTimeout acts as a crash at that step. For each borrow of an update's run in turn (the claim,
    step 4's reservation, step 6's intent, step 8's outcome, the release), the borrow times out; then the lease ends,
    the reaper and the reconciler run, and the worker runs again. Every time: one write, `written`, a whole audit
    chain. An update on a CRM with no conditional write, so a second send would land."""
    real = dbmod.pool

    def times_out_at(n: int, where: list):
        """A stand-in for db.pool(): its n-th borrow raises PoolTimeout, noting who asked; the others borrow."""
        borrows = [0]

        class TimesOut:
            def connection(self):
                borrows[0] += 1
                if borrows[0] == n:
                    where.append(sys._getframe(2).f_code.co_name)
                    raise PoolTimeout("couldn't get a connection after 5.00 sec")
                return real().connection()

        return TimesOut

    # Who asks for each borrow, in order: run_once (the claim), _try_reserve (step 4), steps_5_to_8 (step 6, step 8),
    # release.
    for n, step in enumerate(["run_once", "_try_reserve", "steps_5_to_8", "steps_5_to_8", "release"], start=1):
        db.execute("TRUNCATE audit_log, attempts, approvals, budget_reservations, actions")
        crm.applied.clear()
        crm.person_edits("deal-1", {"close_date": "2027-01-31"})  # version moves on; read it as the agent would
        action_id = approved(client, make_proposal, db, read_version=crm.read("deal-1").version)
        where = []
        monkeypatch.setattr(dbmod, "pool", times_out_at(n, where))
        with suppress(PoolTimeout):
            worker.run_once(crm=crm)
        monkeypatch.setattr(dbmod, "pool", real)
        assert where == [step]

        lease_runs_out(db, action_id)
        reaper.run_once()
        backdate_attempts(db, action_id)
        reconciler_run()
        make_due(db)
        drain(crm)
        assert len(crm.applied) == 1, (step, n)
        assert action(db, action_id)["state"] == "written", (step, n)
        assert_audit_chain(db, action_id)


def test_not_sent_is_decided_before_the_write_and_keeps_the_approved_deadline(db, client, crm, make_proposal,
                                                                             monkeypatch):
    """Past the send window the attempt ends `retryable` and the action keeps the deadline it had; within it, a write
    that is slow on the wire is never taken for one that was not sent."""
    action_id = approved(client, make_proposal, db)
    deadline = db.execute("UPDATE actions SET deadline_at = now() + interval '3 hours' WHERE id = %s"
                          " RETURNING deadline_at", (action_id,)).fetchone()["deadline_at"]
    window = worker.SEND_WINDOW
    monkeypatch.setattr(worker, "SEND_WINDOW", 0.0)
    worker.run_once(crm=crm)
    row = action(db, action_id)
    assert (row["state"], row["deadline_at"], row["claim_count"]) == ("approved", deadline, 1)

    monkeypatch.setattr(worker, "SEND_WINDOW", window)
    make_due(db)
    late = [0.0]
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + late[0]))
    write = crm.write

    def slow_on_the_wire(*args, **kwargs):
        late[0] = 3600.0  # an hour passes once the request has left
        return write(*args, **kwargs)

    monkeypatch.setattr(crm, "write", slow_on_the_wire)
    worker.run_once(crm=crm)
    assert action(db, action_id)["state"] == "written"
    assert [(a["outcome"]) for a in attempts(db, action_id)] == ["retryable", "ok"]
    assert len(crm.applied) == 1


def test_a_connection_killed_while_borrowed_is_replaced_not_lent_again(database_url, monkeypatch):
    own_pool(monkeypatch, "killed-while-borrowed", size=1)
    with pytest.raises(psycopg.OperationalError), connect() as conn, conn.transaction():
        pid = backend(conn)
        with psycopg.connect(database_url, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
        conn.execute("SELECT 1")
    with connect() as conn:
        assert backend(conn) != pid


def test_nested_borrows_that_fill_the_pool_fail_after_the_wait_and_the_pool_recovers(database_url, monkeypatch):
    """ADR 0003's known stall: every connection held by a caller that waits for its second. Bounded: each gets
    PoolTimeout after AIRLOCK_POOL_WAIT and lets go, and the pool lends again."""
    own_pool(monkeypatch, "nested", size=2, wait=1.0)
    barrier, done, results = threading.Barrier(2), threading.Barrier(2), []

    def nested():
        started = time.monotonic()
        with connect():
            barrier.wait()
            try:
                with connect():
                    results.append("both")
            except PoolTimeout:
                results.append(round(time.monotonic() - started))
            # Hold the outer connection until both inner waits have ended: a thread that let go first would hand its
            # connection to the other's inner wait, and that wait would then succeed by luck of timing.
            done.wait(5)

    threads = [threading.Thread(target=nested) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(results, key=str) == [1, 1]
    with connect() as a, connect() as b:
        assert backend(a) != backend(b)


def test_a_forked_child_that_exits_normally_leaves_its_parents_sessions_alive(database_url):
    """ADR 0003's fork test exits its child with os._exit, as multiprocessing does. A gunicorn worker exits through the
    interpreter's shutdown, which runs atexit and collects the parent's pool the child inherited. psycopg finishes a
    libpq connection only in the process that made it, so the parent's sessions live on."""
    script = textwrap.dedent("""
        import gc, os, sys, time
        import airlock.db as db
        from contextlib import ExitStack
        with ExitStack() as stack:
            conns = [stack.enter_context(db.connect()) for _ in range(3)]
            mine = {c.execute("SELECT pg_backend_pid() AS p").fetchone()["p"] for c in conns}
        while db.pool().get_stats()["pool_available"] < 3:  # all three back from their reset
            time.sleep(0.01)
        child = os.fork()
        if child == 0:
            with db.connect() as conn:
                conn.execute("SELECT 1")
            db._inherited.clear()
            gc.collect()
            sys.exit(0)
        os.waitpid(child, 0)
        with ExitStack() as stack:
            conns = [stack.enter_context(db.connect()) for _ in range(3)]
            print(sorted(mine) == sorted(c.execute("SELECT pg_backend_pid() AS p").fetchone()["p"] for c in conns))
    """)
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env = {**os.environ, "DATABASE_URL": database_url, "PYTHONPATH": repo}
    done = subprocess.run([sys.executable, "-W", "ignore", "-c", script], env=env, capture_output=True, text=True,
                          timeout=60, check=False)
    assert done.stdout.strip() == "True", done.stderr
