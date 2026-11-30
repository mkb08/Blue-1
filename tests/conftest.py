"""Loopback Deriv protocol peer. Every credential, quote and position here is synthetic."""

import asyncio
import itertools
import json
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from jsonschema import Draft4Validator
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from config import Settings
from deriv_auth import parse_credentials
from deriv_oauth_and_ws import DerivSession
from deriv_wire import Pacer, Wire

REDIRECT = "https://other.invalid/return?acct7=cr2&token7=real-test&cur7=eur&acct3=vrtc1&token3=demo-test&cur3=usd"
ROWS = [
    {"loginid": a, "currency": c, "is_virtual": v, "is_disabled": 0, "account_category": "trading"}
    for a, c, v in [("VRTC1", "USD", 1), ("CR2", "EUR", 0), ("MF3", "GBP", 0)]
]


class Exchange:
    def __init__(self):
        self.requests = []
        self.by_socket = {}
        self.subs = defaultdict(dict)
        self.cash = {"VRTC1": 1000, "CR2": 25, "MF3": 100, "DOT44": 55}
        self.positions = defaultdict(dict)
        self.journal = defaultdict(list)
        self.ids = itertools.count(901)
        self.drop_buy_ack = False
        self.proposal_payout = "1.45"
        self.scopes = ["read", "trade", "trading_information"]
        self.spot_time = None
        self.server_start = time.monotonic()
        self.epoch = None
        self.first_tick = None

    async def dial(self, url, pacer, timeout):
        u = urlsplit(url)
        path = "/"
        if u.path.endswith("/public"):
            assert u.hostname == "api.derivws.com" and not u.query
            path = "/PUBLIC"
        elif u.path.endswith("/demo"):
            assert u.hostname == "api.derivws.com" and "otp" in parse_qs(u.query)
            path = "/DOT44"
        else:
            assert u.hostname == "ws.derivws.com" and u.path == "/websockets/v3"
            assert parse_qs(u.query)["app_id"] == ["123"]
        return await Wire.open(self.base + path, pacer, timeout)

    async def peer(self, ws):
        aid = ws.request.path[1:] if ws.request.path in ("/DOT44", "/PUBLIC") else None
        self.by_socket[ws] = aid
        try:
            async for raw in ws:
                msg = json.loads(raw)
                op, rid = next(iter(msg)), msg["req_id"]
                self.requests.append((aid, msg))
                frame = {"msg_type": op, "req_id": rid, "echo_req": msg}
                if msg.get("subscribe"):
                    sid = f"{rid:032x}"
                    self.subs[ws][sid] = op, rid
                    frame["subscription"] = {"id": sid}
                if op == "authorize":
                    aid = {"real-test": "CR2", "demo-test": "VRTC1"}.get(msg[op])
                    self.by_socket[ws] = aid
                    if not aid:
                        frame["error"] = {
                            "code": "InvalidToken",
                            "message": "Secret should not be forwarded: " + msg[op],
                        }
                    else:
                        row = next(r for r in ROWS if r["loginid"] == aid)
                        frame[op] = {
                            **row,
                            "balance": self.cash[aid],
                            "account_list": ROWS,
                            "scopes": self.scopes,
                        }
                elif op == "account_list":
                    frame[op] = ROWS
                elif op == "balance":
                    frame[op] = {
                        "balance": self.cash[aid],
                        "currency": "EUR" if aid == "CR2" else "USD",
                        "loginid": aid,
                    }
                    if msg.get("account") == "all":
                        frame[op]["accounts"] = {
                            r["loginid"]: {"balance": self.cash[r["loginid"]]} for r in ROWS
                        }
                elif op == "transaction" or (
                    op == "proposal_open_contract" and not msg.get("contract_id")
                ):
                    continue  # no immediate acknowledgement on an idle account
                elif op == "portfolio":
                    frame[op] = {"contracts": list(self.positions[aid].values())}
                elif op == "statement":
                    frame[op] = {"transactions": list(reversed(self.journal[aid]))}
                elif op == "time":
                    frame[op] = self.server_epoch()
                elif op == "ticks":
                    frame["msg_type"] = "tick"
                    frame["tick"] = (
                        {
                            "symbol": msg["ticks"],
                            "id": sid,
                            "epoch": self.server_epoch(),
                            "quote": 100.03,
                            "pip_size": 2,
                        }
                        if self.first_tick is None
                        else self.first_tick
                    )
                elif op == "ping":
                    frame[op] = "pong"
                elif op == "active_symbols":
                    key = "underlying_symbol" if aid in ("DOT44", "PUBLIC") else "symbol"
                    pip = "pip_size" if key == "underlying_symbol" else "pip"
                    frame[op] = [
                        {
                            key: s,
                            pip: 0.01,
                            "exchange_is_open": int(s != "CLOSED"),
                            "is_trading_suspended": 0,
                        }
                        for s in ("R_100", "frxEURUSD", "CLOSED")
                    ]
                elif op == "contracts_for":
                    if msg[op] == "CLOSED":
                        frame["error"] = {"code": "MarketIsClosed"}
                    else:
                        rows = [{"contract_type": "CALL"}]
                        if msg[op] == "R_100":
                            rows.append(
                                {
                                    "contract_type": "NOTOUCH",
                                    "min_contract_duration": "60s",
                                    "max_contract_duration": "3m",
                                    "expiry_type": "intraday",
                                    "market": "synthetic_index",
                                    "barriers": 1,
                                }
                            )
                        frame[op] = {"available": rows}
                elif op == "proposal":
                    assert msg["contract_type"] == "NOTOUCH"
                    frame[op] = {
                        "id": f"{next(self.ids):032x}",
                        "ask_price": msg["amount"],
                        "payout": self.proposal_payout,
                        "spot_time": self.spot_time or self.server_epoch(),
                        "spot": 100.03,
                        "date_start": self.server_epoch(),
                    }
                elif op == "buy":
                    cid = await self.open_position(aid)
                    if self.drop_buy_ack:
                        await ws.close()
                        break
                    frame[op] = {"contract_id": cid, "buy_price": msg["price"]}
                elif op == "proposal_open_contract":
                    row = self.positions[aid].get(msg["contract_id"])
                    if row:
                        frame[op] = row
                    else:
                        frame["error"] = {"code": "InvalidContractID"}
                elif op == "sell":
                    await self.close_position(aid, msg[op])
                    frame[op] = {"contract_id": msg[op], "sold_for": 1.2}
                elif op == "forget":
                    frame[op] = int(self.subs[ws].pop(msg[op], None) is not None)
                else:
                    raise AssertionError(f"Unexpected request kind: {op}")
                await ws.send(json.dumps(frame))
        except ConnectionClosed:
            pass
        finally:
            self.by_socket.pop(ws, None)
            self.subs.pop(ws, None)

    def server_epoch(self):
        return (
            int(time.time())
            if self.epoch is None
            else self.epoch + int(time.monotonic() - self.server_start)
        )

    async def push(self, aid, op, value):
        for ws, account in list(self.by_socket.items()):
            if account == aid:
                for sid, (kind, rid) in list(self.subs[ws].items()):
                    if op == kind or (op == "tick" and kind == "ticks"):
                        await ws.send(
                            json.dumps(
                                {
                                    "msg_type": op,
                                    "subscription": {"id": sid},
                                    "req_id": rid,
                                    op: value,
                                }
                            )
                        )

    async def _tx(self, aid, cid, action):
        row = {
            "transaction_id": next(self.ids),
            "contract_id": cid,
            "action": action,
            "transaction_time": int(time.time()),
            "amount": -1 if action == "buy" else 1.2,
        }
        self.journal[aid].append({**row, "action_type": action})
        self.cash[aid] += row["amount"]
        await self.push(aid, "transaction", row)
        await self.push(aid, "balance", {"balance": self.cash[aid], "loginid": aid})

    async def open_position(self, aid, kind="NOTOUCH"):
        cid = next(self.ids)
        row = self.positions[aid][cid] = {
            "contract_id": cid,
            "contract_type": kind,
            "status": "open",
            "is_valid_to_sell": 1,
            "is_sold": 0,
            "bid_price": 1.2,
        }
        await self._tx(aid, cid, "buy")
        await self.push(aid, "proposal_open_contract", row)
        return cid

    async def close_position(self, aid, cid):
        row = self.positions[aid].pop(cid)
        await self._tx(aid, cid, "sell")
        await self.push(aid, "proposal_open_contract", {**row, "status": "sold", "is_sold": 1})


