"""The pipeline (steps 4 to 9, undo, the queue, the budget) with the HubSpot adapter, offline: the adapter talks to
tests/hubspot_fake.py through httpx's MockTransport. Versions are timestamps here, so these pin ADR 0002's replacement
for the "+1" rule: the adapter's changed_by_others(), stored as attempts.edit_in_gap and read by the undo guard."""

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from airlock import reconciler, worker
from airlock.crm import ADAPTERS
from airlock.hubspot import token
from tests.hubspot_fake import DEAL, NEW_DATE, REP_DATE, FakeHubSpot, noon
from tests.hubspot_fake import no_network  # noqa: F401  (autouse: offline)

TENANT = {"tenant_id": "tenant-h"}
REP = {"user_id": "rep-1", "role": "rep"}
SHOWN = [("GET", "/crm/objects/2026-09/deals/123")]  # the approval queue's read of the before (T3)
DEAL_PATH = "/crm/objects/2026-09/deals/123"


@pytest.fixture
def hub(db, monkeypatch) -> FakeHubSpot:
    """tenant-h's HubSpot account, registered as its adapter, with a day's budget."""
    fake = FakeHubSpot()
    monkeypatch.setitem(ADAPTERS, ("tenant-h", "hubspot"), fake.adapter())
    db.execute("INSERT INTO budget_ledger (tenant_id, crm, window_start, window_seconds, call_limit)"
               " VALUES ('tenant-h', 'hubspot', now(), 86400, 1000)")
    return fake


