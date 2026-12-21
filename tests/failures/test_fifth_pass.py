"""Fifth pass: attacks on the slice 5 code (the HubSpot adapter, `changed_by_others` and `edit_in_gap`, migration
0005, the opt-in live test). One test or more per finding in docs/FINDINGS.md, "Fifth pass (HubSpot adapter)",
numbered in severity order (V1 to V8).

Offline only. Every HubSpot answer comes from tests/hubspot_fake.py, from `MeasuredHubSpot` below, or from an in-memory
network backend that runs httpcore2's real HTTP/1.1 code with no socket (`InMemory`). Nothing here reads `.env`, and
nothing sets AIRLOCK_LIVE_HUBSPOT: V7 calls the live test's function directly, against the fake.

`MeasuredHubSpot` is FakeHubSpot changed to what the one live run measured (docs/live/2026-12-20-hubspot.txt): a write
of a property's current value leaves no history entry, and a note associated with a deal moves the deal's updatedAt.
tests/hubspot_fake.py does neither, which is why the Builder's suite is green on V1 and V3.

Tests marked `pending("slice 5 fix: ...")` fail against 53e6bbe for the reason their finding names.
"""

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import httpcore2
import httpx2 as httpx
import pytest
from httpcore2._backends.base import NetworkBackend, NetworkStream

import tests.live.test_hubspot_live as live
from adversary import pending
from airlock import hubspot, reconciler, worker
from airlock.crm import ADAPTERS, CrmError, Reservation
from airlock.hubspot import HubSpotAdapter, ms, sent, token
from tests.hubspot_fake import DEAL, NEW_DATE, FakeHubSpot, iso
from tests.hubspot_fake import no_network  # noqa: F401  (autouse: offline)

FIX = "slice 5 fix: "
TENANT = {"tenant_id": "tenant-h"}
REP = {"user_id": "rep-1", "role": "rep"}
DEALS = "/crm/objects/2026-09/deals"
DAILY = {"status": "error", "message": "You have reached your daily limit.", "errorType": "RATE_LIMIT",
         "policyName": "DAILY"}


# --- HubSpot as measured ---

def normal(prop: str, value):
    """HubSpot stores closedate as a datetime: `2027-02-15` and `2027-02-15T00:00:00Z` are one value."""
    if prop != "closedate" or not value:
        return value
    return iso(datetime.fromisoformat(value if "T" in value else value + "T00:00:00+00:00"))


class MeasuredHubSpot(FakeHubSpot):
    """FakeHubSpot as the live run measured it: a same-value write leaves no history entry (and, unless
    `same_value_moves_updated_at`, does not move updatedAt either: the run did not say), and creating a note on a deal
    moves the deal's updatedAt without touching closedate or amount."""

    same_value_moves_updated_at = False

    def edit(self, deal_id: str, props: dict, source: str = "CRM_UI") -> str:
        deal = self.deals[deal_id]
        props = {prop: normal(prop, value) for prop, value in props.items()}
        changed = {p: v for p, v in props.items() if p not in deal["properties"] or deal["properties"][p] != v}
        if not changed and not self.same_value_moves_updated_at:
            return deal["updatedAt"]
        at = self.tick()
        for prop, value in changed.items():
            deal["history"].setdefault(prop, []).insert(0, (at, value, source))
        deal["properties"].update(props)
        deal["updatedAt"] = at
        return at

    def touch(self, deal_id: str = DEAL) -> None:
        """What a note (or any association) did to its deal on the live run: updatedAt moves, no field history."""
        self.deals[deal_id]["updatedAt"] = self.tick()

    def create_note(self, request):
        before = len(self.notes)
        response = super().create_note(request)
        if len(self.notes) > before:  # created, whatever the answer says
            self.touch(self.notes[max(self.notes)]["deal"])
        return response


# --- The pipeline, as tests/integration/test_hubspot_pipeline.py drives it ---

def serve(db, monkeypatch, fake: FakeHubSpot) -> FakeHubSpot:
    """`fake` is tenant-h's HubSpot account, registered as its adapter, with a day's budget."""
    monkeypatch.setitem(ADAPTERS, ("tenant-h", "hubspot"), fake.adapter())
    db.execute("INSERT INTO budget_ledger (tenant_id, crm, window_start, window_seconds, call_limit)"
               " VALUES ('tenant-h', 'hubspot', now(), 86400, 1000)")
    return fake


