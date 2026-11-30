"""No external network. Real ballots/receipts, private loopback proposals, and durable reservations."""

import asyncio
import hashlib
import json
import shutil
import time
from dataclasses import dataclass, replace
from decimal import Decimal as D

import pytest
from conftest import until

from agent_evidence import load_evidence
from agent_feedback import receipt_for
from agents_notouch import evaluate, review_position
from data_collector import DataCollector, Record
from deriv_oauth_and_ws import NoTouchSpec
from deriv_wire import BrokerError, OrderUncertain
from examples.make_replay import START
from research_feed import MarketSegment, Writer
from research_store import ResearchStore
from war_room_council import OrderBook, WarRoomCouncil, deliberate
from window_clock_and_matrix import ResearchPlan

# A small test plan, not the operator's defaults. Fifteen measured earlier windows,
# one genuine price each, a quiet measured peer, and no manual fabrication of votes.
PLAN = ResearchPlan(tenors=["10s"], min_windows=4, decay=1)
W = START + 15 * 300
E = W + 150
AID = "VRTC1"
BASE = {
    "pip": "0.01",
    "contracts": [
        {
            "contract_type": "NOTOUCH",
            "min_contract_duration": "10s",
            "max_contract_duration": "10s",
            "available_barriers": ["+0.2"],
        }
    ],
}


def quote(qid, at, origin="demo_v3"):
    return Record(
        "quote",
        at,
        {
            "symbol": "R_10",
            "tenor": "10s",
            "offset": "+0.2",
            "id": qid,
            "stake": "1",
            "ask": "1",
            "payout": "2",
            "currency": "USD",
            "spot_time": int(at),
            "spot": "100.03",
            "origin": origin,
        },
        "sample",
        int(at),
    )


def tick(sym, t, price):
    return Record("tick", t, {"symbol": sym, "epoch": t, "price": price}, sym, t)


@pytest.fixture(scope="module")
def prefix(tmp_path_factory):
    return seed_prefix(tmp_path_factory.mktemp("meridian") / "synthetic.sqlite3", AID, "demo_v3")


def seed_prefix(db, account, origin):
    rows = [
        Record("market", START, dict(BASE, symbol="R_10"), "market", 1),
        Record("market", W, dict(BASE, symbol="PEER"), "market", 2),
    ]
    for t in range(START, E):
        if (t - START) % 3 == 0:
            rows.append(tick("R_10", t, "100.03"))
            if t >= W:
                rows.append(tick("PEER", t, "80.01" if t % 2 else "80.00"))
        if t % 300 == 149 and t < E - 1:
            rows.append(quote(f"{t:032x}", t + 0.25, origin))
    with ResearchStore(db, PLAN) as store:
        OrderBook(store, account)
        DataCollector(store).ingest(sorted(rows, key=lambda r: r.at), through=E - 1)
    return db


@dataclass
class Desk:
    w: Writer
    c: WarRoomCouncil
    seg: MarketSegment
    x: object
    p: object
    q: object
    clock: list
    updates: list
    path: object

    async def run(self, at=E + 0.25):
        await self.w.call(
            self.w.collector.ingest, [Record("agent_round", at, receipt_for(self.p), "desk", 1)]
        )
        return await self.c.round(self.x, self.p, self.q, at, self.seg)


@pytest.fixture
async def desk(prefix, tmp_path, open_session, exchange, monkeypatch):
    path = tmp_path / "worker.sqlite3"
    shutil.copyfile(prefix, path)
    clock = [E - 0.6]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    exchange.proposal_payout = "2"
    with ResearchStore(path, read_only=True) as store:
        pin = load_evidence(store, "R_10", E - 1).model_hash
    session = await open_session(
        execution_mode="demo", meridian_accounts=AID, meridian_model_hash=pin
    )
    spec = NoTouchSpec(symbol="R_10", barrier="+0.2", stake="1", duration=10, unit="s")
    updates = []
    async with Writer(path, PLAN) as w:
        c = WarRoomCouncil(
            w,
            session,
            session.cfg,
            lambda f=None: updates.append(f) if f else None,
            authority=lambda: True,
        )
        await c.initialise()
        seg = MarketSegment(lambda: clock[0], lambda: True, lambda s, t: True, lambda t: True)
        c.bind(seg)
        old = await w.call(load_evidence, w.store, "R_10", E - 1)
        await c.round(old, evaluate(old), None, E - 0.75, seg)
        await c.arm("ARM DEMO " + AID)
        q = await session.proposal(spec)
        await w.call(
            w.collector.ingest,
            [quote(q.id, E - 0.55), tick("R_10", E, "100.03"), tick("PEER", E, "80.00")],
            E,
        )
        clock[0] = E + 0.35
        x = await w.call(load_evidence, w.store, "R_10", E)
        p = evaluate(x, session=session, proposal=q)
        assert deliberate(x, p).posture == "qualified", [(o.agent, o.reason) for o in p.opinions]
        yield Desk(w, c, seg, x, p, q, clock, updates, path)
        c.unbind(seg)


