import json
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

import pytest

from data_collector import DataCollector, Record, market_rows, replay
from examples.make_replay import START, records
from research_store import ResearchStore
from survival_model import SurvivalModel
from window_clock_and_matrix import Market, ResearchPlan

P = ResearchPlan.model_validate_json(
    (Path(__file__).resolve().parents[1] / "examples/research-plan.json").read_text()
)


def events(extra=()):
    items = sorted([*records(), *extra], key=lambda r: r["at"])
    return [Record(r["kind"], r["at"], r["data"], "batch", i) for i, r in enumerate(items)]


def scalar(store, sql, *args):
    return store.db.execute(sql, args).fetchone()[0]


def test_shadow_worker_causality_pending_and_lessons(tmp_path):
    rows = events()
    pivot = next(i for i, r in enumerate(rows) if r.at > START + 300)
    with ResearchStore(tmp_path / "run.sqlite3", P) as store:
        c = DataCollector(store)
        c.ingest(rows[:pivot], through=START + 300)
        assert store.lessons()[0]["payload"]["counts"]["pending"] > 0
        d = store.db
        sid = c.signal_id("R_10", START + 120, "10s", "+0.2")
        s = d.execute("SELECT * FROM signals WHERE id=?", (sid,)).fetchone()
        assert s["veto"] == "insufficient_evidence" and s["breakeven"] == pytest.approx(1 / 1.9)
        assert s["opening_breakeven"] == s["breakeven"] and s["evidence_mass"] == 0
        frame = json.loads(scalar(store, "SELECT data FROM features WHERE id=?", s["frame"]))
        assert D(frame["spot"]) == 100 and frame["opening_ticks"] == 120 and frame["recon_complete"]
        assert (
            scalar(
                store,
                "SELECT pricing FROM signals WHERE id=?",
                c.signal_id("R_10", START + 120, "10s", "-0.2"),
            )
            == "unquoted_shadow"
        )
        assert (
            scalar(
                store,
                "SELECT pricing FROM signals WHERE id=?",
                c.signal_id("R_10", START + 121, "10s", "-0.2"),
            )
            == "quoted"
        )
        assert scalar(store, "SELECT count(DISTINCT second) FROM signals WHERE w=?", START) == 180
        assert store.best_cell("R_10", START + 120) is None
        assert not store.history("R_10", START + 180, 120, "+0.2", "10s")
        assert scalar(store, "SELECT count(*) FROM contracts") == 0
        assert scalar(store, "SELECT max(end_epoch) FROM outcomes") <= START + 300
        c.ingest(rows[pivot:], through=START + 487)
        trajectory = [r["payload"] for r in store.lessons()]
        final = trajectory[-1]
        assert final["counts"].get("pending", 0) == 0 and final["counts"]["cells"] == 2880
        assert (
            final["hindsight_risk_admissible"] is None
            and final["counts"]["skipped_quoted_gain"] > 0
            and final["counts"]["skipped_quoted_loss"] > 0
        )
        assert 0 <= final["brier"] <= 1 and final["hindsight_quoted"]["conditional_pnl"] == "0.90"
        assert (
            sum(b["n"] for b in final["reliability"]) == final["scored_cells"]
            and final["recon_quotes"]
        )
        assert final["early_control"]["pairs"] == 1
        assert any(
            row["w"] == START for row in store.history("R_10", START + 488, 120, "+0.2", "10s")
        )
        assert store.support(sid, START + 488)["kish_ess"] == pytest.approx(1)
        assert scalar(store, "SELECT count(*) FROM controls WHERE pnl IS NOT NULL") == 1
        cells = list(store.tensor("R_10", START + 120))
        assert len(cells) == 4 * 4 * 5
        assert all(c["policy_pnl"] is None for c in cells if c["exit_policy"] != "hold")
        trace = store.trace("R_10", START)
        assert len(trace) == 300 and trace[120]["ticks"] == 2
        assert scalar(store, "SELECT count(*) FROM learning_targets") == final["scored_cells"]
        versions = list(d.execute("SELECT model,w FROM windows ORDER BY w"))
        assert versions[0][0] == 0 and versions[1][0] == 1
        state = json.loads(
            scalar(store, "SELECT state FROM model_versions ORDER BY id DESC LIMIT 1")
        )
        assert state["blocks"][str(START)][0] == pytest.approx(1)
        assert max(x[1] for x in state["children"].values()) <= 1 + 1e-9
        hedge = SurvivalModel(state, P, START + 600).credibility(frame["regime"], [1, 2])
        assert hedge[1] > hedge[2]
        first = store.poll("agent16")
        store.acknowledge("agent16", first[-1]["id"])
        assert not store.poll("agent16") and store.poll("agent17") == first
        c.ingest(rows, through=c.cursor)
        assert store.lessons() == first