def propose(client, fake, kind="update_close_date", record_id=DEAL, **payload):
    body = {**TENANT, "crm": "hubspot", "idempotency_key": f"key-{uuid.uuid4()}", "kind": kind, "schema_version": 1,
            "record_id": record_id, "payload": payload or {"close_date": NEW_DATE},
            "evidence": {"source": "email:msg-1", "quote": "Can we push it to mid-February?"}}
    if kind != "create_note":
        # The deal's version as the adapter defines it (today its updatedAt), read now, as the agent would.
        body["read_version"] = fake.adapter().read(DEAL, Reservation(1)).version
    return client.post("/actions", json=body)


def approved(client, fake, **overrides) -> str:
    resp = propose(client, fake, **overrides)
    assert resp.status_code == 201, resp.text
    action_id = resp.json()["id"]
    client.get("/approvals/pending", params=TENANT)
    assert client.post(f"/actions/{action_id}/approve", params=TENANT, json=REP).status_code == 200
    return action_id


def note(client, fake, body="Moved the call to Thursday.", record_id=DEAL):
    return propose(client, fake, kind="create_note", record_id=record_id, body=body)


def state(db, action_id) -> str:
    return db.execute("SELECT state FROM actions WHERE id = %s", (action_id,)).fetchone()["state"]


def attempt(db, action_id) -> dict:
    return db.execute("SELECT * FROM attempts WHERE action_id = %s ORDER BY number DESC LIMIT 1",
                      (action_id,)).fetchone()


def undo(client, action_id):
    return client.post(f"/actions/{action_id}/undo", params=TENANT, json={"user_id": "rep-1"})


def settle_now(db) -> dict:
    db.execute("UPDATE attempts SET started_at = started_at - interval '1 hour'")  # as if the settle wait had passed
    return reconciler.run_once()


# --- httpcore2's real HTTP/1.1 code over an in-memory stream: no socket, no DNS ---

class Stream(NetworkStream):
    def __init__(self, chunks, delay):
        self.chunks, self.delay = list(chunks), delay

    def read(self, max_bytes, timeout=None):
        assert timeout is None or self.delay < timeout, "each read stays inside the per-read timeout"
        time.sleep(self.delay)
        return self.chunks.pop(0) if self.chunks else b""

    def write(self, buffer, timeout=None):
        pass

    def close(self):
        pass

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self

    def get_extra_info(self, info):
        return None


class Backend(NetworkBackend):
    def __init__(self, chunks, delay):
        self.chunks, self.delay = chunks, delay

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        return Stream(self.chunks, self.delay)


class InMemory(httpx.HTTPTransport):
    """httpx's own transport, whose pool talks to `Backend` instead of the network."""

    handle_request = httpx.HTTPTransport.handle_request  # the real one, taken before no_network replaces it

    def __init__(self, chunks, delay=0.0, retries=0):
        super().__init__(retries=retries)
        self._pool = httpcore2.ConnectionPool(network_backend=Backend(chunks, delay))


def answer(status: int, body: dict) -> bytes:
    content = json.dumps(body).encode()
    return b"HTTP/1.1 %d X\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (
        status, len(content), content)


DEAL_BODY = {"id": DEAL, "properties": {"closedate": "2027-02-15T00:00:00Z", "amount": "50000.00"},
             "updatedAt": "2026-12-01T10:00:05.000Z"}


# --- V1. Our own history entry is told apart by its value alone ---

# Exactly what Airlock writes for NEW_DATE (noon in the account's zone, sent in UTC): a person who "types our
# value" stores this same instant, so our PATCH is a same-value write.
OUR_CLOSEDATE = sent("close_date", NEW_DATE, ZoneInfo("US/Eastern"))


@pytest.mark.parametrize("moves", [False, True], ids=["updatedAt-stays", "updatedAt-moves"])
def test_v1_a_person_who_typed_our_value_in_the_gap_is_not_taken_for_our_write(db, client, monkeypatch, moves):
    """Agent read Jan 31 and proposes Feb 15. The rep types Feb 15 in the gap; our PATCH is then a same-value write,
    which leaves no entry. The one entry in the window is the rep's (sourceType CRM_UI), and the adapter takes it for
    ours: edit_in_gap false, undo offered, and the undo writes Jan 31 over the date the rep chose."""
    hub = serve(db, monkeypatch, MeasuredHubSpot())
    hub.same_value_moves_updated_at = moves
    action_id = approved(client, hub)
    hub.person_edits_before_next_patch = {"closedate": OUR_CLOSEDATE}

    worker.run_once()

    assert state(db, action_id) == "written"
    assert [source for _, _, source in hub.deals[DEAL]["history"]["closedate"]] == ["CRM_UI", "CRM_UI"]  # rep, start
    assert attempt(db, action_id)["edit_in_gap"] is True, "the rep's edit was taken for our own write"
    resp = undo(client, action_id)
    assert (resp.status_code, resp.json()["detail"]) == (409, {"reason": "overwrote_edit"})


