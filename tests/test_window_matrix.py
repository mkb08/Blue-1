import math
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from survival_model import first_passage
from window_clock_and_matrix import (
    Market,
    ResearchPlan,
    Tick,
    WindowClock,
    condition,
    full_matrix,
    matrix_slice,
)


@pytest.mark.parametrize(
    "t,band,gate",
    [
        (0, "recon", False),
        (119, "recon", False),
        (120, "early", True),
        (179, "early", True),
        (180, "mid", True),
        (239, "mid", True),
        (240, "theta", True),
        (295, "theta", True),
        (296, "guard", False),
        (299, "guard", False),
        (300, "recon", False),
    ],
)
def test_exchange_boundaries(t, band, gate):
    c = WindowClock.read(1800000000 + t + 0.99)
    assert (c.phase, c.entry_gate, c.remaining, c.elapsed) == (band, gate, 300 - t % 300, t % 300)
    assert c.start == 1800000000 + 300 * (t // 300)


def test_causal_recon_late_and_equal_epoch_ticks():
    ticks = [Tick(600 + i, D(100) + D(i % 3), 600 + i, i) for i in range(121)]
    ticks += [
        Tick(717, D(999), 720.1, 300),
        Tick(720, D(111), 720.2, 301),
        Tick(720, D(112), 720.3, 302),
    ]
    a = condition("R_10", 720, ticks, 600, [], 5)
    b = condition("R_10", 721, ticks, 600, [], 5)
    assert (
        a.recon_complete and a.opening_ticks == 120 and a.opening_high == "102" and a.spot == "100"
    )
    assert (
        b.opening_high == a.opening_high
        and b.spot == "112"
        and b.age == 1
        and b.velocity is not None
    )
    assert a.opening_first == "100" and a.most_visited_opening_price in ("100", "101", "102")
    assert not condition("R_10", 720, ticks, 601, [], 5).recon_complete
    assert not condition("R_10", 720, ticks, 600, [(650, 651)], 5).recon_complete
    assert condition("R_10", 740, ticks, 600, [], 5).quality == "stale_tick"


def test_full_finite_cross_product_and_contract_specific_constraints():
    m = Market.from_deriv(
        "R_10",
        ".01",
        [
            {"contract_type": "CALL", "available_barriers": ["+100"]},
            {
                "contract_type": "NOTOUCH",
                "min_contract_duration": "1m",
                "max_contract_duration": "3m",
                "available_barriers": ["+0.10", "-0.20"],
            },
            {
                "contract_type": "NOTOUCH",
                "min_contract_duration": "3t",
                "max_contract_duration": "6t",
                "available_barriers": ["+0.30"],
            },
        ],
    )
    p = ResearchPlan(
        tenors=["aligned", "1m", "4..5t", "10s"],
        take_profits=[0.1, 0.2],
        proximity_fractions=[0.1, 0.25],
    )
    assert list(matrix_slice(m, 719, p)) == []
    rows = list(full_matrix(m, 600, p))
    assert len(rows) == 180 * 3 * 5 * 5
    assert {t % 300 for t, _, _ in rows} == set(range(120, 300))
    assert not any(c.allowed for t, c, _ in rows if c.offset == D(".3") and c.kind == "seconds")
    assert any(
        c.allowed for t, c, _ in rows if t == 720 and c.tenor == "aligned" and c.offset == D("-.2")
    )
    assert not any(c.allowed for t, c, _ in rows if t == 850 and c.tenor == "aligned")
    assert all(c.length == int(c.tenor[:-1]) for _, c, _ in rows if c.tenor.endswith("t"))
    assert not Market.from_deriv(
        "R_10", ".01", [{"contract_type": "NOTOUCH", "available_barriers": ["1234"]}]
    ).offsets(p)
    with pytest.raises(ValidationError):
        ResearchPlan(tenors=["100..2s"])
    assert len(ResearchPlan(tenors=["1..180s"]).tenors) == 180


def test_fpt_symmetry_reflection_extremes_and_degenerate_process():
    assert first_passage(2, 0, 0.5, 16) == pytest.approx(math.erf(1 / math.sqrt(2)), abs=1e-12)
    assert first_passage(1, 0.1, 0.25, 10) < first_passage(1, -0.1, 0.25, 10)
    assert first_passage(1, 1, 0, 1) == 0 and first_passage(1, -1, 0, 100) == 1
    assert first_passage(0, 0, 0, 1) == 0
    for drift in (-1000.0, 1000.0):
        assert 0 <= first_passage(0.01, drift, 1e-8, 180) <= 1


def test_setup_tags_use_side_extreme_and_remaining_contract_time():
    from dataclasses import replace

    from window_clock_and_matrix import Cell, archetypes

    ticks = [Tick(i, D(100 + i % 3), float(i), i) for i in range(600, 851)]
    f = replace(
        condition("R_10", 850, ticks, 600, [], 5),
        swept_high=True,
        path_high="102",
        spot="100",
        opening_last="101",
        velocity=-0.1,
        regime="compressed",
    )
    c = Cell(D(3), "aligned", "seconds", 50, True)
    assert archetypes(f, c) == ("sweep_exhaustion", "drift_away", "theta_compression")
    assert "sweep_exhaustion" not in archetypes(f, replace(c, offset=D(1)))
    assert "drift_away" not in archetypes(f, replace(c, offset=D(-3)))
    assert "theta_compression" not in archetypes(f, replace(c, tenor="3m", length=180))
    assert not archetypes(replace(f, recon_complete=False), c)


def test_expiry_types_predefined_periods_and_expired_offsets_fail_closed():
    p = ResearchPlan(tenors=["10s", "3t"])
    base = {
        "contract_type": "NOTOUCH",
        "min_contract_duration": "1t",
        "max_contract_duration": "3m",
        "available_barriers": ["+1", "-1"],
        "expiry_type": "tick",
        "expired_barriers": ["+1"],
    }
    m = Market.from_deriv("R_10", ".01", [base])
    assert [(c.tenor, c.offset) for c in matrix_slice(m, 720, p) if c.allowed] == [("3t", D(-1))]
    for extra in [
        {"trading_period": {"special": 1}},
        {"start_type": "forward"},
        {"expiry_type": "daily"},
        {"expiry_type": "unrecognised"},
    ]:
        m = Market.from_deriv("R_10", ".01", [{**base, **extra}])
        assert not any(c.allowed for c in matrix_slice(m, 720, p))