def test_restart_atomicity_and_immutable_plan(tmp_path):
    db = tmp_path / "restart.sqlite3"
    f = tmp_path / "capture.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in records()))
    rows = events()
    with ResearchStore(db, P) as s:
        c = DataCollector(s)
        c.ingest(rows[:150])
        before = s.meta("received")
        bad = replace(rows[150], source="test", kind="invalid")
        with pytest.raises(ValueError):
            c.ingest([rows[150], bad])
        assert (
            s.meta("received") == before
            and not s.db.execute("SELECT 1 FROM ingest WHERE seq=?", (rows[150].seq,)).fetchone()
        )
        with pytest.raises(ValueError, match="Another writer"):
            ResearchStore(db)
        with ResearchStore(db, read_only=True) as reader:
            assert reader.plan == P
    with pytest.raises(ValueError, match="plan mismatch"):
        ResearchStore(db, ResearchPlan(pip_steps=[4]))
    with ResearchStore(db) as s, ResearchStore(":memory:", P) as ref:
        c = DataCollector(s)
        c.ingest(rows, through=START + 487)
        replay(ref, f)
        replay(ref, f)
        for table, fields in [
            ("model_versions", "published,hash"),
            ("windows", "*"),
            ("signals", "*"),
            ("outcomes", "*"),
            ("lessons_outbox", "*"),
        ]:
            assert list(
                map(tuple, s.db.execute(f"SELECT {fields} FROM {table} ORDER BY rowid"))
            ) == list(map(tuple, ref.db.execute(f"SELECT {fields} FROM {table} ORDER BY rowid")))
        with pytest.raises(ValueError, match="duplicate"):
            c.ingest([replace(rows[0], body={})])
        with pytest.raises(ValueError, match="watermark"):
            c.ingest([replace(rows[0], source="not_original")])
        c.ingest(
            [
                Record(
                    "gap",
                    START + 488,
                    {
                        "symbol": "R_10",
                        "start": START + 40,
                        "end": START + 42,
                        "reason": "source_gap",
                    },
                    "late",
                    0,
                )
            ]
        )
        assert (
            s.meta("quarantined")
            and s.best_cell("R_10", START + 120) is None
            and s.lessons()[-1]["kind"] == "quarantine"
        )


def test_metadata_roundtrip_partial_recon_and_skip_dark_interval():
    for choices in ([], ["100.01"], [{"offset": "+.5"}]):
        m = Market.from_deriv(
            "R_10", ".01", [{"contract_type": "NOTOUCH", "available_barriers": choices}]
        )
        assert not m.offsets(P)
        assert Market.from_deriv("R_10", ".01", market_rows(m)) == m
    with ResearchStore(":memory:", ResearchPlan(tenors=["3t"], pip_steps=[2])) as s:
        c = DataCollector(s)
        m = Record(
            "market",
            START + 182,
            {"symbol": "R_10", "pip": ".01", "contracts": [{"contract_type": "NOTOUCH"}]},
            "x",
            0,
        )
        c.ingest([m], through=START + 299)
        assert (
            scalar(s, "select count(*) from signals") == 360
            and scalar(s, "select sum(eligible) from signals") == 0
        )
        c.ingest([], through=START + 3600)
        assert (
            scalar(s, "select count(*) from windows") == 2
            and s.poll("audit")[0]["kind"] == "outage"
        )
        assert scalar(s, "select count(*) from learning_targets") == 0


