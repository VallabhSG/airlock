import pytest

from airlock.crm import CrmError, FakeCrm, Reservation


def make_crm(**kwargs) -> FakeCrm:
    return FakeCrm(records={"deal-1": {"close_date": "2027-01-31"}}, **kwargs)


def r(units=1) -> Reservation:
    return Reservation(units)


def error_class(call) -> str:
    with pytest.raises(CrmError) as e:
        call()
    return e.value.error_class


def test_write_bumps_version_and_is_logged():
    crm = make_crm()
    after = crm.write("deal-1", {"close_date": "2027-02-15"}, 1, r())
    assert (after.version, after.fields["close_date"]) == (2, "2027-02-15")
    assert crm.read("deal-1", r()).version == 2
    assert crm.applied == [("deal-1", {"close_date": "2027-02-15"}, 2)]
    assert crm.calls == [("write", "deal-1"), ("read", "deal-1")]


def test_no_reservation_no_call():
    crm, spent = make_crm(), r(1)
    crm.read("deal-1", spent)
    with pytest.raises(RuntimeError, match="no reservation"):
        crm.write("deal-1", {"close_date": "x"}, 1, spent)
    assert crm.calls == [("read", "deal-1")] and crm.applied == []


def test_read_without_reservation_is_a_peek_not_a_call():
    crm = make_crm()
    crm.unauthorized = True
    assert crm.read("deal-1").fields["close_date"] == "2027-01-31"  # faults and logging skip a peek
    assert crm.calls == []


def test_read_returns_a_copy():
    crm = make_crm()
    crm.read("deal-1", r()).fields["close_date"] = "mutated"
    assert crm.read("deal-1").fields["close_date"] == "2027-01-31"


def test_missing_and_deleted_records_are_permanent():
    crm = make_crm()
    assert error_class(lambda: crm.read("deal-404", r())) == "permanent"
    crm.delete("deal-1")
    assert error_class(lambda: crm.read("deal-1", r())) == "permanent"


def test_fail_before_apply_leaves_record_untouched():
    crm = make_crm()
    crm.fail_before_apply = "unknown"  # a timeout that never reached the CRM
    assert error_class(lambda: crm.write("deal-1", {"close_date": "x"}, 1, r())) == "unknown"
    assert crm.read("deal-1").version == 1 and crm.applied == []


def test_drop_answer_applies_then_raises_unknown():
    crm = make_crm()
    crm.drop_answer = True
    assert error_class(lambda: crm.write("deal-1", {"close_date": "2027-02-15"}, 1, r())) == "unknown"
    assert crm.read("deal-1").fields["close_date"] == "2027-02-15"


def test_apply_after_timeout_lands_later_once():
    crm = make_crm()
    crm.apply_after_timeout = True
    assert error_class(lambda: crm.write("deal-1", {"close_date": "2027-02-15"}, 1, r())) == "unknown"
    assert crm.read("deal-1").version == 1  # not yet
    crm.land_late_writes()
    assert crm.read("deal-1").fields["close_date"] == "2027-02-15"
    assert crm.apply_after_timeout is False  # one-shot


def test_late_write_is_refused_by_a_conditional_write_if_the_record_moved():
    crm = make_crm(conditional_writes=True)
    crm.apply_after_timeout = True
    error_class(lambda: crm.write("deal-1", {"close_date": "2027-02-15"}, 1, r()))
    crm.person_edits("deal-1", {"close_date": "2027-06-30"})
    crm.land_late_writes()  # the late original carries expected_version 1 and fails (F2's mitigation)
    assert crm.read("deal-1").fields["close_date"] == "2027-06-30"


def test_error_after_apply_once():
    crm = make_crm()
    crm.error_after_apply = 502
    with pytest.raises(CrmError) as e:
        crm.write("deal-1", {"close_date": "2027-02-15"}, 1, r())
    assert (e.value.error_class, e.value.status) == ("unknown", 502)
    assert crm.read("deal-1").version == 2  # it applied
    assert crm.write("deal-1", {"close_date": "2027-03-01"}, 2, r()).version == 3  # one-shot


def test_delay_past_timeout_applies_and_times_out():
    crm = make_crm(timeout=0.01)
    crm.delay = 0.05
    assert error_class(lambda: crm.write("deal-1", {"close_date": "2027-02-15"}, 1, r())) == "unknown"
    assert error_class(lambda: crm.read("deal-1", r())) == "retryable"
    crm.delay = 0.005  # under the timeout: just slow
    assert crm.read("deal-1", r()).version == 2


def test_429_and_401():
    crm = make_crm()
    crm.rate_limited = True
    with pytest.raises(CrmError) as e:
        crm.write("deal-1", {"close_date": "x"}, 1, r())
    assert (e.value.error_class, e.value.status, e.value.retry_after) == ("retryable", 429, 1.0)
    crm.rate_limited, crm.unauthorized = False, True
    assert error_class(lambda: crm.read("deal-1", r())) == "auth"
    assert crm.applied == []


def test_person_edit_on_next_write_is_overwritten_without_conditional_writes():
    crm = make_crm()
    crm.person_edits_on_next_write = {"close_date": "2027-06-30"}
    after = crm.write("deal-1", {"close_date": "2027-02-15"}, 1, r())
    assert (after.version, after.fields["close_date"]) == (3, "2027-02-15")  # the gap in the design's Limits
    assert crm.person_edits_on_next_write is None  # one-shot


def test_person_edit_on_next_write_is_refused_with_conditional_writes():
    crm = make_crm(conditional_writes=True)
    crm.person_edits_on_next_write = {"close_date": "2027-06-30"}
    assert error_class(lambda: crm.write("deal-1", {"close_date": "2027-02-15"}, 1, r())) == "stale"
    assert crm.read("deal-1").fields["close_date"] == "2027-06-30"


def test_note_is_found_by_marker_on_its_record_and_keeps_version():
    crm = make_crm()
    assert crm.find_marker("deal-1", "key-1", r()) is None
    crm.write("deal-1", {"note": {"body": "hi", "marker": "key-1"}}, None, r())
    assert crm.find_marker("deal-1", "key-1", r()) == {"record_id": "deal-1", "body": "hi", "marker": "key-1"}
    assert crm.find_marker("deal-2", "key-1", r()) is None  # V6: only on the action's own record
    assert crm.read("deal-1").version == 1


def test_unknown_error_class_is_refused():
    with pytest.raises(ValueError):
        CrmError("maybe")
