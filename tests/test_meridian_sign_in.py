"""Private UI/API session to Options REST and an actual loopback broker socket; no real credentials."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app import create_app
from config import Settings
from deriv_oauth_and_ws import DerivSession
from scripts.check_meridian_worker import check

ORIGIN = "https://desk.example.test"
HEADERS = {"Origin": ORIGIN}
COOKIE = "meridian_m5_session"


@pytest.mark.parametrize("flow", ["oauth", "cancel_then_pat", "legacy_with_pat_only"])
async def test_observe_only_options_sign_in_to_account_and_frames(flow, exchange, tmp_path):
    cfg = Settings(
        public_origin=ORIGIN,
        deriv_mode="v3" if flow == "legacy_with_pat_only" else "pkce",
        deriv_client_id="test-oauth-app",
        deriv_pat_app_id="test-pat-app",
        meridian_home=str(tmp_path),
        meridian_accounts="DOT44",
        meridian_symbols="R_100",
        ws_requests_per_second=50,
        meridian_quote_budget=0,
    )
    calls = []
    challenge = ""

    def broker_http(req):
        calls.append(req.url.path)
        assert req.url.scheme == "https" and not req.url.query
        if req.url.host == "auth.deriv.com":
            assert flow == "oauth" and req.url.path == "/oauth2/token" and req.method == "POST"
            fields = parse_qs(req.content.decode())
            (verifier,) = fields.pop("code_verifier")
            assert (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                .decode()
                .rstrip("=")
                == challenge
            )
            assert fields == {
                "grant_type": ["authorization_code"],
                "code": ["fixture-code"],
                "client_id": [cfg.deriv_client_id],
                "redirect_uri": [ORIGIN + "/auth/callback"],
            }
            return httpx.Response(
                200,
                json={"access_token": "fixture-bearer", "token_type": "Bearer", "expires_in": 120},
            )
        assert req.url.host == "api.derivws.com"
        if flow == "oauth":
            assert (
                req.headers["Authorization"] == "Bearer fixture-bearer"
                and "Deriv-App-ID" not in req.headers
            )
        else:
            assert req.headers["Deriv-App-ID"] == cfg.deriv_pat_app_id
            if req.headers["Authorization"] == "Bearer rejected-pat":
                return httpx.Response(401, json={"error": "private broker detail not to forward"})
            assert req.headers["Authorization"] == "Bearer fixture-pat"
        if req.url.path == "/trading/v1/options/accounts":
            assert req.method == "GET"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "account_id": "DOT44",
                            "account_type": "demo",
                            "currency": "USD",
                            "balance": 55,
                            "status": "active",
                        }
                    ]
                },
            )
        assert req.url.path == "/trading/v1/options/accounts/DOT44/otp" and req.method == "POST"
        return httpx.Response(
            200,
            json={
                "data": {
                    "url": "wss://api.derivws.com/trading/v1/options/ws/demo?otp=fixture-ticket"
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(broker_http)) as broker:

        def session(config, _, **kwargs):
            return DerivSession(config, broker, dial=exchange.dial, **kwargs)

        app = create_app(cfg, broker_factory=session)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(base_url=ORIGIN, transport=httpx.ASGITransport(app=app)) as client,
        ):
            # Probes and the public tape never open an account or allocate a ledger.
            health = await client.get("/healthz")
            assert health.json()["status"] == "ok" and "set-cookie" not in health.headers
            boot = (await client.get("/api/bootstrap")).json()
            before = client.cookies[COOKIE]
            assert boot["pat_configured"] and boot["callback_uri"] == cfg.redirect_uri
            assert boot["mirror"] is None and boot["auth_method"] is None and not calls
            if flow != "legacy_with_pat_only":
                auth = await client.get("/auth/login")
                location = urlsplit(auth.headers["location"])
                assert (location.netloc, location.path) == ("auth.deriv.com", "/oauth2/auth")
                q = parse_qs(location.query)
                assert q["scope"] == ["trade"] and q["code_challenge_method"] == ["S256"]
                (challenge,) = q["code_challenge"]
                if flow == "oauth":
                    data = {"code": "fixture-code", "state": q["state"][0]}
                else:
                    data = {"error": "access_denied", "state": q["state"][0]}
                done = await client.get("/auth/callback", params=data)
                assert done.status_code == 303 and done.headers["location"] == "/"
            if flow != "oauth":
                assert client.cookies[COOKIE] == before and not calls
                wrong = await client.post(
                    "/auth/pat", headers=HEADERS, json={"token": "rejected-pat"}
                )
                assert wrong.status_code == 400 and "private broker detail" not in wrong.text
                assert (await client.get("/api/state")).json()["mirror"] is None
                done = await client.post(
                    "/auth/pat", headers=HEADERS, json={"token": "fixture-pat"}
                )
                assert done.status_code == 200 and done.json() == {"ok": True}
            assert (
                client.cookies[COOKIE] != before
                and "HttpOnly" in done.headers["set-cookie"]
                and "Secure" in done.headers["set-cookie"]
            )
            assert (
                await client.get("/api/state", headers={"Cookie": f"{COOKIE}={before}"})
            ).status_code == 401
            if flow == "oauth":
                expiry = SimpleCookie(done.headers["set-cookie"])[COOKIE]["max-age"]
                assert 0 < int(expiry) <= 120
            state = await client.get("/api/state")
            snapshot = state.json()
            assert (
                snapshot["auth_method"] == ("OAuth" if flow == "oauth" else "PAT")
                and not snapshot["notice"]
            )
            assert (
                snapshot["mirror"]["active"] == "DOT44"
                and snapshot["mirror"]["accounts"][0]["status"] == "live"
            )
            assert snapshot["execution_mode"] == "off" and not snapshot["desk"]["armed"]
            assert all(
                v not in state.text
                for v in (
                    "fixture-code",
                    "fixture-pat",
                    "fixture-bearer",
                    "fixture-ticket",
                    challenge or "test-pat-app",
                )
            )
            assert (
                await client.post("/api/desk/control", json={"action": "start"}, headers=HEADERS)
            ).is_success
            async with asyncio.timeout(10):
                while not (frames := (await client.get("/api/desk/live")).json()["frames"]):
                    await asyncio.sleep(0.05)
            assert frames["R_100"]["symbol"] == "R_100" and len(frames["R_100"]["opinions"]) == 20
            assert (await client.post("/auth/logout", json={}, headers=HEADERS)).is_success
            assert (await client.get("/api/desk/live")).status_code == 401
    assert calls.count("/oauth2/token") == int(flow == "oauth")
    assert (
        calls.count("/trading/v1/options/accounts/DOT44/otp") >= 2
    )  # account and research sockets
    assert not any(op in msg for _, msg in exchange.requests for op in ("authorize", "buy", "sell"))


async def test_pat_boundary_and_mismatched_callback_do_not_contact_deriv():
    def no_broker(*_, **__):
        pytest.fail("Invalid credential should not reach brokerage")

    for pat_id in ("", "pat-app"):
        cfg = Settings(
            public_origin=ORIGIN,
            deriv_mode="pkce",
            deriv_client_id="app",
            deriv_pat_app_id=pat_id,
            deriv_redirect_uri="https://other.invalid/auth/callback",
        )
        app = create_app(cfg, broker_factory=no_broker)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(base_url=ORIGIN, transport=httpx.ASGITransport(app=app)) as c,
        ):
            b = (await c.get("/api/bootstrap")).json()
            assert not b["login_configured"] and b["pat_configured"] == bool(pat_id)
            assert (await c.get("/auth/login")).headers["location"] == "/"
            payload = {"token": "only-a-test"}
            assert (
                await c.post(
                    "/auth/pat", json=payload, headers={"Origin": "https://replay.invalid"}
                )
            ).status_code == 403
            assert (
                await c.post(
                    "/auth/fallback", json={"value": "not-a-code-redirect"}, headers=HEADERS
                )
            ).status_code == 400
            if pat_id:
                for invalid in (
                    {"token": "?code=fixture-code&state=other"},
                    {"token": None},
                    {**payload, "host": "https://other.invalid"},
                ):
                    assert (
                        await c.post("/auth/pat", json=invalid, headers=HEADERS)
                    ).status_code == 400
                c.cookies.clear()
                assert (await c.post("/auth/pat", json=payload, headers=HEADERS)).status_code == 401
            else:
                assert (await c.post("/auth/pat", json=payload, headers=HEADERS)).status_code == 409


def test_worker_accepts_nim_naming_and_preflight_never_prints_keys(monkeypatch, tmp_path, capsys):
    env = tmp_path / "config"
    env.write_text(
        "NVIDIA_API_KEYS=from-file\nGEMINI_API_KEYS=gemini-fixture\nDERIV_MODE=pkce\nDERIV_CLIENT_ID=oauth-app\nDERIV_PAT_APP_ID=pat-app\n"
    )
    monkeypatch.delenv("NVIDIA_API_KEYS", raising=False)
    monkeypatch.setenv("NVIDIA_NIM_API_KEYS", "nim-fixture")
    cfg = Settings.load(env)
    assert [k.get_secret_value() for k in cfg.nvidia_api_keys] == ["nim-fixture"]
    assert check(cfg)
    report = capsys.readouterr().out
    assert "NVIDIA NIM" in report and "empty; sign-in only" in report
    assert all(v not in report for v in ("nim-fixture", "gemini-fixture", "from-file"))
    assert not check(Settings())
