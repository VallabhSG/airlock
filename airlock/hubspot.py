"""The HubSpot adapter (ADR 0002): a deal's close date and amount, and notes on a deal, over HubSpot's REST API.

    AIRLOCK_ADAPTERS=airlock.hubspot:from_env

One adapter per tenant: each tenant is one HubSpot account with its own service key.
"""

import math
import os
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import httpx2 as httpx

from airlock.crm import RECORD_IDS, CrmError, CrmRecord, ErrorClass, Reservation

BASE_URL = "https://api.hubapi.com"
DEALS = "/crm/objects/2026-09/deals"
NOTES = "/crm/objects/2026-09/notes"
NOTE_TO_DEAL = 214  # HUBSPOT_DEFINED association type, note to deal
FIELDS = {"close_date": "closedate", "amount": "amount"}  # Airlock's field -> the deal property it is
OUR_SOURCE = "INTEGRATION"  # a history entry's sourceType when an app's key wrote it (measured, second live run)
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")  # an agent's close date; any other closedate value was read from HubSpot
SEARCH_PAGE = 200  # the most results one search request returns [16]
BURST_SECONDS = 10.0  # a 429 that is not the daily limit: one rolling 10-second window, unless Retry-After says more
LOCKED_SECONDS = 2.0  # a 423: "Locks will last for 2 seconds"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")  # RFC 6750's token68: what may follow "Bearer "


