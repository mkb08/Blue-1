"""No Codespace is created. Tunnel metadata, GitHub's gate and Deriv's directory are fixtures."""

import json
import os
import stat
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import ValidationError

from app import create_app
from config import Settings
from deriv_oauth_and_ws import DerivSession
from scripts import codespace_demo as host
from scripts import phone_demo as demo

NAME = "test-green-valley-ab123"
ORIGIN = f"https://{NAME}-8000.app.github.dev"
PRIVATE = {"sourcePort": 8000, "visibility": "private", "browseUrl": ORIGIN}
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def phone(monkeypatch):
    monkeypatch.setenv("CODESPACES", "true")
    monkeypatch.setenv("CODESPACE_NAME", NAME)
    monkeypatch.setenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev")
    for k in ("DERIV_CLIENT_ID", "DERIV_PAT_APP_ID"):
        monkeypatch.delenv(k, raising=False)


def answers(monkeypatch, *values):
    it = iter(values)
    monkeypatch.setattr(demo, "getpass", lambda _: next(it))


def test_devcontainer_is_opt_in_and_prepares_only_one_port():
    spec = json.loads((ROOT / ".devcontainer/devcontainer.json").read_text())
    assert spec["forwardPorts"] == [8000] and spec["portsAttributes"]["8000"]["protocol"] == "http"
    assert set(spec["secrets"]) == {"DERIV_CLIENT_ID", "DERIV_PAT_APP_ID"}
    assert not {"postStartCommand", "postAttachCommand"} & spec.keys()
    assert all((ROOT / p).is_file() for p in spec["customizations"]["codespaces"]["openFiles"])
    assert os.access(ROOT / "demo", os.X_OK)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("CODESPACES", "false"),
        ("CODESPACE_NAME", "other/worker"),
        ("CODESPACE_NAME", ""),
        ("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "other.invalid"),
    ],
)
def test_origin_is_not_a_configurable_redirect(phone, monkeypatch, key, value):
    assert host.forwarded_origin() == ORIGIN
    monkeypatch.setenv(key, value)
    with pytest.raises(demo.SetupError):
        host.forwarded_origin()


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [PRIVATE, PRIVATE],
        [{**PRIVATE, "visibility": "org"}],
        [{**PRIVATE, "visibility": "public"}],
        [{**PRIVATE, "browseUrl": ORIGIN + ".invalid"}],
        [{**PRIVATE, "sourcePort": 8001}],
        [{"unexpected": "response"}],
    ],
)
def test_insecure_or_unconfirmed_port_blocks_before_serving(phone, monkeypatch, tmp_path, rows):
    monkeypatch.setattr(demo, "HOME", tmp_path)
    monkeypatch.setattr(demo.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(demo.os, "umask", lambda _: None)
    answers(monkeypatch, "test-oauth", "test-pat-app", "")
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=json.dumps(rows))
    )
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("no manual override"))
    monkeypatch.setattr(demo.socket, "create_server", lambda *a, **kw: pytest.fail("port opened"))
    with pytest.raises(demo.SetupError, match="Private"):
        host.main()


@pytest.mark.parametrize(
    ("confirmation", "status", "location", "ok"),
    [
        ("Organization", 401, "", False),
        ("Private", 200, "", False),
        ("Private", 502, "", False),
        ("Private", 302, "https://github.dev.other.invalid/pf-signin", False),
        ("Private", 302, "https://github.dev/pf-signin?id=test", True),
        ("Private", 401, "", True),
    ],
)
def test_limited_cli_requires_panel_and_anonymous_gate(
    phone, monkeypatch, confirmation, status, location, ok
):
    def limited(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "gh")

    def stream(method, url, *, headers, follow_redirects, trust_env, timeout):
        assert (
            confirmation == "Private"
        )  # No probe if the operator did not confirm the private ACL.
        assert (method, url, headers) == ("GET", ORIGIN + "/healthz", {"Accept": "text/html"})
        assert not follow_redirects and not trust_env and timeout > 0
        return nullcontext(httpx.Response(status, headers={"location": location}))

    monkeypatch.setattr(subprocess, "run", limited)
    monkeypatch.setattr("builtins.input", lambda _: confirmation)
    monkeypatch.setattr(httpx, "stream", stream)
    with nullcontext() if ok else pytest.raises(demo.SetupError):
        host.verify_private(ORIGIN)


