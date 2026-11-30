import asyncio
import time
from dataclasses import replace
from decimal import Decimal

import pytest
from conftest import until
from pydantic import ValidationError

from deriv_oauth_and_ws import NoTouchSpec
from deriv_wire import BrokerError, OrderUncertain


def spec(**changes):
    return NoTouchSpec(
        **(
            {"symbol": "R_100", "stake": "1.00", "barrier": "+2.30", "duration": 1, "unit": "m"}
            | changes
        )
    )


@pytest.mark.parametrize(
    "change",
    [
        {"stake": 0},
        {"barrier": "0.1"},
        {"barrier": "+0.00"},
        {"duration": None},
        {"duration": True},
        {"date_expiry": 2000000000},
        {"contract_type": "CALL"},
    ],
)
def test_only_well_formed_notouch_cells(change):
    with pytest.raises(ValidationError):
        spec(**change)


async def test_bare_token_directory_and_balance_no_synthesised_tokens(open_session):
    s = await open_session("demo-test")
    snap = s.snapshot()
    assert snap["active"] == "VRTC1"
    real = next(a for a in snap["accounts"] if a["id"] == "CR2")
    assert real["kind"] == "real" and real["balance"] == "25" and not real["selectable"]
    with pytest.raises(BrokerError):
        await s.switch("CR2")
    assert "demo-test" not in str(snap)
    with pytest.raises(BrokerError, match="mismatch"):
        await open_session("acct1=CR2&token1=demo-test")


async def test_universe_aligned_and_concurrent_streams(open_session, exchange):
    s = await open_session()
    result = await s.discover_notouch()
    assert list(result["contracts"]) == ["R_100"] and result["errors"] == {
        "CLOSED": "MarketIsClosed"
    }
    assert result["contracts"]["R_100"] == [
        {
            "contract_type": "NOTOUCH",
            "min_contract_duration": "60s",
            "max_contract_duration": "3m",
            "expiry_type": "intraday",
            "market": "synthetic_index",
            "barriers": 1,
        }
    ]
    aligned = spec(duration=None, unit=None, date_expiry=int(time.time()) + 80, barrier="-0.25")
    async with s.stream_proposals(aligned) as upper, s.stream_proposals(spec()) as lower:
        a, b = await asyncio.gather(anext(upper), anext(lower))
        assert a.id != b.id and a.payout == Decimal("1.45")
        requests = [m for _, m in exchange.requests if "proposal" in m]
        assert all(
            m["subscribe"] == 1 and m["contract_type"] == "NOTOUCH" and m["symbol"] == "R_100"
            for m in requests
        )
        assert all(("duration" in m) != ("date_expiry" in m) for m in requests)
    assert sum("forget" in m for _, m in exchange.requests) == 2


async def test_order_execution_manual_updates_and_reauthorised_switch(open_session, exchange):
    s = await open_session(execution_mode="demo", max_ping_ms=1000)
    await until(lambda: s.feeds["CR2"].status == "live")
    q = await s.proposal(spec())
    cid = (await s.buy(q))["contract_id"]
    with pytest.raises(BrokerError, match="consumed"):
        await s.buy(q)
    await until(lambda: any(p["contract_id"] == str(cid) for p in s.snapshot()["positions"]))
    sold = await s.sell("VRTC1", cid)
    assert sold["sold_for"] == Decimal("1.2")
    await until(lambda: len(s.snapshot()["transactions"]) == 2 and not s.snapshot()["positions"])
    # Buy and sell from a different application on the same Deriv account.
    manual = await exchange.open_position("VRTC1", "CALL")
    await until(lambda: any(p["contract_type"] == "CALL" for p in s.snapshot()["positions"]))
    with pytest.raises(BrokerError, match="NOTOUCH"):
        await s.sell("VRTC1", manual)
    await exchange.close_position("VRTC1", manual)
    await until(lambda: not s.snapshot()["positions"])
    q = await s.proposal(spec())
    old = s.feeds["CR2"].wire
    async with s.stream_proposals(spec()) as prices:
        await anext(prices)
        await s.switch("CR2")
        with pytest.raises(BrokerError, match="selection changed"):
            await anext(prices)
    assert old.closed.is_set() and s.active_id == "CR2" and s.snapshot()["transactions"] == []
    assert sum(m.get("authorize") == "real-test" for _, m in exchange.requests) >= 2
    with pytest.raises(BrokerError, match="disabled"):
        await s.buy(await s.proposal(spec()))
    await s.switch("VRTC1")
    assert len(s.snapshot()["transactions"]) == 4
    with pytest.raises(BrokerError, match="wrong-account"):
        await s.buy(q)
    assert (
        sum("buy" in m for _, m in exchange.requests) == 1
        and sum("sell" in m for _, m in exchange.requests) == 1
    )


