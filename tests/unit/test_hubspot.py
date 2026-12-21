"""The HubSpot adapter's mapping onto CrmAdapter (ADR 0002), offline: every answer comes from tests/hubspot_fake.py
or a hand-built MockTransport response. Nothing here reaches the network."""

import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpcore2
import httpx2 as httpx
import pytest

from airlock import budget, worker
from airlock import crm as crm_module
from airlock.crm import CrmError, CrmRecord, Reservation
from airlock.hubspot import Deadline, HubSpotAdapter, from_env, ms, service_key, token
from tests.hubspot_fake import DEAL, NEW_DATE, REP_DATE, FakeHubSpot, loads, noon
from tests.hubspot_fake import no_network  # noqa: F401  (autouse: offline)

MARKER = "3f9c1e2a-0000-4000-8000-00000000abcd"


def r(units=1) -> Reservation:
    return Reservation(units)


def answering(status, body=None, headers=None, content=None) -> HubSpotAdapter:
    """An adapter whose every request gets this one answer."""
    def handle(request):
        if content is not None:
            return httpx.Response(status, content=content, headers=headers or {})
        return httpx.Response(status, json=body if body is not None else {}, headers=headers or {})
    return HubSpotAdapter("test-key", time_zone="US/Eastern", transport=httpx.MockTransport(handle))


def raising(exc: Exception) -> HubSpotAdapter:
    def handle(request):
        raise exc
    return HubSpotAdapter("test-key", time_zone="US/Eastern", transport=httpx.MockTransport(handle))


# --- One test per mapping: the requests sent, and what Airlock gets back ---

def test_read_gets_the_deal_with_its_fields_history_and_updated_at_as_the_version():
    """Each history entry is (epoch ms, value, sourceType, sourceId), sourceId None where HubSpot gives none."""
    fake = FakeHubSpot()
    fake.edit(DEAL, {"closedate": noon("2027-03-31")}, source="WORKFLOW")
    fake.edit(DEAL, {"closedate": noon("2027-03-31")})  # the value it holds: no entry, nothing moves (measured)
    reservation = r()

    record = fake.adapter().read(DEAL, reservation)

    [request] = fake.requests
    assert (request.method, request.url.path) == ("GET", "/crm/objects/2026-09/deals/123")
    assert dict(request.url.params) == {"properties": "closedate,amount", "propertiesWithHistory": "closedate,amount"}
    assert request.headers["authorization"] == "Bearer test-key"
    assert (record.record_id, record.version) == (DEAL, ms("2026-12-01T10:00:02.000Z"))
    assert record.fields == {"close_date": "2027-03-31", "amount": "50000.00"}  # Airlock's names and forms
    assert record.raw == {"close_date": noon("2027-03-31"), "amount": "50000.00"}  # exactly as HubSpot holds them
    assert record.history == {"close_date": [(ms("2026-12-01T10:00:02.000Z"), "2027-03-31", "WORKFLOW", None),
                                             (ms("2026-12-01T10:00:01.000Z"), "2027-01-31", "CRM_UI", "person-1")],
                              "amount": [(ms("2026-12-01T10:00:01.000Z"), "50000.00", "CRM_UI", "person-1")]}
    assert reservation.spent == 1


def test_the_version_an_update_depends_on_is_its_fields_last_change_not_updated_at():
    """V3: a note moves the deal's updatedAt (measured), so the version step 5, step 8, the reconciler and undo
    compare is the newest history entry of the fields the update writes (CrmRecord.version_for)."""
    fake = FakeHubSpot()
    adapter = fake.adapter()
    adapter.write(DEAL, {"note": {"body": "Called the buyer.", "marker": MARKER}}, None, r())
    fake.edit(DEAL, {"amount": "60000.00"})

    record = adapter.read(DEAL, r())

    assert record.version == fake.version() != fake.field_version("closedate")  # updatedAt moved twice
    assert record.version_for({"close_date": NEW_DATE}) == fake.field_version("closedate")  # untouched by either
    assert record.version_for({"amount": "1.00"}) == fake.field_version("amount") == fake.version()
    assert record.version_for({"close_date": NEW_DATE, "amount": "1.00"}) == fake.version()
    assert CrmRecord(DEAL, 7, {}).version_for({"close_date": NEW_DATE}) == 7  # no history (FakeCrm): the version


