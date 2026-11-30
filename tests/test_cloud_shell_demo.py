"""Google's auth edge is simulated, not provisioned. No cloud or broker credentials."""

import socket
import subprocess
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from scripts import cloud_shell_demo as google
from scripts import phone_demo as demo

WEB_HOST = "cs-demo-default.cs-test-region.cloudshell.dev"
ORIGIN = "https://8000-" + WEB_HOST
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def shell(monkeypatch):
    monkeypatch.delenv("CODESPACES", raising=False)
    monkeypatch.setenv("CLOUD_SHELL", "true")
    monkeypatch.setenv("WEB_HOST", WEB_HOST)
    monkeypatch.setenv("PUBLIC_ORIGIN", "https://ignored.invalid")
    assert google.forwarded_origin() == ORIGIN


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("CLOUD_SHELL", "false"),
        ("CODESPACES", "true"),
        ("WEB_HOST", ""),
        ("WEB_HOST", "other.invalid"),
        ("WEB_HOST", WEB_HOST + ".invalid"),
        ("WEB_HOST", "user@" + WEB_HOST),
        ("WEB_HOST", "path/" + WEB_HOST),
        ("WEB_HOST", "a..cloudshell.dev"),
        ("WEB_HOST", "x" * 62 + ".cloudshell.dev"),
    ],
)
def test_no_guessed_cloud_origin(shell, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(demo.SetupError):
        google.forwarded_origin()


@pytest.mark.parametrize(
    ("code", "location", "ok"),
    [
        (302, "https://accounts.google.com/ServiceLogin", True),
        (303, "https://ssh.cloud.google.com/devshell/proxy", True),
        (401, "", True),
        (403, "", True),
        (204, "", False),
        (200, "", False),
        (404, "", False),
        (502, "", False),
        (302, "https://accounts.google.com.invalid/login", False),
        (302, "http://accounts.google.com/login", False),
    ],
)
def test_guest_probe_uses_only_first_anonymous_https_response(monkeypatch, code, location, ok):
    def stream(method, url, *, headers, trust_env, follow_redirects, timeout):
        assert (method, url, headers) == ("GET", ORIGIN + "/healthz", {"Accept": "text/html"})
        assert not trust_env and not follow_redirects and timeout > 0
        return nullcontext(httpx.Response(code, headers={"location": location}))

    monkeypatch.setattr(httpx, "stream", stream)
    assert google.guest_is_denied(ORIGIN) is ok


def test_only_empty_probe_is_reachable_until_privacy_confirmed(monkeypatch, capsys):
    make_probe = google.ThreadingHTTPServer
    ports = []

    def reserve(address, handler):
        assert address == ("127.0.0.1", 8000)
        server = make_probe((address[0], 0), handler)
        ports.append(server.server_port)
        return server

    def public(origin):
        assert origin == ORIGIN
        r = httpx.get(
            f"http://127.0.0.1:{ports[0]}/auth/callback?code=test-not-logged", trust_env=False
        )
        assert r.status_code == 204 and not r.content and "set-cookie" not in r.headers
        return False

    monkeypatch.setattr(google, "ThreadingHTTPServer", reserve)
    monkeypatch.setattr(google, "guest_is_denied", public)
    with pytest.raises(demo.SetupError, match="No worker started"):
        google.verify_private(ORIGIN)
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", ports[0])) != 0
    captured = capsys.readouterr()
    assert "test-not-logged" not in captured.out + captured.err


@pytest.mark.parametrize("demo_trading", [False, True], ids=["observe", "autostart-off"])
async def test_cloud_shell_handoff_uses_checked_origin_secure_cookie_and_no_authority(
    shell, monkeypatch, tmp_path, capsys, demo_trading
):
    monkeypatch.setenv("DERIV_CLIENT_ID", "test-oauth-app")
    monkeypatch.setenv("DERIV_PAT_APP_ID", "test-pat-app")
    monkeypatch.setenv("EXECUTION_MODE", "real")
    monkeypatch.setenv("MERIDIAN_ACCOUNTS", "SHOULD_NOT_APPLY")
    monkeypatch.setenv("GEMINI_API_KEYS", "never-print-fixture")
    monkeypatch.setattr(demo, "HOME", tmp_path)
    monkeypatch.setattr(demo.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(demo.os, "umask", lambda _: None)
    monkeypatch.setattr(demo, "getpass", lambda _: "DOT44" if demo_trading else "")
    monkeypatch.setattr("builtins.input", lambda _: "")
    checked = []
    apps = []
    reserve = socket.create_server

    def listener(address):
        assert checked == [ORIGIN] and address == ("127.0.0.1", 8000)
        return reserve((address[0], 0))

    def serve(server, *, sockets):
        assert len(sockets) == server.config.workers == 1 and not server.config.access_log
        apps.append(server.config.app)

    monkeypatch.setattr(google, "verify_private", checked.append)
    monkeypatch.setattr(socket, "create_server", listener)
    monkeypatch.setattr(demo.uvicorn.Server, "run", serve)
    google.main(demo_trading=demo_trading)
    (app,) = apps
    callback = ORIGIN + "/auth/callback"
    report = capsys.readouterr().out
    assert (
        ORIGIN + "/preview/check" in report
        and callback in report
        and "never-print-fixture" not in report
    )
    async with httpx.AsyncClient(base_url=ORIGIN, transport=httpx.ASGITransport(app=app)) as c:
        page = await c.get("/preview/check")
        assert page.is_success and '<script src="/preview/check.js"' in page.text
        assert "<form" not in page.text and page.headers["cache-control"] == "no-store"
        assert (await c.get("/preview/check.js")).is_success
        assert (await c.get("/runtime.json")).json()["transport"] == "poll"
        check = "/api/session/check"
        assert (await c.post(check, json={}, headers={"origin": ORIGIN})).status_code == 401
        r = await c.get("/api/bootstrap")
        assert "Secure" in r.headers["set-cookie"] and "HttpOnly" in r.headers["set-cookie"]
        assert (await c.post(check, json={})).status_code == 403
        assert (
            await c.post(check, json={}, headers={"origin": "https://wrong.invalid"})
        ).status_code == 403
        probe = await c.post(check, json={}, headers={"origin": ORIGIN})
        assert probe.status_code == 204 and not probe.content and "set-cookie" not in probe.headers
        state = r.json()
        assert (await c.get("/api/state")).json() == state
        assert state["callback_uri"] == callback
        assert state["execution_mode"] == ("demo" if demo_trading else "off")
        assert state["desk"]["demoAutostart"] == demo_trading and not state["desk"]["armed"]
        assert state["login_configured"] and state["pat_configured"] and state["protocol"] == "pkce"
        assert state["desk"]["configured"] == demo_trading and not state["desk"]["notesConfigured"]
        u = urlsplit((await c.get("/auth/login")).headers["location"])
        assert u.netloc == "auth.deriv.com" and parse_qs(u.query)["redirect_uri"] == [callback]
    assert not list(
        tmp_path.iterdir()
    )  # No broker, ledger, credentials or inherited app IDs written.


def test_shell_wrapper_refuses_ambiguous_or_headless_hosts(tmp_path):
    for flags in ({}, {"CLOUD_SHELL": "true"}, {"CLOUD_SHELL": "true", "CODESPACES": "true"}):
        result = subprocess.run(
            [ROOT / "demo"],
            env={"HOME": str(tmp_path), **flags},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=3,
        )
        assert result.returncode != 0 and b"Preparing" not in result.stdout
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("host", "args"),
    [
        ({"CODESPACES": "true"}, ["--demo-trading"]),
        ({"CLOUD_SHELL": "true"}, ["--real-trading"]),
        ({}, ["--demo-trading"]),
    ],
)
def test_wrapper_refuses_unknown_or_unscoped_trading_flag(host, args):
    result = subprocess.run(
        [ROOT / "demo", *args],
        env=host,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=3,
    )
    assert result.returncode == 1 and b"Usage:" in result.stderr
