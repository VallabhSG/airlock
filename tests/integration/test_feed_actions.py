"""scripts/feed_actions.py, run in-process with its HTTP calls sent to the test client."""

import sys
import time
from contextlib import ExitStack

from airlock.crm import ADAPTERS, FakeCrm
from scripts import feed_actions


def configured_adapters() -> dict:
    """What AIRLOCK_ADAPTERS points at in the test below: an adapter for a tenant the demo did not create."""
    return {("tenant-z", "fake"): FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}})}


def through(client):
    """feed_actions.call, sent to the test client (the API, with the host key) instead of over HTTP."""
    def call(url, path, body=None, headers=None, method=None):
        r = client.request(method or ("GET" if body is None else "POST"), path, json=body, headers=headers)
        return r.status_code, r.json()
    return call


def test_pipeline_serves_only_its_own_crms(db, client, make_proposal, monkeypatch):
    """--pipeline's API runs its startup, which loads what AIRLOCK_ADAPTERS names. The run must still claim nothing
    of a tenant it did not create."""
    db.execute("INSERT INTO budget_ledger (tenant_id, crm, window_start, window_seconds, call_limit)"
               " VALUES ('tenant-z', 'fake', now(), 3600, 1000)")  # a budget: only the missing adapter stops it
    elsewhere = client.post("/actions", json=make_proposal(tenant_id="tenant-z")).json()["id"]  # an approved note
    monkeypatch.setenv("AIRLOCK_ADAPTERS", f"{__name__}:configured_adapters")
    monkeypatch.setattr(feed_actions, "call", through(client))
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["feed_actions", "--pipeline", "--count", "12", "--seed", "1", "--budget", "1000"])
    saved = dict(ADAPTERS)
    try:
        with ExitStack() as api:
            def serve_api() -> str:
                # The test client is the API. Entering it runs the app's startup, as uvicorn does.
                api.enter_context(client)
                return ""

            monkeypatch.setattr(feed_actions, "serve_api", serve_api)
            feed_actions.main()
    finally:
        ADAPTERS.clear()
        ADAPTERS.update(saved)

    row = db.execute("SELECT state, claim_count FROM actions WHERE id = %s", (elsewhere,)).fetchone()
    assert (row["state"], row["claim_count"]) == ("approved", 0)


def test_pipeline_touches_only_the_actions_it_created(db, client, make_proposal, monkeypatch):
    pending = client.post("/actions", json=make_proposal(
        kind="update_close_date", payload={"close_date": "2027-02-15"}, read_version=1)).json()["id"]
    waiting = client.post("/actions", json=make_proposal(record_id="deal-2")).json()["id"]  # an approved note

    monkeypatch.setattr(feed_actions, "call", through(client))
    monkeypatch.setattr(feed_actions, "serve_api", lambda: "")  # the test client is the API
    # Shorter waits: what is left after the settle wait stays unknown, but the 429's 1 s pause on the last tenant
    # still ends, as it does in a real run.
    real_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda seconds: real_sleep(min(seconds, 1.1)))
    monkeypatch.setattr(sys, "argv", ["feed_actions", "--pipeline", "--count", "12", "--seed", "1", "--budget", "1000"])
    saved = dict(ADAPTERS)
    try:
        feed_actions.main()
    finally:
        ADAPTERS.clear()
        ADAPTERS.update(saved)

    states = {str(r["id"]): r["state"] for r in db.execute("SELECT id, state FROM actions")}
    assert (states[pending], states[waiting]) == ("pending_approval", "approved")
    # The run's own actions went through: written, one rejected, and one update undone by its written undo.
    assert {"written", "rejected", "undone"} <= set(states.values())
    # Two tenants, each approver shown its own queue before every approval (T2, T3).
    assert len({r["tenant_id"] for r in db.execute("SELECT tenant_id FROM actions WHERE id <> ALL(%s::uuid[])",
                                                    ([pending, waiting],))}) == 2
    assert db.execute("SELECT count(*) AS n FROM approvals WHERE decision = 'approved' AND shown_at IS NULL"
                      ).fetchone()["n"] == 0


def test_standalone_gives_the_tenants_it_makes_a_budget_before_proposing(db, client, monkeypatch):
    """Without --pipeline the script only proposes, to a running API. Its own tenants are new, so as the operator it
    first gives each a budget through PUT /budget, with the host key: no proposal is refused for want of one."""
    monkeypatch.setattr(feed_actions, "call", through(client))
    monkeypatch.setattr(sys, "argv", ["feed_actions", "--count", "8", "--seed", "1"])

    feed_actions.main()

    set_for = {r["tenant_id"] for r in db.execute("SELECT tenant_id FROM audit_log WHERE event = 'budget_set'")}
    proposed_for = {r["tenant_id"] for r in db.execute("SELECT tenant_id FROM actions")}
    assert len(set_for) == 2 and proposed_for <= set_for
    assert db.execute("SELECT count(*) AS n FROM audit_log WHERE detail->>'reason' = 'no_budget'").fetchone()["n"] == 0


def test_standalone_uses_the_tenants_it_is_given_as_they_are(db, client, monkeypatch):
    """--tenants names tenants an operator has already given a budget (the fixture gives tenant-a one): proposed for
    as named, and their budget is left alone."""
    monkeypatch.setattr(feed_actions, "call", through(client))
    monkeypatch.setattr(sys, "argv", ["feed_actions", "--count", "8", "--seed", "1", "--tenants", "tenant-a"])

    feed_actions.main()

    assert {r["tenant_id"] for r in db.execute("SELECT tenant_id FROM actions")} == {"tenant-a"}
    assert db.execute("SELECT count(*) AS n FROM audit_log WHERE event = 'budget_set'").fetchone()["n"] == 0
