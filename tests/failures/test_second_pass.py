"""Second pass: attacks on the slice 2 code. One test per finding in docs/FINDINGS.md, "Second pass (slice 2 code)",
numbered in severity order. S6 lives with F5 in test_findings.py.

Tests marked `pending("slice 2 fix: ...")` fail against slice 2 for the reason their finding names; they are the
Builder's targets. S2 is a design finding for slice 3's undo.
"""

from adversary import (
    REP_DATE, Crash, action, approved, attempts, backdate_attempts, crash_once, drain, expire_lease, make_due,
    pending, reconciler_run,
)
from airlock import reaper, worker
from airlock.crm import CrmError


# S1: the reconciler's wait used to run from the intent, while the worker could send much later. The worker now
# sends only inside a short window after the intent (tests/integration covers a stall *before* that check). What no
# in-process check can see is a stall *after* the check, before the bytes leave. These two tests pin that down:
# a CRM with conditional writes refuses the late original; a CRM without them cannot, which DESIGN.md states as a limit.
def _stall_after_the_send_check(db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db)
    stall = 45.0
    real_write = crm.write

    def write_after_a_stall(*args, **kwargs):
        # The process paused `stall` seconds after its last check (GC, CPU starvation, a paused VM). Moving the
        # stored times back by `stall` is the same as the clock moving forward by it.
        db.execute("UPDATE attempts SET started_at = started_at - make_interval(secs => %s) WHERE action_id = %s",
                   (stall, action_id))
        db.execute("UPDATE actions SET lease_expires_at = lease_expires_at - make_interval(secs => %s) WHERE id = %s",
                   (stall, action_id))
        return real_write(*args, **kwargs)

    monkeypatch.setattr(crm, "write", write_after_a_stall)
    crm.apply_after_timeout = True  # the CRM holds the request; our client gives up now
    worker.run_once(crm=crm)
    assert action(db, action_id)["state"] == "unknown"

    reconciler_run()  # by the stored times the wait is over, so the read-back sees "untouched" and requeues
    assert action(db, action_id)["state"] == "approved"
    make_due(db)
    drain(crm)  # the retry writes
    crm.land_late_writes()  # then the original arrives
    return len(crm.applied)


def test_s1_late_original_is_refused_by_a_conditional_write(db, client, crm, make_proposal, monkeypatch):
    crm.conditional_writes = True
    assert _stall_after_the_send_check(db, client, crm, make_proposal, monkeypatch) == 1, "one key, two writes"


@pending("documented limit, not a slice: a stall after the send check on a CRM with no conditional write (DESIGN.md, Limits)")
def test_s1_limit_stall_after_send_check_without_conditional_write(db, client, crm, make_proposal, monkeypatch):
    assert _stall_after_the_send_check(db, client, crm, make_proposal, monkeypatch) == 1, "one key, two writes"


# S2 (design): undo of a write flagged `overwrote_edit` puts back the value from before the rep's edit, because
# before_value is the step-5 read. The rep's value is lost a second time.
def test_s2_undo_of_an_overwrite_does_not_restore_the_pre_edit_value(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db)
    crm.person_edits_on_next_write = {"close_date": REP_DATE}
    drain(crm)
    assert action(db, action_id)["overwrote_edit"]

    resp = client.post(f"/actions/{action_id}/undo", params={"tenant_id": "tenant-a"}, json={"user_id": "rep-1"})
    drain(crm)

    assert (resp.status_code, resp.json()["detail"]) == (409, {"reason": "overwrote_edit"}), resp.text
    assert crm.read("deal-1").fields["close_date"] != "2027-01-31", "undo restored a value nobody holds any more"


