"""Shared fixtures. Documented in docs/INTERFACES.md; the Adversary's tests use them too."""

import os
import secrets
import time
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from airlock.api import HOST_KEY_HEADER, app
from airlock.crm import ADAPTERS, FakeCrm
from airlock.db import DEFAULT_URL, connect
from airlock.migrate import migrate

# The server the throwaway test databases are created on.
ADMIN_URL = os.environ.get("AIRLOCK_TEST_ADMIN_URL", DEFAULT_URL)
TABLES = "audit_log, attempts, approvals, budget_reservations, budget_ledger, actions"
HOST_KEY = secrets.token_urlsafe(32)  # made up per run, never committed: 43 characters (the page needs 32, ADR 0004)


@pytest.fixture(scope="session")
def database_url():
    """A fresh, migrated database for this pytest run only, so two runs at once never share rows."""
    name = f"airlock_test_{os.getpid()}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {name}")
    url = make_conninfo(ADMIN_URL, dbname=name)
    migrate(url)

    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    # Some tests hold 20 connections at once in this one process (20 racing workers, and the `db` fixture's).
    os.environ.setdefault("AIRLOCK_POOL_SIZE", "25")
    yield url
    if previous is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = previous
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.fixture
def db(database_url):
    """Empty tables, except that tenant-a (make_proposal's default) and tenant-b have a budget for their fake CRM, as
    an operator would set one up: 1000 calls an hour. A tenant with no ledger row can propose nothing and is never
    served (the budget fails closed), so a test with any other tenant gives it one. And a connection for setup and
    assertions."""
    with connect() as conn:
        conn.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
        conn.execute("INSERT INTO budget_ledger (tenant_id, crm, window_start, window_seconds, call_limit)"
                     " VALUES ('tenant-a', 'fake', now(), 3600, 1000), ('tenant-b', 'fake', now(), 3600, 1000)")
        yield conn


@pytest.fixture
def wait_until_blocked(database_url):
    """wait_until_blocked() returns once another connection to the test database waits for a lock, with the start
    of that connection's transaction (its now()). For a test that holds a row lock while the code under test waits."""
    def wait():
        with connect() as watcher:  # its own connection: pg_stat_activity is a snapshot per transaction
            for _ in range(500):
                row = watcher.execute("SELECT xact_start FROM pg_stat_activity"
                                      " WHERE datname = current_database() AND wait_event_type = 'Lock'").fetchone()
                if row:
                    return row["xact_start"]
                time.sleep(0.01)
        pytest.fail("nothing waited for a lock within 5 s")
    return wait


@pytest.fixture
def client(db, monkeypatch):
    """The host application: it holds the host key, so it may also approve, reject and undo. An agent
    holds no host key; for one, use TestClient(app)."""
    monkeypatch.setenv("AIRLOCK_HOST_KEY", HOST_KEY)
    return TestClient(app, headers={HOST_KEY_HEADER: HOST_KEY})


@pytest.fixture
def crm(monkeypatch):
    """tenant-a's FakeCrm (make_proposal's default tenant), registered as ADAPTERS[("tenant-a", "fake")] so
    the worker and reconciler find it without being told. Another tenant needs its own FakeCrm."""
    fake = FakeCrm(records={
        "deal-1": {"close_date": "2027-01-31", "amount": "50000.00"},
        "deal-2": {"close_date": "2027-03-15", "amount": "12000.00"},
    })
    monkeypatch.setitem(ADAPTERS, ("tenant-a", fake.name), fake)
    return fake


@pytest.fixture
def make_proposal():
    """make_proposal(**overrides) -> a valid POST /actions body with a fresh idempotency key."""
    def make(**overrides) -> dict:
        body = {
            "tenant_id": "tenant-a",
            "idempotency_key": f"key-{uuid.uuid4()}",
            "kind": "create_note",
            "schema_version": 1,
            "record_id": "deal-1",
            "payload": {"body": "Customer asked to move the call to Thursday."},
            "evidence": {"source": "email:msg-1", "quote": "Can we do Thursday instead?"},
            "mode": "live",
        }
        body.update(overrides)
        return body
    return make