async def test_execution_guards(open_session, exchange):
    off = await open_session()
    q = await off.proposal(spec())
    with pytest.raises(BrokerError, match="disabled"):
        await off.buy(q)
    s = await open_session("demo-test", execution_mode="demo", max_ping_ms=1000)
    q = await s.proposal(spec())
    wire = s.feeds[s.active_id].wire
    with pytest.raises(BrokerError, match="Unknown"):
        await s.buy(replace(q, ask=Decimal("0.01")))
    s.feeds[s.active_id].ping_ms = 1001
    with pytest.raises(BrokerError, match="latency"):
        await s.buy(q)
    s.feeds[s.active_id].ping_ms = 1
    with pytest.raises(BrokerError, match="stake"):
        await s.buy(await s.proposal(spec(stake=2)))
    exchange.spot_time = int(time.time()) - 15
    with pytest.raises(BrokerError, match="Stale"):
        await s.buy(await s.proposal(spec()))
    s.feeds[s.active_id].account.scopes = frozenset({"read"})
    with pytest.raises(BrokerError, match="scope"):
        await s.buy(q)
    assert not wire.closed.is_set() and not any("buy" in m for _, m in exchange.requests)


async def test_disconnect_reconciles_and_never_replays_ambiguous_order(open_session, exchange):
    s = await open_session("demo-test", execution_mode="demo", max_ping_ms=1000)
    exchange.drop_buy_ack = True
    first = s.feeds["VRTC1"].wire
    with pytest.raises(OrderUncertain):
        await s.buy(await s.proposal(spec()))
    await until(lambda: s.feeds["VRTC1"].status == "live" and s.feeds["VRTC1"].wire is not first)
    snap = s.snapshot()
    assert snap["orders_uncertain"] and len(snap["positions"]) == len(snap["transactions"]) == 1
    with pytest.raises(OrderUncertain):
        await s.buy(await s.proposal(spec()))
    assert sum("buy" in m for _, m in exchange.requests) == 1


async def test_invalid_token_error_does_not_contain_echo(open_session):
    with pytest.raises(BrokerError) as e:
        await open_session("secret-canary")
    assert e.value.code == "InvalidToken" and "secret-canary" not in str(e.value)


async def test_contract_guardian_stream_and_unavailable_resale(open_session, exchange):
    s = await open_session("demo-test", execution_mode="demo", max_ping_ms=1000)
    cid = await exchange.open_position("VRTC1")
    async with s.contract_updates("VRTC1", cid) as updates:
        assert (await anext(updates))["contract_id"] == cid
        row = exchange.positions["VRTC1"][cid]
        for bid in [1.2, 1.3, 0.85]:
            await exchange.push("VRTC1", "proposal_open_contract", row | {"bid_price": bid})
        assert [float((await anext(updates))["bid_price"]) for _ in range(3)] == [1.2, 1.3, 0.85]
        row["is_valid_to_sell"] = 0
        with pytest.raises(BrokerError, match="resellable"):
            await s.sell("VRTC1", cid)
        with pytest.raises(BrokerError, match="account"):
            await s.sell("CR2", cid)
    assert not any("sell" in m for _, m in exchange.requests)
    assert any("forget" in m for _, m in exchange.requests)


async def test_other_account_live_balance_and_isolated_positions(open_session, exchange):
    s = await open_session()
    await until(lambda: s.feeds["CR2"].status == "live")
    cid = await exchange.open_position("CR2")
    await until(lambda: s.identity.accounts["CR2"].balance == "24")
    assert s.active_id == "VRTC1" and not s.snapshot()["positions"]
    await s.switch("CR2")
    assert s.snapshot()["positions"][0]["contract_id"] == str(cid)