def pytest_addoption(parser):
    parser.addoption(
        "--v3-schemas", type=Path, help="Official binary-com/websockets config/v3 directory"
    )
    parser.addoption(
        "--options-schemas", type=Path, help="Official deriv-api-schemas schemas directory"
    )


@pytest.fixture
async def exchange(request):
    e = Exchange()
    async with serve(e.peer, "127.0.0.1", 0) as server:
        e.base = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        yield e
    # Optional wire audit against pinned upstream schemas, without fetching during tests.
    validators = {}
    for aid, msg in e.requests:
        modern = aid in ("DOT44", "PUBLIC")
        root = request.config.getoption("--options-schemas" if modern else "--v3-schemas")
        if root:
            op = next(iter(msg))
            file = root / (op + "_request.schema.json") if modern else root / op / "send.json"
            if file not in validators:
                validators[file] = Draft4Validator(json.loads(file.read_text()))
            validators[file].validate(msg)


@pytest.fixture
async def open_session(exchange):
    sessions = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(500))
    ) as http:

        async def create(creds=REDIRECT, **kwargs):
            cfg = Settings(deriv_app_id="123", **kwargs)
            s = DerivSession(cfg, http, dial=exchange.dial, pacer=Pacer(10_000))
            sessions.append(s)
            await s.login(parse_credentials(creds))
            return s

        yield create
        await asyncio.gather(*(s.close() for s in sessions))


