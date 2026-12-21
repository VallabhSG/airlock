"""An in-memory HubSpot for the offline tests, behind httpx's MockTransport: nothing here reaches the network.

Every answer is built by hand in the shape HubSpot's docs give (ADR 0002 lists the pages): a deal with `updatedAt` and,
when asked, `propertiesWithHistory` (newest first); a note created with its association; a search answering `results`;
errors as `{"status": "error", "message", ...}`. Its clock moves one second per change, so versions are timestamps.

As the live runs of 20 Dec 2026 measured (docs/live/): a write of the value a property already holds leaves no history
entry and does not move updatedAt, and a note created on a deal moves the deal's updatedAt.

Modelled on HubSpot's docs, not measured: `closedate` is a datetime, returned in UTC (ISO 8601 with milliseconds); a
search returns `limit` results (10 if not given, at most 200) and a `paging.next.after` for the next page; HubSpot
clears a property with an empty string. Not measured, and modelled as the harder case for Airlock: a date alone is taken
as midnight UTC; a `null` property value is refused; a property with no value is left out of a deal's answer. A history
entry's `sourceId` here is a placeholder per sourceType (SOURCE_IDS); the live test prints what HubSpot gives ours.
"""

import json
import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx2 as httpx
import pytest

from airlock.hubspot import HubSpotAdapter, ms