def test_update_is_a_patch_of_the_deal_properties_with_no_precondition():
    """HubSpot has no conditional write: the expected version is not sent (ADR 0002, the S1 limit)."""
    fake = FakeHubSpot()

    answer = fake.adapter().write(DEAL, {"close_date": NEW_DATE}, 1234, r())

    [request] = fake.requests
    assert (request.method, request.url.path) == ("PATCH", "/crm/objects/2026-09/deals/123")
    assert loads(request) == {"properties": {"closedate": noon(NEW_DATE)}}
    assert not {"if-match", "if-unmodified-since"} & set(request.headers)
    assert (answer.version, answer.fields["close_date"], answer.history) == (fake.version(), NEW_DATE, None)


def test_a_close_date_is_noon_in_the_account_time_zone_so_a_wrong_zone_keeps_the_day():
    """closedate is a datetime. An agent's date is written as noon that day in the account's zone (US/Eastern here),
    sent in UTC; a read gives the stored instant's date in the account's zone. Not midnight: that is on the day
    boundary, so with a configured zone even an hour off the account's real one HubSpot shows the day before, while
    Airlock's own read, in the same configured zone, agrees with itself. Noon keeps the day for any error under about
    11 hours, read here through adapters set to other zones."""
    fake = FakeHubSpot()
    adapter = fake.adapter()

    for day, sent in (("2027-02-15", "2027-02-15T17:00:00.000Z"), ("2027-07-01", "2027-07-01T16:00:00.000Z")):  # EDT
        answer = adapter.write(DEAL, {"close_date": day}, 1, r())
        assert loads(fake.requests[-1])["properties"] == {"closedate": sent}
        assert answer.fields["close_date"] == adapter.read(DEAL, r()).fields["close_date"] == day
        for real_zone in ("UTC", "US/Pacific", "Pacific/Honolulu", "Asia/Kolkata"):  # 3 to 10.5 hours off
            assert fake.adapter(time_zone=real_zone).read(DEAL, r()).fields["close_date"] == day, real_zone

    fake.edit(DEAL, {"closedate": "2027-03-01T03:00:00Z"})  # 22:00 on 28 Feb in US/Eastern
    assert adapter.read(DEAL, r()).fields["close_date"] == "2027-02-28"


@pytest.mark.parametrize("value", ["1797744035981", "02/15/2031", "2031-02-15T05:00:00"],
                         ids=["epoch-ms", "us-date", "no-zone"])
def test_a_close_date_that_is_not_an_instant_is_permanent_on_a_read_and_unknown_in_a_write_answer(value):
    """A close date in another form, or with no zone (its day would hang on this machine's zone), cannot be read.
    A ValueError escaped as an unexpected error: the worker left its action claimed with no audited reason, and the
    reconciler's read-back failed every run. On a read it is `permanent`, naming the field, never the key. In a
    write's answer the write has applied, so it is `unknown` (F3), as a 2xx that is not JSON is."""
    fake = FakeHubSpot()
    fake.deals[DEAL]["properties"]["closedate"] = value  # as another integration left it

    with pytest.raises(CrmError) as e:
        fake.adapter().read(DEAL, r())
    assert e.value.error_class == "permanent"
    assert "closedate" in str(e.value) and "test-key" not in str(e.value)

    answer = {"id": DEAL, "updatedAt": "2026-12-01T10:00:05.000Z", "properties": {"closedate": value, "amount": "1"}}
    with pytest.raises(CrmError) as e:
        answering(200, answer).write(DEAL, {"amount": "1"}, 1, r())
    assert e.value.error_class == "unknown"


def test_a_value_with_none_is_sent_as_an_empty_string_which_clears_the_property():
    """An undo of a field that was empty puts None back. HubSpot clears a property with "", not null."""
    fake = FakeHubSpot()

    fake.adapter().write(DEAL, {"close_date": None, "amount": None}, 1, r())

    assert loads(fake.requests[-1]) == {"properties": {"closedate": "", "amount": ""}}
    assert fake.adapter().read(DEAL, r()).fields == {"close_date": None, "amount": None}


