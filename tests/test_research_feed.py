import asyncio
import time
from contextlib import suppress

import pytest
from conftest import until

from config import Settings
from deriv_wire import BrokerError, Pacer
from research_feed import PUBLIC, Writer, capture_connection, run_live
from research_store import ResearchStore
from window_clock_and_matrix import ResearchPlan

START = 1800000000
V3 = "wss://ws.derivws.com/websockets/v3?app_id=123"
PLAN = ResearchPlan(pip_steps=[5], tenors=["1m"])


@pytest.mark.parametrize("legacy", [False, True])
async def test_real_mux_read_only_worker_time_discovery_quote_and_reconnect(
    tmp_path, exchange, legacy
):
    cfg = Settings(deriv_app_id="123", execution_mode="off", ws_requests_per_second=50)
    exchange.epoch = START + 41
    name = None if legacy else "PUBLIC"
    db = tmp_path / "live.sqlite3"
    stop = asyncio.Event()
    async with Writer(db, PLAN) as writer:
        task = asyncio.create_task(
            run_live(
                writer,
                cfg,
                legacy=legacy,
                symbols=None if legacy else ["R_100"],
                quote_budget=1,
                stop=stop,
                dial=exchange.dial,
            )
        )
        try:
            await until(lambda: any("ticks" in m for _, m in exchange.requests))
            for value in (102.11, 102.11, 102.25):
                # Same subscription ID, exchange second and even a repeated price are three arrivals.
                await exchange.push(
                    name,
                    "tick",
                    {
                        "id": "a" * 32,
                        "symbol": "R_100",
                        "epoch": exchange.server_epoch(),
                        "quote": value,
                        "pip_size": 2,
                    },
                )
            await until(lambda: any("proposal" in m for _, m in exchange.requests))
            await next(iter(exchange.by_socket)).close()
            await until(lambda: sum("ticks" in m for _, m in exchange.requests) >= 2, seconds=8)
            await until(lambda: sum("proposal" in m for _, m in exchange.requests) >= 2)
        finally:
            stop.set()
            await asyncio.wait_for(task, 4)
    with ResearchStore(db, read_only=True) as s:
        assert s.db.execute("SELECT count(*) FROM ticks WHERE price='102.11'").fetchone()[0] == 2
        assert (
            s.db.execute(
                "SELECT count(DISTINCT seq) FROM ticks WHERE price='102.11' AND mono_ns IS NOT NULL"
            ).fetchone()[0]
            == 2
        )
        assert s.db.execute("SELECT pip FROM markets").fetchone()[0] == "0.01"
        assert s.db.execute("SELECT 1 FROM gaps WHERE reason='restart'").fetchone()
        assert s.db.execute(
            "SELECT 1 FROM quotes WHERE state='quoted' AND origin=?",
            ("public_v3" if legacy else "public_options",),
        ).fetchone()
        assert s.db.execute("pragma integrity_check").fetchone()[0] == "ok"
    ops = {next(iter(m)) for _, m in exchange.requests}
    assert ops == {"time", "active_symbols", "contracts_for", "ticks", "proposal"}
    for _, m in exchange.requests:
        if "proposal" in m:
            assert (
                m["contract_type"] == "NOTOUCH"
                and m["symbol" if legacy else "underlying_symbol"] == "R_100"
                and m["barrier"] in ("+0.05", "-0.05")
                and m["duration_unit"] == "m"
            )


async def test_authenticated_contract_audit_and_no_order_messages(exchange, open_session, tmp_path):
    exchange.epoch = START + 28
    s = await open_session()
    aid = s.active_id
    now = exchange.server_epoch()
    exchange.positions[aid][12345] = {
        "contract_id": 12345,
        "contract_type": "NOTOUCH",
        "underlying": "R_100",
        "purchase_time": now - 1,
        "date_expiry": now + 60,
        "currency": "USD",
        "status": "open",
        "bid_price": 0.8,
        "entry_tick_time": now,
        "entry_tick": 100.03,
        "barrier": "100.53",
        "buy_price": 1,
        "payout": 1.9,
        "current_spot": 100.03,
        "current_spot_time": now,
        "transaction_ids": {"buy": 23456},
        "is_valid_to_sell": 1,
    }
    stop = asyncio.Event()
    db = tmp_path / "private.sqlite3"
    async with Writer(db, PLAN) as writer:
        task = asyncio.create_task(
            run_live(writer, s.cfg, session=s, symbols=["R_100"], stop=stop, quote_budget=0)
        )
        try:
            await until(lambda: any(m.get("contract_id") == 12345 for _, m in exchange.requests))
            # External broker disposition, not a worker sell request.
            await exchange.push(
                aid,
                "proposal_open_contract",
                {
                    **exchange.positions[aid][12345],
                    "status": "sold",
                    "sell_time": now,
                    "sell_price": 0.85,
                    "profit": -0.15,
                    "transaction_ids": {"buy": 23456, "sell": 23457},
                },
            )
        finally:
            stop.set()
            await asyncio.wait_for(task, 4)
    with ResearchStore(db, read_only=True) as store:
        assert tuple(store.db.execute("SELECT status,profit,signal FROM contracts").fetchone()) == (
            "sold",
            "-0.15",
            None,
        )
        assert store.db.execute("select count(*) from transactions").fetchone()[0] == 2
        dump = "\n".join(store.db.iterdump())
        assert all(s not in dump for s in ("demo-test", "VRTC1", "CR2", "real-test"))
    assert not {next(iter(m)) for _, m in exchange.requests} & {"buy", "sell", "proposal"}


async def test_bad_tick_and_bounded_overflow_fail_closed(exchange, tmp_path):
    exchange.epoch = START + 2
    db = tmp_path / "gap.sqlite3"
    async with Writer(db, PLAN) as writer:
        exchange.first_tick = {"pip_size": 2}
        wire = await exchange.dial(PUBLIC, Pacer(1000), 2)
        try:
            with pytest.raises(BrokerError, match="Missing tick"):
                await asyncio.wait_for(
                    capture_connection(wire, writer, symbols=["R_100"], quote_budget=0), 3
                )
        finally:
            await wire.close()
        assert (
            await writer.call(
                lambda: writer.store.db.execute("select count(*) from ticks").fetchone()[0]
            )
            == 0
        )
        exchange.first_tick = None
        exchange.epoch += 2
        wire = await exchange.dial(PUBLIC, Pacer(1000), 2)
        original = writer.collector.ingest

        def slow(*args):
            time.sleep(0.08)
            return original(*args)

        writer.collector.ingest = slow
        t = asyncio.create_task(
            capture_connection(wire, writer, symbols=["R_100"], quote_budget=0, queue_limit=2)
        )
        try:
            await until(lambda: sum("ticks" in m for _, m in exchange.requests) >= 2)
            for i in range(6):
                await exchange.push(
                    "PUBLIC",
                    "tick",
                    {
                        "symbol": "R_100",
                        "epoch": exchange.server_epoch(),
                        "quote": 100 + i,
                        "pip_size": 2,
                    },
                )
            with pytest.raises(BrokerError, match="overflow"):
                await asyncio.wait_for(t, 4)
        finally:
            t.cancel()
            await wire.close()
            with suppress(asyncio.CancelledError, BrokerError):
                await t
    with ResearchStore(db, read_only=True) as s:
        assert {r[0] for r in s.db.execute("select reason from gaps")} >= {
            "missing_tick",
            "restart",
            "overflow",
        }
