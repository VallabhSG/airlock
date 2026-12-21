"""The API budget (design step 4, guarantee 5): no CRM call without a reservation, and tenant pauses.

One ledger row per (tenant, CRM): a window (`window_start`, `window_seconds`), a `call_limit` per window, the calls
`used` in it, and `paused_until`. A reservation is a row in budget_reservations; what is reserved is the sum of the
live rows (0004 says which are live). Every change to a tenant's budget takes that tenant's advisory lock for its
transaction first. reserve(), release(), unpause() and set_budget() run in a transaction of their own; pause_on(),
paused() and refill_in() run in the caller's, so a pause or a release commits with the action change it belongs to.

The lock order: an action's row, then the tenant's lock. A transaction holding the tenant's lock waits for an action
row only in _wake(), and only for an `approved` row; no transaction holds an `approved` row while it waits for the
tenant's lock (the worker locks a row only while it is still its `claimed` one, the reconciler an `unknown` one, the
approval queue a `pending_approval` one). So the two never deadlock.

A tenant with no ledger row makes no call: it fails closed. Its proposals are refused (409 `no_budget`, U4), and
for any action it has anyway the worker does not claim it, its deadline ends the wait, and alarms.check() reports it.
"No row, no limit" is more convenient, but it turns a typo in a tenant id or a forgotten setup step into unlimited
calls that nobody notices; failing closed turns the same mistake into a refused proposal. An operator makes the row
with set_budget() (PUT /budget). A pause also needs a row to live in.
"""

import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg

from airlock import audit
from airlock.actions import Refused
from airlock.crm import CHECK_CALLS, CrmError, Reservation
from airlock.db import connect

HOLD_SECONDS = 60.0  # how long a reservation with no lease (reconciler, approval queue) counts if never given back
POLL_SECONDS = 0.1  # how often reserve() looks again while it waits
PAUSE_SECONDS = 60.0  # a 429 that names no retry_after pauses the tenant this long


