"""One interactive, demo-only worker. A host adapter supplies the origin and privacy check."""

from __future__ import annotations

import os
import socket
import sys
from collections.abc import Callable
from getpass import getpass
from pathlib import Path
from tempfile import NamedTemporaryFile

import uvicorn
from dotenv import dotenv_values
from fastapi import FastAPI
from pydantic import ValidationError

from app import create_app
from config import Settings

PORT = 8000
HOME = Path(__file__).resolve().parents[1] / "var" / "meridian-phone"


class SetupError(Exception):
    """Safe operator-facing error; never contains entered values or a remote response."""


def configure(origin: str, home: Path, *, demo_trading=False) -> Settings:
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
    prompt = (
        "Verified DEMO account ID for Autostart (required): "
        if demo_trading
        else "Verified demo account ID to observe [first sign-in: press Enter]: "
    )
    account = getpass(prompt).strip()
    pin = ""
    if demo_trading:
        if not account:
            raise SetupError(
                "Autostart needs the verified DEMO ID shown in Accounts. Use plain ./demo for first sign-in."
            )
        print(
            "Only use a model you have independently reviewed on the live demo feed, never the replay."
        )
        pin = input(
            "Approved live model hash for this run [Enter: use local approval file, otherwise observe only]: "
        ).strip()
    # Construct explicitly. A stale .env.meridian, EXECUTION_MODE, redirect, allowlist,
    # or a model key from another project must not change this demo's authority or cost.
    try:
        cfg = Settings(
            public_origin=origin,
            deriv_mode="pkce",
            deriv_demo_only=True,
            execution_mode="demo" if demo_trading else "off",
            meridian_demo_autostart=demo_trading,
            meridian_model_hash=pin,
            deriv_client_id=oauth,
            deriv_pat_app_id=pat_app,
            meridian_accounts=(account,) if account else (),
            meridian_home=str(home / "ledger"),
        )
    except ValidationError:
        raise SetupError(
            "Invalid app ID, demo account ID or model hash. Check the fields and run ./demo again."
        ) from None
    if local_ids:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Only typed registration IDs, never credentials, inherited secrets or the account ID.
        # NamedTemporaryFile creates a 0600 file; replace also makes restarts atomic.
        with NamedTemporaryFile("w", dir=home, delete=False) as f:
            f.writelines(f"{k}={v}\n" for k, v in local_ids.items())
        os.replace(f.name, ids_file)
    return cfg


def launch(
    host: str,
    get_origin: Callable[[], str],
    verify_private: Callable[[str], None],
    finish: str,
    *,
    preview_app: Callable[[Settings], FastAPI] | None = None,
    demo_trading: bool = False,
) -> None:
    os.umask(0o077)
    origin = get_origin()
    if not sys.stdin.isatty():
        raise SetupError(f"Run ./demo in the interactive {host} terminal.")
    print("Register this exact redirect URL in your Deriv OAuth app (no trailing slash):")
    print(origin + "/auth/callback", flush=True)
    cfg = configure(origin, HOME, demo_trading=demo_trading)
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
        app = (preview_app or create_app)(cfg)
        print(
            "\nOpen in a NEW tab of this same browser:",
            origin + ("/preview/check" if preview_app else "/"),
        )
        if cfg.meridian_demo_autostart:
            print(
                "Demo Autostart is OFF. Only your confirmed On request can arm demo orders; no real accounts or paid model calls."
            )
        else:
            print("Trading OFF · active demo accounts only · no paid model calls.")
        print("PAT fallback:", "available" if cfg.deriv_pat_app_id else "not configured")
        print(
            "Observation:",
            "one allowlisted ID"
            if cfg.meridian_accounts
            else "locked; sign in to find your demo ID",
        )
        print(f"Leave this terminal open. When finished, sign out and {finish}.", flush=True)
        # One foreground process; the private provider proxy handles HTTPS.
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                workers=1,
                access_log=False,
                proxy_headers=False,
                log_level="warning",
            )
        )
        server.run(sockets=[listener])


def cli(main: Callable[[], None]) -> None:
    try:
        main()
    except SetupError as err:
        sys.exit(str(err))
    except (KeyboardInterrupt, EOFError):
        sys.exit("Demo stopped.")
    except OSError:
        sys.exit("Could not start the demo. Check workspace storage and that port 8000 is free.")
