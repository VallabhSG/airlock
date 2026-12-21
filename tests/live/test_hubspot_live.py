"""Opt-in: the HubSpot adapter against a real HubSpot developer test account (ADR 0002, "what only the live test can
settle"). It calls HubSpot, so it is skipped unless HUBSPOT_TOKEN is set, AIRLOCK_LIVE_HUBSPOT=1, and
AIRLOCK_LIVE_HUBSPOT_DEAL names a deal in that account it may change (its close date and amount are put back at the
end, exactly as read, and checked). Ask Vallabh before setting AIRLOCK_LIVE_HUBSPOT. Run with -s for the measurements.

Every call, in order (at most 75: 71 for steps 1 to 12, 4 kept apart for 13 and 14; scopes as HubSpot's docs list
them). The adapter is built with the account's time zone from step 1, as production is configured. This is where the
configured zone (AIRLOCK_HUBSPOT_TIME_ZONE, if set) is checked against the account's: from_env() calls nothing.
  1. GET   /account-info/2026-09/details                                     the account's time zone (oauth)
  2. GET   /crm/objects/2026-09/deals/{deal}?properties=closedate,amount
                                        &propertiesWithHistory=closedate,amount        crm.objects.deals.read
  3. GET   /crm/objects/2026-09/deals/{deal}?properties=closedate,amount  (the raw values to put back)
  4. PATCH /crm/objects/2026-09/deals/{deal}  closedate (another writer, in the gap)   crm.objects.deals.write
  5. PATCH /crm/objects/2026-09/deals/{deal}  closedate and amount (ours)              crm.objects.deals.write
  6. GET   the deal with history: anyone else since step 4? (expect no)             crm.objects.deals.read
  7. GET   the deal with history: anyone else since step 2? (expect yes: step 4)    crm.objects.deals.read
  8. PATCH the same close date and amount again (a history entry? updatedAt moved?) crm.objects.deals.write
  9. GET   the deal with history: closedate as stored (printed), noon of the intended date in the account's zone
           (asserted), and our entry's sourceId (printed)                            crm.objects.deals.read
 10. POST  /crm/objects/2026-09/notes  with a marker, associated to the deal (214)   crm.objects.contacts.write
 11. POST  /crm/objects/2026-09/notes/search  body token and associations.deal, 200 a page,
           every 2 s until found, at most 60 (a next page only past 200 matches)     crm.objects.contacts.read
 12. GET   the deal with history: did our note move updatedAt, or the fields?      crm.objects.deals.read
 13. PATCH the original close date and amount back, as read at step 3, up to 3 tries crm.objects.deals.write
 14. GET   as step 3: the deal reads back exactly as before                          crm.objects.deals.read
"""

import os
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from airlock.crm import CrmError, Reservation
from airlock.hubspot import DEALS, OUR_SOURCE, HubSpotAdapter, deal_id, service_key

pytestmark = pytest.mark.skipif(
    not (os.environ.get("HUBSPOT_TOKEN") and os.environ.get("AIRLOCK_LIVE_HUBSPOT") == "1"
         and os.environ.get("AIRLOCK_LIVE_HUBSPOT_DEAL")),
    reason="calls HubSpot: needs HUBSPOT_TOKEN, AIRLOCK_LIVE_HUBSPOT=1 and AIRLOCK_LIVE_HUBSPOT_DEAL"
           " (ask Vallabh first)",
)

OTHER, OURS = {"close_date": "2031-01-15"}, {"close_date": "2031-02-15", "amount": "12345.67"}
RESTORE_TRIES = 3


def raw(hub: HubSpotAdapter, deal: str, budget: Reservation) -> dict:
    """The deal's close date and amount exactly as HubSpot holds them (Airlock's own read keeps only the UTC date)."""
    body = hub._call("GET", f"{DEALS}/{deal_id(deal)}", budget, params={"properties": "closedate,amount"})
    return {"close_date": body["properties"].get("closedate"), "amount": body["properties"].get("amount")}


