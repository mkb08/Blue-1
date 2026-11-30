"""Phone Autostart lifecycle. Only a local Options peer; no network identity or live funds."""

import asyncio
import threading
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest
from conftest import until
from pydantic import ValidationError

from config import Settings
from research_feed import MarketSegment
from scripts import phone_demo
from window_clock_and_matrix import window_start

ROUTE = "/api/desk/control"
PIN = "b4" * 32
ARM = "ARM DEMO DOT44"


async def desk(client):
    return (await client.get("/api/state")).json()["desk"]


async def request_on(client):
    return {"action": "auto-on", "ticket": (await desk(client))["autoTicket"], "confirmation": ARM}


class Warmup:
    """Deterministic feed timing; ledger/arming/lease/HTTP and broker mirror are real.

    The qualified buy through this endpoint uses actual panels in test_meridian_council.py.
    These lifecycle tests intentionally never present a buyable proposal.
    """

    def __init__(self):
        self.ready = asyncio.Event()
        self.ended = asyncio.Event()
        self.now = window_start(1800000000) + 130

    async def __call__(self, writer, cfg, *, session, council, stop, **kwargs):
        self.c, self.broker = council, session
        self.segment = MarketSegment(
            lambda: self.now, lambda: not stop.is_set(), lambda s, t: True, lambda t: True
        )
        council.bind(self.segment)
        self.ready.set()
        try:
            await stop.wait()
        finally:
            council.unbind(self.segment)
            self.ended.set()

    def panel(self):
        self.c.last_panel = SimpleNamespace(
            model_hash=PIN, window=window_start(self.now), epoch=self.now
        )
        self.c.publish()


@pytest.fixture
def warm(monkeypatch):
    w = Warmup()
    monkeypatch.setattr(time, "time", lambda: w.now)
    return w


@pytest.mark.parametrize(
    "bad",
    [
        {"execution_mode": "real"},
        {"execution_mode": "off"},
        {"deriv_mode": "v3"},
        {"deriv_demo_only": False},
        {"meridian_accounts": ""},
        {"meridian_accounts": "D1,D2"},
        {"max_stake": 2},
        {"meridian_daily_cap": 4},
        {"meridian_arm_s": 301},
    ],
)
def test_autostart_capability_cannot_relax_account_or_risk_limits(bad):
    with pytest.raises(ValidationError):
        Settings(
            **(
                {
                    "deriv_mode": "pkce",
                    "deriv_demo_only": True,
                    "execution_mode": "demo",
                    "meridian_demo_autostart": True,
                    "meridian_accounts": "DOT44",
                }
                | bad
            )
        )


def test_private_launcher_requires_local_opt_in_and_one_verified_id(monkeypatch, tmp_path):
    monkeypatch.setenv("EXECUTION_MODE", "real")
    monkeypatch.setenv("MERIDIAN_DEMO_AUTOSTART", "true")
    monkeypatch.setenv("MERIDIAN_MODEL_HASH", "0" * 64)
    monkeypatch.setenv("MERIDIAN_DAILY_CAP", "100000")
    monkeypatch.setenv("MERIDIAN_ACCOUNTS", "DOT99")
    monkeypatch.setenv("DERIV_CLIENT_ID", "fixture-oauth")
    monkeypatch.setenv("DERIV_PAT_APP_ID", "fixture-pat-app")
    monkeypatch.setattr(phone_demo, "getpass", lambda prompt: "")
    origin = "https://private.example.test"
    cfg = phone_demo.configure(origin, tmp_path)
    assert (
        not cfg.meridian_demo_autostart
        and cfg.execution_mode == "off"
        and not cfg.meridian_model_hash
    )
    with pytest.raises(phone_demo.SetupError, match="verified DEMO ID"):
        phone_demo.configure(origin, tmp_path, demo_trading=True)
    monkeypatch.setattr(phone_demo, "getpass", lambda prompt: "DOT44")
    monkeypatch.setattr("builtins.input", lambda _: PIN)
    cfg = phone_demo.configure(origin, tmp_path, demo_trading=True)
    assert (
        cfg.meridian_accounts == ("DOT44",) and cfg.deriv_demo_only and cfg.execution_mode == "demo"
    )
    assert cfg.meridian_demo_autostart and cfg.meridian_model_hash == PIN
    assert (cfg.max_stake, cfg.meridian_daily_cap, cfg.meridian_arm_s) == (
        Decimal(1),
        Decimal(3),
        300,
    )
    assert not list(tmp_path.iterdir())  # no persisted account, consent or auto-approval


