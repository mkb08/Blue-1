"""Optional real Chromium -> Uvicorn HTTP/WS -> mock Options REST + loopback broker test.

MERIDIAN_BROWSER_TEST=1, NODE_PATH with playwright-core, BROWSER_EXECUTABLE with Chromium.
The test server binds only an ephemeral loopback port and stops at test completion.
"""

import asyncio
import hashlib
import os
import shutil
import socket
import time
from contextlib import suppress
from pathlib import Path

import httpx
import pytest
import uvicorn
from websockets.exceptions import ConnectionClosed

from app import create_app
from config import Settings
from deriv_oauth_and_ws import DerivSession
from scripts.cloud_shell_demo import create_preview_app


@pytest.mark.parametrize(
    ("private_preview", "autostart"),
    [(False, False), (True, False), (True, True)],
    ids=["loopback", "https-preview-contract", "demo-autostart"],
)
@pytest.mark.skipif(
    os.getenv("MERIDIAN_BROWSER_TEST") != "1", reason="optional mobile Chromium integration"
)
async def test_private_worker_mobile_oauth_and_pat(
    exchange, tmp_path, private_preview, autostart, monkeypatch
):
    if autostart:
        # Exercise one particular M5; a deliberate deadline crossing is tested separately.
        base, mono = int(time.time()) // 300 * 300 + 60, time.monotonic()
        monkeypatch.setattr(time, "time", lambda: base + time.monotonic() - mono)
    # HTTPS polling on loopback tests the phone cookie/preview contract, not Google's auth edge.
    tls = {}
    if private_preview:
        if not shutil.which("openssl"):
            pytest.skip("openssl is needed for the loopback TLS fixture")
        cert, key = tmp_path / "test.crt", tmp_path / "test.key"
        proc = await asyncio.create_subprocess_exec(
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert await asyncio.wait_for(proc.wait(), 10) == 0
        tls = {"ssl_keyfile": str(key), "ssl_certfile": str(cert)}

    def provider(req):
        if req.url.path == "/oauth2/token":
            assert req.url.host == "auth.deriv.com"
            return httpx.Response(
                200,
                json={"token_type": "Bearer", "expires_in": 300, "access_token": "browser-bearer"},
            )
        assert req.url.host == "api.derivws.com"
        token = req.headers["Authorization"]
        if token == "Bearer browser-rejected":
            return httpx.Response(401)
        if token == "Bearer browser-pat":
            assert req.headers["Deriv-App-ID"] == "browser-pat-app"
        else:
            assert token == "Bearer browser-bearer" and "Deriv-App-ID" not in req.headers
        if req.url.path == "/trading/v1/options/accounts/DOT44/otp":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "url": "wss://api.derivws.com/trading/v1/options/ws/demo?otp=browser-otp"
                    }
                },
            )
        assert req.url.path == "/trading/v1/options/accounts"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "account_id": "DOT99",  # Prefix is not proof: never mirror or request its OTP.
                        "account_type": "real",
                        "status": "active",
                        "currency": "USD",
                        "balance": 500,
                    },
                    {
                        "account_id": "DOT44",
                        "account_type": "demo",
                        "status": "active",
                        "currency": "USD",
                        "balance": 55,
                    },
                ]
            },
        )

    async def tick_feed():
        # The fixture otherwise sends just the initial subscription print. If that lands
        # at second 299, the next M5 legitimately has no chart until the next real print.
        while True:
            await asyncio.sleep(0.5)
            with suppress(ConnectionClosed):  # concurrent sign-out can close the fixture peer
                await exchange.push(
                    "DOT44",
                    "tick",
                    {
                        "symbol": "R_100",
                        "epoch": exchange.server_epoch(),
                        "quote": 100.03,
                        "pip_size": 2,
                    },
                )

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as upstream:

        def session(cfg, _, **kwargs):
            return DerivSession(cfg, upstream, dial=exchange.dial, **kwargs)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            origin = f"{'https' if private_preview else 'http'}://127.0.0.1:{sock.getsockname()[1]}"
            build = create_preview_app if private_preview else create_app
            app = build(
                Settings(
                    public_origin=origin,
                    deriv_mode="pkce",
                    deriv_demo_only=True,
                    execution_mode="demo" if autostart else "off",
                    meridian_demo_autostart=autostart,
                    # Explicitly approved cold model for the local fixture only. No qualified signals.
                    meridian_model_hash=hashlib.sha256(b"{}").hexdigest() if autostart else "",
                    deriv_client_id="browser-app",
                    deriv_pat_app_id="browser-pat-app",
                    meridian_accounts="DOT44",
                    meridian_home=str(tmp_path),
                    meridian_symbols="R_100",
                    meridian_quote_budget=0,
                    ws_requests_per_second=50,
                ),
                broker_factory=session,
            )
            server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error", **tls))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            feed = asyncio.create_task(tick_feed())
            proc = None
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        await asyncio.sleep(0.02)
                script = Path(__file__).parent / "browser" / "worker-sign-in.cjs"
                proc = await asyncio.create_subprocess_exec(
                    "node", str(script), origin, str(int(time.time() * 1000)) if autostart else "0"
                )
                assert await asyncio.wait_for(proc.wait(), 45) == 0
            finally:
                feed.cancel()
                with suppress(asyncio.CancelledError):
                    await feed
                if proc and proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                server.should_exit = True
                await asyncio.wait_for(task, 12)
    assert not any("buy" in msg or "sell" in msg for _, msg in exchange.requests)