def test_v1_a_write_that_never_landed_is_not_taken_for_ours_when_a_person_typed_our_value(db, client, monkeypatch):
    """Our PATCH is refused unapplied (a 504: unknown, F3), and a rep then types the agent's date. The history holds one
    entry, the rep's, with sourceType CRM_UI. HubSpot can tell this case apart (DESIGN Limits says a CRM cannot), but
    the adapter sets the rep's entry aside as ours: edit_in_gap false, and an undo would put back Jan 31 over the
    rep's choice although Airlock never wrote."""
    hub = serve(db, monkeypatch, MeasuredHubSpot())
    action_id = approved(client, hub)
    hub.refuse_next_write = 504
    worker.run_once()
    assert state(db, action_id) == "unknown"
    hub.edit(DEAL, {"closedate": OUR_CLOSEDATE})

    settle_now(db)

    resp = undo(client, action_id)
    assert resp.status_code == 409, f"undo offered ({resp.status_code}) for a value only a person wrote"


# --- V2. The agent's record id goes into the URL path as it is ---

@pytest.mark.parametrize("record", ["../contacts/5", "123#renewal", "x/../123", "123?idProperty=dealname"])
def test_v2_a_record_id_reaches_hubspot_as_that_one_deal_id_or_not_at_all(record):
    """Contacts and companies have a `closedate` property too, so `../contacts/5` with an approved close date writes
    a contact. Either no request is sent, or the path names exactly this record id as one segment under deals."""
    fake = FakeHubSpot()
    adapter = fake.adapter()
    for call in (lambda: adapter.read(record, Reservation(1)),
                 lambda: adapter.write(record, {"close_date": NEW_DATE}, 1, Reservation(1))):
        try:
            call()
        except CrmError:
            pass

    for request in fake.requests:
        path, _, _ = request.url.raw_path.decode().partition("?")
        prefix, _, segment = path.rpartition("/")
        assert (prefix, unquote(segment)) == (DEALS, record), f"{request.method} {request.url.raw_path}"
        assert set(request.url.params) <= {"properties", "propertiesWithHistory"}, f"query {request.url.query}"


def test_v2_another_name_for_a_deal_is_not_written_while_an_action_on_that_deal_is_unknown(db, client, monkeypatch):
    """F4 holds one action in flight per record id string. `123#renewal` is deal 123 to httpx (the fragment never
    leaves), so while the first action's write may still land, a second one writes the same deal."""
    hub = serve(db, monkeypatch, FakeHubSpot())
    first = approved(client, hub)
    hub.refuse_next_write = 504  # nothing applied, but unknown: it may still land
    worker.run_once()
    assert state(db, first) == "unknown"
    hub.requests.clear()

    resp = propose(client, hub, record_id=DEAL + "#renewal", close_date="2027-03-31")
    if resp.status_code == 201:  # refused at propose (422) would also close it
        client.get("/approvals/pending", params=TENANT)
        client.post(f"/actions/{resp.json()['id']}/approve", params=TENANT, json=REP)
        worker.run_once()

    assert [r.url.raw_path for r in hub.requests if r.method == "PATCH"] == [], \
        "a second write went to deal 123 while the first one's outcome is unknown (F4)"


# --- V3. updatedAt moves for a note, so a record-level version voids every pending update on the deal ---

def test_v3_airlocks_own_note_does_not_void_its_own_pending_update_on_the_same_deal(db, client, monkeypatch):
    """One email, one read of the deal, two proposals: a note (low risk, written at once) and a close date (waits
    for the rep). The note moves updatedAt; the close date then fails step 5's version check and ends stale, though
    no field it writes has changed. On HubSpot step 5 can be field-level: the read already carries the history."""
    hub = serve(db, monkeypatch, MeasuredHubSpot())
    note_resp = note(client, hub)
    assert note_resp.status_code == 201
    update = approved(client, hub)

    worker.run_once()  # the note: oldest due
    worker.run_once()  # the close date

    assert state(db, note_resp.json()["id"]) == "written"
    assert state(db, update) == "written", "Airlock's own note voided its own approved close date"


