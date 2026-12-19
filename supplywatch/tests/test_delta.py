"""Delta/trend test (Chapter 3.2 contract): hand-constructed score
sequences with a known expected trend direction. Pure function, no DB.
"""

from snapshot.delta import TREND_FALLING, TREND_RISING, TREND_UNCHANGED, compute_trend


def test_rising_sequence():
    assert compute_trend([40, 55]) == TREND_RISING
    assert compute_trend([10, 20, 30, 45]) == TREND_RISING


def test_falling_sequence():
    assert compute_trend([55, 40]) == TREND_FALLING
    assert compute_trend([80, 60, 45, 30]) == TREND_FALLING


def test_unchanged_sequence():
    assert compute_trend([40, 40]) == TREND_UNCHANGED
    assert compute_trend([25, 25, 25]) == TREND_UNCHANGED


def test_insufficient_history_is_unchanged():
    assert compute_trend([]) == TREND_UNCHANGED
    assert compute_trend([50]) == TREND_UNCHANGED


# --- same rule version only (Task 3) ----------------------------------------

from snapshot.delta import latest_rule_version_only  # noqa: E402


def _rows(*pairs):
    return [{"rule_version": v, "score": s} for v, s in pairs]


def _scores(rows):
    return [r["score"] for r in latest_rule_version_only(rows, lambda r: r["rule_version"])]


def test_rule_change_does_not_show_as_a_jump():
    # Old live rows ran at about a third of the new scale. Comparing 14 -> 40
    # would read as "rising" when only the rule changed.
    rows = _rows(("v1-averaged", 13), ("v1-averaged", 14), ("v2-merged-scale", 40))
    assert _scores(rows) == [40]
    assert compute_trend(_scores(rows)) == TREND_UNCHANGED


def test_same_version_rows_are_compared_normally():
    rows = _rows(("v1-averaged", 13), ("v2-merged-scale", 40), ("v2-merged-scale", 46))
    assert _scores(rows) == [40, 46]
    assert compute_trend(_scores(rows)) == TREND_RISING


def test_rows_without_a_version_only_match_each_other():
    assert _scores(_rows((None, 10), (None, 12))) == [10, 12]
    assert _scores(_rows((None, 10), ("v2-merged-scale", 40))) == [40]
    assert _scores([]) == []