def put_back(hub: HubSpotAdapter, deal: str, original: dict, budget: Reservation) -> None:
    """Write the original values back (an idempotent write, so retried), or fail loudly with what to set by hand. The
    adapter sends a value read from HubSpot as it was, and "" for none."""
    for attempt in range(1, RESTORE_TRIES + 1):
        try:
            hub.write(deal, original, None, budget)
            return
        except CrmError as e:
            if e.error_class in ("auth", "permanent") or attempt == RESTORE_TRIES:
                pytest.fail(f"DEAL {deal} WAS NOT PUT BACK ({e}): set closedate={original['close_date']!r} and "
                            f"amount={original['amount']!r} in HubSpot by hand")
            time.sleep(2)


def test_hubspot_live():
    deal = os.environ["AIRLOCK_LIVE_HUBSPOT_DEAL"]
    configured, key = os.environ.get("AIRLOCK_HUBSPOT_TIME_ZONE"), service_key(os.environ["HUBSPOT_TOKEN"])
    budget, restoring = Reservation(71), Reservation(RESTORE_TRIES + 1)  # the restore never waits on the search's calls

    zone = HubSpotAdapter(key, time_zone=configured or "UTC").account_time_zone(budget)  # 1
    print(f"account time zone: {zone}")
    assert configured in (None, zone), "AIRLOCK_HUBSPOT_TIME_ZONE differs from the account's setting"
    hub = HubSpotAdapter(key, time_zone=zone)

    before = hub.read(deal, budget)  # 2
    original = raw(hub, deal, budget)  # 3
    try:
        since = before.version_for(OURS)
        other = hub.write(deal, OTHER, since, budget)  # 4
        started = time.monotonic()
        ours = hub.write(deal, OURS, other.version, budget)  # 5
        print(f"write took {time.monotonic() - started:.2f} s")
        assert {field: ours.fields[field] for field in OURS} == OURS, "values do not round-trip as written"
        assert hub.changed_by_others(deal, OURS, other.version, ours, budget) is False, \
            "our own entry was not recognised (its timestamp, value or sourceType)"  # 6
        assert hub.changed_by_others(deal, OURS, since, ours, budget) is True  # 7

        again = hub.write(deal, OURS, ours.version, budget)  # 8
        after = hub.read(deal, budget)  # 9
        mine = [entry for entry in after.history["close_date"] if entry[0] == ours.version]
        print(f"our write's history entry: {mine} (sourceType expected {OUR_SOURCE})")
        print(f"our entry's sourceId: {[entry[3] for entry in mine]}")
        print(f"a same-value write left a history entry: {after.version_for(OURS) != ours.version}")
        print(f"a same-value write moved updatedAt: {again.version != ours.version}")
        stored = after.raw["close_date"]
        print(f"closedate as HubSpot stores {OURS['close_date']!r}: {stored!r}")
        assert after.fields["close_date"] == OURS["close_date"], "the close date reads back as another day"
        local = datetime.fromisoformat(stored).astimezone(ZoneInfo(zone))
        assert (local.date().isoformat(), local.hour, local.minute) == (OURS["close_date"], 12, 0), \
            f"not stored as noon in {zone}: {local}"

        marker = str(uuid.uuid4())
        hub.write(deal, {"note": {"body": "Airlock live test note.", "marker": marker}}, None, budget)  # 10
        created, found = time.monotonic(), None
        for _ in range(60):  # 11
            found = hub.find_marker(deal, marker, budget)
            if found:
                break
            time.sleep(2)
        lag = time.monotonic() - created
        print(f"search found the marker after {lag:.1f} s (settle_delay {hub.settle_delay} s)")
        assert found and lag < hub.settle_delay, \
            "not found within the settle delay: search lag, the associations.deal filter, or a changed note body"

        noted = hub.read(deal, budget)  # 12
        print(f"our note moved the deal's updatedAt: {noted.version != after.version}")
        assert noted.version_for(OURS) == after.version_for(OURS), "a note changed the fields' version"
    finally:
        put_back(hub, deal, original, restoring)  # 13
        assert raw(hub, deal, restoring) == original, "the deal does not read back as it was before the test"  # 14