async def until(predicate, seconds=4):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.005)


@pytest.fixture
def demo_console(exchange, tmp_path):
    """Two isolated browser cookie jars -> real demo worker -> fixture REST and local Options WS."""
    from app import create_app
    from research_feed import run_live

    def provider(req):
        assert req.url.host == "api.derivws.com" and req.headers["Deriv-App-ID"] == "test-app"
        if req.url.path == "/trading/v1/options/accounts":
            common = {"currency": "USD", "balance": exchange.cash["DOT44"], "status": "active"}
            rows = [
                {**common, "account_id": key, "account_type": kind}
                for key, kind in (("DOT99", "real"), ("DOT44", "demo"))
            ]
            return httpx.Response(200, json={"data": rows})
        assert req.url.path == "/trading/v1/options/accounts/DOT44/otp"
        return httpx.Response(
            200,
            json={
                "data": {"url": "wss://api.derivws.com/trading/v1/options/ws/demo?otp=test-ticket"}
            },
        )

    @asynccontextmanager
    async def build(*, runner=run_live, **overrides):
        origin = "https://private.example.test"
        cfg = Settings(
            **(
                {
                    "public_origin": origin,
                    "deriv_mode": "pkce",
                    "deriv_demo_only": True,
                    "execution_mode": "demo",
                    "meridian_demo_autostart": True,
                    "meridian_accounts": "DOT44",
                    "deriv_pat_app_id": "test-app",
                    "meridian_home": str(tmp_path),
                    "ws_requests_per_second": 50,
                    "ws_timeout_s": 2,
                }
                | overrides
            )
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as upstream:

            def session(cfg, _, **kw):
                return DerivSession(cfg, upstream, dial=exchange.dial, **kw)

            app = create_app(cfg, broker_factory=session, runner=runner, poll_dashboard=True)
            args = {
                "transport": httpx.ASGITransport(app=app),
                "base_url": origin,
                "headers": {"Origin": origin},
            }
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(**args) as client,
                httpx.AsyncClient(**args) as other,
            ):
                for c in (client, other):
                    await c.get("/api/bootstrap")
                assert (await client.post("/auth/pat", json={"token": "only-a-fixture"})).is_success
                yield client, other

    return build
