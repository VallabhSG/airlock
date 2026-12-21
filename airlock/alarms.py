"""Alarms (design case 16): a tenant and CRM that had work to do in the last window and wrote nothing.

Errors are not the signal: a tenant can fail quietly, with every action released for lack of budget, left waiting
because no worker serves it (no ledger row, a pause, no adapter), or stuck behind an `unknown`. So the alarm asks only
"was there work, and did anything succeed?". An idle tenant has no work, so it raises none. How an alarm reaches a
person is out of scope: check() returns the alarms and records each in the audit log, once per window.
"""

from airlock import audit
from airlock.db import connect

WINDOW_SECONDS = 3600
LOCK_ID = 7_302  # pg advisory lock key: one check() at a time, so two at once record one alarm (U7)
# An audit row's `at` is its transaction's start (now()), but the row is seen only once that transaction commits: a
# try that ends in a long transaction (the reconciler holds one across its read-backs) can commit after a check, with
# a time before it. So tries that ended are looked for this much further back than the window, which covers a
# transaction this long when check() runs once per window. Successes get no margin, so the margin can add an alarm,
# never hide one: a write counts by its attempt's finished_at, stamped by the clock as its outcome is recorded at the
# end of its transaction, so one whose transaction began before the window and committed in it counts, and one that
# committed before the window does not.
# ponytail: a fixed margin, far above the longest such transaction (the reconciler's: two reads within the adapter's
# timeout, plus lock waits); derive it from the adapters' timeouts if one ever comes near it.
MARGIN_SECONDS = 300

# Work in the window: an action due since before it began and still waiting, or a try that ended in it (or in the
# margin before it) without a write (from `claimed` or `unknown` to anything but `written`, or `approved` to `failed`
# at its deadline), whenever it began, so a try that straddles a check is seen by the next one. A try still `claimed`
# or `unknown` has not ended: in flight, it has not failed yet (U8). Success: an action of the same tenant and CRM
# written in the window (its attempt finished `ok`: the worker's or the reconciler's step 8, the only way to `written`).
NO_SUCCESSES = """
    WITH tried AS (
        SELECT tenant_id, crm FROM actions
         WHERE state = 'approved' AND next_run_at <= %(since)s
        UNION
        SELECT a.tenant_id, a.crm FROM audit_log l JOIN actions a ON a.id = l.action_id
         WHERE l.at > %(since)s - make_interval(secs => %(margin)s)
           AND l.from_state IN ('approved', 'claimed', 'unknown')
           AND l.to_state NOT IN ('claimed', 'unknown', 'written')
    ), wrote AS (
        SELECT a.tenant_id, a.crm FROM attempts t JOIN actions a ON a.id = t.action_id
         WHERE t.outcome = 'ok' AND t.finished_at > %(since)s
    )
    SELECT tenant_id, crm, 'no_successes' AS kind FROM (SELECT * FROM tried EXCEPT SELECT * FROM wrote) AS failing
     ORDER BY tenant_id, crm
"""

RECORDED = """
    SELECT 1 FROM audit_log
     WHERE event = 'alarm' AND tenant_id = %(tenant_id)s AND detail->>'crm' = %(crm)s AND detail->>'kind' = %(kind)s
       AND at > %(since)s
"""


def check(window_seconds: float = WINDOW_SECONDS) -> list[dict]:
    """Returns [{"tenant_id", "crm", "kind": "no_successes"}] for each tenant and CRM that had work in the last
    `window_seconds` and wrote nothing, and records each as an `alarm` audit row (action_id null), unless the same
    alarm was recorded within the last `window_seconds`: however often, or however many schedulers at once, call it,
    one window's alarm is recorded once (U7). Call it at least once per window: a try that ended is then seen by some
    check unless its transaction ran longer than MARGIN_SECONDS (more, the more often it is called)."""
    # ponytail: scans the window's audit rows and attempts; index audit_log (event, at) and attempts (finished_at)
    # when that gets slow.
    with connect() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
        # The window ends at the clock as it is once the lock is held: now() is when this transaction began, which
        # may be before a wait for another check() that has since recorded its alarms.
        since = conn.execute("SELECT clock_timestamp() - make_interval(secs => %s) AS since",
                             (window_seconds,)).fetchone()["since"]
        alarms = conn.execute(NO_SUCCESSES, {"since": since, "margin": MARGIN_SECONDS}).fetchall()
        for alarm in alarms:
            if conn.execute(RECORDED, alarm | {"since": since}).fetchone() is None:
                audit.write(conn, tenant_id=alarm["tenant_id"], action_id=None, actor="alarms", event="alarm",
                            from_state=None, to_state=None, crm=alarm["crm"], kind=alarm["kind"])
    return alarms