def states(w):
    return [
        tuple(r) for r in w.store.db.execute("SELECT action,state FROM council_intents ORDER BY id")
    ]


def orders(exchange):
    return [(aid, m) for aid, m in exchange.requests if "buy" in m or "sell" in m]


async def acknowledged_mark(desk, exchange):
    d = desk
    c = d.c
    assert len(d.p.opinions) == 20 and d.p.opinions[-1].reason == "review_only"
    assert [t[1] for t in deliberate(d.x, d.p).turns] == [
        "Motion",
        "Thesis",
        "Challenge",
        "Verification",
        "Ruling",
    ]
    cid = await d.run()
    assert cid and orders(exchange)[0][1]["buy"] == d.q.id
    ref = c.ref(AID, cid)
    assert ref == await d.w.call(d.w.store.pseudonym, AID, cid)
    assert await d.w.call(c.book.known) == c.links
    # Replay of an already processed panel, even in its own second, cannot buy twice.
    assert await c.round(d.x, d.p, d.q, E + 0.25, d.seg) is None
    assert d.updates[-1]["receipt"] == "already_reviewed"
    row = dict(
        exchange.positions[AID][cid],
        purchase_time=E,
        entry_tick_time=E + 1,
        entry_tick="100.03",
        barrier="100.23",
        underlying="R_10",
        currency="USD",
        buy_price="1",
        payout="2",
        current_spot_time=E + 2,
        current_spot="100.22",
        bid_price="0.82",
        date_expiry=E + 10,
    )
    assert c.link(AID, row) == {"epoch": E, "tenor": "10s", "offset": "+0.2"}
    for change in (
        {"contract_type": "CALL"},
        {"currency": "EUR"},
        {"barrier": "101"},
        {"purchase_time": E + 5},
        {"date_expiry": E + 11},
        {"payout": "9"},
        {"contract_id": cid + 1},
    ):
        assert not c.link(AID, {**row, **change})
    assert not c.link("CR2", row)

    async def ingest(r, at, seq):
        await d.w.call(
            d.w.collector.ingest,
            [Record("contract", at, dict(r, scope=AID, link=c.link(AID, r)), "private", seq)],
        )

    await d.w.call(
        d.w.collector.ingest, [tick("R_10", E + 1, "100.03"), tick("R_10", E + 2, "100.22")]
    )
    at = E + 2.25
    d.clock[0] = at + 0.1
    exchange.positions[AID][cid] = row.copy()
    await exchange.push(AID, "proposal_open_contract", row)
    await until(lambda: c.session.feeds[AID].positions[str(cid)].get("current_spot_time") == E + 2)
    await ingest(row, at, 2)
    finding = await d.w.call(review_position, d.w.store, "R_10", ref, at)
    assert finding.reason == "review_early_sale" and D(finding.metrics()["hold_only_value"]) < D(
        ".82"
    )
    return row, ref, at, ingest