def test_a_field_with_no_hubspot_property_is_refused_before_anything_is_sent():
    fake = FakeHubSpot()
    with pytest.raises(CrmError) as e:
        fake.adapter().write(DEAL, {"stage": "won"}, 1, r())
    assert e.value.error_class == "permanent" and fake.requests == []


def test_a_note_is_created_on_its_deal_in_one_request_with_the_marker_as_one_token():
    fake = FakeHubSpot()

    fake.adapter().write(DEAL, {"note": {"body": "Moved the call to Thursday.", "marker": MARKER}}, None, r())

    [request] = fake.requests
    assert (request.method, request.url.path) == ("POST", "/crm/objects/2026-09/notes")
    sent = loads(request)
    assert sent["properties"]["hs_note_body"] == "Moved the call to Thursday.\n\n[airlock3f9c1e2a000040008000" \
                                                "00000000abcd]"
    assert abs(int(sent["properties"]["hs_timestamp"]) - time.time() * 1000) < 60_000
    assert sent["associations"] == [{"to": {"id": DEAL}, "types": [
        {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 214}]}]
    assert fake.notes["1001"]["deal"] == DEAL


def test_find_marker_searches_the_deal_notes_for_the_token():
    fake = FakeHubSpot()
    adapter = fake.adapter()
    assert adapter.find_marker(DEAL, MARKER, r()) is None
    adapter.write(DEAL, {"note": {"body": "Moved the call.", "marker": MARKER}}, None, r())

    found = adapter.find_marker(DEAL, MARKER, r())

    assert found == {"note_id": "1001", "body": f"Moved the call.\n\n[{token(MARKER)}]", "marker": MARKER}
    search = fake.requests[-1]
    assert (search.method, search.url.path) == ("POST", "/crm/objects/2026-09/notes/search")
    assert loads(search) == {"filterGroups": [{"filters": [
        {"propertyName": "hs_note_body", "operator": "CONTAINS_TOKEN", "value": token(MARKER)},
        {"propertyName": "associations.deal", "operator": "EQ", "value": DEAL}]}],
        "properties": ["hs_note_body"], "limit": 200}  # the most one page may hold


def test_find_marker_takes_only_a_note_on_the_deal_that_ends_with_the_marker():
    """V6: a body that quotes the marker, or a note on another deal, is not the note Airlock made. Every result is
    looked at, so one that quotes it does not hide ours."""
    fake = FakeHubSpot()
    fake.add_deal("456", closedate="2027-03-31T00:00:00Z", amount="9000.00")
    adapter = fake.adapter()
    ending = f"[{token(MARKER)}]"
    fake.notes["1"] = {"body": f"As the note {ending} said.", "deal": DEAL, "searchable": True}
    fake.notes["2"] = {"body": f"Copied.\n\n{ending}", "deal": "456", "searchable": True}
    assert adapter.find_marker(DEAL, MARKER, r()) is None

    fake.notes["3"] = {"body": f"Moved the call.\n\n{ending}\n", "deal": DEAL, "searchable": True}
    assert adapter.find_marker(DEAL, MARKER, r())["note_id"] == "3"


def test_find_marker_pages_through_every_result_and_pays_for_each_page():
    """Notes on the deal that quote the marker fill the first page (200, the most one request returns); ours is on the
    second. Each page is a call and spends a unit of the reservation; one it cannot pay for is not made, and the
    search raises instead of answering "not there", which would make the reconciler create the note again."""
    fake = FakeHubSpot()
    adapter = fake.adapter()
    for n in range(250):
        fake.notes[str(n)] = {"body": f"As [{token(MARKER)}] said.", "deal": DEAL, "searchable": True}
    assert adapter.find_marker(DEAL, MARKER, r(2)) is None  # both pages read: not there
    adapter.write(DEAL, {"note": {"body": "Moved the call.", "marker": MARKER}}, None, r())
    fake.requests.clear()

    reservation = r(2)
    found = adapter.find_marker(DEAL, MARKER, reservation)

    assert found["body"] == f"Moved the call.\n\n[{token(MARKER)}]"
    assert [(loads(q)["limit"], loads(q).get("after")) for q in fake.requests] == [(200, None), (200, "200")]
    assert reservation.spent == 2
    with pytest.raises(RuntimeError, match="no reservation, no call"):
        adapter.find_marker(DEAL, MARKER, r(1))


