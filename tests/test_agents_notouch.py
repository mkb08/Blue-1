"""The local desk reads frozen evidence, not a final window tensor or broker capabilities."""

import json
from dataclasses import replace
from decimal import Decimal as D

import pytest
from agent_samples import EPOCH, PLAN, events, op

from agent_evidence import Episode, load_evidence
from agent_feedback import PREDICTIVE
from agent_risk import AccountCheck, AgentPolicy, kelly_cap
from agent_validation import challenge, sandbox
from agents_notouch import ROSTER, Brief, arbiter, evaluate, review
from data_collector import DataCollector, Record
from examples.make_replay import START, records
from research_store import ResearchStore, digest
from survival_model import first_passage
from window_clock_and_matrix import ResearchPlan


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    path = tmp_path_factory.mktemp("agents") / "sample.sqlite3"
    with ResearchStore(path, PLAN) as s:
        DataCollector(s).ingest(events(records()), through=START + 487)
    return path


def test_cold_roles_are_specific_and_do_not_buy_a_high_win_probability(sample):
    with ResearchStore(sample, read_only=True) as s:
        x = load_evidence(s, "R_10", EPOCH, tenor="10s", offset="+.2")
        panel = evaluate(x)
        assert (
            panel.contract_type == "NOTOUCH"
            and panel.model_version == 0
            and panel.model_hash == digest("{}")
        )
        assert [r.agent for r in panel.opinions] == list(range(1, 21))
        assert len({r.tool for r in ROSTER}) == len({r.mandate for r in ROSTER}) == 20
        assert {r.number for r in ROSTER if r.predictive} == PREDICTIVE
        assert (
            op(panel, 1).metrics()["elapsed"] == 120
            and op(panel, 2).metrics()["opening_ticks"] == 120
        )
        assert op(panel, 3).metrics()["open_markets"] == 1
        assert op(panel, 4).p_survive == pytest.approx(
            first_passage(0.2, x.frame.velocity, x.frame.sigma, 10)
        )
        assert op(panel, 5).reason == "insufficient_evidence" and op(panel, 5).metrics()[
            "break_even"
        ] == pytest.approx(1 / 1.9)
        assert (
            "acceleration_toward" in op(panel, 6).metrics()
            and op(panel, 7).metrics()["confirmed_toward"] == 0
        )
        assert (
            op(panel, 8).metrics()["mode_price"] == "100.00"
            and op(panel, 9).metrics()["one_second_survival_change"] == 0
        )
        assert (
            op(panel, 10).p_survive == pytest.approx(x.subject.hazard)
            and op(panel, 11).status == "abstain"
        )
        assert (
            op(panel, 12).reason == "no_measured_peers"
            and op(panel, 13).reason == "stress_ev_nonpositive"
        )
        assert (
            op(panel, 14).metrics()["windows"] == 0
            and op(panel, 15).metrics()["advisory_stake"] == "0"
        )
        assert [op(panel, n).reason for n in (16, 17, 18, 19, 20)] == [
            "no_confirmed_mark",
            "no_published_autopsy",
            "too_few_priced_windows",
            "no_session",
            "binding_gates",
        ]
        assert [v["agent"] for v in panel.forecast_bodies()] == [4, 7, 10]
        assert all(r.p_survive is None for r in panel.opinions if r.status in ("abstain", "veto"))
        assert (
            panel.fingerprint == review(s, "R_10", EPOCH, tenor="10s", offset="+0.200").fingerprint
        )
        assert op(review(s, "R_10", EPOCH), 5).metrics()["leading_offset"] == "+0.2"
        assert (
            op(review(s, "R_10", EPOCH, tenor="10s", offset="-.02"), 5).reason
            == "provider_rejected"
        )
        assert op(review(s, "R_10", EPOCH, tenor="3t", offset="+.2"), 3).status == "veto"
        assert (
            op(review(s, "R_10", EPOCH, tenor="3t", offset="+.02"), 4).metrics()[
                "tick_clock_estimate"
            ]
            is True
        )