async def test_launch_uses_checked_https_origin_and_isolates_authority(
    phone, monkeypatch, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.meridian").write_text(
        "EXECUTION_MODE=real\nDERIV_REDIRECT_URI=https://wrong.invalid/cb\n"
    )
    monkeypatch.setenv("EXECUTION_MODE", "real")
    monkeypatch.setenv("PUBLIC_ORIGIN", "https://wrong.invalid")
    monkeypatch.setenv("MERIDIAN_ACCOUNTS", "OTHER7")
    monkeypatch.setenv("GROQ_API_KEYS", "never-used-fixture")
    monkeypatch.setenv("DERIV_PAT_APP_ID", "inherited-pat-app-id")
    monkeypatch.setattr(demo, "HOME", tmp_path / "local")
    monkeypatch.setattr(demo.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(demo.os, "umask", lambda _: None)
    answers(monkeypatch, "public-oauth-id", "")
    called = []

    def ports(cmd, **kw):
        assert cmd == [
            "gh",
            "codespace",
            "ports",
            "-c",
            NAME,
            "--json",
            "sourcePort,visibility,browseUrl",
        ]
        assert kw["check"] and kw["stdin"] == subprocess.DEVNULL
        return SimpleNamespace(stdout=json.dumps([PRIVATE]))

    create_listener = demo.socket.create_server

    def reserve(address):
        assert address == ("127.0.0.1", 8000)
        return create_listener((address[0], 0))  # Keep the automated test on an ephemeral port.

    def serve(server, *, sockets):
        (listener,) = sockets
        assert listener.getsockname()[0] == "127.0.0.1" and server.config.workers == 1
        assert not server.config.access_log and not server.config.proxy_headers
        called.append(server.config.app)

    monkeypatch.setattr(subprocess, "run", ports)
    monkeypatch.setattr(demo.socket, "create_server", reserve)
    monkeypatch.setattr(demo.uvicorn.Server, "run", serve)
    host.main()
    (app,) = called
    async with httpx.AsyncClient(base_url=ORIGIN, transport=httpx.ASGITransport(app=app)) as c:
        assert (await c.get("/runtime.json")).json()["transport"] == "websocket"
        boot = await c.get("/api/bootstrap")
        s = boot.json()
        assert s["execution_mode"] == "off" and s["protocol"] == "pkce" and s["mirror"] is None
        assert s["login_configured"] and s["pat_configured"] and not s["desk"]["configured"]
        assert not s["desk"]["notesConfigured"] and "Secure" in boot.headers["set-cookie"]
        callback = ORIGIN + "/auth/callback"
        assert s["callback_uri"] == callback
        auth = urlsplit((await c.get("/auth/login")).headers["location"])
        assert auth.netloc == "auth.deriv.com" and parse_qs(auth.query)["redirect_uri"] == [
            callback
        ]
    output = capsys.readouterr().out
    assert callback in output and all(
        x not in output for x in ("never-used-fixture", "public-oauth-id", "inherited-pat-app-id")
    )
    ids_file = demo.HOME / "app-ids.env"
    assert ids_file.read_text() == "DERIV_CLIENT_ID=public-oauth-id\n"
    assert stat.S_IMODE(ids_file.stat().st_mode) == 0o600
    # Resume: keep the typed app ID, scope this run to one demo account, don't save the account.
    answers(monkeypatch, "", "DOT44")
    cfg = demo.configure(ORIGIN, demo.HOME)
    assert cfg.oauth_ready and cfg.deriv_demo_only and cfg.meridian_accounts == ("DOT44",)
    assert "DOT44" not in ids_file.read_text() and cfg.meridian_home == str(demo.HOME / "ledger")


@pytest.mark.parametrize("args", [("", "other"), ("same-id", "same-id"), ("a\nb", "other")])
def test_invalid_registrations_not_saved(phone, monkeypatch, tmp_path, args):
    answers(monkeypatch, *args, "")
    with pytest.raises(demo.SetupError):
        demo.configure(ORIGIN, tmp_path)
    assert not (tmp_path / "app-ids.env").exists()


def test_demo_boundary_requires_modern_api_and_execution_off():
    for mode, execution in (("pkce", "real"), ("pkce", "demo"), ("v3", "off")):
        with pytest.raises(ValidationError):
            Settings(deriv_mode=mode, deriv_demo_only=True, execution_mode=execution)


@pytest.mark.parametrize("demo_active", [False, True])
async def test_first_sign_in_never_connects_real_or_starts_observation(
    phone, monkeypatch, tmp_path, exchange, demo_active
):
    answers(monkeypatch, "oauth-id", "pat-app-id", "")
    cfg = demo.configure(ORIGIN, tmp_path)
    calls = []

    def upstream(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/accounts"):
            common = {"currency": "USD", "balance": 55, "status": "active"}
            return httpx.Response(
                200,
                json={
                    "data": [
                        {**common, "account_id": "DOT99", "account_type": "real"},
                        {
                            **common,
                            "account_id": "DOT44",
                            "account_type": "demo",
                            "status": "active" if demo_active else "inactive",
                        },
                    ]
                },
            )
        assert demo_active and req.url.path.endswith("/DOT44/otp")
        return httpx.Response(
            200,
            json={"data": {"url": "wss://api.derivws.com/trading/v1/options/ws/demo?otp=fixture"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as broker:

        def session(settings, _, **kw):
            return DerivSession(settings, broker, dial=exchange.dial, **kw)

        app = create_app(cfg, broker_factory=session)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                base_url=ORIGIN, headers={"Origin": ORIGIN}, transport=httpx.ASGITransport(app=app)
            ) as c,
        ):
            await c.get("/")
            login = await c.post("/auth/pat", json={"token": "fixture"})
            state = (await c.get("/api/state")).json()
            if demo_active:
                assert login.is_success and state["mirror"]["active"] == "DOT44"
                assert [r["id"] for r in state["mirror"]["accounts"]] == ["DOT44"]
                assert not state["desk"]["permitted"] and not state["desk"]["armed"]
                assert (
                    await c.post("/api/desk/control", json={"action": "start"})
                ).status_code == 403
            else:
                assert (
                    login.status_code == 400 and "No active Deriv Options demo" in state["notice"]
                )
                assert state["mirror"] is None and len(calls) == 1 and not exchange.requests
            assert (await c.post("/auth/logout", json={})).is_success
    assert not Path(cfg.meridian_home).exists()