def test_find_marker_misses_a_note_the_search_index_has_not_caught_up_with():
    """Search lags writes ("a few moments"): this is why the reconciler searches only after the settle wait."""
    fake = FakeHubSpot()
    adapter = fake.adapter()
    fake.searchable = False
    adapter.write(DEAL, {"note": {"body": "Moved the call.", "marker": MARKER}}, None, r())

    assert adapter.find_marker(DEAL, MARKER, r()) is None
    fake.index_catches_up()
    assert adapter.find_marker(DEAL, MARKER, r())["note_id"] == "1001"


@pytest.mark.parametrize("record", ["../contacts/5", "123#x", "123?idProperty=dealname", "x/../123", "0123", "..",
                                    "١٢٣", ""])
def test_a_record_id_that_is_not_a_deal_id_sends_nothing(record):
    """V2: HubSpot ids are positive integers. Anything else could reach another path, or name deal 123 twice (F4)."""
    fake = FakeHubSpot()
    adapter = fake.adapter()
    for call in (lambda: adapter.read(record, r()), lambda: adapter.write(record, {"close_date": NEW_DATE}, 1, r())):
        with pytest.raises(CrmError) as e:
            call()
        assert e.value.error_class == "permanent"
    assert fake.requests == []


def test_no_reservation_no_call():
    fake = FakeHubSpot()
    with pytest.raises(RuntimeError, match="no reservation, no call"):
        fake.adapter().read(DEAL, Reservation(0))
    assert fake.requests == []


def test_the_adapter_learns_the_account_time_zone_from_its_details():
    assert FakeHubSpot().adapter().account_time_zone(r()) == "US/Eastern"


# --- Errors into Airlock's closed set ---

DAILY = {"status": "error", "message": "You have reached your daily limit.", "errorType": "RATE_LIMIT",
         "policyName": "DAILY"}
BURST = DAILY | {"message": "You have reached your ten secondly limit.", "policyName": "TEN_SECONDLY_ROLLING"}


@pytest.mark.parametrize(("status", "body", "headers", "expected"), [
    (429, DAILY, None, ("retryable", 100.0)),  # until the account's midnight (until_midnight is 100 s here)
    (429, DAILY, {"Retry-After": "30"}, ("retryable", 100.0)),  # never earlier than the reset
    (429, DAILY, {"Retry-After": "500"}, ("retryable", 500.0)),
    (429, BURST, None, ("retryable", 10.0)),  # one rolling window
    (429, BURST, {"Retry-After": "3"}, ("retryable", 3.0)),
    (429, None, None, ("retryable", 10.0)),  # search's own limit, or a body we cannot read
    (401, None, None, ("auth", None)),
    (403, None, None, ("auth", None)),
    (404, None, None, ("permanent", None)),
    (409, None, None, ("permanent", None)),  # a conflict, never `stale`: there is no conditional write
    (400, None, None, ("permanent", None)),
    (423, None, None, ("retryable", 2.0)),
    (477, None, {"Retry-After": "60"}, ("retryable", 60.0)),
    (500, None, None, ("unknown", None)),
    (502, None, None, ("unknown", None)),
    (503, None, None, ("unknown", None)),
    (504, None, None, ("unknown", None)),
], ids=lambda v: str(v) if isinstance(v, int) else None)
def test_an_error_answer_maps_into_the_closed_set(status, body, headers, expected, monkeypatch):
    adapter = answering(status, body, headers)
    monkeypatch.setattr(adapter, "until_midnight", lambda now=None: 100.0)
    with pytest.raises(CrmError) as e:
        adapter.write(DEAL, {"close_date": NEW_DATE}, 1, r())
    assert (e.value.error_class, e.value.retry_after) == expected
    assert e.value.status == status


