"""Private evidence is point in time, stays off the provider path, and grants no order capability."""

import asyncio
import json
import time
from dataclasses import replace
from decimal import Decimal as D

import httpx
import pytest
from agent_samples import EPOCH, PLAN, events, op

from agent_commentary import AnalystNotes
from agent_evidence import load_evidence, mark_path, position_at
from agent_risk import AgentPolicy, guardian, inspect_account, kelly_cap
from agents_notouch import evaluate, review, review_position
from brain_router import CognitiveBrainRouter
from config import Settings
from data_collector import DataCollector
from deriv_oauth_and_ws import NoTouchSpec
from examples.make_replay import START, records
from research_store import ResearchStore


def contracts():
    t = START + 160
    base = {
        "contract_type": "NOTOUCH",
        "contract_id": 348991,
        "scope": "CR-private",
        "underlying": "R_10",
        "status": "open",
        "purchase_time": t - 10,
        "entry_tick_time": t - 9,
        "entry_tick": "100",
        "barrier": "100.2",
        "buy_price": "1",
        "payout": "1.9",
        "current_spot": "100.19",
        "current_spot_time": t,
        "bid_price": ".7",
        "currency": "USD",
        "is_valid_to_sell": 1,
        "date_expiry": t + 30,
    }

    def row(at, **kw):
        return {"kind": "contract", "at": at, "data": {**base, **kw}}

    # This late open packet must not resurrect a broker-confirmed close.
    return [
        row(t + 0.25),
        row(t + 1.25, current_spot_time=t + 1, is_expired=1),
        row(t + 5.5, status="sold", sell_time=t + 5, profit="-0.35", sell_price=".65", is_sold=1),
        row(t + 6.5, current_spot_time=t + 6),
    ]


def test_guardian_uses_asof_sellable_bid_and_strictly_separates_closed_contract():
    rows = events([*records(), *contracts()])
    t = START + 160
    with ResearchStore(":memory:", PLAN) as s:
        c = DataCollector(s)
        ref = s.pseudonym("CR-private", 348991)
        c.ingest([r for r in rows if r.at <= t + 0.25])
        early = review_position(s, "R_10", ref, t + 0.25)
        assert early.reason == "review_early_sale"
        f = early.metrics()
        assert (
            f["trigger"] == "proximity"
            and D(f["observed_bid"]) == D(".70")
            and D(f["net_bid"]) > D(f["hold_only_value"])
        )
        assert early.p_survive is None  # a conditional mark scenario is not the entry forecast
        assert review_position(s, "R_10", ref, t + 0.2).reason == "no_confirmed_mark"
        mark = position_at(s.db, "R_10", ref, t + 0.25)
        ticks, gaps = mark_path(s.db, mark, t + 0.25)

        def check(m, at=t + 0.25, policy=None):
            return guardian(m, ticks, gaps, at, PLAN, policy or AgentPolicy())

        assert check(replace(mark, bid=D(".001")))[0] == "continue_observation"
        priced = check(
            replace(mark, bid=D("1.2")), policy=AgentPolicy(sale_cost=D(".06"), hold_cost=D(".02"))
        )[1]
        assert (
            priced["trigger"] == "profit"
            and D(priced["net_bid"]) == D("1.14")
            and D(priced["hold_only_value"]) == D(f["hold_only_value"]) - D(".02")
        )
        assert check(mark, t + 4)[0] == "no_fresh_sellable_bid"
        assert check(replace(mark, bid=None))[0] == "no_fresh_sellable_bid"
        assert check(replace(mark, sellable=False))[0] == "no_fresh_sellable_bid"
        assert check(replace(mark, currency="EUR"))[0] == "currency_mismatch"
        assert check(replace(mark, spot=mark.barrier))[0] == "breach_requires_reconciliation"
        assert (
            check(replace(mark, expiry=None, tick_count=3, tick_passed=None))[0]
            == "uncertain_remaining_horizon"
        )
        assert (
            check(replace(mark, expiry=None, tick_count=3, tick_passed=2))[1]["seconds_estimate"]
            == 1
        )
        c.ingest([r for r in rows if r.at > t + 0.25], through=START + 487)
        assert review_position(s, "R_10", ref, t + 0.25) == early
        assert (
            review_position(s, "R_10", ref, t + 1).reason == "no_fresh_sellable_bid"
        )  # newer tick, no refreshed POC
        assert (
            review_position(s, "R_10", ref, t + 1.25).reason == "no_fresh_sellable_bid"
        )  # explicit expiry flag
        assert review_position(s, "R_10", ref, t + 6.5).reason == "not_open"
        assert op(review(s, "R_10", t + 7, contract_ref=ref), 16).reason == "not_open"
        assert review_position(s, "R_100", ref, t + 0.25).reason == "no_confirmed_mark"
        with pytest.raises(ValueError, match="opaque research"):
            review_position(s, "R_10", "348991", t + 0.25)
        assert "trade_actual_pnl" not in op(review(s, "R_10", t + 7), 17).metrics()
        assert op(review(s, "R_10", START + 420), 17).metrics()["trade_actual_pnl"] == "-0.35"