# S3: one action whose read-back raises something other than CrmError stops the reconciler for every unknown
# queued behind it; they sit until their 24 h deadline, each blocking its record (F4).
def test_s3_one_bad_read_back_does_not_stall_the_other_unknowns(db, client, crm, make_proposal, monkeypatch):
    bad = approved(client, make_proposal, db)  # deal-1
    good = approved(client, make_proposal, db, record_id="deal-2")
    crm.fail_before_apply = "unknown"
    drain(crm)
    crm.fail_before_apply = None
    assert action(db, bad)["state"] == action(db, good)["state"] == "unknown"
    db.execute("UPDATE actions SET next_run_at = now() - interval '1 minute' WHERE id = %s", (bad,))  # first in line
    for i in (bad, good):
        backdate_attempts(db, i)

    real_read = crm.read

    def read(record, reservation=None):
        if record == "deal-1" and reservation is not None:
            raise ValueError("unparseable answer")  # e.g. an HTML error page where the adapter expected JSON
        return real_read(record, reservation)

    monkeypatch.setattr(crm, "read", read)
    for _ in range(3):  # reconciler.main: log the error, sleep, run again
        try:
            reconciler_run()
        except ValueError:
            pass

    assert action(db, good)["state"] == "approved", "an unknown queued behind a bad one is never reconciled"
    assert action(db, bad)["state"] == "unknown"


# S4: "every 5xx is unknown, no adapter exception" (ruling, 19 Dec) is applied to the write only. A read that an
# adapter misclasses as permanent with a 5xx pages a human from the reconciler, or fails the action at step 5.
def test_s4_a_5xx_on_a_read_is_never_permanent(db, client, crm, make_proposal, monkeypatch):
    first = approved(client, make_proposal, db)  # deal-1: unknown, then a 503 at its read-back
    second = approved(client, make_proposal, db, record_id="deal-2")  # deal-2: a 503 at its step-5 re-read
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)  # takes `first`, the older
    crm.fail_before_apply = None
    assert action(db, first)["state"] == "unknown"
    backdate_attempts(db, first)

    real_read = crm.read

    def read(record, reservation=None):
        if reservation is not None:
            raise CrmError("permanent", status=503)  # the adapter misclassed a gateway's 503
        return real_read(record, reservation)

    monkeypatch.setattr(crm, "read", read)
    reconciler_run()
    assert action(db, first)["state"] == "unknown", "a transient 503 on the read-back paged a human"

    worker.run_once(crm=crm)  # takes `second`
    assert action(db, second)["state"] == "approved", "a transient 503 on the re-read failed the action"


# S5: unknown -> approved keeps the unknown's fresh 24 h deadline, so a retry through `unknown` resets the
# `approved` deadline (ruling, 19 Dec: a retry does not reset it).
def test_s5_retry_through_unknown_keeps_the_approved_deadline(db, client, crm, make_proposal):
    action_id = approved(client, make_proposal, db, kind="create_note")
    first_deadline = action(db, action_id)["deadline_at"]
    crm.fail_before_apply = "unknown"
    worker.run_once(crm=crm)
    crm.fail_before_apply = None
    assert action(db, action_id)["state"] == "unknown"

    backdate_attempts(db, action_id)
    reconciler_run()  # the marker is not there: not applied

    row = action(db, action_id)
    assert row["state"] == "approved"
    assert row["deadline_at"] == first_deadline, "the retry got a fresh deadline"


# S7: the reaper ends an `unknown` at its deadline but leaves the attempt `sending`, so the record says the call
# is still in flight forever.
def test_s7_unknown_past_its_deadline_closes_its_attempt(db, client, crm, make_proposal, monkeypatch):
    action_id = approved(client, make_proposal, db)
    monkeypatch.setattr(crm, "write", crash_once([], crm.write))  # dies after the intent: attempt stays `sending`
    try:
        worker.run_once(crm=crm)
    except Crash:
        pass
    expire_lease(db, action_id)
    assert reaper.run_once() == {action_id: "unknown"}

    db.execute("UPDATE actions SET deadline_at = now() - interval '1 second' WHERE id = %s", (action_id,))
    assert reaper.run_once() == {action_id: "needs_human"}

    assert [(a["phase"], a["outcome"]) for a in attempts(db, action_id)] == [("finished", "unknown")]