def test_any_5xx_or_timeout_is_unknown_on_a_write_and_retryable_on_a_read():
    for adapter in (answering(503), raising(httpx.ReadTimeout("slow"))):
        for call in (lambda: adapter.write(DEAL, {"close_date": NEW_DATE}, 1, r()), lambda: adapter.read(DEAL, r())):
            with pytest.raises(CrmError) as e:
                call()
            assert (e.value.error_class, e.value.read_class()) == ("unknown", "retryable")


def test_a_success_whose_body_is_not_json_is_unknown():
    with pytest.raises(CrmError) as e:
        answering(200, content=b"<html>").write(DEAL, {"close_date": NEW_DATE}, 1, r())
    assert (e.value.error_class, e.value.status) == ("unknown", 200)


@pytest.mark.parametrize(("exc", "error_class"), [
    (httpx.ConnectError("refused"), "retryable"),  # never left
    (httpx.ConnectTimeout("slow"), "retryable"),
    (httpx.PoolTimeout("busy"), "retryable"),
    (httpx.ReadTimeout("slow"), "unknown"),  # may have left
    (httpx.WriteTimeout("slow"), "unknown"),
    (httpx.ReadError("reset"), "unknown"),
    (httpx.RemoteProtocolError("dropped"), "unknown"),
], ids=lambda v: type(v).__name__ if isinstance(v, Exception) else v)
def test_a_transport_error_maps_by_whether_the_request_may_have_left(exc, error_class):
    with pytest.raises(CrmError) as e:
        raising(exc).write(DEAL, {"close_date": NEW_DATE}, 1, r())
    assert (e.value.error_class, e.value.status) == (error_class, None)


def test_a_daily_429_pauses_until_midnight_in_the_account_time_zone_on_a_day_the_clocks_change():
    """8 March 2026: US/Eastern springs forward, so the day is 23 hours long."""
    adapter = answering(200)
    tz = adapter.time_zone
    assert adapter.until_midnight(datetime(2026, 3, 7, 23, 0, tzinfo=tz)) == 3600
    assert adapter.until_midnight(datetime(2026, 3, 8, 0, 30, tzinfo=tz)) == 22.5 * 3600  # not 23.5
    assert adapter.until_midnight(datetime(2026, 11, 1, 0, 30, tzinfo=tz)) == 24.5 * 3600  # falls back: 25 hours


def test_a_daily_429_waits_for_the_midnight_after_hubspot_refused_by_its_date_header():
    """V5: the wait runs from when HubSpot answered (its Date header, its clock), not from when the answer is read:
    a refusal at 23:00 US/Eastern pauses an hour, whatever this machine's clock says."""
    adapter = answering(429, DAILY, {"Date": "Mon, 21 Dec 2026 04:00:00 GMT"})  # 23:00 on the 20th in US/Eastern
    with pytest.raises(CrmError) as e:
        adapter.write(DEAL, {"close_date": NEW_DATE}, 1, r())
    assert e.value.retry_after == 3600.0


# --- Did anyone else change what we wrote (the "+1" rule's replacement)? ---

CLOSE = {"close_date": NEW_DATE}


def since_read(adapter) -> int:
    """Step 5: the version of the close date, as read."""
    return adapter.read(DEAL, r()).version_for(CLOSE)


def test_nobody_else_wrote_after_a_clean_write():
    """Our entry is the one at the updatedAt our write returned (measured equal), with our value, from an app."""
    fake = FakeHubSpot()
    adapter = fake.adapter()
    since = since_read(adapter)
    ours = adapter.write(DEAL, CLOSE, since, r())
    reservation = r()

    assert adapter.changed_by_others(DEAL, CLOSE, since, ours, reservation) is False
    assert reservation.spent == 1 and fake.calls()[-1] == ("GET", "/crm/objects/2026-09/deals/123")  # the history


def test_a_person_edit_to_the_field_between_our_read_and_our_write_is_seen():
    fake = FakeHubSpot()
    adapter = fake.adapter()
    since = since_read(adapter)
    fake.edit(DEAL, {"closedate": noon(REP_DATE)})  # the rep, in the gap
    ours = adapter.write(DEAL, CLOSE, since, r())

    assert adapter.changed_by_others(DEAL, CLOSE, since, ours, r()) is True