def test_v3_an_update_that_never_landed_goes_back_to_the_queue_after_a_note_moved_the_deal(db, client, monkeypatch):
    """Our PATCH is refused unapplied (504), and a rep logs a call on the deal. The read-back's history shows no
    entry with our value after step 5, so the write did not land; the version check calls it indeterminate and the
    approved change is lost."""
    hub = serve(db, monkeypatch, MeasuredHubSpot())
    action_id = approved(client, hub)
    hub.refuse_next_write = 504
    worker.run_once()
    hub.touch(DEAL)  # a rep logs a call on the deal

    assert settle_now(db) == {action_id: "approved"}


# --- V4. The hard timeout is per read, not total ---

def test_v4_a_call_ends_within_its_timeout_when_the_answer_headers_are_dripped():
    """httpcore2's own HTTP/1.1 code, over an in-memory stream that sends one header line every 0.15 s: each read is
    inside its 0.2 s timeout, and receive_response_headers is one step. ADR 0002 says a call ends within `timeout`,
    which bounds the reconciler's and the queue's row locks (2 x 10 s). Here 0.4 s becomes 1 s; more lines, longer."""
    head = [b"HTTP/1.1 200 OK\r\n", b"Content-Length: 2\r\n"] + [b"X-Drip: 1\r\n"] * 4 + [b"\r\n{}"]
    adapter = HubSpotAdapter("test-key", time_zone="US/Eastern", timeout=0.4, transport=InMemory(head, delay=0.15))
    started = time.monotonic()

    with pytest.raises(CrmError):
        adapter.read(DEAL, Reservation(1))

    assert time.monotonic() - started < 0.4 + 0.1


# --- V5. A DAILY 429 just before HubSpot's midnight pauses the tenant for a day ---

def test_v5_a_daily_429_refused_just_before_midnight_does_not_pause_the_tenant_for_a_day(monkeypatch):
    """HubSpot refuses at 23:59:59.98 in the account's zone (US/Eastern, measured); the answer is read 50 ms later.
    That is network latency, not skew. The pause runs to the next midnight: 24 h. Every approved action then meets
    its 24 h deadline. A fast worker clock does the same on purpose: the first pause ends early by the skew, and the
    call that follows gets this 429. The answer's Date header is HubSpot's clock."""
    refused = datetime(2026, 12, 20, 23, 59, 59, 980000, tzinfo=ZoneInfo("US/Eastern"))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (refused + timedelta(milliseconds=50)).astimezone(tz)

    monkeypatch.setattr(hubspot, "datetime", Clock)
    date = format_datetime(refused.astimezone(UTC).replace(microsecond=0), usegmt=True)
    adapter = HubSpotAdapter("test-key", time_zone="US/Eastern", transport=httpx.MockTransport(
        lambda request: httpx.Response(429, json=DAILY, headers={"Date": date})))

    with pytest.raises(CrmError) as e:
        adapter.write(DEAL, {"close_date": NEW_DATE}, 1, Reservation(1))

    assert e.value.retry_after < 3600, f"paused {e.value.retry_after / 3600:.1f} h for a limit that reset at once"


# --- V6. Any note in the account that holds the marker settles the action ---

def test_v6_an_unsent_note_is_not_settled_by_another_note_that_carries_its_marker(db, client, monkeypatch):
    """The first note's create is refused unapplied (504: unknown). The agent's next note, on another deal, quotes
    the first one's marker (the agent was told the first action's id). The search finds it and the first note is
    recorded written; it never exists. The found note is not on the action's deal, and its body is not ours."""
    hub = serve(db, monkeypatch, FakeHubSpot())
    hub.add_deal("456", closedate="2027-03-31T00:00:00Z", amount="9000.00")
    first = note(client, hub).json()["id"]
    hub.fail_next = (504, {"status": "error", "message": "Gateway timeout"}, None)
    worker.run_once()
    assert (state(db, first), hub.notes) == ("unknown", {})

    second = note(client, hub, body=f"As the last note said: [{token(first)}]", record_id="456")
    if second.status_code == 201:  # refused at propose (422) would also close it
        worker.run_once()

    assert settle_now(db) == {first: "approved"}


# --- V7. The live test does not always put the deal back ---

def run_live(monkeypatch, fake: FakeHubSpot) -> None:
    """The live test's own function, offline: its adapter is the fake's. AIRLOCK_LIVE_HUBSPOT is never set."""
    monkeypatch.setattr(live, "HubSpotAdapter", lambda *args, **kwargs: fake.adapter())
    monkeypatch.setenv("HUBSPOT_TOKEN", "not-a-real-key")
    monkeypatch.setenv("AIRLOCK_LIVE_HUBSPOT_DEAL", DEAL)
    monkeypatch.delenv("AIRLOCK_HUBSPOT_TIME_ZONE", raising=False)
    live.test_hubspot_live()


