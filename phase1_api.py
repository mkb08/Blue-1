"""Single-worker session console. Run `python -m phase1_api`; no orders over HTTP."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import secrets
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from config import Settings
from deriv_auth import LoginAttempt, parse_credentials
from deriv_oauth_and_ws import DerivSession
from deriv_wire import BrokerError, Pacer

STATIC = Path(__file__).parent / "console"
COOKIE = "nt_session"


class CallbackLogFilter(logging.Filter):
    def filter(self, record):
        # Also protect users who run uvicorn from the CLI with access logs on.
        a = record.args
        if (
            isinstance(a, tuple)
            and len(a) == 5
            and isinstance(a[2], str)
            and "/auth/callback" in a[2]
        ):
            record.args = (*a[:2], "/auth/callback", *a[3:])
        return True


logging.getLogger("uvicorn.access").addFilter(CallbackLogFilter())


@dataclass(repr=False)
class Browser:
    expires: float
    auto_offer: tuple[tuple, str] | None = (
        None  # in-memory review context + opaque single-use ticket
    )
    pending: LoginAttempt | None = None
    broker: DerivSession | None = None
    notice: str | None = None
    auth_method: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    event: asyncio.Event = field(default_factory=asyncio.Event)

    def changed(self):
        self.event.set()
        self.event = asyncio.Event()


def create_app(
    cfg: Settings | None = None, *, broker_factory=DerivSession, workspace=None
) -> FastAPI:
    cfg = cfg or Settings.load()
    cookie_name = COOKIE if workspace is None else "meridian_m5_session"
    sessions: dict[str, Browser] = {}
    pacer = Pacer(cfg.ws_requests_per_second)

    async def retire(sid):
        s = sessions.pop(sid, None)
        if s:
            s.expires = 0  # revoke any grant immediately, before waiting for an in-flight route
            s.changed()
            async with s.lock:
                s.pending = None
                if workspace:
                    await workspace.detach(s)
                if s.broker:
                    await s.broker.close()
                    s.broker = None

    async def reap():
        while True:
            await asyncio.sleep(15)
            await asyncio.gather(
                *(retire(k) for k, s in list(sessions.items()) if s.expires <= time.monotonic())
            )

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(timeout=cfg.ws_timeout_s, trust_env=False) as http:
            app.state.http = http
            janitor = asyncio.create_task(reap())
            try:
                yield
            finally:
                janitor.cancel()
                with suppress(asyncio.CancelledError):
                    await janitor
                await asyncio.gather(*(retire(k) for k in tuple(sessions)))

    app = FastAPI(
        title="Meridian M5" if workspace else "NOTOUCH · Phase 1",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def lookup(req, create=False):
        sid = req.cookies.get(cookie_name)
        s = sessions.get(sid)
        if not s or time.monotonic() >= s.expires:
            if not create:
                raise HTTPException(401, "Session expired. Reload and sign in again.")
            if len(sessions) >= 128:
                raise HTTPException(503, "Session capacity reached. Try again later.")
            sid = secrets.token_urlsafe(32)
            s = sessions[sid] = Browser(time.monotonic() + cfg.session_ttl_s)
        return sid, s

    def cookie(response, sid):
        session = sessions.get(sid)
        response.set_cookie(
            cookie_name,
            sid,
            max_age=max(0, math.ceil(session.expires - time.monotonic())) if session else 0,
            httponly=True,
            samesite="lax",
            secure=cfg.public_origin.startswith("https://"),
            path="/",
        )
        return response

    def snapshot(s):
        return {
            **({"desk": workspace.summary(s)} if workspace else {}),
            "protocol": cfg.deriv_mode,
            "execution_mode": cfg.execution_mode,
            "login_configured": cfg.oauth_ready,
            "pat_configured": bool(cfg.deriv_pat_app_id),
            "callback_uri": cfg.public_origin + "/auth/callback",
            "auth_method": s.auth_method,
            "notice": s.notice,
            "mirror": s.broker.snapshot() if s.broker else None,
        }

    async def body(req):
        if req.headers.get("origin") != cfg.public_origin:
            raise HTTPException(403, "Request origin does not match PUBLIC_ORIGIN.")
        if req.headers.get("content-type", "").split(";")[0] != "application/json":
            raise HTTPException(415, "Send a JSON object.")
        raw = bytearray()
        async for chunk in req.stream():
            if len(raw) + len(chunk) > 40_000:
                raise HTTPException(413, "Request too large.")
            raw.extend(chunk)
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise HTTPException(400, "Invalid JSON.") from None
        if not isinstance(value, dict):
            raise HTTPException(400, "Expected a JSON object.")
        return value

    @app.middleware("http")
    async def privacy(req, call_next):
        response = await call_next(req)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'",
            }
        )
        return response

    @app.get("/")
    async def home(req: Request):
        sid, _ = lookup(req, create=True)
        return cookie(FileResponse(workspace.index if workspace else STATIC / "session.html"), sid)

    @app.get("/api/state")
    async def state(req: Request):
        _, s = lookup(req)
        return snapshot(s)

    @app.get("/auth/login")
    async def login(req: Request):
        sid, s = lookup(req, create=True)
        async with s.lock:
            attempt = LoginAttempt()
            try:
                url = attempt.url(cfg)
            except BrokerError as err:
                s.notice = str(err)
                return cookie(RedirectResponse("/", 303), sid)
            s.pending, s.notice = attempt, None
        return cookie(RedirectResponse(url, 303), sid)

    async def authenticate(req, text, flow: Literal["callback", "paste", "pat"]):
        automatic = flow == "callback"
        sid, s = lookup(req)
        async with s.lock:
            # Recheck after acquiring the lock: another tab may have rotated this cookie.
            lookup(req)
            new = None
            attempt, s.pending = s.pending, None  # single-use, including malformed callbacks
            try:
                creds = parse_credentials(text)
                session_cfg = cfg
                if flow == "pat":
                    if not creds.raw:
                        raise BrokerError(
                            "Enter only your Deriv personal access token, not a callback URL."
                        )
                    # A deliberately selected Options PAT never goes to a legacy WS,
                    # even on a worker with a legacy OAuth registration.
                    session_cfg = cfg.model_copy(update={"deriv_mode": "pkce"})
                elif workspace and flow == "paste" and cfg.deriv_mode == "pkce" and not creds.code:
                    raise BrokerError(
                        "Code recovery needs the original OAuth redirect. Select PAT sign-in for a personal access token."
                    )
                if automatic or creds.code or creds.state:
                    if not attempt or creds.raw:
                        raise BrokerError(
                            "No matching sign-in in this browser. Start again or use the paste form."
                        )
                    attempt.verify(creds.state)
                if workspace and s.broker:
                    await workspace.detach(s)  # never keep trading through replacement sign-in
                new = broker_factory(
                    session_cfg, req.app.state.http, pacer=pacer, changed=s.changed
                )
                await new.login(creds, attempt)
                now = time.monotonic()
                expires = now + cfg.session_ttl_s
                if new.identity.expires is not None:
                    expires = min(expires, new.identity.expires)
                if sessions.get(sid) is not s or now >= min(s.expires, expires):
                    raise BrokerError("Session expired during sign-in.")
            except (BrokerError, KeyError, ValueError, TypeError) as err:
                if new:
                    await new.close()
                s.notice = (
                    str(err)
                    if isinstance(err, BrokerError)
                    else "Deriv returned an invalid account response."
                )
                s.changed()
                if automatic:
                    return RedirectResponse("/", 303)  # always remove credential-bearing query
                return JSONResponse({"detail": s.notice}, status_code=400)
            old = s.broker
            s.broker, s.notice = new, None
            s.auth_method = (
                ("PAT" if session_cfg.deriv_mode == "pkce" else "v3 token")
                if creds.raw
                else "OAuth"
            )
            sessions.pop(sid, None)
            sid = secrets.token_urlsafe(32)  # rotate opaque session id after authentication
            sessions[sid] = s
            s.expires = expires
            s.changed()
            if old:
                await old.close()
            return cookie(
                RedirectResponse("/", 303) if automatic else JSONResponse({"ok": True}), sid
            )

    @app.get("/auth/callback")
    async def callback(req: Request):
        try:
            return await authenticate(req, req.url.query, "callback")
        except HTTPException as err:
            if err.status_code != 401:
                raise
            sid, s = lookup(req, create=True)
            s.notice = "Sign-in session missing or expired. Start sign-in again in this browser."
            return cookie(RedirectResponse("/", 303), sid)

    @app.post("/auth/fallback")
    async def fallback(req: Request):
        data = await body(req)
        if set(data) != {"value"} or not isinstance(data["value"], str):
            raise HTTPException(400, "Supply one redirect URL or token.")
        return await authenticate(req, data["value"], "paste")

    @app.post("/auth/pat")
    async def pat(req: Request):
        data = await body(req)
        if not cfg.deriv_pat_app_id:
            raise HTTPException(409, "PAT sign-in is not configured on this worker.")
        if set(data) != {"token"} or not isinstance(data["token"], str):
            raise HTTPException(400, "Supply one personal access token.")
        return await authenticate(req, data["token"], "pat")

    @app.post("/api/switch")
    async def switch(req: Request):
        data = await body(req)
        _, s = lookup(req)
        async with s.lock:
            lookup(req)
            if not s.broker:
                raise HTTPException(401, "Sign in first.")
            try:
                if not isinstance(data.get("account_id"), str):
                    raise BrokerError("Select an authorised account.")
                if workspace and data["account_id"] != s.broker.active_id:
                    await workspace.detach(s)
                await s.broker.switch(data["account_id"])
            except BrokerError as err:
                raise HTTPException(409, str(err)) from None
        return {"ok": True}

    @app.post("/auth/logout")
    async def logout(req: Request):
        await body(req)
        sid, _ = lookup(req)
        await retire(sid)
        response = JSONResponse({"ok": True})
        response.delete_cookie(cookie_name, path="/")
        return response

    @app.websocket("/ws")
    async def mirror(ws: WebSocket):
        sid = ws.cookies.get(cookie_name)
        s = sessions.get(sid)
        if not s or ws.headers.get("origin") != cfg.public_origin or time.monotonic() >= s.expires:
            await ws.close(code=1008)
            return
        await ws.accept()
        try:
            while sessions.get(sid) is s and time.monotonic() < s.expires:
                changed = s.event
                await ws.send_json(snapshot(s))
                # Coalesce UI paints, not broker updates. A periodic snapshot also detects dead peers.
                with suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), 10)
                await asyncio.sleep(0.1)
            await ws.close(code=1008)
        except (WebSocketDisconnect, OSError):
            return

    if workspace:

        @app.get("/api/bootstrap")
        async def bootstrap(req: Request):
            sid, s = lookup(req, create=True)
            return cookie(JSONResponse(snapshot(s)), sid)

        @app.post("/api/session/check")
        async def check_session(req: Request):
            # Same cookie + Origin/JSON checks as a control, without creating a session,
            # changing the active account or sending a broker request.
            await body(req)
            lookup(req)
            return Response(status_code=204)

        workspace.install(app, lookup, body)
    else:
        app.mount("/console", StaticFiles(directory=STATIC), name="console")
    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_app(), host="0.0.0.0", port=8000, access_log=False)