def test_a_person_who_typed_our_value_in_the_gap_is_seen_too():
    """V1: our PATCH then changes nothing, so it leaves no entry (measured) and, in this fake, does not move updatedAt
    either: the updatedAt it returns is the person's, and so is the one entry at it. Its source tells it apart."""
    fake = FakeHubSpot()
    adapter = fake.adapter()
    since = since_read(adapter)
    fake.edit(DEAL, {"closedate": noon(NEW_DATE)})
    ours = adapter.write(DEAL, CLOSE, since, r())

    assert ours.version == fake.version() and len(fake.deals[DEAL]["history"]["closedate"]) == 2
    assert adapter.changed_by_others(DEAL, CLOSE, since, ours, r()) is True


def test_limit_an_app_that_typed_our_value_in_the_gap_passes_for_us_if_a_same_value_write_keeps_updated_at():
    """Pinned limit (ADR 0002): as above, but the other writer is an app, whose entry has our source. A write that
    changes nothing does not move updatedAt (measured, second live run), so its entry sits at the timestamp our write
    returns. Its sourceId would tell it apart once a live run shows that sourceId identifies our key."""
    fake = FakeHubSpot()
    adapter = fake.adapter()
    since = since_read(adapter)
    fake.edit(DEAL, {"closedate": noon(NEW_DATE)}, source="INTEGRATION")
    ours = adapter.write(DEAL, CLOSE, since, r())

    assert adapter.changed_by_others(DEAL, CLOSE, since, ours, r()) is False


def test_a_write_that_left_no_entry_at_its_timestamp_is_not_ours():
    """V1, when a write that changes nothing does move updatedAt: no entry at our timestamp, so the field already held
    our value, set by someone else in the gap."""
    fake = FakeHubSpot()
    adapter = fake.adapter()
    since = since_read(adapter)
    fake.edit(DEAL, {"closedate": noon(NEW_DATE)}, source="INTEGRATION")
    ours = adapter.write(DEAL, CLOSE, since, r())
    ours.version += 1  # as HubSpot would answer if a same-value write moved updatedAt

    assert adapter.changed_by_others(DEAL, CLOSE, since, ours, r()) is True


def test_an_edit_after_our_write_or_to_another_field_is_not_an_edit_in_the_gap():
    """Field-level (T4): the amount changing in the gap leaves the close date's before value right."""
    fake = FakeHubSpot()
    adapter = fake.adapter()
    since = since_read(adapter)
    fake.edit(DEAL, {"amount": "60000.00"})  # another field, in the gap
    ours = adapter.write(DEAL, CLOSE, since, r())
    fake.edit(DEAL, {"closedate": noon(REP_DATE)})  # after our write

    assert adapter.changed_by_others(DEAL, CLOSE, since, ours, r()) is False


def test_after_a_read_back_no_entry_can_be_told_for_ours_and_no_call_is_made():
    """The reconciler's case: its read-back carries no timestamp of our write, so a person who typed our value cannot
    be told from our write (V1): yes, an edit is not ruled out, and undo is refused (T1)."""
    fake = FakeHubSpot()
    adapter = fake.adapter()
    since = since_read(adapter)
    adapter.write(DEAL, CLOSE, since, r())
    read_back = adapter.read(DEAL, r())
    fake.requests.clear()

    assert adapter.changed_by_others(DEAL, CLOSE, since, read_back, Reservation(0)) is True
    assert fake.requests == []


def test_fake_crm_keeps_the_counter_rule():
    from airlock.crm import FakeCrm

    fake = FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}})
    assert fake.changed_by_others("deal-1", {}, 1, CrmRecord("deal-1", 2, {}), Reservation(0)) is False
    assert fake.changed_by_others("deal-1", {}, 1, CrmRecord("deal-1", 3, {}), Reservation(0)) is True
    assert fake.calls == []


# --- The hard timeout, in the transport ---

class Inner(httpx.BaseTransport):
    """Stands in for the network: runs `script(trace)` as the request's steps, then answers with `chunks`, each after
    `chunk_delay`. Records the step timeouts it was given."""

    def __init__(self, script=None, chunks=(b"{}",), chunk_delay=0.0):
        self.script, self.chunks, self.chunk_delay, self.timeouts = script, chunks, chunk_delay, None

    def handle_request(self, request):
        self.timeouts = request.extensions["timeout"]
        if self.script:
            self.script(request.extensions["trace"])

        def body():
            for chunk in self.chunks:
                time.sleep(self.chunk_delay)
                yield chunk
        return httpx.Response(200, stream=Chunks(body()))