@pytest.mark.parametrize(
    "status,expected_y,src", [("sold", 1, "followup"), ("lost", 0, "settlement")]
)
def test_contract_ground_truth_not_early_sale_reward(status, expected_y, src):
    def record(delta, body):
        return {"kind": "contract", "at": START + delta, "data": body}

    base = {
        "scope": "VRTC-private-canary",
        "contract_id": 4242,
        "contract_type": "NOTOUCH",
        "underlying": "R_10",
        "purchase_time": START + 120,
        "entry_spot_time": START + 121,
        "entry_spot": "100.02",
        "barrier": "100.22",
        "date_expiry": START + 130,
        "currency": "USD",
        "buy_price": "1",
        "payout": "1.9",
        "status": "open",
        "transaction_ids": {"buy": 1234567},
    }
    link = {"epoch": START + 120, "tenor": "10s", "offset": "+0.20"}
    open_row = record(
        121.3,
        dict(
            base,
            link=link,
            current_spot="100.02",
            current_spot_time=START + 121,
            is_valid_to_sell=1,
            bid_price=".9",
        ),
    )
    unsellable = record(
        122.1,
        dict(
            base,
            current_spot="100.04",
            current_spot_time=START + 122,
            is_valid_to_sell=0,
            bid_price="9",
        ),
    )
    bid = record(
        125.2,
        dict(
            base,
            current_spot="100.1",
            current_spot_time=START + 125,
            is_valid_to_sell=1,
            bid_price="1.15",
        ),
    )
    end = 126 if status == "sold" else 130
    closed = record(
        end + 0.5,
        dict(
            base,
            sell_time=START + end,
            status=status,
            profit="-0.25" if status == "sold" else "-1",
            sell_price=".75" if status == "sold" else "0",
            transaction_ids={"buy": 1234567, "sell": 1234568},
        ),
    )
    extra = [
        open_row,
        unsellable,
        bid,
        closed,
        dict(closed, at=closed["at"] + 0.01),
        record(138, dict(base, contract_id=4444, contract_type="CALL")),
    ]
    with ResearchStore(":memory:", P) as s:
        c = DataCollector(s)
        c.ingest(events(extra), through=START + 487)
        assert (
            scalar(s, "select count(*) from contracts") == 1
            and scalar(s, "select count(*) from transactions") == 2
        )
        evidence = json.loads(scalar(s, "select report from trade_autopsies"))
        assert (
            evidence["actual_pnl"] == closed["data"]["profit"]
            and evidence["shadow_hold_to_expiry"]["state"] == "survived"
        )
        assert (
            not evidence["pending"]
            and evidence["bid_policy_replay"]["0.1:0.15"]["observed_bid"] == "1.15"
        )
        assert evidence["bid_policy_replay"]["0.25:0.15"] is None and evidence["bid_policy_replay"][
            "0.1:0.15"
        ]["vs_hold"] == ("-0.75" if status == "sold" else "1.15")
        if status == "sold":
            assert D(evidence["sale_net_minus_hold"]) == D("-1.15")
        else:
            assert evidence["hold_basis"] == "settlement" and evidence["settlement_disagrees"]
        assert (
            evidence["to_exit"]["mae"] is not None and s.outcomes_by_currency()[0]["contracts"] == 1
        )
        assert tuple(
            s.db.execute(
                "SELECT t.y,t.source FROM learning_targets t JOIN contracts c ON c.signal=t.signal"
            ).fetchone()
        ) == (expected_y, src)
        history = s.exit_history("R_10", "0.1:0.15", START + 488)
        assert (
            history["windows"] == 1
            and history["underpowered"]
            and s.exit_history("R_10", "0.1:0.15", START + 125)["windows"] == 0
        )
        marks = s.db.execute(
            "SELECT m.bid,v.hold_only_fpt,v.breakeven FROM mark_values v JOIN contract_updates m ON v.mark=m.id"
        ).fetchall()
        assert marks and all(
            m[0] != "9" and 0 <= m[1] <= 1 and m[2] == pytest.approx(float(m[0]) / 1.9)
            for m in marks
        )
        assert not s.meta("quarantined") and "VRTC-private-canary" not in "\n".join(s.db.iterdump())


def test_outage_and_quote_terms_never_price_a_shadow():
    rows = events()
    rows = [r for r in rows if r.at < START + 120.3]
    b = {
        "symbol": "R_10",
        "tenor": "10s",
        "offset": "+.2",
        "id": "f" * 32,
        "currency": "USD",
        "stake": "1",
        "ask": "1",
        "payout": "2",
    }
    x = [
        Record("quote", START + 120.3, dict(b, spot_time=START + 100), "extra", 1),
        Record(
            "quote", START + 121.2, dict(b, expiry=START + 190, spot_time=START + 121), "extra", 2
        ),
        Record(
            "gap",
            START + 122.5,
            {"symbol": "R_10", "start": START + 122, "end": START + 122.5, "reason": "overflow"},
            "extra",
            3,
        ),
    ]
    with ResearchStore(":memory:", P) as s:
        c = DataCollector(s)
        c.ingest([*rows, *x], through=START + 299)
        for sec, why in [(121, "stale_quote"), (122, "terms_mismatch"), (123, "interrupted_quote")]:
            row = s.db.execute(
                "SELECT pricing,ev FROM signals WHERE id=?",
                (c.signal_id("R_10", START + sec, "10s", "+.2"),),
            ).fetchone()
            assert tuple(row) == (why, None)
        assert not scalar(
            s,
            "SELECT eligible FROM signals WHERE id=?",
            c.signal_id("R_10", START + 123, "10s", "+.2"),
        )