def _hold(conn: psycopg.Connection, tenant_id: str, crm: str):
    """Hold the tenant's budget for this transaction: take its lock, read the clock as it is once held (now() is
    when the transaction began, before any wait for the lock), and start a new window if the last one has ended.
    Returns that clock reading.

    The new window is the one that holds that reading on the last window's schedule (date_bin: its start plus a whole
    number of windows), not one starting at the reading, so after an idle spell the boundaries do not drift (U3)."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))", (tenant_id, crm))
    t = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
    conn.execute("UPDATE budget_ledger"
                 "   SET window_start = date_bin(make_interval(secs => window_seconds), %(t)s, window_start), used = 0"
                 " WHERE tenant_id = %(tenant)s AND crm = %(crm)s"
                 "   AND window_start + make_interval(secs => window_seconds) <= %(t)s",
                 {"t": t, "tenant": tenant_id, "crm": crm})
    return t


def reserve(action: dict, units: int, *, wait: float = 0.0) -> Reservation | None:
    """Reserve `units` CRM calls for the action's tenant and CRM. None if the tenant has no ledger row, is paused,
    or has no `units` free in its window, or if the action's lease (a worker's claim) is over.

    With `wait`, it looks again every POLL_SECONDS for up to `wait` seconds while units held by other callers could
    still come back; a spent window, a pause, a missing row or a lease that is over is answered at once. The reservation counts until the
    action's lease ends (a worker's claim; HOLD_SECONDS for a caller with no lease), and only while the action is not
    claimed again (F11); one its holder never gave back then counts as spent until its window ends (U1). Give it back
    with release() once its calls are made.
    """
    give_up = time.monotonic() + wait
    while True:
        reservation, worth_waiting = _try_reserve(action, units)
        if reservation or not worth_waiting or time.monotonic() >= give_up:
            return reservation
        time.sleep(POLL_SECONDS)


def _try_reserve(action: dict, units: int) -> tuple[Reservation | None, bool]:
    """One try. Returns the reservation or None, and whether a later try in this window could succeed."""
    tenant = {"tenant": action["tenant_id"], "crm": action["crm"]}
    with connect() as conn, conn.transaction():
        t = _hold(conn, action["tenant_id"], action["crm"])
        # A claim whose lease is over gets nothing: its row would be dead when made, and in a window that began after
        # the lease ended the next reservation would drop it uncharged while its holder still made its call.
        if action["lease_expires_at"] is not None and action["lease_expires_at"] <= t:
            return None, False
        held = _held(conn, action["tenant_id"], action["crm"], t)
        ledger = conn.execute("SELECT call_limit, used, coalesce(paused_until > %(t)s, false) AS paused"
                              " FROM budget_ledger WHERE tenant_id = %(tenant)s AND crm = %(crm)s",
                              tenant | {"t": t}).fetchone()
        if ledger is None or ledger["paused"]:
            return None, False
        if ledger["used"] + held + units > ledger["call_limit"]:
            return None, ledger["used"] + units <= ledger["call_limit"]  # only held units can come back
        row = conn.execute(
            "INSERT INTO budget_reservations (tenant_id, crm, action_id, lease_epoch, units, expires_at)"
            " VALUES (%(tenant)s, %(crm)s, %(id)s, %(epoch)s, %(units)s,"
            "         coalesce(%(lease_ends)s, %(t)s + make_interval(secs => %(hold)s)))"
            " RETURNING id",
            tenant | {"id": action["id"], "epoch": action["lease_epoch"], "units": units, "t": t,
                      "lease_ends": action["lease_expires_at"], "hold": HOLD_SECONDS},
        ).fetchone()
    return Reservation(units, id=row["id"]), False


def _held(conn: psycopg.Connection, tenant_id: str, crm: str, t, *, besides=None) -> int:
    """The units the tenant's live reservations hold at `t` (the clock read by _hold), leaving out action `besides`'s.
    reserve() and refill_in() both count through this, so they cannot disagree about what is free.

    Dead rows go first: expired, or made under a lease that is over because the action was claimed again (F11). Their
    units are not given back: the holder may have made its calls and died before release() (U1). They count as used
    in the window the row died in, and a row that died before this window began is dropped (F11)."""
    where = {"tenant": tenant_id, "crm": crm, "t": t, "besides": besides}
    conn.execute("WITH dead AS (DELETE FROM budget_reservations r WHERE tenant_id = %(tenant)s AND crm = %(crm)s"
                 "               AND (expires_at <= %(t)s OR EXISTS (SELECT 1 FROM actions a"
                 "                                                   WHERE a.id = r.action_id"
                 "                                                     AND a.lease_epoch <> r.lease_epoch))"
                 "              RETURNING units, least(expires_at, %(t)s) AS died_at)"
                 " UPDATE budget_ledger l"
                 "    SET used = used + (SELECT coalesce(sum(units), 0) FROM dead WHERE died_at >= l.window_start)"
                 "  WHERE tenant_id = %(tenant)s AND crm = %(crm)s", where)
    return conn.execute("SELECT coalesce(sum(units), 0) AS n FROM budget_reservations"
                        " WHERE tenant_id = %(tenant)s AND crm = %(crm)s"
                        "   AND action_id IS DISTINCT FROM %(besides)s", where).fetchone()["n"]


def release(action: dict, reservation: Reservation) -> None:
    """Give a reservation back once its calls are made: the units not spent are free again, and the spent ones
    count in the current window's `used`. Call it once, after the caller's own transaction has ended.

    A caller that dies never gets here: its row dies, and reserve() counts all its units as used (U1). A slow caller
    whose row died before it got here adds its spent calls on top of those: an over-count, never an under-count.
    """
    with connect() as conn, conn.transaction():
        _hold(conn, action["tenant_id"], action["crm"])
        conn.execute("DELETE FROM budget_reservations WHERE id = %s", (reservation.id,))
        conn.execute("UPDATE budget_ledger SET used = used + %s WHERE tenant_id = %s AND crm = %s",
                     (reservation.spent, action["tenant_id"], action["crm"]))


def paused(conn: psycopg.Connection, action: dict) -> bool:
    """Whether the action's tenant is paused on its CRM (or has no ledger row), by the clock read once the tenant's
    lock is held. It takes that lock in the caller's transaction, so an unpause either committed first, and this says
    no, or waits for the caller to commit and then wakes what it released (step 6, U2). Lock the action's row first."""
    t = _hold(conn, action["tenant_id"], action["crm"])
    return conn.execute("SELECT NOT EXISTS (SELECT 1 FROM budget_ledger WHERE tenant_id = %s AND crm = %s"
                        "   AND (paused_until IS NULL OR paused_until <= %s)) AS paused",
                        (action["tenant_id"], action["crm"], t)).fetchone()["paused"]