class Chunks(httpx.SyncByteStream):
    def __init__(self, it):
        self.it = it

    def __iter__(self):
        return iter(self.it)


def through(inner, timeout=0.4) -> httpx.Client:
    return httpx.Client(transport=Deadline(timeout, inner), base_url="https://api.hubapi.com")


def test_each_step_gets_half_the_timeout():
    inner = Inner()
    through(inner, timeout=10.0).get("/x")
    assert inner.timeouts == {"connect": 5.0, "read": 5.0, "write": 5.0, "pool": 5.0}


def test_a_body_dripped_past_the_timeout_is_cut_off_within_it():
    started = time.monotonic()
    with pytest.raises(httpx.ReadTimeout):
        through(Inner(chunks=[b"{"] * 50, chunk_delay=0.05), timeout=0.4).get("/x")
    assert time.monotonic() - started < 0.4 + 0.1  # one chunk's delay of slack, not the 2.5 s the drip would take


def test_a_step_that_would_start_late_before_sending_is_a_connect_timeout():
    def slow_connect(trace):
        trace("connection.connect_tcp.started", {})
        time.sleep(0.25)
        trace("connection.connect_tcp.complete", {})
        trace("http11.send_request_headers.started", {})  # past the cutoff: never sent

    with pytest.raises(httpx.ConnectTimeout):
        through(Inner(slow_connect), timeout=0.4).get("/x")


def test_a_step_that_would_start_late_after_sending_is_a_read_timeout():
    def slow_answer(trace):
        trace("http11.send_request_headers.started", {})
        trace("http11.send_request_body.started", {})
        time.sleep(0.25)
        trace("http11.receive_response_headers.started", {})  # the request may have reached HubSpot

    with pytest.raises(httpx.ReadTimeout):
        through(Inner(slow_answer), timeout=0.4).get("/x")


REAL_HANDLE = httpx.HTTPTransport.handle_request  # taken before no_network replaces it


class Dripping(httpcore2.NetworkStream):
    """A connection whose server answers one byte every `delay` seconds."""

    def __init__(self, answer: bytes, delay: float):
        self.answer, self.delay = answer, delay

    def read(self, max_bytes, timeout=None):
        time.sleep(self.delay)
        byte, self.answer = self.answer[:1], self.answer[1:]
        return byte

    def write(self, buffer, timeout=None):
        pass

    def close(self):
        pass

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self


class DrippingServer(httpx.HTTPTransport):
    """httpx's own transport, with httpcore's own HTTP/1.1 code, over a Dripping connection instead of a socket."""

    handle_request = REAL_HANDLE

    def __init__(self, answer: bytes, delay: float):
        super().__init__(retries=0)
        backend = httpcore2.MockBackend([])
        backend.connect_tcp = lambda *args, **kwargs: Dripping(answer, delay)
        self._pool = httpcore2.ConnectionPool(network_backend=backend)


def test_an_answer_dripped_one_byte_at_a_time_ends_within_the_timeout():
    """V4: each read is well inside its own timeout, and the headers are one network step to httpcore, so only a total
    deadline stops this. 200 bytes at 20 ms take 4 s; the call ends at its 0.4 s, as `unknown` (the request went)."""
    answer = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n" + b"X-Drip: 1\r\n" * 12 + b"\r\n"
    adapter = HubSpotAdapter("test-key", time_zone="US/Eastern", timeout=0.4,
                             transport=DrippingServer(answer, delay=0.02))
    started = time.monotonic()

    with pytest.raises(CrmError) as e:
        adapter.write(DEAL, {"close_date": NEW_DATE}, 1, r())

    assert time.monotonic() - started < 0.4 + 0.05
    assert e.value.error_class == "unknown"