DEAL, NEW_DATE, REP_DATE = "123", "2027-02-15", "2027-06-30"
ZONE = ZoneInfo("US/Eastern")  # the test account's time zone (measured)
SOURCE_IDS = {"CRM_UI": "person-1", "INTEGRATION": "app-1"}  # a history entry's sourceId, by sourceType; others have none
SEARCH_MAX = 200  # the most results one search request may ask for


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Import into a test module: any request that reaches a real transport fails the test instead of leaving."""
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *_: pytest.fail("a real HTTP request"))


def iso(t: datetime) -> str:
    """A time as HubSpot returns it: in UTC, ISO 8601, milliseconds."""
    return t.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def noon(day: str) -> str:
    """Noon on `day` in the account's time zone, as HubSpot returns it: what the adapter writes for an agent's date,
    so what a person who sets that same value stores."""
    return iso(datetime.combine(date.fromisoformat(day), time(12), ZONE))


class FakeHubSpot:
    def __init__(self):
        self.now = datetime(2026, 12, 1, 10, tzinfo=UTC)
        self.deals: dict[str, dict] = {}  # id -> {"properties", "history": {prop: [(at, value, source)]}, "updatedAt"}
        self.notes: dict[str, dict] = {}  # id -> {"body", "deal"}
        self.requests: list[httpx.Request] = []
        self.searchable = True  # False: the search index has not caught up with the notes made so far
        self.fail_next: tuple | None = None  # one-shot (status, body, headers): refuse the next request, apply nothing
        self.answer_after_apply: int | None = None  # one-shot: apply the next write, then answer this status (a 502)
        self.refuse_next_write: int | None = None  # one-shot: refuse the next write with this status, applying nothing
        self.person_edits_before_next_patch: dict | None = None  # one-shot: a person's edit lands just before ours
        self.add_deal(DEAL, closedate=noon("2027-01-31"), amount="50000.00")

    # --- The world ---

    def tick(self) -> str:
        self.now += timedelta(seconds=1)
        return iso(self.now)

    def add_deal(self, deal_id: str, **props) -> None:
        self.deals[deal_id] = {"properties": {}, "history": {}, "updatedAt": None}
        self.edit(deal_id, props, source="CRM_UI")

    def edit(self, deal_id: str, props: dict, source: str = "CRM_UI") -> str:
        """A change to the deal now: a person in HubSpot's UI by default. Only a property whose value changes gets a
        history entry; if none does, nothing changes, updatedAt included."""
        deal = self.deals[deal_id]
        changed = {prop: stored(prop, value) for prop, value in props.items()
                   if deal["properties"].get(prop) != stored(prop, value)}
        if not changed:
            return deal["updatedAt"]
        at = self.tick()
        for prop, value in changed.items():
            deal["properties"][prop] = value
            deal["history"].setdefault(prop, []).insert(0, (at, value, source))
        deal["updatedAt"] = at
        return at

    def version(self, deal_id: str = DEAL) -> int:
        """The deal's updatedAt in epoch ms."""
        return ms(self.deals[deal_id]["updatedAt"])

    def field_version(self, prop: str = "closedate", deal_id: str = DEAL) -> int:
        """The newest history entry of one property, in epoch ms: what an agent sends as read_version (ADR 0002)."""
        return ms(self.deals[deal_id]["history"][prop][0][0])

    def calls(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.requests]

    def adapter(self, time_zone: str = "US/Eastern", **kwargs) -> HubSpotAdapter:
        return HubSpotAdapter("test-key", time_zone=time_zone, transport=httpx.MockTransport(self.handle), **kwargs)

    # --- The API ---

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_next:
            (status, body, headers), self.fail_next = self.fail_next, None
            return httpx.Response(status, json=body, headers=headers or {})
        path, method = request.url.path, request.method
        if match := re.fullmatch(r"/crm/objects/2026-09/deals/(\w+)", path):
            if match[1] not in self.deals:
                return error(404, "Object not found.")
            return self.patch(match[1], request) if method == "PATCH" else self.get(match[1], request)
        if (method, path) == ("POST", "/crm/objects/2026-09/notes"):
            return self.create_note(request)
        if (method, path) == ("POST", "/crm/objects/2026-09/notes/search"):
            return self.search(request)
        if (method, path) == ("GET", "/account-info/2026-09/details"):
            return httpx.Response(200, json={"portalId": 1, "accountType": "DEVELOPER_TEST", "timeZone": "US/Eastern",
                                             "utcOffset": "-05:00", "utcOffsetMilliseconds": -18000000})
        return error(404, "Not found.")

    def get(self, deal_id: str, request: httpx.Request) -> httpx.Response:
        deal = self.deals[deal_id]
        asked = request.url.params.get("properties", "").split(",")
        body = self.deal_body(deal_id, {p: v for p, v in deal["properties"].items() if p in asked})
        if "propertiesWithHistory" in request.url.params:
            with_history = request.url.params["propertiesWithHistory"].split(",")
            body["propertiesWithHistory"] = {
                prop: [{"value": v, "timestamp": at, "sourceType": source}
                       | ({"sourceId": SOURCE_IDS[source]} if source in SOURCE_IDS else {})
                       for at, v, source in entries]
                for prop, entries in deal["history"].items() if prop in with_history}
        return httpx.Response(200, json=body)

    def patch(self, deal_id: str, request: httpx.Request) -> httpx.Response:
        if self.refuse_next_write:
            (status, self.refuse_next_write) = (self.refuse_next_write, None)
            return error(status, "Refused")
        if self.person_edits_before_next_patch:
            edit, self.person_edits_before_next_patch = self.person_edits_before_next_patch, None
            self.edit(deal_id, edit)
        props = loads(request)["properties"]
        if None in props.values():
            return error(400, "Property values were not valid.")  # a null is refused; "" clears a property
        self.edit(deal_id, props, source="INTEGRATION")
        stored_now = self.deals[deal_id]["properties"]
        return self.after_apply(200, self.deal_body(deal_id, {prop: stored_now[prop] for prop in props}))

    def create_note(self, request: httpx.Request) -> httpx.Response:
        body = loads(request)
        [association] = body["associations"]
        deal_id = association["to"]["id"]
        if deal_id not in self.deals:
            return error(400, "One or more associations are invalid.")
        note_id, at = str(len(self.notes) + 1001), self.tick()
        self.notes[note_id] = {"body": body["properties"]["hs_note_body"], "deal": deal_id,
                               "searchable": self.searchable}
        self.deals[deal_id]["updatedAt"] = at  # measured: the note moves its deal's updatedAt, and no field's history
        return self.after_apply(201, {"id": note_id, "properties": body["properties"], "createdAt": at,
                                      "updatedAt": at, "archived": False})

    def search(self, request: httpx.Request) -> httpx.Response:
        """Notes whose body holds the token, and, if asked (`associations.deal`), that are on that deal: one page of
        `limit` from `after`, with the `after` of the next page if there is one."""
        asked = loads(request)
        limit, start = asked.get("limit", 10), int(asked.get("after", 0))
        if limit > SEARCH_MAX:
            return error(400, f"limit must be at most {SEARCH_MAX}")
        [filters] = [group["filters"] for group in asked["filterGroups"]]
        wanted = {(f["propertyName"], f["operator"]): f["value"] for f in filters}
        word, deal_id = wanted.pop(("hs_note_body", "CONTAINS_TOKEN")), wanted.pop(("associations.deal", "EQ"), None)
        assert not wanted, f"a filter this fake does not know: {wanted}"
        found = [{"id": note_id, "properties": {"hs_note_body": note["body"]}}
                 for note_id, note in self.notes.items()
                 if note["searchable"] and deal_id in (None, note["deal"])
                 and word.lower() in re.findall(r"[a-z0-9]+", note["body"].lower())]
        page = {"total": len(found), "results": found[start:start + limit]}
        if start + limit < len(found):
            page["paging"] = {"next": {"after": str(start + limit)}}
        return httpx.Response(200, json=page)

    def index_catches_up(self) -> None:
        for note in self.notes.values():
            note["searchable"] = True

    def deal_body(self, deal_id: str, props: dict) -> dict:
        updated = self.deals[deal_id]["updatedAt"]
        props = {prop: value for prop, value in props.items() if value}  # a property with no value is left out
        return {"id": deal_id, "properties": props | {"hs_object_id": deal_id, "hs_lastmodifieddate": updated},
                "createdAt": iso(datetime(2026, 11, 1, tzinfo=UTC)), "updatedAt": updated, "archived": False}

    def after_apply(self, status: int, body: dict) -> httpx.Response:
        if self.answer_after_apply:
            status, self.answer_after_apply = self.answer_after_apply, None
            return error(status, "Bad gateway")
        return httpx.Response(status, json=body)


def stored(prop: str, value: str) -> str:
    """A value as HubSpot stores and returns it: closedate is a datetime, an instant returned in UTC, and a date alone is
    midnight UTC (`2027-02-15` is `2027-02-15T00:00:00.000Z`, which US/Eastern calls the 14th)."""
    if prop != "closedate" or not value:
        return value
    return iso(datetime.fromisoformat(value if "T" in value else value + "T00:00:00+00:00"))


def loads(request: httpx.Request) -> dict:
    return json.loads(request.content)


def error(status: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"status": "error", "message": message, "correlationId": "test"})
