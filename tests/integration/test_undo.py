"""Undo as an action (design: undo is keyed by the system, allowed only when the parent is `written`)."""

from airlock import reconciler, worker

NEW = "2027-02-15"
REP = {"user_id": "rep-7", "role": "rep"}
A = {"tenant_id": "tenant-a"}  # every host call names its tenant (T2)
ASKER = {"user_id": "rep-7"}  # who asks for the undo (T6)


def written_update(client, crm, make_proposal) -> str:
    body = make_proposal(kind="update_close_date", payload={"close_date": NEW}, read_version=1)
    action_id = client.post("/actions", json=body).json()["id"]
    client.get("/approvals/pending", params=A)
    client.post(f"/actions/{action_id}/approve", params=A, json=REP)
    worker.run_once(crm=crm)
    return action_id


def audit(db, action_id) -> list[dict]:
    return db.execute("SELECT * FROM audit_log WHERE action_id = %s ORDER BY id", (action_id,)).fetchall()


def test_undo_needs_the_parents_approval_then_undoes_the_parent_in_the_same_transaction(db, client, crm, make_proposal):
    parent = written_update(client, crm, make_proposal)

    resp = client.post(f"/actions/{parent}/undo", params=A, json=ASKER)

    assert resp.status_code == 201
    undo = resp.json()
    assert (undo["kind"], undo["key_source"], undo["idempotency_key"], undo["parent_action_id"]) == (
        "undo", "system", f"undo:{parent}", parent)
    # It writes the parent's before_value, guarded by the version the parent's write produced.
    assert (undo["payload"], undo["read_version"], undo["risk_tier"], undo["state"]) == (
        {"close_date": "2027-01-31"}, 2, "medium", "pending_approval")
    [item] = client.get("/approvals/pending", params=A).json()
    assert (item["diff"], item["before_version"]) == ({"close_date": {"before": NEW, "after": "2027-01-31"}}, 2)
    # The parent's queue read, re-read and write; the undo's diff needed no read.
    assert crm.calls == [("read", "deal-1"), ("read", "deal-1"), ("write", "deal-1")]

    client.post(f"/actions/{undo['id']}/approve", params=A, json=REP)
    worker.run_once(crm=crm)

    assert crm.read("deal-1").fields["close_date"] == "2027-01-31"
    undo_done, parent_done = audit(db, undo["id"])[-1], audit(db, parent)[-1]
    assert (undo_done["event"], undo_done["to_state"]) == ("ok", "written")
    assert (parent_done["event"], parent_done["from_state"], parent_done["to_state"], parent_done["detail"]) == (
        "undone", "written", "undone", {"undo_action_id": undo["id"]})
    assert parent_done["at"] == undo_done["at"]  # now() is the transaction's start: one transaction


def test_undo_is_refused_unless_the_parent_is_a_written_update(db, client, crm, make_proposal):
    pending = client.post("/actions", json=make_proposal(
        kind="update_close_date", payload={"close_date": NEW}, read_version=1)).json()["id"]
    resp = client.post(f"/actions/{pending}/undo", params=A, json=ASKER)
    assert (resp.status_code, resp.json()["detail"]) == (409, {"reason": "not_written"})

    note = client.post("/actions", json=make_proposal(record_id="deal-2")).json()["id"]
    worker.run_once(crm=crm)
    resp = client.post(f"/actions/{note}/undo", params=A, json=ASKER)
    assert (resp.status_code, resp.json()["detail"]) == (409, {"reason": "not_undoable"})  # a create

    assert client.post("/actions/00000000-0000-0000-0000-000000000000/undo", params=A, json=ASKER).status_code == 404
    assert db.execute("SELECT count(*) AS n FROM actions WHERE kind = 'undo'").fetchone()["n"] == 0


