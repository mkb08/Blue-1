"""Foreground, demo-only launcher for a supervised session in a github.com Codespace."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from getpass import getpass
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import httpx
import uvicorn
from dotenv import dotenv_values
from pydantic import ValidationError

from app import create_app
from config import Settings

PORT = 8000
DOMAIN = "app.github.dev"
HOME = Path(__file__).resolve().parents[1] / "var" / "meridian-phone"
PORT_HELP = "In the editor's Ports tab, forward 8000 and set its visibility to Private (not Organization or Public). Then run ./demo again."


class SetupError(Exception):
    """Safe operator-facing error; never contains an entered value or a remote response."""


def forwarded_origin() -> str:
    name = os.getenv("CODESPACE_NAME", "")
    if (
        os.getenv("CODESPACES") != "true"
        or os.getenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN") != DOMAIN
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,56}[a-z0-9])?", name)
    ):
        raise SetupError(
            "Open the branch in a github.com Codespace. No valid forwarded address found."
        )
    return f"https://{name}-{PORT}.{DOMAIN}"


def github_challenges_guest(origin: str) -> bool:
    """Fallback corroboration, not an ACL: organization ports can challenge guests too."""
    try:
        # No cookies, tokens, redirects, environment proxies or response-body logging.
        with httpx.stream(
            "GET",
            origin + "/healthz",
            headers={"Accept": "text/html"},
            trust_env=False,
            follow_redirects=False,
            timeout=8,
        ) as r:
            if r.status_code == 401:
                return True
            u = urlsplit(r.headers.get("location", ""))
            return (
                r.has_redirect_location
                and u.scheme == "https"
                and (u.netloc, u.path)
                in {
                    ("github.dev", "/pf-signin"),
                    ("github.com", "/login"),
                    ("github.com", "/login/oauth/authorize"),
                }
            )
    except (httpx.HTTPError, ValueError):
        return False


def verify_private(origin: str) -> None:
    print("Checking port 8000 with GitHub before starting the worker…", flush=True)
    try:
        p = subprocess.run(
            [
                "gh",
                "codespace",
                "ports",
                "-c",
                os.environ["CODESPACE_NAME"],
                "--json",
                "sourcePort,visibility,browseUrl",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_HOST": "github.com"},
            timeout=20,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        # A repository-scoped Codespaces token need not have port-management access.
        # Never ask for broader credentials. Use GitHub's Ports panel as the ACL source.
        print("The CLI could not read visibility. Open Ports and check the row for 8000.")
        if input("Type Private only if its Visibility is exactly Private: ").strip() != "Private":
            raise SetupError(PORT_HELP) from None
        if not github_challenges_guest(origin):
            raise SetupError("Could not confirm the GitHub sign-in gate. " + PORT_HELP) from None
        return
    try:
        rows = [r for r in json.loads(p.stdout) if r["sourcePort"] == PORT]
        if len(rows) == 1 and rows[0]["visibility"] == "private" and rows[0]["browseUrl"] == origin:
            return
    except (ValueError, KeyError, TypeError):
        pass
    # A shared, missing, ambiguous or mismatched port is never a manual override.
    raise SetupError(PORT_HELP)


def configure(origin: str, home: Path) -> Settings:
    ids_file = home / "app-ids.env"
    saved = dotenv_values(ids_file, interpolate=False)
    local_ids = {}
    print("Enter public app IDs only. Never enter a token, password, callback code or AI key here.")

    def public_id(key, label):
        if value := os.getenv(key):
            return value
        hint = "Enter keeps saved ID; " if saved.get(key) else ""
        typed = getpass(f"{label} [{hint}typing is hidden]: ").strip()
        local_ids[key] = typed or saved.get(key) or ""
        return local_ids[key]

    oauth = public_id("DERIV_CLIENT_ID", "OAuth public app ID (required)")
    pat_app = public_id("DERIV_PAT_APP_ID", "Separate PAT app's public ID (optional; NOT a token)")
    if not oauth:
        raise SetupError("Missing OAuth public app ID. Run ./demo again with your registration.")
    if oauth == pat_app:
        raise SetupError("Use the separate PAT app's public ID for the fallback, not the OAuth ID.")
    account = getpass("Verified demo account ID to observe [first sign-in: press Enter]: ").strip()
    # Construct explicitly. A stale .env.meridian, EXECUTION_MODE, redirect, allowlist,
    # or a model key from another project must not change this demo's authority or cost.
    try:
        cfg = Settings(
            public_origin=origin,
            deriv_mode="pkce",
            deriv_demo_only=True,
            execution_mode="off",
            deriv_client_id=oauth,
            deriv_pat_app_id=pat_app,
            meridian_accounts=(account,) if account else (),
            meridian_home=str(home / "ledger"),
        )
    except ValidationError:
        raise SetupError(
            "Invalid app ID or demo account ID. Check the fields and run ./demo again."
        ) from None
    if local_ids:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Only typed registration IDs, never credentials, inherited secrets or the account ID.
        # NamedTemporaryFile creates a 0600 file; replace also makes restarts atomic.
        with NamedTemporaryFile("w", dir=home, delete=False) as f:
            f.writelines(f"{k}={v}\n" for k, v in local_ids.items())
        os.replace(f.name, ids_file)
    return cfg


def main() -> None:
    os.umask(0o077)
    origin = forwarded_origin()
    if not sys.stdin.isatty():
        raise SetupError("Run ./demo in the interactive Codespaces terminal.")
    print("Register this exact redirect URL in your Deriv OAuth app (no trailing slash):")
    print(origin + "/auth/callback", flush=True)
    cfg = configure(origin, HOME)
    verify_private(origin)
    # Own this exact loopback port before handing the operator a sign-in address.
    # A second launcher must not point them at a different process already using 8000.
    try:
        listener = socket.create_server(("127.0.0.1", PORT))
    except OSError:
        raise SetupError(
            "Port 8000 is unavailable. Stop the old demo terminal, then retry."
        ) from None
    with listener:
        print("\nOpen in a NEW tab of this same browser:", origin + "/")
        print("Trading OFF · active demo accounts only · no paid model calls.")
        print("PAT fallback:", "available" if cfg.deriv_pat_app_id else "not configured")
        print(
            "Observation:",
            "one allowlisted ID"
            if cfg.meridian_accounts
            else "locked; sign in to find your demo ID",
        )
        print(
            "Leave this terminal open. When finished, sign out and stop the Codespace.", flush=True
        )
        # One foreground process; GitHub handles HTTPS. No access/query logging or reload.
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(cfg),
                workers=1,
                access_log=False,
                proxy_headers=False,
                log_level="warning",
            )
        )
        server.run(sockets=[listener])


if __name__ == "__main__":
    try:
        main()
    except SetupError as err:
        sys.exit(str(err))
    except (KeyboardInterrupt, EOFError):
        sys.exit("Demo stopped.")
    except OSError:
        sys.exit("Could not start the demo. Check workspace storage and that port 8000 is free.")