@pytest.mark.parametrize(
    ("elapsed", "phase"),
    [
        (0, "recon"),
        (119, "recon"),
        (120, "early"),
        (179, "early"),
        (180, "mid"),
        (239, "mid"),
        (240, "theta"),
        (295, "theta"),
        (296, "guard"),
        (299, "guard"),
    ],
)
def test_all_clock_edges(sample, elapsed, phase):
    with ResearchStore(sample, read_only=True) as s:
        p = review(s, "R_10", START + elapsed)
        assert p.phase == phase
        assert (p.signal_id is None) == (phase == "recon")
        if phase == "recon":
            assert op(p, 1).status == "observe" and not p.forecast_bodies()
        if phase == "guard":
            assert (
                op(p, 1).reason == "expiry_guard" and not op(p, 20).metrics()["eligible_for_debate"]
            )


def test_high_and_low_side_have_different_drift_magnet_and_stress_responses(sample):
    with ResearchStore(sample, read_only=True) as s:

        def panel(offset):
            return review(s, "R_10", START + 125, offset=offset, tenor="10s")

        above, below = panel("+.02"), panel("-.02")
        assert (
            op(above, 8).metrics()["unbroken_extreme_traverses"]
            and op(below, 8).metrics()["unbroken_extreme_traverses"]
        )  # both extremes still intact
        assert (
            not op(above, 8).metrics()["mode_traverses"]
            and op(below, 8).metrics()["mode_traverses"]
        )
        assert op(above, 13).metrics()["adverse_tick"] < op(below, 13).metrics()["adverse_tick"]
        a = review(s, "R_10", START + 245, tenor="aligned", offset="+.2")
        assert (
            op(a, 9).metrics()["horizon_seconds"] == 55
            and op(a, 9).metrics()["one_second_survival_change"] > 0
        )
        with pytest.raises(ValueError, match="both tenor"):
            review(s, "R_10", EPOCH, tenor="1m")
        with pytest.raises(ValueError, match="does not exist"):
            review(s, "R_10", EPOCH, tenor="1m", offset="+88")
        with pytest.raises(ValueError, match="not been sealed"):
            review(s, "R_10", START + 488)


def test_prefix_and_completed_replay_give_identical_historical_panels_and_lessons():
    data = list(records())
    new_market = {**data[0]["data"], "symbol": "LATE"}
    rows = events(
        [
            *data,
            {"kind": "market", "at": EPOCH + 0.75, "data": new_market},
            {"kind": "inactive", "at": EPOCH + 0.85, "data": {"symbol": "R_10"}},
        ]
    )
    splits = [EPOCH, START + 300, START + 420, START + 487]
    with ResearchStore(":memory:", PLAN) as s:
        collector = DataCollector(s)
        last = -1
        prefixes = {}
        for stop in splits:
            collector.ingest([r for r in rows if last < r.at <= stop], through=stop)
            for old, p in prefixes.items():
                assert review(s, "R_10", old) == p
            prefixes[stop] = review(s, "R_10", stop)
            last = stop
        assert op(prefixes[EPOCH], 3).metrics()["discovered"] == 1
        later = prefixes[splits[-1]]
        assert op(later, 3).status == "veto" and op(later, 3).metrics()["discovered"] == 2
        assert prefixes[START + 300].lesson_ids == later.lesson_ids and later.lesson_ids
        assert s.lessons()[-1]["id"] not in later.lesson_ids  # maturity arrived after W
        assert op(prefixes[EPOCH], 17).reason == "no_published_autopsy"
        assert op(review(s, "LATE", EPOCH), 3).status == "veto"