def test_an_undo_is_approved_only_after_the_queue_showed_it(db, client, crm, make_proposal):
    """T3 for an undo: its before values are known when it is made, with no CRM read, but approving it still
    waits until the queue has shown the diff."""
    parent = written_update(client, crm, make_proposal)
    undo = client.post(f"/actions/{parent}/undo", params=A, json=ASKER).json()

    early = client.post(f"/actions/{undo['id']}/approve", params=A, json=REP)
    assert (early.status_code, early.json()["detail"]) == (409, {"reason": "diff_not_shown"})

    client.get("/approvals/pending", params=A)
    assert client.post(f"/actions/{undo['id']}/approve", params=A, json=REP).status_code == 200


def test_a_new_undo_after_a_dead_one_gets_the_next_key_and_a_live_one_is_returned(db, client, crm, make_proposal):
    """T5: after an undo that ended without writing, the next request makes a new one; while that one is live,
    asking again returns it."""
    parent = written_update(client, crm, make_proposal)
    first = client.post(f"/actions/{parent}/undo", params=A, json=ASKER).json()
    client.post(f"/actions/{first['id']}/reject", params=A, json=REP)

    second = client.post(f"/actions/{parent}/undo", params=A, json=ASKER)
    again = client.post(f"/actions/{parent}/undo", params=A, json=ASKER)

    assert (second.status_code, second.json()["idempotency_key"]) == (201, f"undo:{parent}:2")
    assert (again.status_code, again.json()["id"]) == (200, second.json()["id"])


def test_no_new_undo_after_one_that_may_have_written(db, client, crm, make_proposal):
    """An undo whose answer was lost, and whose field a rep edited before the reconciler looked, ends `stale` with its
    attempt's outcome unknown: it may have written. A second undo would write again over the rep's value."""
    parent = written_update(client, crm, make_proposal)
    first = client.post(f"/actions/{parent}/undo", params=A, json=ASKER).json()
    client.get("/approvals/pending", params=A)
    client.post(f"/actions/{first['id']}/approve", params=A, json=REP)
    crm.drop_answer = True  # the undo lands (Jan); its answer is lost
    worker.run_once(crm=crm)
    crm.drop_answer = False
    crm.person_edits("deal-1", {"close_date": NEW})  # a rep puts Feb back
    db.execute("UPDATE attempts SET started_at = started_at - interval '1 hour'")  # past the settle wait
    assert reconciler.run_once() == {first["id"]: "stale"}

    resp = client.post(f"/actions/{parent}/undo", params=A, json=ASKER)

    assert (resp.status_code, resp.json().get("detail")) == (409, {"reason": "undo_outcome_unknown"})
    assert db.execute("SELECT count(*) AS n FROM actions WHERE kind = 'undo'").fetchone()["n"] == 1


def test_an_undo_after_an_edit_to_another_field_expects_the_version_it_accepted(db, client, crm, make_proposal):
    """T4: the attempt keeps the version step 5 accepted, which is what the write, step 8 and the reconciler
    compare with; read_version stays the version the parent's write produced."""
    parent = written_update(client, crm, make_proposal)
    crm.person_edits("deal-1", {"amount": "75000.00"})  # v3
    undo = client.post(f"/actions/{parent}/undo", params=A, json=ASKER).json()
    client.get("/approvals/pending", params=A)
    client.post(f"/actions/{undo['id']}/approve", params=A, json=REP)

    worker.run_once(crm=crm)

    [attempt] = db.execute("SELECT * FROM attempts WHERE action_id = %s", (undo["id"],)).fetchall()
    assert (undo["read_version"], attempt["expected_version"], attempt["crm_version_after"]) == (2, 3, 4)


def test_a_write_with_no_answer_on_record_about_the_gap_is_not_undone(db, client, crm, make_proposal):
    """edit_in_gap is NULL on a write recorded by slice 4's processes after 0005 ran (its backfill covered only the
    rows already there): an edit in the gap is not ruled out, so a person picks the value (S2, T1)."""
    parent = written_update(client, crm, make_proposal)
    db.execute("UPDATE attempts SET edit_in_gap = NULL WHERE action_id = %s", (parent,))

    resp = client.post(f"/actions/{parent}/undo", params=A, json=ASKER)

    assert (resp.status_code, resp.json()["detail"]) == (409, {"reason": "overwrote_edit"})