def bound_slice():
    # Matching public terms alone must not pass the authenticated gate. Fixture
    # keys are ordinary capture rows, not a hand-constructed account attestation.
    rows = [r for r in records() if r["at"] <= EPOCH]
    for r in rows:
        if r["kind"] == "tick":
            r["data"]["price"] = "100.03"
        if r["kind"] == "quote":
            r["data"].update(payout="1.45", spot="100.03", origin="public_v3")
    with ResearchStore(":memory:", PLAN) as s:
        DataCollector(s).ingest(events(rows), through=EPOCH)
        return load_evidence(s, "R_10", EPOCH, tenor="10s", offset="+.2")


async def test_auditor_checks_completed_rtt_both_clocks_and_exact_account_binding(
    monkeypatch, exchange, open_session
):
    x = bound_slice()
    session = await open_session(execution_mode="demo", max_ping_ms=400)
    monkeypatch.setattr(time, "time", lambda: EPOCH + 0.4)
    feed = session.feeds[session.active_id]
    spec = NoTouchSpec(symbol="R_10", barrier="+0.2", stake="1", duration=10, unit="s")
    q = await session.proposal(spec)

    def check(q=q):
        return inspect_account(x, session, q)

    assert check(None).reason == "proposal_not_bound"
    # Authentication and completed RTT come from the real loopback mirror; the
    # check neither generates a price nor consumes the cached proposal.
    a = check()
    assert a.reason == "bound_and_fresh" and a.capital_fault is None and a.ping_ms < 100
    assert check(replace(q)).reason == "proposal_not_bound"
    with monkeypatch.context() as m:
        m.setattr(feed, "ping_ms", 100.0)
        assert check().reason == "latency_gate"
    with monkeypatch.context() as m:
        m.setattr(feed, "last_ping", time.monotonic() - 36)
        assert check().reason == "latency_gate"
    with monkeypatch.context() as m:
        m.setattr(feed, "status", "reconnecting")
        assert check().reason == "mirror_not_reconciled"
    with monkeypatch.context() as m:
        m.setattr(session.identity, "expires", time.monotonic() - 1)
        assert check().reason == "credential_expired"
    with monkeypatch.context() as m:
        m.setattr(session, "cfg", session.cfg.model_copy(update={"execution_mode": "off"}))
        assert check().reason == "read_only_permission"
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: EPOCH + 1.2)
        assert check().reason == "slice_not_current"
    with monkeypatch.context() as m:
        m.setattr(exchange, "spot_time", EPOCH - 5)
        old = await session.proposal(spec)
        assert check(old).reason == "proposal_stale"
    q2 = await session.proposal(spec.model_copy(update={"barrier": "-0.2"}))
    assert check(q2).reason == "reprice_required"
    async with session._lock:
        assert not session.owns_current_quote(q)
    with monkeypatch.context() as m:
        m.setattr(feed, "positions", {"other": {"buy_price": "1.0"}})
        limited = check()
        assert (
            limited.capital_fault == "exposure_unknown"
            and kelly_cap(D(1), D(2), D(0), 0.9, AgentPolicy(), limited)[1] == 0
        )
    with monkeypatch.context() as m:
        m.setattr(session, "_uncertain_accounts", {session.active_id})
        assert check().reason == "uncertain_acknowledgement"
    panel = evaluate(x, session=session, proposal=q)
    assert op(panel, 19).status == "support" and op(panel, 15).status == "veto"  # cold evidence
    text = panel.model_dump_json()
    assert all(
        k not in text
        for k in (session.active_id, q.id, "demo-test", "real-test", "cash", "access_token")
    )
    await session.switch("CR2")
    assert not session.owns_current_quote(q) and check().reason == "proposal_not_bound"
    assert all("buy" not in msg and "sell" not in msg for _, msg in exchange.requests)


