import base64
import hashlib
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import ValidationError

from config import Settings
from deriv_auth import DerivIdentity, LoginAttempt, parse_credentials
from deriv_oauth_and_ws import DerivSession
from deriv_wire import BrokerError, Pacer


def test_sparse_redirect_is_paired_and_never_fetched():
    result = parse_credentials(
        "https://elsewhere.invalid/finish#token12=b%2B2&acct2=cr90&token2=a1-x&cur2=usd&acct12=vrtc1&cur12=eur"
    )
    assert [(a.loginid, a.currency, a.token.get_secret_value()) for a in result.accounts] == [
        ("CR90", "USD", "a1-x"),
        ("VRTC1", "EUR", "b+2"),
    ]
    assert "a1-x" not in repr(result.accounts)
    assert parse_credentials("  raw-test  ").raw.get_secret_value() == "raw-test"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "code=x",
        "acct1=CR1&token2=x",
        "acct1=CR1&token1=x&token1=y",
        "acct1=CR1&token1=a&acct2=CR1&token2=b",
        "acct0=CR1&token0=t",
        "https://elsewhere.invalid/empty",
        "ftp://x/?acct1=CR1&token1=a",
        "?error=access_denied",
        "?acct1=BAD!&token1=x",
        "?code=X&state=S&acct1=CR2&token1=x",
    ],
)
def test_invalid_inputs(value):
    with pytest.raises(BrokerError):
        parse_credentials(value)


def test_registered_urls_and_state():
    attempt = LoginAttempt()
    u = urlsplit(attempt.url(Settings(deriv_app_id="123")))
    assert (u.netloc, u.path) == ("oauth.deriv.com", "/oauth2/authorize")
    assert parse_qs(u.query) == {
        "app_id": ["123"],
        "l": ["EN"],
        "brand": ["deriv"],
        "state": [attempt.state],
    }
    cfg = Settings(deriv_mode="pkce", deriv_client_id="app-test")
    u = urlsplit(attempt.url(cfg))
    q = parse_qs(u.query)
    assert (u.netloc, u.path) == ("auth.deriv.com", "/oauth2/auth")
    assert q["code_challenge"] == [
        base64.urlsafe_b64encode(hashlib.sha256(attempt.verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    ]
    assert q["scope"] == ["trade"] and q["code_challenge_method"] == ["S256"]
    assert (
        q["redirect_uri"] == ["http://localhost:8000/auth/callback"]
        and attempt.verifier not in u.query
    )
    for wrong in ["", "wrong", "α"]:
        with pytest.raises(BrokerError):
            attempt.verify(wrong)
    attempt.until = time.monotonic() - 1
    with pytest.raises(BrokerError):
        attempt.verify(attempt.state)


async def test_current_code_exchange_directory_otp_and_wire(exchange):
    cfg = Settings(deriv_mode="pkce", deriv_client_id="app-test")
    a = LoginAttempt()
    calls = []

    def handle(req):
        calls.append(req.url.path)
        assert req.url.scheme == "https"
        if req.url.path == "/oauth2/token":
            form = parse_qs(req.content.decode())
            assert form == {
                "grant_type": ["authorization_code"],
                "client_id": ["app-test"],
                "redirect_uri": [cfg.redirect_uri],
                "code": ["demo-code"],
                "code_verifier": [a.verifier],
            }
            return httpx.Response(
                200, json={"access_token": "local-secret", "expires_in": 50, "token_type": "bearer"}
            )
        assert (
            req.headers["Authorization"] == "Bearer local-secret"
            and "Deriv-App-ID" not in req.headers
        )
        if req.url.path.endswith("/otp"):
            assert req.method == "POST" and req.url.path.endswith("/DOT44/otp")
            return httpx.Response(
                200,
                json={"data": {"url": "wss://api.derivws.com/trading/v1/options/ws/demo?otp=fake"}},
            )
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

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        s = DerivSession(cfg, http, pacer=Pacer(10000), dial=exchange.dial)
        try:
            await s.login(parse_credentials(f"?state={a.state}&code=demo-code"), a)
            assert s.snapshot()["active"] == "DOT44" and s.identity.expires > time.monotonic()
            assert "R_100" in (await s.discover_notouch())["contracts"]
            from deriv_oauth_and_ws import NoTouchSpec

            await s.proposal(
                NoTouchSpec(symbol="R_100", stake=1, barrier="+0.1", duration=1, unit="m")
            )
            assert not any("authorize" in msg for _, msg in exchange.requests)
            assert all(
                "currency" not in msg for _, msg in exchange.requests if "contracts_for" in msg
            )
            assert all(
                "underlying_symbol" in msg and "symbol" not in msg
                for _, msg in exchange.requests
                if "proposal" in msg
            )
            s.identity.expires = 0
            with pytest.raises(BrokerError, match="expired"):
                await s.identity.connect_account(s.identity.accounts["DOT44"])
        finally:
            await s.close()
    assert calls == [
        "/oauth2/token",
        "/trading/v1/options/accounts",
        "/trading/v1/options/accounts/DOT44/otp",
    ]


async def test_current_pat_header_otp_host_and_mode_separation():
    cfg = Settings(deriv_mode="pkce", deriv_pat_app_id="pat-app")

    def handle(req):
        assert (
            req.headers["deriv-app-id"] == "pat-app"
            and req.headers["authorization"] == "Bearer own-pat"
        )
        if req.url.path.endswith("/otp"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "url": "wss://not-deriv.invalid/trading/v1/options/ws/real?otp=private"
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "account_id": "R22",
                        "currency": "USD",
                        "status": "active",
                        "balance": 0,
                        "account_type": "real",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as h:
        i = DerivIdentity(cfg, h, Pacer(10))
        with pytest.raises(BrokerError):
            await i.discover(parse_credentials("acct1=CR2&token1=x"))
        await i.discover(parse_credentials("own-pat"))
        with pytest.raises(BrokerError, match="Invalid account WebSocket"):
            await i.connect_account(i.accounts["R22"])
        with pytest.raises(BrokerError):
            await DerivIdentity(Settings(), h, Pacer(10)).discover(
                parse_credentials("?code=x&state=s")
            )


def test_config_load_and_secret_repr(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("DERIV_MODE=v3\nGEMINI_API_KEYS=alpha-test,beta-test\nBRAIN_RPM=5\n")
    monkeypatch.setenv("BRAIN_RPM", "10")
    cfg = Settings.load(env)
    assert cfg.brain_rpm == 10 and cfg.execution_mode == "off" and len(cfg.gemini_api_keys) == 2
    assert "alpha-test" not in repr(cfg)
    for data in [
        {"public_origin": "http://remote.invalid"},
        {"deriv_app_id": "x&fake=y"},
        {"max_stake": "NaN"},
        {"execution_mode": "maybe"},
    ]:
        with pytest.raises(ValidationError):
            Settings(**data)
