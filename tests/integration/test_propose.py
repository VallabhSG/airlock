from concurrent.futures import ThreadPoolExecutor

import pytest

from airlock.actions import Proposal, propose


def audit_trail(db, action_id) -> list[tuple]:
    rows = db.execute(
        "SELECT event, from_state, to_state FROM audit_log WHERE action_id = %s ORDER BY id", (action_id,)
    ).fetchall()
    return [(r["event"], r["from_state"], r["to_state"]) for r in rows]


def test_note_is_approved_in_one_step_and_audited(db, client, make_proposal):
    r = client.post("/actions", json=make_proposal())
    assert r.status_code == 201
    action = r.json()
    assert (action["state"], action["risk_tier"], action["crm"], action["key_source"]) == (
        "approved", "low", "fake", "agent")
    assert audit_trail(db, action["id"]) == [("proposed", None, "approved")]  # never stored as "proposed"


def test_deadline_comes_from_the_database_clock(db, client, make_proposal):
    action_id = client.post("/actions", json=make_proposal()).json()["id"]
    row = db.execute("SELECT deadline_at - created_at AS wait FROM actions WHERE id = %s", (action_id,)).fetchone()
    assert row["wait"].total_seconds() == 24 * 3600


@pytest.mark.parametrize("kind, payload, tier", [
    ("update_close_date", {"close_date": "2027-02-15"}, "medium"),
    ("update_amount", {"amount": "62500.00"}, "high"),
])
def test_updates_wait_for_approval(client, make_proposal, kind, payload, tier):
    action = client.post("/actions", json=make_proposal(kind=kind, payload=payload, read_version=1)).json()
    assert (action["state"], action["risk_tier"]) == ("pending_approval", tier)
    assert action["deadline_at"]


def test_dry_run_is_simulated(client, make_proposal):
    action = client.post("/actions", json=make_proposal(mode="dry_run")).json()
    assert (action["state"], action["deadline_at"]) == ("simulated", None)


@pytest.mark.parametrize("overrides, reason", [
    ({"kind": "delete_deal"}, "unknown_kind"),
    ({"schema_version": 2}, "unknown_kind"),
    ({"payload": {"body": ""}}, "invalid_payload"),
    ({"payload": {"body": "x", "extra": 1}}, "invalid_payload"),
    ({"kind": "update_amount", "payload": {"amount": 1.005}, "read_version": 1}, "invalid_payload"),
    ({"kind": "update_close_date", "payload": {"close_date": "2027-02-15"}}, "missing_read_version"),
    ({"read_version": 3}, "unexpected_read_version"),
])
def test_invalid_proposal_is_422_and_never_stored(db, client, make_proposal, overrides, reason):
    r = client.post("/actions", json=make_proposal(**overrides))
    assert (r.status_code, r.json()["detail"]) == (422, {"reason": reason})
    assert db.execute("SELECT count(*) AS n FROM actions").fetchone()["n"] == 0


def test_refused_proposal_is_audited_without_its_payload(db, client, make_proposal):
    """No action row, but an audit row with the kind and the reason. Never the payload, nor an unknown
    kind, which is agent text."""
    client.post("/actions", json=make_proposal(kind="update_close_date", payload={"close_date": "not a date"},
                                               read_version=1))
    client.post("/actions", json=make_proposal(kind="drop_table_deals"))
    rows = db.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
    assert [(r["tenant_id"], r["action_id"], r["event"], r["detail"]) for r in rows] == [
        ("tenant-a", None, "refused", {"reason": "invalid_payload", "kind": "update_close_date"}),
        ("tenant-a", None, "refused", {"reason": "unknown_kind"}),
    ]


def test_malformed_envelope_is_422(client, make_proposal):
    body = make_proposal()
    del body["idempotency_key"]
    assert client.post("/actions", json=body).status_code == 422


def test_repeat_returns_existing_row(db, client, make_proposal):
    body = make_proposal()
    first = client.post("/actions", json=body)
    second = client.post("/actions", json={**body, "evidence": {"source": "email:2", "quote": "again"}})
    assert (first.status_code, second.status_code) == (201, 200)  # evidence is not part of the hash
    assert first.json()["id"] == second.json()["id"]
    assert db.execute("SELECT count(*) AS n FROM audit_log").fetchone()["n"] == 1


@pytest.mark.parametrize("change", [
    {"payload": {"body": "a different note"}},
    {"record_id": "deal-2"},
    {"mode": "dry_run"},
])
def test_same_key_different_body_is_409(db, client, make_proposal, change):
    body = make_proposal()
    first = client.post("/actions", json=body).json()
    r = client.post("/actions", json={**body, **change})
    assert r.status_code == 409
    assert r.json()["detail"] == {"reason": "key_reused_with_different_body", "existing_id": first["id"]}
    assert db.execute("SELECT count(*) AS n FROM actions").fetchone()["n"] == 1


def test_same_key_in_another_tenant_is_a_new_action(client, make_proposal):
    body = make_proposal()
    a = client.post("/actions", json=body).json()["id"]
    b = client.post("/actions", json={**body, "tenant_id": "tenant-b"}).json()["id"]
    assert a != b


def test_concurrent_duplicates_make_one_action(db, make_proposal):
    proposal = Proposal(**make_proposal())
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda _: propose(proposal), range(10)))
    assert len({row["id"] for row, _ in results}) == 1
    assert sum(created for _, created in results) == 1
    assert db.execute("SELECT count(*) AS n FROM actions").fetchone()["n"] == 1


def test_get_action(client, make_proposal):
    action = client.post("/actions", json=make_proposal()).json()
    got = client.get(f"/actions/{action['id']}", params={"tenant_id": action["tenant_id"]}).json()
    assert (got["id"], got["state"], got["attempts"]) == (action["id"], "approved", [])


def test_get_missing_or_another_tenants_action_is_404(client, make_proposal):
    action = client.post("/actions", json=make_proposal()).json()
    assert client.get(f"/actions/{action['id']}", params={"tenant_id": "someone-else"}).status_code == 404
    assert client.get(f"/actions/{action['id']}").status_code == 422  # the tenant is required
    missing = "/actions/00000000-0000-0000-0000-000000000000"
    assert client.get(missing, params={"tenant_id": action["tenant_id"]}).status_code == 404