async def test_qualified_buy_joins_only_its_official_fill_and_guardian_uses_minimum_bid(
    desk, exchange
):
    d = desk
    c = d.c
    row, _, at, ingest = await acknowledged_mark(desk, exchange)
    cid = row["contract_id"]
    # New receipt on the position lane, independent of entry panel and chat.
    await c.mark(AID, row, at, d.seg, lambda: False)
    await c.mark(AID, dict(row, contract_id=cid + 1), at, d.seg, lambda: True)
    assert len(orders(exchange)) == 1
    await c.mark(AID, row, at, d.seg, lambda: True)
    assert [(a, m["sell"], m["price"]) for a, m in orders(exchange) if "sell" in m] == [
        (AID, cid, 0.82)
    ]
    assert await d.w.call(states, d.w) == [("buy", "ack"), ("sell", "ack")]
    await c.mark(AID, row, at, d.seg, lambda: True)
    assert len(orders(exchange)) == 2
    close = dict(row, status="sold", is_sold=1, sell_time=E + 2, sell_price=".82", profit="-.18")
    await ingest(close, at + 0.2, 3)
    await c.mark(AID, close, at + 0.2, d.seg, lambda: True)
    assert not c.links and not await d.w.call(c.book.known)
    with ResearchStore(d.path, read_only=True) as s:
        assert tuple(s.db.execute("SELECT status,signal,profit FROM contracts").fetchone()) == (
            "sold",
            d.x.subject.id,
            "-0.18",
        )
        assert s.db.execute("SELECT verdict FROM decisions").fetchone()[0] == "taken"
        assert (
            s.db.execute("pragma integrity_check").fetchone()[0] == "ok"
            and not s.db.execute("pragma foreign_key_check").fetchall()
        )
        assert all(
            raw not in json.dumps(list(s.capture())) for raw in [AID, "demo-test", "real-test"]
        )


@pytest.mark.parametrize(
    "failure",
    [
        "late",
        "different_quote",
        "revoked",
        "ttl",
        "tick",
        "peer",
        "transaction",
        "grant_window",
        "budget",
        "mirror_reconnect",
    ],
)
async def test_council_never_sends_on_stale_or_unauthorised_decision(
    desk, exchange, monkeypatch, failure
):
    d = desk
    c = d.c
    s = c.session
    before = c.grant
    if failure == "different_quote":
        d.q = await s.proposal(d.q.spec)  # authentic, identical terms, wrong ID for this receipt
    if failure == "budget":
        c.cfg = c.cfg.model_copy(update={"meridian_daily_cap": D(".50")})
    if failure == "grant_window":
        d.clock[0] = W + 300
    if failure == "mirror_reconnect":
        s.feeds[AID].wire.epoch = object()
    # A round can pass every preliminary check and then wait in the shared pacer.
    # Exercise the real post-pacing guard, not a pre-send mock of session.buy().
    stable = [True]
    current = [True]
    newseg = MarketSegment(d.seg.now, d.seg.alive, lambda s, t: current[0], lambda t: stable[0])
    c.segment = d.seg = newseg

    async def paced():
        if failure == "revoked":
            c.disarm()
        elif failure == "ttl":
            d.clock[0] = E + 1.01
        elif failure == "tick":
            current[0] = False
        elif failure == "peer":
            stable[0] = False
        elif failure == "transaction":
            s.feeds[AID]._transaction(
                {"transaction_id": 11111, "contract_id": 22222, "action": "buy"}
            )

    monkeypatch.setattr(s.feeds[AID].wire.pacer, "wait", paced)
    assert await d.run(E + 1.1 if failure == "late" else E + 0.25) is None
    assert not orders(exchange)
    vals = await d.w.call(states, d.w)
    if failure in {"ttl", "tick", "peer", "transaction", "revoked"}:
        assert vals == [("buy", "rejected")]
    else:
        assert vals == []
    if failure == "revoked":
        assert c.grant is not before
    if failure == "late":
        assert d.updates[-1]["receipt"] == "late"


async def test_dropped_ack_is_not_retried_and_blocks_a_restarted_owner(desk, exchange, tmp_path):
    d = desk
    c = d.c
    exchange.drop_buy_ack = True
    assert await d.run() is None and c.session.orders_uncertain and not c.armed()
    assert await d.w.call(states, d.w) == [("buy", "uncertain")] and len(orders(exchange)) == 1
    copy = tmp_path / "backup.sqlite3"

    def backup():
        import sqlite3

        dest = sqlite3.connect(copy)
        try:
            d.w.store.db.backup(dest)
        finally:
            dest.close()

    await d.w.call(backup)
    with ResearchStore(copy, PLAN) as store:
        restarted = OrderBook(store, AID)
        with pytest.raises(OrderUncertain):
            restarted.clear(AID)
        with pytest.raises(ValueError, match="other-account"):
            OrderBook(store, "CR2")
        assert not restarted.known()  # do not guess a fill ID from a later matching position


