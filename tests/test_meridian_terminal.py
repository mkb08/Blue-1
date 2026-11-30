"""Same-origin operator controls, segment repair, owner isolation, and the public archive."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from functools import partial
from zipfile import ZipFile

import httpx
import pytest
from conftest import REDIRECT
from pydantic import ValidationError

from app import ASSETS, create_app
from config import Settings
from deriv_oauth_and_ws import DerivSession
from examples.make_replay import START
from research_store import ResearchStore

ORIGIN = "http://localhost:8000"
H = {"Origin": ORIGIN}


async def test_operator_feed_is_private_and_detaches_before_switch_or_logout(tmp_path, exchange):
    exchange.epoch = START + 150
    home = tmp_path / "meridian"
    cfg = Settings(
        deriv_app_id="123",
        meridian_accounts="VRTC1,CR2",
        meridian_symbols="R_100",
        meridian_home=str(home),
        meridian_quote_budget=0,
        ws_requests_per_second=50,
    )
    app = create_app(cfg, broker_factory=partial(DerivSession, dial=exchange.dial))
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url=ORIGIN) as owner,
        httpx.AsyncClient(transport=transport, base_url=ORIGIN) as other,
    ):
        page = await owner.get("/")
        assert page.is_success and "Meridian M5" in page.text
        assert (
            "meridian_m5_session=" in page.headers["set-cookie"]
            and "HttpOnly" in page.headers["set-cookie"]
            and "nt_session" not in page.headers["set-cookie"]
        )
        assert (await owner.get("/runtime.json")).json() == {
            "service": "meridian-m5-blue1",
            "transport": "websocket",
        }
        assert not home.exists()

        async def ctl(client, a, **kw):
            return await client.post("/api/desk/control", json={"action": a, **kw}, headers=H)

        assert (await ctl(owner, "start")).status_code == 403
        assert (
            await owner.post(
                "/api/desk/control",
                json={"action": "start"},
                headers={"Origin": "https://other.invalid"},
            )
        ).status_code == 403
        assert (await ctl(owner, "buy")).status_code == 400 and (
            await ctl(owner, "start", account="VRTC1")
        ).status_code == 400
        await other.get("/api/bootstrap")
        for client in [owner, other]:
            assert (
                await client.post("/auth/fallback", headers=H, json={"value": REDIRECT})
            ).is_success
        assert (await ctl(owner, "start")).is_success
        assert (await ctl(other, "start")).status_code == 409 and (
            await ctl(other, "disarm")
        ).status_code == 403
        assert (await other.get("/api/desk/live")).status_code == 403
        assert (await other.post("/api/desk/note", headers=H, json={"agent": 4})).status_code == 403
        async with asyncio.timeout(10):
            while not (frames := (await owner.get("/api/desk/live")).json()["frames"]):
                await asyncio.sleep(0.05)
        f = frames["R_100"]
        assert (
            len(f["opinions"]) == 20
            and f["debate"]["posture"] == "stand_aside"
            and f["receipt"] in ("ineligible", "late")
        )
        assert all(v not in json.dumps(f) for v in ["VRTC1", "CR2", "demo-test", "real-test"])
        assert (await ctl(owner, "arm", confirmation="ARM DEMO VRTC1")).status_code == 409
        assert (
            await owner.post("/api/desk/note", headers=H, json={"agent": 4, "snapshot": "old"})
        ).status_code == 409
        # Interrupt only the research socket, not the reconciled broker mirror.
        ws = next(
            ws
            for ws, subs in list(exchange.subs.items())
            if any(kind == "ticks" for kind, _ in subs.values())
        )
        await ws.close()
        before = f["epoch"]
        async with asyncio.timeout(10):
            while True:
                state = (await owner.get("/api/state")).json()
                live = (await owner.get("/api/desk/live")).json()
                if (
                    state["desk"]["streamLive"]
                    and any(
                        ws2 != ws and any(k == "ticks" for k, _ in subs.values())
                        for ws2, subs in list(exchange.subs.items())
                    )
                    and live["frames"]["R_100"]["epoch"] > before
                ):
                    break
                await asyncio.sleep(0.05)
        assert not state["desk"]["armed"]
        assert (await owner.post("/api/switch", headers=H, json={"account_id": "CR2"})).is_success
        st = (await owner.get("/api/state")).json()
        assert (
            st["mirror"]["active"] == "CR2" and not st["desk"]["owned"] and not st["desk"]["armed"]
        )
        assert (await owner.get("/api/desk/live")).status_code == 403
        assert (await ctl(owner, "start")).is_success
        async with asyncio.timeout(8):
            while not (await owner.get("/api/state")).json()["desk"]["streamLive"]:
                await asyncio.sleep(0.04)
        assert (await owner.post("/auth/logout", headers=H, json={})).is_success
        assert (await owner.get("/api/desk/live")).status_code == 401
        assert (await other.get("/api/state")).json()["desk"]["state"] == "idle"
    ledgers = [p for p in home.glob("*.sqlite3") if ".writer." not in p.name]
    assert len(ledgers) == 2
    owners = set()
    currencies = set()
    for p in ledgers:
        with ResearchStore(p, read_only=True) as store:
            owners.add(store.meta("meridian_owner"))
            currencies.add(store.plan.currency)
            assert not store.db.execute("select 1 from council_intents").fetchone()
            if store.plan.currency == "USD":
                assert store.db.execute("select 1 from gaps where reason='restart'").fetchone()
                assert store.db.execute("select 1 from council_rounds").fetchone()
            assert store.db.execute("pragma integrity_check").fetchone()[0] == "ok"
    assert len(owners) == 2 and currencies == {"EUR", "USD"}
    assert not any("buy" in m or "sell" in m for _, m in exchange.requests)


def test_new_settings_default_to_no_authority_and_reject_ambiguous_symbols(tmp_path):
    cfg = Settings()
    assert (
        cfg.meridian_accounts == ()
        and cfg.meridian_model_hash == ""
        and cfg.execution_mode == "off"
    )
    for kwargs in (
        {"meridian_symbols": ""},
        {"meridian_model_hash": "latest"},
        {"meridian_accounts": "../private"},
        {"meridian_quote_budget": 9},
        {"meridian_daily_cap": "0"},
        {"meridian_arm_s": 36000},
    ):
        with pytest.raises(ValidationError):
            Settings(**kwargs)
    cfg = Settings(meridian_accounts="CR2, VRTC1, CR2")
    assert cfg.meridian_accounts == ("CR2", "VRTC1")


def test_published_synthetic_archive_is_causal_complete_and_not_an_execution_ledger():
    tape = json.loads((ASSETS / "replay.json").read_text())
    assert tape["brand"] == "Meridian M5" and tape["source"] == "synthetic_replay"
    assert len(tape["roster"]) == 20 and set(tape["frames"]) == {"R_10", "R_25"}
    for sym, frames in tape["frames"].items():
        assert len(frames) == 18
        assert all(row["window"] < tape["window"] for row in tape["learning"][sym])
        for f in frames:
            assert f["remaining"] + f["second"] == 300 and all(
                t <= f["second"] for t, _ in f["series"]
            )
            assert len(f["opinions"]) == 20 and f["opinions"][18]["reason"] == "no_session"
            assert len(f["debate"]["turns"]) == 5 and f["debate"]["posture"] != "qualified"
            assert (f["subject"] is None) == (f["second"] < 120)
        middle = next(f for f in frames if f["second"] == tape["defaultSecond"])
        assert len(middle["matrix"]) == 24
    assert json.loads((ASSETS / "runtime.json").read_text())["transport"] == "archive"
    assert json.loads((ASSETS / "vercel.json").read_text())["outputDirectory"] == "public"


@pytest.mark.skipif(
    not shutil.which("node"), reason="Node is needed only for the Vercel asset build"
)
def test_hosted_build_allowlists_assets_and_refuses_extra_output(tmp_path, monkeypatch):
    allowed = {
        "index.html",
        "icons.svg",
        "meridian.svg",
        "replay.json",
        "desk.js",
        "desk.css",
        "runtime.json",
    }
    for name in allowed | {"build.mjs"}:
        shutil.copyfile(ASSETS / name, tmp_path / name)
    (tmp_path / "private.env").write_text("canary")

    def build():
        return subprocess.run(
            ["node", tmp_path / "build.mjs"], check=False, capture_output=True, timeout=10
        )

    assert build().returncode == 0
    out = tmp_path / "public"
    assert {p.name for p in out.iterdir()} == allowed and build().returncode == 0
    monkeypatch.setenv("GROQ_API_KEYS", "private-build-canary")
    monkeypatch.setenv("NVIDIA_NIM_API_KEYS", "private-build-canary")
    monkeypatch.setenv("MERIDIAN_WORKER_ORIGIN", "https://worker.example.test/")
    assert build().returncode == 0
    assert json.loads((out / "runtime.json").read_text()) == {
        "service": "meridian-m5-blue1",
        "transport": "archive",
        "workerOrigin": "https://worker.example.test",
    }
    assert all(b"private-build-canary" not in p.read_bytes() for p in out.iterdir())
    for bad in (
        "http://worker.example.test",
        "https://x.invalid/auth/callback",
        "https://x.invalid/?private-build-canary",
    ):
        monkeypatch.setenv("MERIDIAN_WORKER_ORIGIN", bad)
        result = build()
        assert result.returncode and b"private-build-canary" not in result.stderr
    monkeypatch.delenv("MERIDIAN_WORKER_ORIGIN")
    assert build().returncode == 0 and "workerOrigin" not in json.loads(
        (out / "runtime.json").read_text()
    )
    (out / "unreviewed").write_text("canary")
    assert build().returncode != 0


@pytest.mark.skipif(not shutil.which("node"), reason="Node is needed for the offline exporter")
def test_phone_download_contains_only_a_current_standalone_replay(tmp_path):
    source = ASSETS.parent
    shutil.copytree(ASSETS, tmp_path / "terminal", ignore=shutil.ignore_patterns("public"))
    exporter = tmp_path / "scripts" / "export_meridian_replay.mjs"
    exporter.parent.mkdir()
    shutil.copyfile(source / "scripts" / exporter.name, exporter)
    subprocess.run(["node", exporter], check=True, capture_output=True, timeout=10)
    name = "Meridian-M5-Replay.html"
    html = (tmp_path / "downloads" / name).read_bytes()
    with ZipFile(source / "downloads" / "Meridian-M5-Replay.zip") as download:
        assert download.namelist() == [name]
        assert download.read(name) == html
    assert b'<script type="application/json" id="meridian-offline-tape">' in html
    assert b"connect-src 'none'" in html and b"'unsafe-inline'" not in html
    assert b'<script defer src="/desk.js">' not in html and b'href="/desk.css"' not in html
    assert len(list((tmp_path / "terminal" / "public").iterdir())) == 7


def test_local_approval_is_exact_scoped_and_has_no_browser_write_path(tmp_path):
    from app import account_pin

    approval = tmp_path / "account.approved"
    value = "e1" * 32
    assert account_pin(approval) == ""
    for bad in ["latest", value + "Z", value + "\n\n", value.upper(), value + "\x00"]:
        approval.write_text(bad)
        assert account_pin(approval) == ""
    for end in ["", "\n", "\r\n"]:
        approval.write_text(value + end)
        assert account_pin(approval) == value
    link = tmp_path / "other.approved"
    link.symlink_to(approval)
    assert account_pin(link) == ""
