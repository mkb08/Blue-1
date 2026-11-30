"""Google Cloud Shell Web Preview adapter. No Google API calls, billing setup or credentials."""

from __future__ import annotations

import argparse
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI
from fastapi.responses import FileResponse

from app import create_app
from config import Settings
from scripts.phone_demo import PORT, SetupError, cli, launch

CHECK_FILES = Path(__file__).with_name("preview-check")
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def forwarded_origin() -> str:
    # Google's documented https://$PORT-$WEB_HOST, never an operator-supplied redirect.
    host = os.getenv("WEB_HOST", "")
    preview = f"{PORT}-{host}"
    if (
        os.getenv("CLOUD_SHELL") != "true"
        or os.getenv("CODESPACES") == "true"
        or not host.endswith(".cloudshell.dev")
        or not LABEL.fullmatch(host.split(".", 1)[0])
        or len(preview) > 253
        or not all(LABEL.fullmatch(label) for label in preview.split("."))
    ):
        raise SetupError(
            "No valid Google Web Preview address. Open the regular Google Cloud Shell terminal and retry."
        )
    return f"https://{preview}"


class _Probe(BaseHTTPRequestHandler):
    # Only a non-sensitive marker is served during the anonymous check. No worker,
    # forms, account state, or URL/query logging, even if a preview were misconfigured.
    def do_GET(self):
        self.send_response_only(204)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def log_message(self, *_):
        pass


def guest_is_denied(origin: str) -> bool:
    try:
        # Do not forward browser/Google credentials, consult proxies, follow redirects,
        # or print login locations. An error page or broken tunnel is not proof of privacy.
        with httpx.stream(
            "GET",
            origin + "/healthz",
            headers={"Accept": "text/html"},
            trust_env=False,
            follow_redirects=False,
            timeout=10,
        ) as r:
            if r.status_code in {401, 403}:
                return True
            u = urlsplit(r.headers.get("location", ""))
            return (
                r.has_redirect_location
                and u.scheme == "https"
                and u.netloc
                in {
                    "accounts.google.com",
                    "shell.cloud.google.com",
                    "ssh.cloud.google.com",
                    "console.cloud.google.com",
                }
            )
    except (httpx.HTTPError, ValueError):
        return False


def verify_private(origin: str) -> None:
    print("Checking that Google's preview denies a signed-out visitor…", flush=True)
    try:
        probe = ThreadingHTTPServer(("127.0.0.1", PORT), _Probe)
    except OSError:
        raise SetupError(
            "Port 8000 is already in use. Stop the old demo before restarting."
        ) from None
    with probe:
        thread = Thread(target=probe.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        thread.start()
        try:
            if not guest_is_denied(origin):
                raise SetupError(
                    "Cannot verify Google's private Web Preview. No worker started. Reopen Cloud Shell and retry; do not use a public tunnel."
                )
        finally:
            probe.shutdown()
            thread.join()


def create_preview_app(cfg: Settings, **kwargs) -> FastAPI:
    # Use existing cookie-backed HTTPS polling for the dashboard. The broker WS stays
    # on the worker: no WebSocket upgrade through Google's preview proxy is required.
    app = create_app(cfg, poll_dashboard=True, **kwargs)

    # GETs only. These are private-host diagnostics, not Vercel assets or an auth bypass.
    @app.get("/preview/check")
    async def preview_check():
        return FileResponse(CHECK_FILES / "index.html")

    @app.get("/preview/check.js")
    async def preview_script():
        return FileResponse(CHECK_FILES / "check.js", media_type="text/javascript")

    return app


def main(*, demo_trading=False) -> None:
    launch(
        "Google Cloud Shell",
        forwarded_origin,
        verify_private,
        "press Ctrl+C in this terminal",
        preview_app=create_preview_app,
        demo_trading=demo_trading,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--demo-trading", action="store_true", help="Offer supervised demo Autostart; initially OFF"
    )
    args = parser.parse_args()
    cli(lambda: main(demo_trading=args.demo_trading))