async def test_arming_is_explicit_current_model_account_and_segment_bound(desk, exchange):
    d = desk
    c = d.c
    c.disarm()
    orig = c.cfg
    for confirmation in ("ARM REAL VRTC1", "ARM DEMO CR2", "", None):
        with pytest.raises(BrokerError):
            await c.arm(confirmation)
    for kw in (
        {"meridian_model_hash": "f" * 64},
        {"meridian_accounts": ()},
        {"execution_mode": "off"},
    ):
        c.cfg = orig.model_copy(update=kw)
        with pytest.raises(BrokerError):
            await c.arm("ARM DEMO VRTC1")
    c.cfg = orig
    c.authority = lambda: False
    with pytest.raises(BrokerError):
        await c.arm("ARM DEMO VRTC1")
    c.authority = lambda: True
    await c.arm("ARM DEMO VRTC1")
    assert c.armed()
    # Issued after this second began: cannot backdate the grant to claim this review.
    assert await d.run() is None and not orders(exchange)
    c.grant = replace(c.grant, expires=time.monotonic() - 1)
    assert not c.armed()
    await c.arm("ARM DEMO VRTC1")
    c.unbind(d.seg)
    assert not c.armed() and c.grant is None
    c.bind(d.seg)
    assert c.last_panel is None
    with pytest.raises(BrokerError):
        await c.arm("ARM DEMO VRTC1")


def test_legacy_or_research_ledgers_cannot_become_execution_books(tmp_path):
    with ResearchStore(tmp_path / "research.sqlite3", PLAN) as s:
        DataCollector(s).ingest([Record("market", START, dict(BASE, symbol="R_10"), "old", 1)])
        with pytest.raises(ValueError, match="Refusing to adopt"):
            OrderBook(s, AID)


def test_power_loss_pending_is_a_fence_even_before_any_known_response(tmp_path):
    path = tmp_path / "pending.sqlite3"
    with ResearchStore(path, PLAN) as s:
        b = OrderBook(s, AID)
        with s.db:
            b._reserve("buy", str(W), E + 0.1, D(1), "USD", None)
    with ResearchStore(path, PLAN) as s, pytest.raises(OrderUncertain):
        OrderBook(s, AID).clear(AID)


@pytest.mark.parametrize("failure", ["repriced", "pace", "quarantine", "expired_mark"])
async def test_guardian_refuses_obsolete_marks_even_for_managed_contracts(
    desk, exchange, monkeypatch, failure
):
    d = desk
    row, _, at, _ = await acknowledged_mark(desk, exchange)
    cid = row["contract_id"]
    current = [True]
    if failure == "repriced":
        exchange.positions[AID][cid]["bid_price"] = "0.71"
    if failure == "pace":
        calls = 0

        async def wait():
            nonlocal calls
            calls += 1
            if calls == 2:
                current[0] = False  # after the fresh POC request, immediately before sell

        monkeypatch.setattr(d.c.session.feeds[AID].wire.pacer, "wait", wait)
    if failure == "quarantine":
        await d.w.call(d.w.store.set_meta, "quarantined", "test gap")
    if failure == "expired_mark":
        d.clock[0] += 5
    await d.c.mark(AID, row, at, d.seg, lambda: current[0])
    assert len(orders(exchange)) == 1
    assert await d.w.call(states, d.w) == (
        [("buy", "ack"), ("sell", "rejected")]
        if failure in ("repriced", "pace")
        else [("buy", "ack")]
    )