@pytest.mark.parametrize(
    "cfg",
    [{"execution_mode": "off", "meridian_demo_autostart": False}, {"meridian_accounts": "DOT99"}],
)
async def test_controls_cannot_enable_execution_on_an_observer_or_a_real_id(
    cfg, demo_console, tmp_path
):
    async with demo_console(**cfg) as (c, _):
        state = (await c.get("/api/state")).json()
        assert [a["id"] for a in state["mirror"]["accounts"]] == ["DOT44"]
        for phrase in (ARM, "ARM REAL DOT99"):
            r = await c.post(
                ROUTE,
                json={"action": "auto-on", "confirmation": phrase, "ticket": "not-an-authority"},
            )
            assert r.status_code == 403
        assert not list(tmp_path.iterdir()) and not (await desk(c))["owned"]


async def test_controls_reject_wrong_origin_session_confirmation_and_replayed_on(
    demo_console, warm, tmp_path
):
    async with demo_console(runner=warm) as (c, other):
        on = await request_on(c)
        assert (
            await c.post(ROUTE, json=on, headers={"Origin": "https://other.invalid"})
        ).status_code == 403
        for patch in ({"account": "DOT99"}, {"pin": PIN}, {"price": 1}):
            assert (await c.post(ROUTE, json=on | patch)).status_code == 400
        assert (
            await c.post(ROUTE, json=on | {"confirmation": "ARM REAL DOT44"})
        ).status_code == 409
        assert (await other.post(ROUTE, json=on)).status_code == 403
        assert not list(tmp_path.iterdir())
        assert (await c.post(ROUTE, json={"action": "auto-off"})).is_success
        assert (await c.post(ROUTE, json=on)).status_code == 409  # late On arriving after Off
        assert not list(tmp_path.iterdir())
        on = await request_on(c)
        assert (await c.post(ROUTE, json=on)).is_success
        assert (await other.post("/auth/pat", json={"token": "different-fixture"})).is_success
        assert (await other.post(ROUTE, json={"action": "auto-off"})).status_code == 403
        assert (await other.post(ROUTE, json=on)).status_code == 409
        assert (await other.post(ROUTE, json=await request_on(other))).status_code == 409
        assert not (await desk(other))["autoStarting"]
        assert (await c.post(ROUTE, json={"action": "arm", "confirmation": ARM})).status_code == 409
        assert (await c.post(ROUTE, json={"action": "auto-off"})).is_success


@pytest.mark.parametrize(
    "abort", ["auto-off", "stop", "disarm", "logout", "replace-login", "switch"]
)
async def test_no_late_activation_after_operator_cancels_warmup(
    abort, demo_console, warm, exchange
):
    async with demo_console(runner=warm, meridian_model_hash=PIN) as (c, _):
        on = await request_on(c)
        r = await c.post(ROUTE, json=on)
        assert r.json()["autoStarting"] and not r.json()["armed"]
        await asyncio.wait_for(warm.ready.wait(), 3)
        if abort == "logout":
            assert (await c.post("/auth/logout", json={})).is_success
            assert (await c.get("/api/state")).status_code == 401
        elif abort == "switch":
            # Even a refused selection must stop the old run; never arm the old feed later.
            assert (await c.post("/api/switch", json={"account_id": "DOT99"})).status_code == 409
        elif abort == "replace-login":
            assert (await c.post("/auth/pat", json={"token": "new-fixture"})).is_success
        else:
            assert (await c.post(ROUTE, json={"action": abort})).is_success
        warm.panel()
        if abort != "logout":
            d = await desk(c)
            assert not d["autoStarting"] and not d["armed"] and d["owned"] == (abort == "disarm")
            assert (await c.post(ROUTE, json=on)).status_code == 409
        assert warm.c.grant is None and warm.ended.is_set() == (abort != "disarm")
    assert not any("buy" in m or "sell" in m for _, m in exchange.requests)