def refill_in(conn: psycopg.Connection, action: dict, units: int) -> float:
    """Seconds from now() until a claimed action that sent nothing (step 4 found no `units`, or step 6 found the
    tenant paused) could be served, so that it is not claimed again before. The caller moves it back to `approved`
    in the same transaction, having locked its row first.

    It takes the tenant's lock in that transaction, so set_budget() and unpause() either committed before it reads
    the ledger, and it sees their change, or wait for the caller to commit and then wake the action. By the clock read
    once the lock is held: while the tenant is paused, the pause's end if the window has room for `units` (U5; at once
    for an auth pause, which the claim skips until unpause); otherwise at once if `units` are free (other actions'
    live reservations held, dead ones charged or dropped, by _held as reserve() counts them); otherwise when the
    window refills.
    """
    t = _hold(conn, action["tenant_id"], action["crm"])
    held = _held(conn, action["tenant_id"], action["crm"], t, besides=action["id"])
    row = conn.execute(
        "SELECT extract(epoch FROM CASE"
        "         WHEN paused_until > %(t)s AND used + %(units)s <= call_limit"
        "             THEN coalesce(nullif(paused_until, 'infinity'), %(t)s)"
        "         WHEN paused_until > %(t)s OR used + %(units)s + %(held)s > call_limit"
        "             THEN window_start + make_interval(secs => window_seconds)"
        "         ELSE %(t)s END - now()) AS secs"
        " FROM budget_ledger WHERE tenant_id = %(tenant)s AND crm = %(crm)s",
        {"units": units, "held": held, "tenant": action["tenant_id"], "crm": action["crm"], "t": t}).fetchone()
    return max(float(row["secs"]), 0.0) if row else 0.0


def pause_on(action: dict, error: CrmError, *, actor: str, conn: psycopg.Connection | None = None) -> None:
    """A 429 pauses the action's tenant and CRM for the error's retry_after (PAUSE_SECONDS if it named none); a 401
    or 403 pauses it until an operator lifts it (unpause). Any other error pauses nothing. A pause is never shortened.

    The ledger change and its audit row are one transaction (F13): `conn`'s, when the caller passes the transaction
    that records what the error did to the action, so the outcome never commits without the pause (a crash between
    two commits would leave the tenant running into the error); else one of its own. Lock the action's row first."""
    if error.error_class == "auth":
        seconds = None
    elif error.status == 429:
        seconds = error.retry_after or PAUSE_SECONDS
    else:
        return
    if conn is None:
        with connect() as own, own.transaction():
            return pause_on(action, error, actor=actor, conn=own)
    tenant_id, crm = action["tenant_id"], action["crm"]
    t = _hold(conn, tenant_id, crm)
    # 'infinity' is later than every time, so `paused_until > now()` holds until someone clears it. (psycopg
    # cannot load it into a datetime: compare it in SQL, never select it.)
    until = "infinity" if seconds is None else t + timedelta(seconds=seconds)
    changed = conn.execute(
        "UPDATE budget_ledger SET paused_until = %(until)s::timestamptz"
        " WHERE tenant_id = %(tenant)s AND crm = %(crm)s"
        "   AND (paused_until IS NULL OR paused_until < %(until)s::timestamptz) RETURNING 1",
        {"until": until, "tenant": tenant_id, "crm": crm}).fetchone()
    if changed:
        retry = {} if seconds is None else {"retry_after": seconds}
        audit.write(conn, tenant_id=tenant_id, action_id=None, actor=actor, event="paused",
                    from_state=None, to_state=None, crm=crm, status=error.status, **retry)


def unpause(tenant_id: str, crm: str, user_id: str) -> None:
    """POST /budget/unpause: an operator lifts the tenant's pause, typically an auth pause once the credentials are
    fixed. Raises Refused: 404 no ledger row for this tenant and CRM, 409 `not_paused`."""
    with connect() as conn, conn.transaction():
        t = _hold(conn, tenant_id, crm)
        ledger = conn.execute("SELECT coalesce(paused_until > %s, false) AS paused,"
                              "       nullif(paused_until, 'infinity') AS ends"
                              " FROM budget_ledger WHERE tenant_id = %s AND crm = %s", (t, tenant_id, crm)).fetchone()
        if ledger is None:
            raise Refused(404, "not_found")
        if not ledger["paused"]:
            raise Refused(409, "not_paused")
        # What the pause held back is due now (U5): each action that would have come back by the pause's end. For an
        # auth pause, which never ends, that is every waiting action, so one released for a 429 that the auth pause
        # overrode is woken too, and reserve() sends back any that waits for its window.
        _wake(conn, tenant_id, crm, t, until=ledger["ends"])
        conn.execute("UPDATE budget_ledger SET paused_until = NULL WHERE tenant_id = %s AND crm = %s", (tenant_id, crm))
        audit.write(conn, tenant_id=tenant_id, action_id=None, actor=f"user:{user_id}", event="unpaused",
                    from_state=None, to_state=None, crm=crm)