async def test_one_attempt_per_window_and_exact_on_time_proof_even_after_rejection(desk):
    d = desk
    c = d.c
    at = E + 0.25
    await d.w.call(d.w.collector.ingest, [Record("agent_round", at, receipt_for(d.p), "desk", 1)])
    ruling = deliberate(d.x, d.p)
    assert await d.w.call(c.book.note, d.p, at, ruling) == "on_time"

    async def reserve(t, cap):
        return await d.w.call(c.book.reserve_entry, d.p, d.q, "demo_v3", t, D(cap))

    with pytest.raises(BrokerError, match="provenance"):
        await reserve(at + 0.01, "3")
    key = await reserve(at, "3")
    await d.w.call(c.book.finish, key, "rejected")
    with pytest.raises(BrokerError, match="already reserved"):
        await reserve(at, "3")
    with pytest.raises(BrokerError, match="Daily gross"):
        await reserve(at, "1")
    assert await d.w.call(states, d.w) == [("buy", "rejected")]


async def test_confirmed_autostart_from_idle_can_send_a_qualified_options_demo_order(
    demo_console, tmp_path, exchange, monkeypatch
):
    # No synthetic votes substituted, no direct call to arm/buy. The click claims a real worker,
    # and an on-time committed 20-role panel must pass the same book and post-pacing guards.
    aid = "DOT44"
    path = tmp_path / (hashlib.sha256(b"meridian-m5:DOT44").hexdigest() + ".sqlite3")
    seed_prefix(path, aid, "demo_options")
    with ResearchStore(path, read_only=True) as store:
        pin = load_evidence(store, "R_10", E - 1).model_hash
    clock = [E - 0.6]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr("app.ResearchPlan", lambda currency: PLAN)
    exchange.cash[aid] = 1000
    exchange.proposal_payout = "2"
    ready, step, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    councils = []

    async def market(w, cfg, *, session, council, stop, agents, **kw):
        assert agents and kw["quote_budget"] == 1
        councils.append(council)
        seg = MarketSegment(
            lambda: clock[0], lambda: not stop.is_set(), lambda s, t: True, lambda t: True
        )
        council.bind(seg)
        try:
            old = await w.call(load_evidence, w.store, "R_10", E - 1)
            await council.round(old, evaluate(old), None, E - 0.75, seg)
            ready.set()
            await step.wait()
            q = await session.proposal(
                NoTouchSpec(symbol="R_10", barrier="+0.2", stake="1", duration=10, unit="s")
            )
            await w.call(
                w.collector.ingest,
                [
                    quote(q.id, E - 0.55, "demo_options"),
                    tick("R_10", E, "100.03"),
                    tick("PEER", E, "80.00"),
                ],
                E,
            )
            clock[0] = E + 0.35
            x = await w.call(load_evidence, w.store, "R_10", E)
            p = evaluate(x, session=session, proposal=q)
            await w.call(
                w.collector.ingest, [Record("agent_round", E + 0.25, receipt_for(p), "desk", 1)]
            )
            await council.round(x, p, q, E + 0.25, seg)
            completed.set()
            await stop.wait()
        finally:
            council.unbind(seg)

    async with demo_console(runner=market, meridian_model_hash=pin) as (c, _):
        route = "/api/desk/control"
        d = (await c.get("/api/state")).json()["desk"]
        assert d["demoAutostart"] and not d["owned"] and not d["armed"]
        on = {"action": "auto-on", "ticket": d["autoTicket"], "confirmation": "ARM DEMO DOT44"}
        r = await c.post(route, json=on)
        assert r.is_success and r.json()["autoStarting"] and not r.json()["armed"]
        await asyncio.wait_for(ready.wait(), 4)
        await until(councils[0].armed)
        assert not orders(exchange)
        assert (await c.post(route, json=on)).status_code == 409  # not a renewable grant
        step.set()
        await asyncio.wait_for(completed.wait(), 5)
        assert [(owner, msg["price"]) for owner, msg in orders(exchange)] == [(aid, 1)]
        r = await c.post(route, json={"action": "auto-off"})
        assert r.is_success and not r.json()["armed"] and not r.json()["owned"]
        assert (await c.post(route, json=on)).status_code == 409
        assert (await c.post(route, json={"action": "auto-off"})).is_success
        state = (await c.get("/api/state")).json()
        assert state["mirror"]["active"] == aid and len(state["mirror"]["positions"]) == 1
        assert len(orders(exchange)) == 1  # no liquidation on Off
    with ResearchStore(path, read_only=True) as store:
        assert [tuple(r) for r in store.db.execute("SELECT action,state FROM council_intents")] == [
            ("buy", "ack")
        ]
