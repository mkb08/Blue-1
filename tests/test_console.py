import logging
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from config import Settings
from phase1_api import CallbackLogFilter, create_app

ORIGIN = "http://localhost:8000"
H = {"Origin": ORIGIN}


class SessionProbe:
    """Route test double; the real brokerage layer is exercised over loopback separately."""

    def __init__(self, cfg, http, *, pacer, changed):
        self.identity = SimpleNamespace(expires=None)
        self.changed = changed
        self.active = None

    async def login(self, c, attempt):
        self.active = c.accounts[0].loginid if c.accounts else "VRTC1"

    def snapshot(self):
        return {"active": self.active}

    async def switch(self, account_id):
        self.active = account_id
        self.changed()

    async def close(self):
        self.active = None


def test_callback_state_rotation_sanitisation_replay_and_isolation():
    app = create_app(Settings(deriv_app_id="123"), broker_factory=SessionProbe)
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as c:
        home = c.get("/")
        assert home.status_code == 200 and "Sign in with Deriv" in home.text
        assert (
            "HttpOnly" in home.headers["set-cookie"]
            and "samesite=lax" in home.headers["set-cookie"].lower()
        )
        before = c.cookies["nt_session"]
        auth = c.get("/auth/login")
        state = parse_qs(urlsplit(auth.headers["location"]).query)["state"][0]
        url = f"/auth/callback?acct1=VRTC1&token1=secret-canary&cur1=USD&state={state}"
        done = c.get(url)
        assert done.status_code == 303 and done.headers["location"] == "/"
        assert (
            done.headers["cache-control"] == "no-store"
            and done.headers["referrer-policy"] == "no-referrer"
        )
        assert c.cookies["nt_session"] != before
        snap = c.get("/api/state")
        assert snap.json()["mirror"] == {"active": "VRTC1"} and "secret-canary" not in snap.text
        assert c.get(url).status_code == 303
        assert "No matching sign-in" in c.get("/api/state").json()["notice"]
        current = c.cookies["nt_session"]
        c.cookies.clear()
        assert c.get("/api/state", headers={"Cookie": "nt_session=" + before}).status_code == 401
        c.get("/")
        assert c.get("/api/state").json()["mirror"] is None
        assert c.post("/api/switch", json={"account_id": "CR2"}, headers=H).status_code == 401
        c.cookies.clear()
        assert (
            c.post(
                "/auth/logout", json={}, headers={**H, "Cookie": "nt_session=" + current}
            ).status_code
            == 200
        )
        assert c.get("/api/state", headers={"Cookie": "nt_session=" + current}).status_code == 401


def test_origin_fallback_websocket_and_logout():
    app = create_app(Settings(), broker_factory=SessionProbe)
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as c:
        c.get("/")
        assert (
            c.post(
                "/auth/fallback",
                json={"value": "fake"},
                headers={"Origin": "https://other.invalid"},
            ).status_code
            == 403
        )
        assert (
            c.post("/auth/fallback", json={"value": {"token": "canary"}}, headers=H).status_code
            == 400
        )
        assert c.post("/auth/fallback", content="value=canary", headers=H).status_code == 415
        assert c.post("/auth/fallback", json={"value": "x" * 41000}, headers=H).status_code == 413
        assert (
            c.post("/auth/fallback", json={"value": "synthetic-bare"}, headers=H).status_code == 200
        )
        assert c.post("/api/switch", json={"account_id": "CR2"}, headers=H).status_code == 200
        with c.websocket_connect("ws://localhost:8000/ws", headers=H) as ws:
            assert ws.receive_json()["mirror"] == {"active": "CR2"}
        with (
            pytest.raises(WebSocketDisconnect),
            c.websocket_connect(
                "ws://localhost:8000/ws", headers={"Origin": "https://other.invalid"}
            ),
        ):
            pass
        assert c.post("/auth/logout", json={}, headers=H).status_code == 200
        assert c.get("/api/state").status_code == 401


def test_wrong_state_never_activates_session_and_never_echoes_code():
    with TestClient(
        create_app(Settings(deriv_mode="pkce", deriv_client_id="cli"), broker_factory=SessionProbe),
        base_url=ORIGIN,
        follow_redirects=False,
    ) as c:
        c.get("/")
        c.get("/auth/login")
        r = c.get("/auth/callback?code=secret-canary&state=not-a-match")
        assert r.status_code == 303 and r.headers["location"] == "/"
        snap = c.get("/api/state")
        assert snap.json()["mirror"] is None and "secret-canary" not in snap.text
        assert (
            c.post("/auth/fallback", json={"value": "?code=private&state=x"}, headers=H).status_code
            == 400
        )


def test_callback_access_log_redaction():
    r = logging.LogRecord(
        "uvicorn.access",
        20,
        "",
        0,
        "%s - %s %s HTTP/%s %s",
        ("client", "GET", "/auth/callback?token1=secret", "1.1", 303),
        None,
    )
    assert CallbackLogFilter().filter(r) and "secret" not in r.getMessage()


async def test_console_to_broker_end_to_end(exchange):
    from functools import partial
    from urllib.parse import urlsplit

    import httpx
    from conftest import REDIRECT

    from deriv_oauth_and_ws import DerivSession

    app = create_app(
        Settings(deriv_app_id="123", ws_requests_per_second=50),
        broker_factory=partial(DerivSession, dial=exchange.dial),
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client,
    ):
        await client.get("/")
        auth = await client.get("/auth/login")
        nonce = parse_qs(urlsplit(auth.headers["location"]).query)["state"][0]
        redirect = await client.get(
            "/auth/callback?" + urlsplit(REDIRECT).query + "&state=" + nonce
        )
        assert redirect.status_code == 303 and redirect.headers["location"] == "/"
        snap = (await client.get("/api/state")).json()
        assert snap["mirror"]["active"] == "VRTC1" and snap["execution_mode"] == "off"
        cid = await exchange.open_position("CR2")  # external platform purchase
        assert (await client.post("/api/switch", json={"account_id": "CR2"}, headers=H)).is_success
        state = await client.get("/api/state")
        assert not any(token in state.text for token in ("demo-test", "real-test"))
        assert state.json()["mirror"]["positions"][0]["contract_id"] == str(cid)
        assert not any("buy" in m or "sell" in m for _, m in exchange.requests)
        assert (await client.post("/auth/logout", json={}, headers=H)).is_success
