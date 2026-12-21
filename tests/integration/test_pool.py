"""The connection pool (ADR 0003): what a borrowed connection carries, and what happens when connections die."""

import multiprocessing
import os
import socket
import time
from contextlib import ExitStack

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from airlock.db import connect, pool


def backend(conn) -> int:
    return conn.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]


def test_what_one_caller_leaves_on_a_connection_never_reaches_the_next(database_url, monkeypatch):
    """A session advisory lock, a SET and a temp table left on a pooled connection are gone when it is lent again.
    Without the reset the lock would be held for as long as the pool keeps the connection, and by whoever borrows it
    next. Settings given when the connection was made (the URL's options) are kept."""
    monkeypatch.setenv("AIRLOCK_POOL_SIZE", "1")  # one connection, so the next caller gets the same one
    monkeypatch.setenv("DATABASE_URL", make_conninfo(database_url, options="-c statement_timeout=61s"))  # its own pool
    with connect() as conn:
        pid = backend(conn)
        conn.execute("SELECT pg_advisory_lock(7303)")
        conn.execute("SET lock_timeout = '1s'")
        conn.execute("SET statement_timeout = '5min'")
        conn.execute("CREATE TEMP TABLE leftover (x int)")

    with connect() as conn:
        assert backend(conn) == pid
        assert conn.execute("SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory'"
                            " AND pid = pg_backend_pid()").fetchone()["n"] == 0
        assert conn.execute("SHOW lock_timeout").fetchone()["lock_timeout"] == "0"
        assert conn.execute("SHOW statement_timeout").fetchone()["statement_timeout"] == "61s"
        assert conn.execute("SELECT to_regclass('pg_temp.leftover') AS t").fetchone()["t"] is None


def test_what_one_caller_sets_on_the_connection_object_is_put_back_not_passed_on(database_url, monkeypatch):
    """The client-side half of the reset (W3): autocommit off, deferrable and prepared statements on, and the next
    borrower gets the connection as the pool made it. The same connection, not a replacement: before the reset put
    autocommit back, DISCARD ALL failed inside the transaction psycopg opened, and the pool closed it."""
    monkeypatch.setenv("AIRLOCK_POOL_SIZE", "1")
    monkeypatch.setenv("DATABASE_URL", make_conninfo(database_url, application_name="client-side-reset"))
    with connect() as conn:
        pid = backend(conn)
        conn.autocommit = False
        conn.deferrable = True
        conn.prepare_threshold = 0

    with connect() as conn:
        assert backend(conn) == pid
        assert (conn.autocommit, conn.deferrable, conn.prepare_threshold) == (True, None, None)


def test_every_pooled_connection_has_tcp_keepalives(database_url):
    """So a peer that went away is found in about a minute, not the OS's two hours (ADR 0003). tcp_user_timeout only
    where the platform has it (Linux)."""
    with connect() as conn:
        sock = socket.socket(fileno=os.dup(conn.pgconn.socket))
    with sock:
        idle = getattr(socket, "TCP_KEEPIDLE", None) or socket.TCP_KEEPALIVE  # macOS names it TCP_KEEPALIVE
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        assert [sock.getsockopt(socket.IPPROTO_TCP, opt) for opt in (idle, socket.TCP_KEEPINTVL, socket.TCP_KEEPCNT)] \
            == [30, 10, 3]
        if hasattr(socket, "TCP_USER_TIMEOUT"):
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT) == 60_000


def test_connections_that_died_while_idle_are_replaced_not_handed_out(database_url, monkeypatch):
    """A database restart as the pool sees it: every idle connection is dead. The next caller gets a live one at once,
    not an error, and not a wait past AIRLOCK_POOL_WAIT while the pool backs off on each dead one in turn."""
    monkeypatch.setenv("DATABASE_URL", make_conninfo(database_url, application_name="pool-restart"))  # its own pool
    with ExitStack() as stack:
        dead = {backend(stack.enter_context(connect())) for _ in range(8)}
    while pool().get_stats()["pool_available"] < 8:  # back from their reset
        time.sleep(0.01)
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid = ANY(%s)", (list(dead),))
        while admin.execute("SELECT 1 FROM pg_stat_activity WHERE pid = ANY(%s)", (list(dead),)).fetchone():
            time.sleep(0.01)

    started = time.monotonic()
    with connect() as conn:
        assert backend(conn) not in dead
    assert time.monotonic() - started < 1.0


def _child_backend(out) -> None:
    with connect() as conn:
        out.put(backend(conn))


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")  # the case under test
def test_a_forked_child_never_uses_its_parents_connections(database_url):
    """A process forked after its parent opened the pool makes its own pool: the parent's connections are sockets it
    shares with the parent, and using one would interleave two processes' queries on one session."""
    with connect() as conn:
        mine = {r["pid"] for r in conn.execute("SELECT pid FROM pg_stat_activity WHERE datname = current_database()")}
    fork = multiprocessing.get_context("fork")
    out = fork.Queue()
    child = fork.Process(target=_child_backend, args=(out,))
    child.start()
    theirs = out.get(timeout=10)
    child.join(10)

    assert theirs not in mine
    with connect() as conn:  # and the parent's pool still works once the child has gone
        assert backend(conn) in mine