def test_peer_shock_and_reversed_extreme_are_measured_not_personas():
    plan = ResearchPlan(tenors=["10s"], pip_steps=[20])
    base = next(records())["data"]
    rows = []
    for symbol in ("R_10", "PEER"):
        rows.append({"kind": "market", "at": START, "data": dict(base, symbol=symbol)})
        for i in range(154):
            price = D(100) + D(i % 2) * D(".01")
            if symbol == "PEER" and i >= 120:
                price = D(100) + D(i % 2) * D(".18")
            elif symbol == "R_10" and i >= 120:
                price = D("100.10") - D(i - 120) * D(".005")
            rows.append(
                {
                    "kind": "tick",
                    "at": START + i,
                    "data": {"symbol": symbol, "epoch": START + i, "price": str(price)},
                }
            )
    with ResearchStore(":memory:", plan) as s:
        DataCollector(s).ingest(events(rows), through=START + 153)
        p = review(s, "R_10", START + 153, tenor="10s", offset="+.2")
        assert op(p, 12).reason == "peer_shock" and op(p, 12).metrics()["strongest"] == "PEER"
        assert op(p, 2).reason == "behind_reversed_extreme" and op(p, 7).reason == "drift_away"
        assert (
            op(p, 6).metrics()["sweep_exhaustion"]
            and not op(p, 20).metrics()["eligible_for_debate"]
        )


def episode(i, *, end=None, origin="capture", pnl=1.0, edge=0.1, regime="normal", survived=True):
    w = START + i * 300
    return Episode(
        w,
        w + 180 if end is None else end,
        regime,
        survived,
        0.01,
        0.005,
        D(str(pnl)),
        D(1),
        origin,
        edge,
        None,
        0.5,
        1.0,
    )


def test_verifier_purges_long_horizons_clusters_time_and_separates_origins():
    rows = tuple(
        episode(
            i,
            end=START + i * 300 + 725,
            origin="real_v3" if i % 2 else "capture",
            survived=bool(i % 2),
        )
        for i in range(45)
    )
    stats = sandbox(rows, "normal", "capture")
    assert stats["matched"] == 45 and stats["windows"] == 15 and stats["overlaps_removed"] == 30
    assert (
        stats["priced"] == 8
        and stats["survival"] == pytest.approx(7 / 15)
        and 0 < stats["lower"] < stats["survival"]
    )
    flat = sandbox(tuple(episode(i) for i in range(45)), "normal", None)
    assert (
        flat["effective_windows"] == 15
        and flat["windows"] == 45
        and flat["priced"] == 0
        and flat["mean_quoted_pnl"] is None
    )
    assert not sandbox(rows, "expanded", "real_v3")["windows"]


def test_evolution_holds_out_later_prices_and_never_promotes_a_policy():
    rows = tuple(
        episode(i, pnl=-1 if i % 2 else 1, edge=0.01 if i % 2 else 0.10) for i in range(100)
    )
    reason, facts = challenge(rows, "capture", 8, 600)
    assert reason == "offline_review_only" and facts["validation_lower"] > 0
    assert (
        facts["train_windows"] + facts["validation_windows"] < len(rows)
        and facts["challengers"] == 5
    )
    changed = tuple(replace(r, pnl=D(1)) if i >= 60 else r for i, r in enumerate(rows))
    assert challenge(changed, "capture", 8, 600)[0] == "validation_failed"
    assert challenge(rows, "demo_v3", 8, 600)[0] == "too_few_priced_windows"
    assert challenge(rows, "capture", 8, 60000)[0] == "insufficient_purged_fold"


