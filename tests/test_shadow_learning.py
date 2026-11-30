import random
from decimal import Decimal as D

import pytest

from self_learning_engine import IndexedPath
from survival_model import SurvivalModel, calibration
from window_clock_and_matrix import ResearchPlan, Tick


def path(values, epochs=None, now=130, gaps=()):
    epochs = epochs or list(range(100, 100 + len(values)))
    return IndexedPath(
        [
            Tick(t, D(str(v)), float(t), i)
            for i, (t, v) in enumerate(zip(epochs, values, strict=True))
        ],
        gaps,
        5,
        now,
    )


def test_equality_touches_same_second_ticks_and_exact_expiry():
    p = path([999, 10, 12, 8, 11, 25], [100, 101, 101, 101, 102, 103])
    upper = p.shadow(100, D(2), "seconds", 2, 10)
    assert (
        upper["state"] == "touched"
        and upper["touch_epoch"] == 101
        and upper["clearance"] == "0"
        and upper["mae"] == "2"
    )
    lower = p.shadow(100, D(-2), "ticks", 3, 10)
    assert (
        lower["state"] == "touched" and lower["end_epoch"] == 101 and lower["event_fraction"] == 1
    )
    assert p.shadow(100, D(-2), "ticks", 2, 10)["state"] == "survived"
    assert (
        p.shadow(100, D(4), "seconds", 2, 10)["state"] == "survived"
    )  # post-expiry 25 is only the coverage witness
    assert p.shadow(100, D(2), "ticks", 1, 10)["mae"] == "0"


def test_censoring_rollover_known_gaps_and_missing_tick_horizons():
    p = path([1, 1, 1, 1], [299, 300, 301, 302], now=302)
    assert p.shadow(299, D(1), "seconds", 4, 20) is None
    assert p.shadow(299, D(1), "ticks", 6, 20) is None
    assert path([2, 3], [299, 300], now=340).shadow(299, D(1), "ticks", 6, 20)["state"] == "unknown"
    assert (
        path([2, 3], [299, 300], now=340).shadow(299, D(1), "seconds", 2, 20)["reason"]
        == "missing_expiry_witness"
    )
    p = path([1, 2, 3, 2, 2], [299, 300, 301, 302, 303], now=310, gaps=[(301, 301)])
    assert p.shadow(299, D(1), "seconds", 3, 20)["state"] == "unknown"
    assert p.actual(299, 302, D(1), D(2))["state"] == "unknown"


def test_range_index_matches_bruteforce_for_both_sides_and_first_touch():
    rng = random.Random(43)
    prices = [rng.randrange(95, 106) for _ in range(80)]
    p = path(prices, now=200)
    for _ in range(150):
        i = rng.randint(0, 78)
        j = rng.randint(i, 79)
        sign = rng.choice([-1, 1])
        d = rng.randrange(1, 6)
        barrier = D(prices[i] + sign * d)
        row, k = p.measure(i, j, D(prices[i]), barrier)
        adverse = [sign * (v - prices[i]) for v in prices[i : j + 1]]
        first = next((i + a for a, v in enumerate(adverse) if v >= d), None)
        assert (
            k == first and D(row["mae"]) == max(adverse) and D(row["clearance"]) == d - max(adverse)
        )


def test_purged_blend_blocked_calibration_and_partial_pooling():
    # Known past cohorts favour empirical=.9 over hazard=.4 when y=1.
    blocks = {str(i * 300): [1, 0.3, 0.25, 1, 0.9, 0.4, 0.01, 0.05, 0.1] for i in range(20)}
    weight, haircut = calibration(blocks, 21 * 300, 180, 6)
    assert weight == 1 and haircut == 0
    assert calibration(blocks, 600, 180, 6) == (0.5, None)
    # Unseen/future blocks cannot change a past generation's calibration.
    blocks["90000000"] = [1, -100, 0.01, 0, 1, 1, 1, 1, 1]
    assert calibration(blocks, 21 * 300, 180, 6) == (weight, haircut)
    m = SurvivalModel(
        {"parents": {"p": [6.0, 8.0]}, "children": {"c": [2.0, 4.0, 1.0, 2.0]}}, ResearchPlan(), 0
    )
    mean, lo, mass = m.posterior("p", "c")
    assert mass == 4 and mean == pytest.approx((4 * 6 / 8 + 2) / 8) and lo < mean
    assert m.credibility("unseen", [1, 2]) == {1: 0.5, 2: 0.5}


def test_confirmed_tick_horizon_requires_unambiguous_entry_and_not_clock_expiry():
    p = path([10, 11, 12, 9, 13], [101, 101, 102, 102, 103])
    o = p.actual_ticks(101, 3, D(11), D(9), 10)
    assert o["state"] == "touched" and o["touch_epoch"] == 102
    assert p.actual_ticks(101, 1, D(11), D(12), 10)["state"] == "survived"
    assert p.actual_ticks(101, 2, D(42), D(40), 10)["reason"] == "missing_entry_tick"
    assert (
        path([10, 10], [101, 101]).actual_ticks(101, 2, D(10), D(11), 10)["reason"]
        == "ambiguous_entry_tick"
    )