def set_budget(tenant_id: str, crm: str, user_id: str, call_limit: int, window_seconds: int,
               time_zone: str | None = None) -> None:
    """PUT /budget: an operator sets the tenant's budget on this CRM, `call_limit` calls per `window_seconds` (U4).
    A new row's window starts now. A changed row keeps the calls already used in its window, so a change never hands
    out calls already made: a new limit keeps the window, and a new length starts a new window now that carries them.
    (Kept, the old start with a shorter length could put the window's end in the past, and the next _hold() would roll
    over to a fresh window with nothing used.) Dead reservations are counted first, in the window they died in, as
    reserve() would; live ones go on counting. Every action waiting for the old budget is due now, even while the
    tenant is paused: the claim skips a paused tenant, so it is served once the pause ends, however it ends. The row,
    the wake and the `budget_set` audit row are one transaction.

    With `time_zone`, the window starts on the schedule anchored at the last midnight in that zone instead of now,
    still carrying `used`: HubSpot's daily limit resets at midnight in the account's time zone (ADR 0002).
    Raises Refused(422, `call_limit_too_low`) for a limit below what one update reserves on this CRM: it would serve
    none, and each one would be claimed and released for nothing until its deadline."""
    if call_limit < 2 + CHECK_CALLS.get(crm, 0):
        raise Refused(422, "call_limit_too_low")
    with connect() as conn, conn.transaction():
        t = _hold(conn, tenant_id, crm)
        _held(conn, tenant_id, crm, t)  # for its sweep of dead rows into `used`, before the window can move past them
        start = t if time_zone is None else anchored(t, window_seconds, time_zone)
        conn.execute("INSERT INTO budget_ledger (tenant_id, crm, window_start, window_seconds, call_limit)"
                     " VALUES (%(tenant)s, %(crm)s, %(start)s, %(secs)s, %(limit)s)"
                     " ON CONFLICT (tenant_id, crm) DO UPDATE"
                     "   SET window_seconds = EXCLUDED.window_seconds, call_limit = EXCLUDED.call_limit,"
                     "       window_start = CASE WHEN budget_ledger.window_seconds = EXCLUDED.window_seconds"
                     "                            AND %(zone)s::text IS NULL"
                     "                           THEN budget_ledger.window_start ELSE EXCLUDED.window_start END",
                     {"tenant": tenant_id, "crm": crm, "start": start, "secs": window_seconds, "limit": call_limit,
                      "zone": time_zone})
        _wake(conn, tenant_id, crm, t)
        zone = {} if time_zone is None else {"time_zone": time_zone}
        audit.write(conn, tenant_id=tenant_id, action_id=None, actor=f"user:{user_id}", event="budget_set",
                    from_state=None, to_state=None, crm=crm, call_limit=call_limit, window_seconds=window_seconds,
                    **zone)


def anchored(t: datetime, window_seconds: int, time_zone: str) -> datetime:
    """The start of the window that holds `t`, on the schedule of `window_seconds` from the last midnight in
    `time_zone` (ADR 0002). In Python, with the zone names HubSpot gives (e.g. US/Eastern), which the Postgres image
    may not have; and in UTC, so each step is exactly `window_seconds`, as _hold()'s date_bin counts them.

    ponytail: a fixed schedule from one midnight is an hour off the local midnight between clock changes (U3); store
    the zone on the row and roll by calendar day if that hour matters."""
    zone = ZoneInfo(time_zone)
    midnight = datetime.combine(t.astimezone(zone).date(), datetime.min.time(), zone).astimezone(UTC)
    step = timedelta(seconds=window_seconds)
    return midnight + (t - midnight) // step * step


def _wake(conn: psycopg.Connection, tenant_id: str, crm: str, t, until=None) -> None:
    """Make due at `t` each `approved` action of the tenant and CRM that waits past `t` and would come back by `until`
    (None: whenever). One that still cannot be served costs a claim and no call: reserve() sends it back to wait.

    It waits for a row another transaction has locked, rather than skip it and leave it waiting: no transaction holds
    an `approved` row while it waits for the tenant's lock (the lock order, at the top of this module), and those
    that lock one (a claim, the reaper, a late approve or queue view) hold it for moments."""
    conn.execute("UPDATE actions SET next_run_at = %(t)s, row_version = row_version + 1"
                 " WHERE tenant_id = %(tenant)s AND crm = %(crm)s AND state = 'approved'"
                 "   AND next_run_at > %(t)s AND next_run_at <= coalesce(%(until)s::timestamptz, 'infinity')",
                 {"t": t, "tenant": tenant_id, "crm": crm, "until": until})