def test_through_the_adapter_a_cut_off_before_sending_is_retryable_and_after_is_unknown():
    for script, error_class in ((lambda t: (time.sleep(0.25), t("connection.connect_tcp.started", {})), "retryable"),
                                (lambda t: (t("http11.send_request_headers.started", {}), time.sleep(0.25),
                                            t("http11.receive_response_headers.started", {})), "unknown")):
        adapter = HubSpotAdapter("test-key", time_zone="US/Eastern", timeout=0.4, transport=Inner(script))
        with pytest.raises(CrmError) as e:
            adapter.write(DEAL, {"close_date": NEW_DATE}, 1, r())
        assert e.value.error_class == error_class


def test_the_ledger_window_starts_at_the_last_midnight_in_the_account_time_zone():
    eastern = ZoneInfo("US/Eastern")
    t = datetime(2026, 12, 20, 15, 30, tzinfo=eastern)
    assert budget.anchored(t, 86400, "US/Eastern") == datetime(2026, 12, 20, tzinfo=eastern)
    assert budget.anchored(t, 3600, "US/Eastern") == datetime(2026, 12, 20, 15, tzinfo=eastern)
    # The stated limit: a fixed 24-hour step puts the last hour of the 25-hour day into the next window.
    assert budget.anchored(datetime(2026, 11, 1, 23, 30, tzinfo=eastern), 86400, "US/Eastern") == \
        datetime(2026, 11, 1, 23, tzinfo=eastern)


# --- Registration and the worker's timing ---

def test_registered_through_airlock_adapters_for_its_one_tenant(monkeypatch):
    monkeypatch.setattr(crm_module, "ADAPTERS", {})
    monkeypatch.setenv("AIRLOCK_ADAPTERS", "airlock.hubspot:from_env")
    monkeypatch.setenv("HUBSPOT_TOKEN", "not-a-real-key")
    monkeypatch.setenv("AIRLOCK_HUBSPOT_TENANT", "tenant-h")
    monkeypatch.setenv("AIRLOCK_HUBSPOT_TIME_ZONE", "US/Eastern")

    crm_module.register_adapters()

    [(key, adapter)] = crm_module.ADAPTERS.items()
    assert key == ("tenant-h", "hubspot") and isinstance(adapter, HubSpotAdapter)
    assert (adapter.timeout, adapter.settle_delay, str(adapter.time_zone)) == (10.0, 120.0, "US/Eastern")
    assert from_env().keys() == {("tenant-h", "hubspot")}
    # No zone, no start: never a default. Nothing here calls HubSpot; the live test checks it against the account's.
    monkeypatch.delenv("AIRLOCK_HUBSPOT_TIME_ZONE")
    with pytest.raises(KeyError):
        from_env()


def test_the_service_key_is_trimmed_and_a_malformed_one_stops_startup(monkeypatch):
    """V8: `echo key > file` leaves a newline, which h11 refuses before sending: every write would be `unknown`."""
    assert service_key(" pat-na1-0a1b2c3d-4e5f\n") == "pat-na1-0a1b2c3d-4e5f"
    for bad in ("", " \n", "pat na1", "pat\r\nX-Evil: 1", "pät-na1"):
        with pytest.raises(ValueError) as e:
            service_key(bad)
        assert str(e.value) == "HUBSPOT_TOKEN is not a well-formed service key"  # never the key itself
    monkeypatch.setenv("HUBSPOT_TOKEN", "pat na1")
    monkeypatch.setenv("AIRLOCK_HUBSPOT_TENANT", "tenant-h")
    monkeypatch.setenv("AIRLOCK_HUBSPOT_TIME_ZONE", "US/Eastern")
    with pytest.raises(ValueError):
        from_env()


def test_the_lease_covers_a_third_call_on_hubspot():
    """Re-read, write and the history check: 1 + 10 + 5 + 2 * 10 + 1 = 37 s at the defaults (FakeCrm's rule is
    unchanged, its check makes no call)."""
    adapter = answering(200)
    worker.check_timing(adapter, worker.LEASE_SECONDS)
    with pytest.raises(ValueError):
        worker.check_timing(adapter, 37.0)
    worker.check_timing(adapter, 37.1)
    assert worker.units({"read_version": 1, "crm": "hubspot"}) == 3
    assert worker.units({"read_version": None, "crm": "hubspot"}) == 1