def test_only_past_independent_windows_unlock_research_ranking():
    plan = ResearchPlan(tenors=["10s"], min_windows=4, decay=1)
    with ResearchStore(":memory:", plan) as store:
        c = DataCollector(store)
        rows = [
            Record(
                "market",
                START,
                {
                    "symbol": "R_10",
                    "pip": ".01",
                    "contracts": [
                        {
                            "contract_type": "NOTOUCH",
                            "min_contract_duration": "10s",
                            "max_contract_duration": "10s",
                            "available_barriers": ["+0.02"],
                        }
                    ],
                },
                "f",
                0,
            )
        ]
        for j in range(10):
            for i in range(300):
                at = START + j * 300 + i
                rows.append(
                    Record(
                        "tick",
                        at,
                        {"symbol": "R_10", "epoch": at, "price": "100.0"},
                        "t",
                        j * 300 + i,
                    )
                )
                if i == 119:
                    rows.append(
                        Record(
                            "quote",
                            at + 0.5,
                            {
                                "symbol": "R_10",
                                "tenor": "10s",
                                "offset": "+0.02",
                                "id": f"{j:032x}",
                                "ask": "1",
                                "payout": "2",
                                "spot_time": at,
                                "currency": "USD",
                                "stake": "1",
                            },
                            "q",
                            j,
                        )
                    )
        c.ingest(rows, through=START + 3000)
        assert store.best_cell("R_10", START + 120) is None
        assert scalar(
            store, "SELECT max(evidence_mass) FROM signals WHERE w=?", START + 300
        ) == pytest.approx(1)
        ranked = store.best_cell("R_10", START + 9 * 300 + 120)
        assert (
            ranked
            and 0 < ranked["lower_ev"] <= ranked["ev"]
            and ranked["evidence_mass"] == pytest.approx(9)
        )
        assert store.support(ranked["id"], START + 2700)["kish_ess"] <= 9
        assert scalar(store, "select count(*) from contracts") == 0


def test_sanitised_private_journal_replays_across_databases(tmp_path):
    contract = {
        "contract_type": "NOTOUCH",
        "scope": "CR-private-canary",
        "contract_id": 55111,
        "underlying": "R_10",
        "purchase_time": START + 10,
        "status": "won",
        "sell_time": START + 15,
        "profit": "0.8",
        "transaction_ids": {"buy": 112331234, "sell": 112331235},
        "currency": "USD",
        "echo_req": {"authorize": "secret-must-not-escape"},
    }
    source = tmp_path / "safe.jsonl"
    rows = events([{"kind": "contract", "at": START + 16, "data": contract}])
    rows = [r for r in rows if r.at < START + 60]
    with ResearchStore(":memory:", P) as first, ResearchStore(":memory:", P) as second:
        DataCollector(first).ingest(rows, through=START + 60)
        body = "\n".join(json.dumps(r) for r in first.capture())
        source.write_text(body)
        assert all(
            raw not in body
            for raw in (
                "CR-private-canary",
                "secret-must-not-escape",
                "112331234",
                '"contract_id"',
                "echo_req",
                '"scope"',
            )
        )
        replay(second, source)
        for table in ("transactions", "contracts", "trade_autopsies", "lessons_outbox"):
            assert list(
                map(tuple, first.db.execute(f"select * from {table} order by rowid"))
            ) == list(map(tuple, second.db.execute(f"select * from {table} order by rowid")))
        assert first.meta("sealed") == second.meta("sealed")


def test_late_link_never_quietly_replaces_a_learned_shadow():
    with ResearchStore(":memory:", P) as s:
        c = DataCollector(s)
        c.ingest(events(), through=START + 487)
        learned = scalar(s, "SELECT count(*) FROM learning_targets")
        b = {
            "contract_type": "NOTOUCH",
            "scope": "local",
            "contract_id": 123,
            "underlying": "R_10",
            "purchase_time": START + 120,
            "entry_spot_time": START + 121,
            "entry_spot": "100.02",
            "barrier": "100.22",
            "date_expiry": START + 130,
            "sell_time": START + 130,
            "status": "lost",
            "profit": "-1",
            "currency": "USD",
            "link": {"epoch": START + 120, "tenor": "10s", "offset": "+0.2"},
        }
        c.ingest([Record("contract", START + 488, b, "reconciled", 1)])
        assert s.meta("quarantined") and any(l["kind"] == "quarantine" for l in s.lessons())
        assert scalar(s, "SELECT count(*) FROM learning_targets") == learned