def propose(client, fake, kind="update_close_date", **payload) -> dict:
    body = {**TENANT, "crm": "hubspot", "idempotency_key": f"key-{uuid.uuid4()}", "kind": kind, "schema_version": 1,
            "record_id": DEAL, "payload": payload or {"close_date": NEW_DATE},
            "evidence": {"source": "email:msg-1", "quote": "Can we push it to mid-February?"}}
    if kind != "create_note":
        body["read_version"] = fake.field_version("closedate")  # the close date's last change, as the agent read it
    resp = client.post("/actions", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def approved(client, fake) -> str:
    action_id = propose(client, fake)["id"]
    client.get("/approvals/pending", params=TENANT)
    assert client.post(f"/actions/{action_id}/approve", params=TENANT, json=REP).status_code == 200
    return action_id


def row(db, action_id) -> dict:
    return db.execute("SELECT * FROM actions WHERE id = %s", (action_id,)).fetchone()


def attempt(db, action_id) -> dict:
    [a] = db.execute("SELECT * FROM attempts WHERE action_id = %s", (action_id,)).fetchall()
    return a


def undo(client, action_id):
    return client.post(f"/actions/{action_id}/undo", params=TENANT, json={"user_id": "rep-1"})


def undo_approved(client, action_id) -> str:
    resp = undo(client, action_id)
    assert resp.status_code == 201, resp.text
    undo_id = resp.json()["id"]
    client.get("/approvals/pending", params=TENANT)
    assert client.post(f"/actions/{undo_id}/approve", params=TENANT, json=REP).status_code == 200
    return undo_id


def settle_now(db) -> dict:
    db.execute("UPDATE attempts SET started_at = started_at - interval '1 hour'")  # as if the settle wait had passed
    return reconciler.run_once()


def test_an_update_is_read_written_and_checked_for_an_edit_in_the_gap(db, client, hub):
    action_id = approved(client, hub)

    assert worker.run_once() == action_id  # through ADAPTERS, as in production

    r, a = row(db, action_id), attempt(db, action_id)
    assert (r["state"], r["overwrote_edit"], a["edit_in_gap"]) == ("written", False, False)
    assert a["crm_version_after"] == hub.version()  # the updatedAt our PATCH returned
    assert hub.calls() == SHOWN + [("GET", DEAL_PATH), ("PATCH", DEAL_PATH), ("GET", DEAL_PATH)]
    assert db.execute("SELECT used FROM budget_ledger WHERE tenant_id = 'tenant-h'").fetchone()["used"] == 4
    assert undo(client, action_id).status_code == 201  # ruled out, so undo is offered


def test_a_person_edit_to_the_field_in_the_gap_is_flagged_and_undo_is_refused(db, client, hub):
    """F5 and S2 with timestamps: the version after our write is not "read + 1" on HubSpot, so the property history
    is what shows the rep's edit came between step 5 and our write."""
    action_id = approved(client, hub)
    hub.person_edits_before_next_patch = {"closedate": noon(REP_DATE)}

    worker.run_once()

    r, a = row(db, action_id), attempt(db, action_id)
    assert (r["state"], r["overwrote_edit"], a["edit_in_gap"]) == ("written", True, True)
    last = db.execute("SELECT detail FROM audit_log WHERE action_id = %s ORDER BY id DESC LIMIT 1",
                      (action_id,)).fetchone()
    assert last["detail"] == {"attempt": 1, "status": None, "overwrote_edit": True}
    resp = undo(client, action_id)
    assert (resp.status_code, resp.json()["detail"]) == (409, {"reason": "overwrote_edit"})


def test_an_edit_to_another_field_in_the_gap_does_not_block_undo(db, client, hub):
    """Field-level, as the undo guard is (T4): the close date's before value is still right."""
    action_id = approved(client, hub)
    hub.person_edits_before_next_patch = {"amount": "65000.00"}

    worker.run_once()

    assert (row(db, action_id)["overwrote_edit"], attempt(db, action_id)["edit_in_gap"]) == (False, False)
    assert undo(client, action_id).status_code == 201


def test_a_failed_check_after_a_good_write_is_an_edit_that_cannot_be_ruled_out(db, client, hub, monkeypatch):
    action_id = approved(client, hub)
    adapter = ADAPTERS[("tenant-h", "hubspot")]
    real_write = adapter.write

    def write_then_trip(*args):
        answer = real_write(*args)
        hub.fail_next = (503, {"status": "error", "message": "unavailable"}, None)  # the history read fails
        return answer
    monkeypatch.setattr(adapter, "write", write_then_trip)

    worker.run_once()

    r, a = row(db, action_id), attempt(db, action_id)
    assert (r["state"], r["overwrote_edit"], a["edit_in_gap"]) == ("written", False, True)
    last = db.execute("SELECT detail FROM audit_log WHERE action_id = %s ORDER BY id DESC LIMIT 1",
                      (action_id,)).fetchone()
    assert last["detail"] == {"attempt": 1, "status": None, "unattributed_edit": True}
    assert undo(client, action_id).json()["detail"] == {"reason": "overwrote_edit"}


def test_a_lost_answer_is_settled_from_one_read_and_is_not_undoable(db, client, hub):
    """The read-back shows our value, but with no answer there is no timestamp to tell our entry from a person's who
    typed the same value (V1), so an edit is not ruled out: written, and a person picks any undo value (T1)."""
    action_id = approved(client, hub)
    hub.answer_after_apply = 502  # HubSpot applied the PATCH; the gateway lost the answer (F3)
    worker.run_once()
    assert row(db, action_id)["state"] == "unknown"
    hub.requests.clear()

    assert settle_now(db) == {action_id: "written"}

    assert hub.calls() == [("GET", DEAL_PATH)]  # one read-back, no second call
    r, a = row(db, action_id), attempt(db, action_id)
    assert (r["settled_by"], a["edit_in_gap"], a["crm_version_after"]) == ("reconcile", True, hub.field_version())
    assert undo(client, action_id).json()["detail"] == {"reason": "overwrote_edit"}


def test_an_edit_to_another_field_or_a_note_does_not_void_a_pending_update(db, client, hub):
    """V3 per field: the version a close-date update depends on is the close date's last change, so the amount
    changing and a note being logged while it waits for the rep leave it to be written."""
    action_id = approved(client, hub)
    hub.edit(DEAL, {"amount": "65000.00"})
    note = propose(client, hub, kind="create_note", body="Called the buyer.")["id"]
    db.execute("UPDATE actions SET next_run_at = now() - interval '1 minute' WHERE id = %s", (note,))

    assert worker.run_once() == note
    assert worker.run_once() == action_id

    assert (row(db, note)["state"], row(db, action_id)["state"]) == ("written", "written")
    assert attempt(db, action_id)["edit_in_gap"] is False


def test_a_record_id_that_is_not_a_deal_id_is_refused_at_propose(db, client, hub):
    """V2: 422, nothing stored, and an audit row with the reason."""
    for record_id in ("123#renewal", "../contacts/5", "0123"):
        resp = client.post("/actions", json={**TENANT, "crm": "hubspot", "idempotency_key": f"key-{record_id}",
                                             "kind": "create_note", "schema_version": 1, "record_id": record_id,
                                             "payload": {"body": "hi"}, "evidence": {"source": "s", "quote": "q"}})
        assert (resp.status_code, resp.json()["detail"]) == (422, {"reason": "invalid_record_id"})
    assert db.execute("SELECT count(*) AS n FROM actions").fetchone()["n"] == 0
    audits = db.execute("SELECT detail FROM audit_log WHERE event = 'refused'").fetchall()
    assert [a["detail"] for a in audits] == [{"reason": "invalid_record_id", "kind": "create_note"}] * 3
    assert hub.requests == []


def test_a_401_fails_the_write_and_pauses_the_tenant_until_an_operator_lifts_it(db, client, hub):
    """V8: a key HubSpot refuses is `auth`, never `unknown`: the tenant stops at once instead of paging per action."""
    action_id = approved(client, hub)
    hub.refuse_next_write = 401

    worker.run_once()

    assert row(db, action_id)["state"] == "failed"
    assert db.execute("SELECT paused_until = 'infinity' AS forever FROM budget_ledger"
                      " WHERE tenant_id = 'tenant-h'").fetchone()["forever"]
    assert db.execute("SELECT count(*) AS n FROM audit_log WHERE event = 'paused'").fetchone()["n"] == 1


def test_a_reconciled_write_with_an_edit_in_the_gap_is_unattributed_and_not_undoable(db, client, hub):
    """T1 with timestamps."""
    action_id = approved(client, hub)
    hub.person_edits_before_next_patch = {"closedate": noon(REP_DATE)}
    hub.answer_after_apply = 502
    worker.run_once()

    assert settle_now(db) == {action_id: "written"}

    assert (row(db, action_id)["overwrote_edit"], attempt(db, action_id)["edit_in_gap"]) == (False, True)
    last = db.execute("SELECT detail FROM audit_log WHERE action_id = %s ORDER BY id DESC LIMIT 1",
                      (action_id,)).fetchone()
    assert last["detail"] == {"attempt": 1, "unattributed_edit": True}
    assert undo(client, action_id).json()["detail"] == {"reason": "overwrote_edit"}


def test_an_untouched_deal_goes_back_to_the_queue(db, client, hub):
    """The reconciler's "untouched" check is equality, which a timestamp version keeps."""
    action_id = approved(client, hub)
    hub.refuse_next_write = 504  # never applied, but a 5xx on a write is unknown (F3)
    worker.run_once()
    assert settle_now(db) == {action_id: "approved"}


def test_a_note_whose_answer_was_lost_is_found_by_its_marker_after_the_settle_wait(db, client, hub):
    action_id = propose(client, hub, kind="create_note", body="Moved the call to Thursday.")["id"]
    hub.searchable = False  # the search index is behind
    hub.answer_after_apply = 502
    worker.run_once()
    assert row(db, action_id)["state"] == "unknown"
    hub.requests.clear()

    assert reconciler.run_once() == {}  # inside the settle wait (120 s on HubSpot): no search at all
    assert hub.requests == []
    hub.index_catches_up()  # within the settle delay
    assert settle_now(db) == {action_id: "written"}
    assert len(hub.notes) == 1


def test_s1_limit_a_note_the_index_shows_only_after_the_settle_wait_is_made_twice(db, client, hub):
    """Pinned limit (ADR 0002): a miss after the settle wait is the answer, so the settle delay must cover HubSpot's
    search lag. The live test measures that lag."""
    action_id = propose(client, hub, kind="create_note", body="Moved the call to Thursday.")["id"]
    hub.searchable = False
    hub.answer_after_apply = 502
    worker.run_once()

    assert settle_now(db) == {action_id: "approved"}  # marker not found, the deal still exists: not applied
    db.execute("UPDATE actions SET next_run_at = now()")
    hub.searchable = True
    worker.run_once()

    assert len(hub.notes) == 2


def test_a_daily_429_pauses_the_tenant_until_midnight_in_the_account_time_zone(db, client, hub):
    action_id = approved(client, hub)
    hub.fail_next = (429, {"status": "error", "message": "You have reached your daily limit.",
                           "errorType": "RATE_LIMIT", "policyName": "DAILY"}, None)

    worker.run_once()

    until = ADAPTERS[("tenant-h", "hubspot")].until_midnight()
    assert row(db, action_id)["state"] == "approved"
    assert db.execute("SELECT abs(extract(epoch FROM paused_until - now()) - %s) < 5 AS at_midnight"
                      " FROM budget_ledger WHERE tenant_id = 'tenant-h'", (until,)).fetchone()["at_midnight"]


def test_budget_minimum_on_hubspot_is_what_one_update_reserves(client, hub):
    where = TENANT | {"crm": "hubspot"}
    resp = client.put("/budget", params=where, json={"user_id": "ops-1", "call_limit": 2, "window_seconds": 86400})
    assert (resp.status_code, resp.json()["detail"]) == (422, {"reason": "call_limit_too_low"})
    assert client.put("/budget", params=where,
                      json={"user_id": "ops-1", "call_limit": 3, "window_seconds": 86400}).status_code == 200


def test_the_daily_window_is_anchored_at_midnight_in_the_account_time_zone(db, client, hub):
    where = TENANT | {"crm": "hubspot"}
    body = {"user_id": "ops-1", "call_limit": 1000, "window_seconds": 86400, "time_zone": "US/Eastern"}
    db.execute("UPDATE budget_ledger SET used = 7 WHERE tenant_id = 'tenant-h'")

    assert client.put("/budget", params=where, json=body).status_code == 200

    ledger = db.execute("SELECT window_start, used FROM budget_ledger WHERE tenant_id = 'tenant-h'").fetchone()
    local = ledger["window_start"].astimezone(ZoneInfo("US/Eastern"))
    assert (local.hour, local.minute, local.second, ledger["used"]) == (0, 0, 0, 7)  # re-anchored, calls kept
    assert local.date() == datetime.now(ZoneInfo("US/Eastern")).date()
    [audit] = db.execute("SELECT detail FROM audit_log WHERE event = 'budget_set'").fetchall()
    assert audit["detail"] == {"crm": "hubspot", "call_limit": 1000, "window_seconds": 86400,
                               "time_zone": "US/Eastern"}
    assert client.put("/budget", params=where, json=body | {"time_zone": "Mars/Olympus"}).status_code == 422


# --- The undo record keeps what HubSpot held, exactly ---

SET_BY_A_PERSON = "2027-01-31T17:45:00.000Z"  # a close date with a time of day: 12:45 on 31 Jan in US/Eastern


def test_undo_puts_back_the_close_date_exactly_as_it_was_read_time_of_day_included(db, client, hub):
    """The undo record keeps closedate as HubSpot held it, not Airlock's date of it, and the undo writes that back:
    the time a person set survives. The undo's own check recognises its entry: undoable in turn."""
    hub.edit(DEAL, {"closedate": SET_BY_A_PERSON})
    action_id = approved(client, hub)
    worker.run_once()
    assert attempt(db, action_id)["before_value"] == {"close_date": SET_BY_A_PERSON}
    undo_id = undo_approved(client, action_id)

    assert worker.run_once() == undo_id

    assert hub.deals[DEAL]["properties"]["closedate"] == SET_BY_A_PERSON
    assert (row(db, undo_id)["state"], row(db, action_id)["state"]) == ("written", "undone")
    assert attempt(db, undo_id)["edit_in_gap"] is False


def test_an_undo_whose_answer_was_lost_is_settled_from_the_exact_value(db, client, hub):
    """The reconciler's read-back compares the undo's value as HubSpot holds it, not only Airlock's date of it."""
    hub.edit(DEAL, {"closedate": SET_BY_A_PERSON})
    action_id = approved(client, hub)
    worker.run_once()
    undo_id = undo_approved(client, action_id)
    hub.answer_after_apply = 502
    worker.run_once()
    assert row(db, undo_id)["state"] == "unknown"

    assert settle_now(db) == {undo_id: "written"}
    assert hub.deals[DEAL]["properties"]["closedate"] == SET_BY_A_PERSON


def test_undo_of_a_close_date_that_was_empty_clears_it_again(db, client, hub):
    """The undo record holds None for a field with no value; the undo sends "" (HubSpot clears with that, not null)."""
    hub.edit(DEAL, {"closedate": ""})  # a rep cleared it
    action_id = approved(client, hub)
    worker.run_once()
    assert attempt(db, action_id)["before_value"] == {"close_date": None}
    undo_id = undo_approved(client, action_id)

    worker.run_once()

    assert row(db, undo_id)["state"] == "written"
    assert hub.deals[DEAL]["properties"]["closedate"] == ""


# --- Search pages ---

SEARCH = ("POST", "/crm/objects/2026-09/notes/search")


def test_a_note_past_the_first_page_of_search_results_is_never_taken_as_missing_and_its_search_backs_off(
        db, client, hub):
    """200 notes on the deal quote the action's marker, so its own note is on the second page. The reconciler
    reserves one search page; the next page cannot be paid for, so the action stays unknown (its deadline the
    backstop) instead of going back to the queue to create the note a second time.

    Nor is it searched again every run (every 5 s, a unit each time, until its deadline): its next try waits 60 s,
    then twice as long each time, at most an hour, each wait audited. Its deadline does not move and no claim is
    counted."""
    action_id = propose(client, hub, kind="create_note", body="Moved the call to Thursday.")["id"]
    for n in range(200):
        hub.notes[str(n)] = {"body": f"As [{token(action_id)}] said.", "deal": DEAL, "searchable": True}
    hub.answer_after_apply = 502
    worker.run_once()
    before = row(db, action_id)
    assert before["state"] == "unknown"
    hub.requests.clear()

    assert settle_now(db) == {}
    assert reconciler.run_once() == {}  # not due again yet: no search, no unit
    assert hub.calls() == [SEARCH]
    for _ in range(7):
        db.execute("UPDATE actions SET next_run_at = now()")  # as if each wait had passed
        assert reconciler.run_once() == {}

    after = row(db, action_id)
    assert after["state"] == "unknown" and attempt(db, action_id)["marker_missed"] is False
    assert len(hub.notes) == 201
    assert (after["deadline_at"], after["claim_count"]) == (before["deadline_at"], before["claim_count"])
    waits = db.execute("SELECT from_state, to_state, detail FROM audit_log"
                       " WHERE action_id = %s AND event = 'search_unfinished' ORDER BY id", (action_id,)).fetchall()
    assert [w["detail"]["retry_after"] for w in waits] == [60, 120, 240, 480, 960, 1920, 3600, 3600]
    assert waits[0] == {"from_state": "unknown", "to_state": "unknown", "detail": {"attempt": 1, "retry_after": 60}}
    assert db.execute("SELECT next_run_at > now() + interval '3599 seconds' AS later FROM actions WHERE id = %s",
                      (action_id,)).fetchone()["later"]
    assert hub.calls() == [SEARCH] * 8
    assert db.execute("SELECT used FROM budget_ledger WHERE tenant_id = 'tenant-h'").fetchone()["used"] == 1 + 8