class HubSpotAdapter:
    name = "hubspot"

    def __init__(self, token: str, *, time_zone: str, timeout: float = 10.0, settle_delay: float = 120.0,
                 transport: httpx.BaseTransport | None = None, base_url: str = BASE_URL):
        self.timeout = timeout  # hard limit on one call, enforced by Deadline below
        self.settle_delay = settle_delay  # must cover search-index lag for a note's marker; the live test measures it
        self.time_zone = ZoneInfo(time_zone)  # the account's setting: its daily limit resets at midnight there
        # The library retries nothing (retries=0 is a connect retry; status codes are never retried) and follows no
        # redirect; a test passes a MockTransport instead of the network.
        self._client = httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {token}"},
                                    transport=Deadline(timeout, transport or httpx.HTTPTransport(retries=0)))

    # --- CrmAdapter ---

    def read(self, record: str, reservation: Reservation) -> CrmRecord:
        """The deal, with the history of the fields Airlock writes: CrmRecord.version_for() reads each field's version
        from it, and changed_by_others() too."""
        props = ",".join(FIELDS.values())
        return deal(self._call("GET", f"{DEALS}/{deal_id(record)}", reservation,
                               params={"properties": props, "propertiesWithHistory": props}),
                    self.time_zone, with_history=True)

    def write(self, record: str, change: dict, expected_version: int | None, reservation: Reservation) -> CrmRecord:
        """HubSpot has no conditional write, so expected_version is not sent: the S1 limit applies (ADR 0002)."""
        if "note" in change:
            note = change["note"]
            created = self._call("POST", NOTES, reservation, json={
                "properties": {"hs_timestamp": str(int(time.time() * 1000)),
                               "hs_note_body": f"{note['body']}\n\n[{token(note['marker'])}]"},
                "associations": [{"to": {"id": deal_id(record)}, "types": [
                    {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": NOTE_TO_DEAL}]}],
            })
            return CrmRecord(record, ms(created["updatedAt"]), {})  # the note's version: a create changes no field
        if change.keys() - FIELDS.keys():
            raise CrmError("permanent")  # a field with no HubSpot property; nothing was sent
        properties = {FIELDS[field]: sent(field, value, self.time_zone) for field, value in change.items()}
        return deal(self._call("PATCH", f"{DEALS}/{deal_id(record)}", reservation, json={"properties": properties}),
                    self.time_zone, unreadable="unknown")  # applied, so an answer we cannot read is unknown (F3)

    def find_marker(self, record: str, key: str, reservation: Reservation) -> dict | None:
        """The note on this deal whose body ends with this action's marker, as write() ends every note. A note that
        only quotes the marker, or one on another deal, is not ours. Search lags writes by "a few moments", which the
        settle delay covers: the reconciler searches only after it.

        Every result is checked, page after page, until ours or the last page. Each page is a call: one the reservation
        cannot pay for is not made, and the "no reservation, no call" error is raised rather than an answer of "not
        there", which would make the reconciler create the note again."""
        ending = f"[{token(key)}]"
        query = {"filterGroups": [{"filters": [
                     {"propertyName": "hs_note_body", "operator": "CONTAINS_TOKEN", "value": token(key)},
                     {"propertyName": "associations.deal", "operator": "EQ", "value": deal_id(record)}]}],
                 "properties": ["hs_note_body"], "limit": SEARCH_PAGE}
        while True:
            page = self._call("POST", f"{NOTES}/search", reservation, json=query)
            for note in page["results"]:
                body = note["properties"].get("hs_note_body") or ""
                if body.rstrip().endswith(ending):
                    return {"note_id": note["id"], "body": body, "marker": key}
            query["after"] = (page.get("paging") or {}).get("next", {}).get("after")
            if query["after"] is None:
                return None

    def changed_by_others(self, record: str, change: dict, since: int, ours: CrmRecord,
                          reservation: Reservation) -> bool:
        """From each written field's property history, after a write (one call reads it). Our own entry is the one at
        the timestamp our write returned (measured: equal to the updatedAt it answered), holding our value, written by
        an app. If there is none, our write changed nothing: the field already held our value, which someone else set
        in the gap. Any other entry after `since` and up to our write is someone else's.

        The source is checked too because a write that changes nothing leaves updatedAt where it was (measured): the
        timestamp our write returns is then that of the last change before it, perhaps a person typing our value. Not
        yet the sourceId: another app that typed our value passes for us (ADR 0002, a stated limit).

        A read-back (the reconciler) carries no timestamp of our write, so no entry can be told for ours: yes."""
        if ours.history is not None:
            return True
        history = self.read(record, reservation).history
        for field, value in change.items():
            in_gap = [entry[:3] for entry in history.get(field, []) if since < entry[0] <= ours.version]
            if in_gap != [(ours.version, airlock_form(field, value, self.time_zone), OUR_SOURCE)]:  # ours, alone
                return True
        return False

    # --- Not part of CrmAdapter ---

    def account_time_zone(self, reservation: Reservation) -> str:
        """The account's time zone setting, to configure the adapter with (the live test checks it)."""
        return self._call("GET", "/account-info/2026-09/details", reservation)["timeZone"]

    def until_midnight(self, now: datetime | None = None) -> float:
        """Seconds from `now` (default: this clock, now) until the next midnight in the account's time zone, when
        HubSpot's daily limit resets. By the timestamps, so a day the clocks change is 23 or 25 hours long."""
        now = (now or datetime.now(UTC)).astimezone(self.time_zone)
        midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), self.time_zone)
        return midnight.timestamp() - now.timestamp()

    def _call(self, method: str, path: str, reservation: Reservation, **kwargs) -> dict:
        reservation.spend()  # no reservation, no call (F12)
        try:
            response = self._client.request(method, path, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise CrmError("retryable") from None  # never left
        except httpx.HTTPError:
            raise CrmError("unknown") from None  # may have left: a write waits for the reconciler, a read retries (S4)
        if not response.is_success:
            raise self._error(response)
        try:
            return response.json()
        except ValueError:
            raise CrmError("unknown", status=response.status_code) from None  # processed, but we cannot tell how

    def _error(self, response: httpx.Response) -> CrmError:
        """Into Airlock's closed set (ADR 0002, Errors)."""
        status = response.status_code
        retry_after = seconds(response.headers.get("Retry-After"))
        if status == 429:
            if policy(response) == "DAILY":  # "resets at midnight based on your time zone setting"
                # The midnight after HubSpot refused, by its clock: a refusal just before midnight read just after it
                # must not wait for the next one.
                wait = self.until_midnight(answered_at(response))
                return CrmError("retryable", status, max(retry_after or 0.0, wait))
            return CrmError("retryable", status, retry_after or BURST_SECONDS)
        if status in (401, 403):
            return CrmError("auth", status)
        if status in (423, 477):  # locked for a moment, or the account is moving data centres: refused, not applied
            return CrmError("retryable", status, retry_after or LOCKED_SECONDS)
        if status >= 500:
            return CrmError("unknown", status)  # a write may have applied (F3); read_class() retries a read (S4)
        return CrmError("permanent", status)  # 400, 404, 409 and the rest: refused (no conditional write, so not stale)


def from_env() -> dict:
    """For AIRLOCK_ADAPTERS: one tenant's HubSpot account, from HUBSPOT_TOKEN (its service key),
    AIRLOCK_HUBSPOT_TENANT and AIRLOCK_HUBSPOT_TIME_ZONE (the account's time zone setting)."""
    # ponytail: one tenant per process; read a file of tenants and their keys when there is a second.
    key, zone = service_key(os.environ["HUBSPOT_TOKEN"]), os.environ["AIRLOCK_HUBSPOT_TIME_ZONE"]
    adapter = HubSpotAdapter(key, time_zone=zone)
    return {(os.environ["AIRLOCK_HUBSPOT_TENANT"], adapter.name): adapter}


def service_key(raw: str) -> str:
    """The service key without the whitespace around it (`echo key > file` leaves a newline). Raises ValueError, which
    stops the process at startup, if it is still not a bearer token: h11 would refuse every request before sending it,
    and each write would wait a day as `unknown`. The message never holds the key."""
    key = raw.strip()
    if not BEARER.fullmatch(key):
        raise ValueError("HUBSPOT_TOKEN is not a well-formed service key")
    return key


class Deadline(httpx.BaseTransport):
    """The adapter's hard timeout, in the transport (DESIGN step 7): the caller has its answer or an error within
    `timeout` seconds, whatever the network or the server does.

    The whole request (DNS, connect, TLS, sending, the headers and the whole body) runs in a thread of its own, and the
    caller waits for it at most `timeout`. Each network step may take half of it, and none starts once the first half
    has gone, so a request the caller has stopped waiting for cannot start sending afterwards, and its thread ends soon
    after. Stopped before the request headers started: ConnectTimeout (retryable). After: ReadTimeout (on a write,
    `unknown`)."""

    def __init__(self, timeout: float, inner: httpx.BaseTransport):
        self.timeout, self.inner = timeout, inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        started = time.monotonic()
        cutoff = started + self.timeout / 2
        sent = False

        def step(event: str, info: dict) -> None:  # httpcore calls this as each network step starts and ends
            nonlocal sent
            if event.endswith(".started") and not event.endswith("response_closed.started") \
                    and time.monotonic() > cutoff:
                raise (httpx.ReadTimeout if sent else httpx.ConnectTimeout)("hard timeout")
            if event.endswith("send_request_headers.started"):
                sent = True  # from here the request may reach the CRM

        def call() -> None:
            nonlocal sent
            try:
                response = self.inner.handle_request(request)
                sent = True  # an answer came, so the request went
                try:
                    content = b"".join(Body(response.stream, cutoff))
                finally:
                    response.stream.close()
                done["response"] = httpx.Response(response.status_code, headers=response.headers,
                                                  stream=httpx.ByteStream(content), extensions=response.extensions)
            except BaseException as e:  # noqa: BLE001  handed to the caller, if it is still waiting
                done["error"] = e

        request.extensions["timeout"] = dict.fromkeys(("connect", "read", "write", "pool"), self.timeout / 2)
        request.extensions["trace"] = step
        done: dict = {}
        worker = threading.Thread(target=call, daemon=True)
        worker.start()
        worker.join(started + self.timeout - time.monotonic())
        if worker.is_alive():
            raise (httpx.ReadTimeout if sent else httpx.ConnectTimeout)("hard timeout")
        if "error" in done:
            raise done["error"]
        return done["response"]

    def close(self) -> None:
        self.inner.close()


class Body:
    """A response body read under the same rule: no read starts after the cutoff."""

    def __init__(self, stream, cutoff: float):
        self.stream, self.cutoff = stream, cutoff

    def __iter__(self):
        chunks = iter(self.stream)
        while True:
            if time.monotonic() > self.cutoff:
                raise httpx.ReadTimeout("hard timeout")
            try:
                chunk = next(chunks)
            except StopIteration:
                return
            yield chunk


def deal_id(record: str) -> str:
    """The record id, if it is one HubSpot issues (crm.RECORD_IDS); otherwise nothing is sent: in a path, `..`, `/`,
    `#` or `?` would reach another object or name this deal twice (F4). POST /actions refuses it first."""
    if not RECORD_IDS["hubspot"].fullmatch(record):
        raise CrmError("permanent")
    return record


def deal(body: dict, zone: ZoneInfo, *, with_history: bool = False,
         unreadable: ErrorClass = "permanent") -> CrmRecord:
    """A deal as Airlock sees it: version `updatedAt` in epoch ms, Airlock's field names and forms, each value as
    HubSpot holds it (`raw`, which an undo puts back), and the fields' history if it was asked for, each entry
    (epoch ms, value, sourceType, sourceId), None for a part HubSpot leaves out (as it may a property with no value).

    A value that cannot be read (a close date in another form) raises CrmError(`unreadable`), never a ValueError,
    which would escape the pipeline as an unexpected error: `permanent` for a read, `unknown` for a write's answer."""
    properties = body.get("properties") or {}
    try:
        fields = {field: airlock_form(field, properties.get(prop), zone) for field, prop in FIELDS.items()}
        history = None
        if with_history:
            past = body.get("propertiesWithHistory") or {}
            history = {field: [(ms(h["timestamp"]), airlock_form(field, h.get("value"), zone), h.get("sourceType"),
                                h.get("sourceId")) for h in past.get(prop, [])]
                       for field, prop in FIELDS.items()}
        version = ms(body["updatedAt"])
    except ValueError as e:
        raise CrmError(unreadable, detail=str(e)) from None  # the message names the property, never the key
    raw = {field: properties.get(prop) for field, prop in FIELDS.items()}
    return CrmRecord(body["id"], version, fields, history, raw)


def airlock_form(field: str, value: str | None, zone: ZoneInfo) -> str | None:
    """A value as Airlock reads and compares it. Empty is None. `closedate` is a datetime: Airlock's close_date is the
    date of that instant in the account's time zone, so an agent's date, written as noon that day there, reads back
    as itself. A date alone (an agent's, as given) is already in this form. Raises ValueError, naming the property, for
    a close date that is not an ISO 8601 time with a zone: another form, or no zone, whose day would hang on this
    machine's zone."""
    if not value:
        return None
    if field != "close_date" or DATE.fullmatch(value):
        return value
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        when = None
    if when is None or when.tzinfo is None:
        raise ValueError(f"{FIELDS[field]} is not an ISO 8601 time with a zone")
    return when.astimezone(zone).date().isoformat()


def sent(field: str, value: str | None, zone: ZoneInfo) -> str:
    """A value as write() sends it. None is "": HubSpot clears a property with an empty string, not null. An agent's
    close date (YYYY-MM-DD) is noon that day in the account's time zone, sent in UTC as ISO 8601. Noon, not midnight:
    midnight is on the day boundary, so if the configured zone is even an hour off the account's (a wrong setting, an
    admin who changes the account's zone later, tz data a version apart), HubSpot shows the day before, and Airlock's
    own read, in the same configured zone, agrees with itself and sees nothing. Noon keeps the day for any error under
    about 11 hours. Any other close date was read from HubSpot (an undo puts it back) and goes back exactly as read."""
    if value is None:
        return ""
    if field == "close_date" and DATE.fullmatch(value):
        noon = datetime.fromisoformat(f"{value}T12:00").replace(tzinfo=zone)
        return noon.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return value


def ms(iso: str) -> int:
    """An ISO 8601 time as epoch milliseconds, exactly (no float rounding)."""
    return (datetime.fromisoformat(iso) - EPOCH) // timedelta(milliseconds=1)


def token(marker: str) -> str:
    """The marker as one alphanumeric token (`airlock` + the action id's hex digits), which search cannot split."""
    return "airlock" + marker.replace("-", "")


def seconds(retry_after: str | None) -> float | None:
    """A Retry-After header given in seconds, at most a day. ponytail: the HTTP-date form is ignored (the default
    pause applies)."""
    try:
        wait = float(retry_after)
    except (TypeError, ValueError):
        return None
    return min(max(wait, 0.0), 86400.0) if math.isfinite(wait) else None


def answered_at(response: httpx.Response) -> datetime | None:
    """When HubSpot answered, by its own clock: the Date header. None without one, and the caller uses its own clock
    (the answer has just arrived)."""
    try:
        when = parsedate_to_datetime(response.headers["Date"])
    except (KeyError, TypeError, ValueError):
        return None
    return when if when.tzinfo else None


def policy(response: httpx.Response) -> str | None:
    """A 429's `policyName` (DAILY, or a 10-second one), if its body says."""
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("policyName") if isinstance(body, dict) else None