def test_warm_verifier_one_replay_per_preceding_window_and_hard_gate():
    # Exercise the real SQL retrieval and one-sided FPT on a deterministic flat path.
    plan = ResearchPlan(tenors=["10s"], min_windows=4, decay=1)
    rows = []
    base = {
        "symbol": "R_10",
        "pip": ".01",
        "contracts": [
            {
                "contract_type": "NOTOUCH",
                "min_contract_duration": "10s",
                "max_contract_duration": "10s",
                "available_barriers": ["+0.2"],
            }
        ],
    }
    rows.append(Record("market", START, base, "market", 0))
    for i in range(15 * 300 + 123):
        at = START + i
        if i % 3 == 0:
            rows.append(
                Record("tick", at, {"symbol": "R_10", "epoch": at, "price": "100.03"}, "ticks", i)
            )
        if i % 300 == 119:
            rows.append(
                Record(
                    "quote",
                    at + 0.5,
                    {
                        "symbol": "R_10",
                        "tenor": "10s",
                        "offset": "+0.2",
                        "id": f"{i:032x}",
                        "stake": "1",
                        "ask": "1",
                        "payout": "2",
                        "currency": "USD",
                        "spot_time": at,
                        "spot": "100.03",
                    },
                    "quotes",
                    i,
                )
            )
    selected = START + 15 * 300 + 120
    rows.append(
        Record(
            "decision",
            selected + 0.4,
            {
                "symbol": "R_10",
                "epoch": selected,
                "offset": "+0.2",
                "tenor": "10s",
                "verdict": "skip",
                "reason": "operator_skip",
            },
            "selection",
            1,
        )
    )
    with ResearchStore(":memory:", plan) as s:
        DataCollector(s).ingest(sorted(rows, key=lambda r: r.at), through=START + 15 * 300 + 122)
        assert s.best_cell("R_10", selected) is None  # latest projection, not the old agent input
        x = load_evidence(s, "R_10", START + 15 * 300 + 120)
        p = evaluate(x)
        v = op(p, 14)
        assert op(p, 5).reason == "leading_quote" and op(p, 11).p_survive > 0.8
        assert (
            v.status == "support"
            and v.p_survive == 1
            and v.metrics()["inspected"] == v.metrics()["windows"] == 15
        )
        assert v.metrics()["blocks"] == v.metrics()["effective_windows"] == 5
        assert (
            op(p, 17).metrics()["window_origin"] < x.clock.start
            and op(p, 18).reason != "no_matched_pricing_origin"
        )
        assert (
            not op(p, 20).metrics()["eligible_for_debate"] and op(p, 20).metrics()["families"] == 2
        )
        # More prior manifest keys than available observations must never manufacture trials.
        old = json.dumps(base)
        s.db.executemany(
            "INSERT INTO windows(symbol,w,model,manifest) VALUES(?,?,0,?)",
            [("R_10", START - i * 300, old) for i in range(1, 505)],
        )
        vv = op(review(s, "R_10", x.epoch), 14).metrics()
        assert vv["inspected"] == 500 and vv["windows"] == 15
        # Hypothetical positive capital facts for role arithmetic only. Historical
        # paths have no live account attestation. No order primitive is reachable.
        a = AccountCheck("bound_and_fresh", 25, 0.2, D(1000), D(0), D(1))
        brief = Brief(x, a, AgentPolicy())
        assert ROSTER[14].tool(brief).metrics()["advisory_stake"] == "1"
        z = replace(a, exposure=D(30))
        assert ROSTER[14].tool(replace(brief, account=z)).metrics()["advisory_stake"] == "0"
        f, cap = kelly_cap(D(1), D(2), D(".15"), 0.55, brief.policy, a)
        assert (f, cap) == (0, 0)
        assert arbiter(replace(brief, previous=(op(p, 4), op(p, 11)))).reason == "incomplete_panel"
        pri = list(p.opinions[:19])
        pri[11] = pri[11].model_copy(update={"status": "support"})
        pri[14] = pri[14].model_copy(update={"status": "support"})
        pri[18] = pri[18].model_copy(update={"status": "support"})
        opinion = arbiter(replace(brief, previous=tuple(pri)))
        assert opinion.reason == "review_only" and opinion.p_survive is None
        pri[12] = pri[12].model_copy(update={"status": "veto"})
        assert arbiter(replace(brief, previous=tuple(pri))).status == "veto"


def test_late_discontinuity_cannot_change_the_opening_version_before_its_receipt():
    prefix = events(r for r in records() if r["at"] <= START + 300)
    gap = Record(
        "gap",
        START + 300.5,
        {"symbol": "R_10", "start": START + 125, "end": START + 129, "reason": "source_gap"},
        "gap",
        1,
    )
    with ResearchStore(":memory:", PLAN) as a, ResearchStore(":memory:", PLAN) as b:
        DataCollector(a).ingest(prefix, through=START + 300)
        DataCollector(b).ingest([*prefix, gap], through=START + 420)
        assert b.meta("quarantined")
        assert review(a, "R_10", START + 300) == review(b, "R_10", START + 300)
        assert op(review(b, "R_10", START + 420), 15).reason == "quarantined"
