"""Meridian M5 persistent FastAPI worker. Start locally with `python -m app`."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from contextlib import suppress
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse

from agent_commentary import AnalystNotes
from brain_router import CognitiveBrainRouter
from config import Settings
from deriv_oauth_and_ws import DerivSession
from deriv_wire import BrokerError
from phase1_api import create_app as session_app
from research_feed import Writer, run_live
from war_room_council import WarRoomCouncil
from window_clock_and_matrix import ResearchPlan

ASSETS = Path(__file__).resolve().parent / "terminal"


def account_pin(path):
    """Private operator file, never an API write. Read only at explicit arm time."""
    if path.is_symlink() or not path.is_file():
        return ""
    with path.open("rb") as f:
        data = f.read(67)
    if not re.fullmatch(rb"[a-f0-9]{64}(?:\r?\n)?", data):
        return ""
    return data.rstrip().decode("ascii")


class Workspace:
    index = ASSETS / "index.html"

    def __init__(self, cfg, runner, *, poll_dashboard=False):
        self.poll_dashboard = poll_dashboard
        self.cfg = cfg
        self.runner = runner
        self.owner = None
        self.task = None
        self.council = None
        self.stop = None
        self.revision = 0
        self.frames = {}
        self.lease = 0
        self.pin_file = None
        self.status = "idle"
        self.fault = None
        self.notes = None

    def permitted(self, s):
        return bool(s.broker and s.broker.active_id in self.cfg.meridian_accounts)

    def summary(self, s):
        own = s is self.owner
        return {
            "service": "meridian-m5-blue1",
            "worker": True,
            "permitted": self.permitted(s),
            "configured": bool(self.cfg.meridian_accounts),
            "owned": own,
            "lease": self.lease if own else None,
            "streamLive": bool(
                own and self.council and self.council.segment and self.council.segment.alive()
            ),
            "state": self.status if own else "idle",
            "revision": self.revision if own else 0,
            "armed": bool(own and self.council and self.council.armed()),
            "fault": self.fault if own else None,
            "armSeconds": self.cfg.meridian_arm_s,
            "dailyCap": str(self.cfg.meridian_daily_cap),
            "pinSource": "configuration" if self.cfg.meridian_model_hash else "operator file",
            "pinFile": self.pin_file.name if own and self.pin_file else None,
            "notesConfigured": any(
                (self.cfg.gemini_api_keys, self.cfg.groq_api_keys, self.cfg.nvidia_api_keys)
            ),
        }

    def changed(self, frame=None):
        if frame is not None:
            self.frames[frame["symbol"]] = frame
        self.revision += 1
        if self.owner:
            self.owner.changed()

    async def start(self, s):
        if not self.permitted(s):
            raise HTTPException(403, "This verified account is not on the worker allowlist.")
        if self.owner is not None:
            raise HTTPException(
                409, "A worker lease is already active. Stop it before starting again."
            )
        session = s.broker
        cur = session.identity.accounts[session.active_id].currency
        if not isinstance(cur, str) or not re.fullmatch("[A-Z0-9]{2,20}", cur):
            raise HTTPException(409, "A verified currency is required.")
        home = Path(self.cfg.meridian_home)
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Select a persistent ledger only by the verified account; never trust a client path.
        path = home / (
            hashlib.sha256(("meridian-m5:" + session.active_id).encode()).hexdigest() + ".sqlite3"
        )
        self.pin_file = path.with_suffix(".approved")
        self.owner = s
        self.lease += 1
        self.stop = asyncio.Event()
        self.status = "starting"
        self.fault = None

        async def supervise():
            try:
                async with (
                    Writer(path, ResearchPlan(currency=cur)) as writer,
                    CognitiveBrainRouter(self.cfg) as router,
                ):
                    self.notes = AnalystNotes(router)
                    c = self.council = WarRoomCouncil(
                        writer,
                        session,
                        self.cfg,
                        self.changed,
                        read_pin=lambda: (
                            self.cfg.meridian_model_hash
                            or account_pin(path.with_suffix(".approved"))
                        ),
                        authority=lambda: (
                            self.owner is s
                            and s.broker is session
                            and s.expires > time.monotonic()
                            and not self.stop.is_set()
                        ),
                    )
                    await c.initialise()
                    self.status = "observing"
                    self.changed()
                    await self.runner(
                        writer,
                        self.cfg,
                        session=session,
                        agents=True,
                        council=c,
                        symbols=self.cfg.meridian_symbols,
                        quote_budget=self.cfg.meridian_quote_budget,
                        stop=self.stop,
                    )
            except asyncio.CancelledError:
                raise
            except (BrokerError, ValueError, OSError) as exc:
                self.fault = (
                    exc.code
                    if isinstance(exc, BrokerError)
                    else "Worker unavailable. Check the local ledger, plan and configuration."
                )
                self.status = "stopped"
            except Exception:  # noqa: BLE001 -- do not expose account or wire payloads to browsers
                self.fault = "Worker stopped. Inspect local service health before restarting."
                self.status = "stopped"
            finally:
                if self.council:
                    self.council.active = False
                    self.council.disarm("Worker stopped.")
                self.notes = None
                self.changed()

        self.task = asyncio.create_task(supervise())
        self.changed()

    async def detach(self, s):
        if self.owner is not s:
            return
        self.stop.set()
        if self.council:
            self.council.active = False
            self.council.disarm("Worker stopped or account changed.")
        if self.task:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), self.cfg.ws_timeout_s + 3)
            except TimeoutError:
                self.task.cancel()
                with suppress(asyncio.CancelledError):
                    await self.task
        self.task = None
        self.council = None
        self.notes = None
        self.frames.clear()
        self.pin_file = None
        self.status = "idle"
        self.fault = None
        self.owner = None
        self.revision += 1
        s.changed()

    def install(self, app, lookup, body):
        @app.get("/healthz")
        async def health():
            # Process liveness only, not an account probe. Allocate no session or ledger.
            return {"service": "meridian-m5-blue1", "status": "ok"}

        @app.get("/runtime.json")
        async def runtime():
            return {
                "service": "meridian-m5-blue1",
                "transport": "poll" if self.poll_dashboard else "websocket",
            }

        @app.get("/api/desk/live")
        async def live(req: Request):
            _, s = lookup(req)
            async with s.lock:
                lookup(req)
                if self.owner is not s or not self.permitted(s):
                    raise HTTPException(403, "No worker belongs to this session.")
                c = self.council
                # Atomically serve the owner's latest projections. A browser can
                # neither query the order writer nor hold its lock waiting for SQL.
                return {
                    "revision": self.revision,
                    "lease": self.lease,
                    "frames": {
                        sym: {k: v for k, v in f.items() if k != "learning"}
                        for sym, f in self.frames.items()
                    },
                    "learning": {sym: f["learning"] for sym, f in self.frames.items()},
                    "audit": c.audit if c else [],
                }

        @app.post("/api/desk/control")
        async def control(req: Request):
            data = await body(req)
            _, s = lookup(req)
            action = data.get("action")
            if set(data) - {"action", "confirmation"} or action not in (
                "start",
                "stop",
                "arm",
                "disarm",
            ):
                raise HTTPException(400, "Unknown worker control.")
            async with s.lock:
                lookup(req)
                if action == "start":
                    await self.start(s)
                elif self.owner is not s:
                    raise HTTPException(403, "No worker belongs to this session.")
                elif action == "stop":
                    await self.detach(s)
                elif not self.council or not self.permitted(s):
                    raise HTTPException(409, "No active council.")
                elif action == "disarm":
                    self.council.disarm()
                else:
                    try:
                        await self.council.arm(data.get("confirmation"))
                    except BrokerError as exc:
                        raise HTTPException(409, str(exc)) from None
                return self.summary(s)

        @app.post("/api/desk/note")
        async def note(req: Request):
            data = await body(req)
            _, s = lookup(req)
            if self.owner is not s or not self.permitted(s) or not self.notes or not self.council:
                raise HTTPException(403, "Connect the operator worker first.")
            p = self.council.last_panel
            if not p or p.fingerprint != data.get("snapshot"):
                raise HTTPException(409, "That frame is no longer current.")
            if type(data.get("agent")) is not int or not 1 <= data["agent"] <= 20:
                raise HTTPException(400, "Select a roster member.")
            notes = self.notes
            value = await notes.explain(p, data["agent"])
            lookup(req)
            if self.owner is not s or self.notes is not notes:
                raise HTTPException(409, "Session changed.")
            return value

        @app.get("/{asset}")
        async def asset(asset: str):
            if asset not in ("desk.css", "desk.js", "replay.json", "meridian.svg", "icons.svg"):
                raise HTTPException(404)
            return FileResponse(ASSETS / asset)


def create_app(
    cfg: Settings | None = None,
    *,
    broker_factory=DerivSession,
    runner=run_live,
    poll_dashboard=False,
):
    cfg = cfg or Settings.load(".env.meridian")
    workspace = Workspace(cfg, runner, poll_dashboard=poll_dashboard)
    return session_app(cfg, broker_factory=broker_factory, workspace=workspace)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_app(), host="0.0.0.0", port=8000, access_log=False)
