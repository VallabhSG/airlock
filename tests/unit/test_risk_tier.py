from airlock.actions import risk_tier


def test_tier_is_the_highest_among_the_fields_a_change_touches():
    assert risk_tier([]) == "low"  # a note changes no field: it passes through
    assert risk_tier(["close_date"]) == "medium"  # the rep
    assert risk_tier(["amount"]) == "high"  # a manager
    assert risk_tier(["close_date", "amount"]) == "high"  # both: the higher
    assert risk_tier(["stage"]) == "high"  # a field with no rule fails closed