@pytest.mark.parametrize(
    "blocked",
    [
        "missing-pin",
        "wrong-pin",
        "timeout",
        "rollover",
        "generation",
        "market-rebind",
        "latency",
        "uncertain",
        "token-expired",
        "type",
    ],
)
async def test_arm_attempt_is_bounded_single_use_and_fails_closed(
    blocked, demo_console, warm, monkeypatch
):
    if blocked == "timeout":
        monkeypatch.setattr("app.START_TIMEOUT", 0.25)
    pin = {"missing-pin": "", "wrong-pin": "01" * 32}.get(blocked, PIN)
    async with demo_console(runner=warm, meridian_model_hash=pin) as (c, _):
        on = await request_on(c)
        assert (await c.post(ROUTE, json=on)).is_success
        await asyncio.wait_for(warm.ready.wait(), 2)
        feed = warm.broker.feeds["DOT44"]
        if blocked == "rollover":
            warm.now += 300
        if blocked == "generation":
            warm.broker.generation += 1
        if blocked == "market-rebind":
            warm.c.unbind(warm.segment)
            warm.c.bind(warm.segment)
        if blocked == "latency":
            feed.ping_ms = 150
        if blocked == "uncertain":
            warm.broker._uncertain_accounts.add("DOT44")
        if blocked == "token-expired":
            warm.broker.identity.expires = time.monotonic() - 1
        if blocked == "type":
            feed.account.demo = False
        if blocked != "timeout":
            warm.panel()
        async with asyncio.timeout(3):
            while (d := await desk(c))["autoStarting"]:
                await asyncio.sleep(0.01)
        assert d["owned"] and not d["armed"] and d["autoNotice"]
        if blocked.endswith("-pin"):
            assert "model approval" in d["autoNotice"]
        # Later eligible evidence must not repeat an unsuccessful On.
        feed.ping_ms = 1
        warm.panel()
        await asyncio.sleep(0)
        assert warm.c.grant is None


async def test_reviewed_observer_lease_is_reused_but_consent_cannot_cross_a_reconnect(
    demo_console, warm, tmp_path
):
    async with demo_console(runner=warm) as (client, _):
        assert (await client.post(ROUTE, json={"action": "start"})).is_success
        await asyncio.wait_for(warm.ready.wait(), 2)
        warm.panel()
        reviewed = await request_on(client)
        initial = await desk(client)
        (tmp_path / initial["pinFile"]).write_text(PIN + "\n")  # local approval, no browser write
        feed = warm.broker.feeds["DOT44"]
        old = feed.wire
        old.abort()
        await until(lambda: feed.wire and feed.wire is not old and feed.status == "live", 5)
        assert (await client.post(ROUTE, json=reviewed)).status_code == 409
        reviewed = await request_on(client)
        warm.now += 300
        warm.panel()
        assert (await client.post(ROUTE, json=reviewed)).status_code == 409
        assert warm.c.grant is None
        assert (await client.post(ROUTE, json=await request_on(client))).is_success
        await until(warm.c.armed)
        assert (await desk(client))["lease"] == initial["lease"]


async def test_off_during_blocking_local_approval_read_cannot_arm_after_shutdown(
    demo_console, warm, monkeypatch
):
    reading, release = threading.Event(), threading.Event()

    def read_pin(_):
        reading.set()
        assert release.wait(5)
        return PIN

    monkeypatch.setattr("app.account_pin", read_pin)
    try:
        async with demo_console(runner=warm) as (c, _):
            on = await request_on(c)
            assert (await c.post(ROUTE, json=on)).is_success
            await asyncio.wait_for(warm.ready.wait(), 3)
            warm.panel()
            assert await asyncio.to_thread(reading.wait, 2)
            r = await c.post(ROUTE, json={"action": "auto-off"})
            assert r.is_success and not r.json()["owned"]
            release.set()
            assert (await c.post(ROUTE, json=on)).status_code == 409
            assert not warm.c.active and warm.c.grant is None
    finally:
        release.set()


async def test_grant_not_renewed_by_next_window_or_dashboard_refresh(demo_console, warm):
    async with demo_console(runner=warm, meridian_model_hash=PIN) as (c, _):
        on = await request_on(c)
        assert (await c.post(ROUTE, json=on)).is_success
        await asyncio.wait_for(warm.ready.wait(), 3)
        warm.panel()
        await until(warm.c.armed)
        grant = warm.c.grant
        assert (await c.get("/api/bootstrap")).json()["desk"]["armed"] and warm.c.grant is grant
        warm.now += 300
        warm.panel()
        assert not (await desk(c))["armed"] and not (await desk(c))["autoStarting"]
        assert (await c.post(ROUTE, json=on)).status_code == 409 and warm.c.grant is grant