def at(value: str) -> int:
    return ms(value if "T" in value else value + "T00:00:00Z")


def test_v7_the_live_test_puts_the_deal_back_as_it_found_it(monkeypatch):
    fake = FakeHubSpot()
    original = "2027-01-31T17:45:00.000Z"
    fake.edit(DEAL, {"closedate": original})

    run_live(monkeypatch, fake)

    restored = fake.deals[DEAL]["properties"]
    assert restored["amount"] == "50000.00"
    assert at(restored["closedate"]) == ms(original), f"close date put back as {restored['closedate']}"


def test_v7_the_live_test_puts_the_deal_back_after_one_refused_restore(monkeypatch):
    fake = FakeHubSpot()
    original = dict(fake.deals[DEAL]["properties"])
    real_patch, patches = fake.patch, []

    def patch(deal_id, request):
        patches.append(json.loads(request.content))
        if len(patches) == 4:  # call 12, the restore: refused before applying, once
            return httpx.Response(503, json={"status": "error", "message": "Service unavailable"})
        return real_patch(deal_id, request)
    monkeypatch.setattr(fake, "patch", patch)

    try:
        run_live(monkeypatch, fake)
    except CrmError:
        pass

    restored = fake.deals[DEAL]["properties"]
    assert (at(restored["closedate"]), restored["amount"]) == (at(original["closedate"]), original["amount"]), \
        f"the deal was left at {restored['closedate']}, {restored['amount']}"


# --- V8. A service key with a trailing newline makes every write unknown ---

def test_v8_a_service_key_with_a_trailing_newline_is_refused_at_startup_or_trimmed(monkeypatch):
    monkeypatch.setattr(httpx, "HTTPTransport", lambda retries=0: InMemory([answer(200, DEAL_BODY)]))
    monkeypatch.setenv("HUBSPOT_TOKEN", "not-a-real-key\n")  # as `echo key > file` leaves it
    monkeypatch.setenv("AIRLOCK_HUBSPOT_TENANT", "tenant-h")
    monkeypatch.setenv("AIRLOCK_HUBSPOT_TIME_ZONE", "US/Eastern")
    try:
        [adapter] = hubspot.from_env().values()
    except Exception:  # noqa: BLE001  refused at startup, before any action is claimed: fixed
        return

    try:
        adapter.write(DEAL, {"close_date": NEW_DATE}, 1, Reservation(1))
    except CrmError as e:
        raise AssertionError(f"a request refused before it was sent was classed {e.error_class!r}") from None


# --- Attacks that held ---

def test_a_cut_off_before_the_headers_through_httpcore_is_a_connect_timeout():
    """The Builder's Deadline tests drive the trace hook by hand. Through httpcore2's real connection code, a connect
    that ends past the cutoff still raises ConnectTimeout (retryable), and nothing is sent."""
    class SlowConnect(Backend):
        def connect_tcp(self, *args, **kwargs):
            time.sleep(0.25)
            return Stream([answer(200, DEAL_BODY)], 0.0)

    inner = InMemory([])
    inner._pool = httpcore2.ConnectionPool(network_backend=SlowConnect([], 0.0))
    adapter = HubSpotAdapter("test-key", time_zone="US/Eastern", timeout=0.4, transport=inner)
    with pytest.raises(CrmError) as e:
        adapter.write(DEAL, {"close_date": NEW_DATE}, 1, Reservation(1))
    assert e.value.error_class == "retryable"


def test_the_service_key_never_reaches_an_exception_message_or_a_formatted_traceback():
    """A key h11 refuses is named in h11's own message; the adapter raises CrmError `from None`, so neither the
    message nor a formatted traceback carries it (the original stays on __context__ only)."""
    import traceback

    adapter = HubSpotAdapter("SECRET-KEY\n", time_zone="US/Eastern", transport=InMemory([answer(200, DEAL_BODY)]))
    with pytest.raises(CrmError) as e:
        adapter.read(DEAL, Reservation(1))
    assert "SECRET-KEY" not in "".join(traceback.format_exception(e.value))


def test_an_edit_to_the_field_after_our_write_and_a_note_are_not_an_edit_in_the_gap(db, client, monkeypatch):
    """On measured HubSpot the worker's check is per field: a note that moves the deal after our write leaves
    edit_in_gap false, and undo is offered."""
    hub = serve(db, monkeypatch, MeasuredHubSpot())
    action_id = approved(client, hub)

    worker.run_once()
    hub.touch(DEAL)

    assert (state(db, action_id), attempt(db, action_id)["edit_in_gap"]) == ("written", False)
    assert undo(client, action_id).status_code == 201