async def test_router_annotation_is_allowlisted_deduplicated_and_cannot_modify_panel():
    p = evaluate(bound_slice())
    key = p.fingerprint
    calls = []

    def handler(req):
        body = json.loads(req.content)
        prompt = json.loads(body["contents"][0]["parts"][0]["text"])
        calls.append(prompt)
        assert prompt["snapshot"] == key and prompt["facts"]["reason"] == "no_session"
        assert (
            "ping_ms" not in prompt["facts"]
            and "quote_row" not in prompt
            and "opinions" not in prompt
        )
        reply = {
            "snapshot": key,
            "cited_fact": "reason",
            "observation": "No session was attested.",
            "limitation": "Public quotes do not measure account latency.",
        }
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(reply)}]}}
                ]
            },
        )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http,
        CognitiveBrainRouter(Settings(gemini_api_keys="fixture"), http=http) as router,
    ):
        notes = AnalystNotes(router)
        value = await notes.explain(p, 19)
        assert (
            value["status"] == "annotation" and value["advisory_only"] and value["snapshot"] == key
        )
        assert (await notes.explain(p, 19))["status"] == "suppressed" and len(calls) == 1
    assert p.fingerprint == key and op(p, 19).status == "veto"
    async with CognitiveBrainRouter(Settings()) as empty:
        assert (await AnalystNotes(empty).explain(p, 19))["status"] == "unavailable"
    started = asyncio.Event()

    async def stuck(_):
        started.set()
        await asyncio.Event().wait()

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(stuck)) as http,
        CognitiveBrainRouter(Settings(gemini_api_keys="fixture"), http=http) as router,
    ):
        notes = AnalystNotes(router, timeout_s=0.05)
        first = asyncio.create_task(notes.explain(p, 4))
        await asyncio.wait_for(started.wait(), 1)
        assert (await notes.explain(p, 4))["status"] == "in_flight" and (await first)[
            "status"
        ] == "unavailable"
    assert p.fingerprint == key


async def test_private_shadow_worker_prices_once_on_the_bound_account_socket(
    monkeypatch, tmp_path, exchange, open_session
):
    from research_feed import Writer, run_live
    from window_clock_and_matrix import ResearchPlan

    exchange.epoch = START + 148
    monkeypatch.setattr(
        time, "time", lambda: exchange.epoch + 0.5 + time.monotonic() - exchange.server_start
    )
    session = await open_session(execution_mode="off")
    plan = ResearchPlan(tenors=["1m"], pip_steps=[5])
    stop = asyncio.Event()
    path = tmp_path / "private-desk.sqlite3"
    async with Writer(path, plan) as w:
        task = asyncio.create_task(
            run_live(
                w,
                session.cfg,
                session=session,
                agents=True,
                symbols=["R_100"],
                quote_budget=1,
                stop=stop,
            )
        )
        try:
            async with asyncio.timeout(9):
                while not await w.call(
                    lambda: w.store.db.execute(
                        "SELECT 1 FROM ingest WHERE kind='agent_round' AND json_extract(data,'$.opinions[18].reason')='read_only_permission' LIMIT 1"
                    ).fetchone()
                ):
                    await asyncio.sleep(0.05)
        finally:
            stop.set()
            await asyncio.wait_for(task, 4)
    with ResearchStore(path, read_only=True) as store:
        count = store.db.execute(
            "SELECT count(*) FROM quotes WHERE origin='demo_v3' AND state='quoted'"
        ).fetchone()[0]
        assert count and all(
            r["data"]["opinions"][14]["p"] is None
            for r in store.capture()
            if r["kind"] == "agent_round"
        )
        assert "demo-test" not in json.dumps(list(store.capture()))
    assert all(aid == session.active_id for aid, msg in exchange.requests if "proposal" in msg)
    assert not any("buy" in msg or "sell" in msg for _, msg in exchange.requests)
