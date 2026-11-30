"""Receipt time, role typing and prequential credit survive a crash and independent replay."""

import asyncio
import json
from copy import deepcopy
from dataclasses import replace

import pytest
from agent_samples import EPOCH, PLAN, events
from pydantic import ValidationError

from agent_feedback import Receipt, receipt_for, scorecard
from agents_notouch import review
from config import Settings
from data_collector import DataCollector, Record, replay
from examples.make_agent_replay import agent_records
from examples.make_replay import START, records
from research_feed import Writer, run_live
from research_store import ResearchStore, pack
from window_clock_and_matrix import ResearchPlan


def test_received_ballots_learn_once_with_no_retroactive_or_operational_votes(tmp_path):
    a = tmp_path / "first.sqlite3"
    b = tmp_path / "second.sqlite3"
    export = tmp_path / "capture.jsonl"
    data = events(agent_records())
    stop = START + 121
    with ResearchStore(a, PLAN) as s:
        c = DataCollector(s)
        c.ingest([r for r in data if r.at <= stop], through=stop)
        partial = scorecard(s)
        assert partial["receipts"] == {"on_time": 1}
        assert all(r["resolved"] == 0 and r["window_brier"] is None for r in partial["agents"])
    with ResearchStore(a, PLAN) as s:
        c = DataCollector(s)
        c.ingest(data, through=START + 487)
        c.ingest(data, through=START + 487)
        report = scorecard(s)
        assert report["receipts"] == {"on_time": 1, "late": 1}
        assert [v["agent"] for v in report["agents"]] == [4, 7, 10]
        with s.db:
            for r in report["agents"]:
                assert r["forecasts"] == r["resolved"] == r["scored_symbol_windows"] == 1
                assert 0 <= r["window_brier"] <= 1 and r["same_sample_fpt_brier"] == pytest.approx(
                    report["agents"][0]["window_brier"]
                )
        states = list(s.db.execute("SELECT hash,state FROM model_versions ORDER BY id"))
        assert set(json.loads(states[-1]["state"])["hedge"]["unknown"]) == {"4", "7", "10"}
        assert scorecard(s, stop) == partial
        with export.open("w") as f:
            for item in s.capture():
                print(pack(item), file=f)
    with ResearchStore(b, PLAN) as s:
        replay(s, export)
        assert scorecard(s) == report
        assert [r[0] for r in s.db.execute("SELECT hash FROM model_versions ORDER BY id")] == [
            r[0] for r in states
        ]
        assert (
            s.db.execute("pragma integrity_check").fetchone()[0] == "ok"
            and not s.db.execute("pragma foreign_key_check").fetchall()
        )


@pytest.mark.parametrize(
    "change",
    ["probability", "abstain", "extra", "not_all", "reorder", "nan", "veto", "not_canonical"],
)
def test_non_forecasts_never_validate_as_agent_votes(change):
    body = next(item["data"] for item in agent_records() if item["kind"] == "agent_round")
    bad = deepcopy(body)
    if change == "probability":
        bad["opinions"][18]["p"] = 0.99
    if change == "abstain":
        bad["opinions"][3]["status"] = "abstain"
    if change == "extra":
        bad["balance"] = "private"
    if change == "not_all":
        bad["opinions"].pop()
    if change == "reorder":
        bad["opinions"].reverse()
    if change == "nan":
        bad["opinions"][3]["p"] = float("nan")
    if change == "veto":
        bad["opinions"][3]["status"] = "veto"
    if change == "not_canonical":
        bad["offset"] = "+0.200"
    with pytest.raises(ValidationError):
        Receipt.model_validate(bad)


@pytest.mark.parametrize(
    ("event", "state"),
    [
        ("future_tick", "after_entry_tick"),
        ("gap", "interrupted"),
        ("delay", "late"),
        ("ok", "on_time"),
    ],
)
def test_queue_receipt_not_simulated_decision_time_controls_grading(event, state):
    with ResearchStore(":memory:", PLAN) as store:
        c = DataCollector(store)
        c.ingest(events(r for r in records() if r["at"] <= EPOCH), through=EPOCH)
        panel = review(store, "R_10", EPOCH, tenor="10s", offset="+.2")
        body = receipt_for(panel)
        if event == "future_tick":
            c.ingest(
                [
                    Record(
                        "tick",
                        EPOCH + 0.2,
                        {"symbol": "R_10", "epoch": EPOCH + 1, "price": "101.0"},
                        "fast",
                        1,
                    )
                ]
            )
        if event == "gap":
            c.ingest(
                [
                    Record(
                        "gap",
                        EPOCH + 0.2,
                        {"symbol": "R_10", "start": EPOCH + 0.1, "reason": "source_gap"},
                        "gap",
                        1,
                    )
                ]
            )
        at = EPOCH + (1 if event == "delay" else 0.4)
        r = Record("agent_round", at, body, "desk", 1)
        with pytest.raises(ValueError, match="version mismatch"):
            c.ingest([replace(r, body={**body, "model_hash": "0" * 64})])
        c.ingest([r])
        c.ingest([r])
        assert scorecard(store)["receipts"] == {state: 1}
        assert store.db.execute("SELECT COUNT(*) FROM votes").fetchone()[0] == (
            3 if state == "on_time" else 0
        )
        assert store.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0
        if state == "on_time":
            c.ingest([replace(r, seq=2, body={**body, "snapshot": "a" * 64})])
            assert scorecard(store)["receipts"] == {"on_time": 1, "duplicate": 1}
            assert store.db.execute("SELECT COUNT(*) FROM votes").fetchone()[0] == 3


async def test_live_desk_records_partial_recon_but_cannot_order_or_backfill(tmp_path, exchange):
    plan = ResearchPlan(pip_steps=[5], tenors=["1m"])
    path = tmp_path / "desk.sqlite3"
    stop = asyncio.Event()
    exchange.epoch = START + 147
    cfg = Settings(execution_mode="off", ws_requests_per_second=50)
    async with Writer(path, plan) as writer:
        task = asyncio.create_task(
            run_live(
                writer,
                cfg,
                symbols=["R_100"],
                quote_budget=0,
                agents=True,
                stop=stop,
                dial=exchange.dial,
            )
        )
        try:
            async with asyncio.timeout(8):
                while not await writer.call(
                    lambda: writer.store.db.execute("SELECT 1 FROM agent_rounds").fetchone()
                ):
                    await asyncio.sleep(0.03)
        finally:
            stop.set()
            await asyncio.wait_for(task, 4)
    with ResearchStore(path, read_only=True) as s:
        assert scorecard(s)["receipts"].get("ineligible") and not scorecard(s)["agents"]
        rec = next(r for r in s.capture() if r["kind"] == "agent_round")
        assert len(rec["data"]["opinions"]) == 20
        assert (
            rec["data"]["opinions"][0]["reason"] == "opening_incomplete"
            and rec["data"]["opinions"][18]["reason"] == "no_session"
        )
        assert all(o["p"] is None for o in rec["data"]["opinions"])
    assert {next(iter(m)) for _, m in exchange.requests} == {
        "time",
        "active_symbols",
        "contracts_for",
        "ticks",
    }
