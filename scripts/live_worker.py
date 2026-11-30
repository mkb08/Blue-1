"""Explicit real-money launcher for one private worker. Never the default path.

Real authority still requires the dashboard's typed ``ARM REAL <id>`` grant; this
launcher only makes the process capable of it. The demo launchers
(``./demo``, ``scripts/cloud_shell_demo.py``) remain demo-only and are untouched.

Usage on Google Cloud Shell (interactive terminal, project under $HOME)::

    .venv/bin/python -m scripts.live_worker --accept-real-money --stake 0.35 \\
        --daily-cap 1.00 --arm-seconds 120

On a private host with a stable HTTPS origin, prefer ``.env.meridian`` (see
``.env.live.example``) and ``python -m app``. This launcher is for the phone
preview, where an exact callback is printed each session.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
from getpass import getpass
from pathlib import Path
from tempfile import NamedTemporaryFile

import uvicorn
from dotenv import dotenv_values
from fastapi import FastAPI
from pydantic import ValidationError

from app import create_app
from config import Settings
from scripts.cloud_shell_demo import create_preview_app, forwarded_origin, verify_private
from scripts.live_config import (
    ACCEPT_PHRASE,
    Caps,
    LiveConfigError,
    check_pin,
    parse_accounts,
    parse_caps,
)
from scripts.phone_demo import PORT, SetupError

HOME = Path(__file__).resolve().parents[1] / "var" / "meridian-live"


def configure_live(
    origin: str,
    home: Path,
    caps: Caps,
    *,
    client_id: str,
    pat_app_id: str = "",
    accounts: tuple[str, ...] | list[str] | str = (),
    pin: str = "",
) -> Settings:
    """Build the only Settings shape this launcher will ever start.

    Constructed explicitly so a stale ``EXECUTION_MODE``, ``DERIV_DEMO_ONLY`` or
    model key in the environment cannot widen this process's authority.
    """
    if not client_id:
        raise LiveConfigError("Missing OAuth public app ID.")
    if pat_app_id and pat_app_id == client_id:
        raise LiveConfigError("The PAT fallback needs its own app ID, not the OAuth ID.")
    ids = parse_accounts(accounts)
    approved = check_pin(pin)
    try:
        return Settings(
            public_origin=origin,
            deriv_mode="pkce",
            deriv_demo_only=False,
            execution_mode="real",
            meridian_demo_autostart=False,
            meridian_model_hash=approved,
            deriv_client_id=client_id,
            deriv_pat_app_id=pat_app_id,
            meridian_accounts=ids,
            meridian_home=str(Path(home) / "ledger"),
            max_stake=caps.stake,
            meridian_daily_cap=caps.daily,
            meridian_arm_s=caps.arm_s,
        )
    except ValidationError:
        raise LiveConfigError(
            "Invalid app ID, origin or ledger path. Check the public IDs and the preview address."
        ) from None


def resolve_origin() -> tuple[str, bool]:
    """Return the exact origin and whether Google's preview adapter is in use."""
    if os.getenv("CLOUD_SHELL") == "true":
        return forwarded_origin(), True
    if origin := os.getenv("PUBLIC_ORIGIN"):
        return origin.rstrip("/"), False
    return f"http://localhost:{PORT}", False


def _prompt_ids(saved: dict[str, str]) -> tuple[str, str]:
    print("Enter public app IDs only. Never enter a token, password, callback code or AI key here.")
    hint = "Enter keeps the saved ID; " if saved.get("DERIV_CLIENT_ID") else ""
    client_id = getpass(f"OAuth public app ID (required) [{hint}typing is hidden]: ").strip()
    client_id = client_id or saved.get("DERIV_CLIENT_ID", "")
    hint = "Enter keeps the saved ID; " if saved.get("DERIV_PAT_APP_ID") else ""
    pat_app_id = getpass(f"Separate PAT app public ID (optional) [{hint}typing is hidden]: ").strip()
    pat_app_id = pat_app_id or saved.get("DERIV_PAT_APP_ID", "")
    return client_id, pat_app_id


def _remember(home: Path, ids: dict[str, str]) -> None:
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=home, delete=False) as f:
        f.writelines(f"{k}={v}\n" for k, v in ids.items())
    os.replace(f.name, home / "app-ids.env")
    os.chmod(home / "app-ids.env", 0o600)


def serve(cfg: Settings, origin: str, cloud: bool) -> None:
    app: FastAPI = create_preview_app(cfg) if cloud else create_app(cfg)
    try:
        listener = socket.create_server(("127.0.0.1", PORT))
    except OSError:
        raise SetupError("Port 8000 is occupied. Stop the old worker terminal, then retry.") from None
    with listener:
        print("\nOpen in a NEW tab of this same browser:", origin + ("/preview/check" if cloud else "/"))
        print(
            "REAL MONEY · orders need Start observing + a typed ARM REAL <id> · "
            "demo accounts use ARM DEMO.",
            flush=True,
        )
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


def main(*, accept: bool, stake=None, daily=None, arm=None) -> None:
    os.umask(0o077)  # ledgers and the saved app IDs are private by construction
    if not accept:
        raise SetupError(
            "Refusing to start a real-money worker. Pass --accept-real-money after reading "
            "docs/live-trading.md."
        )
    if not sys.stdin.isatty():
        raise SetupError("Run this in an interactive terminal; it asks for public IDs only.")
    try:
        caps = parse_caps(stake, daily, arm)
    except LiveConfigError as err:
        raise SetupError(str(err)) from None

    print("MERIDIAN M5 · REAL-MONEY WORKER")
    for line in (
        "Orders spend real funds on a verified Deriv account after you type ARM REAL <id>.",
        "Nothing here trades automatically. The process just becomes capable of an armed order.",
        f"Ceilings: {caps.describe()}.",
        "Demo and real accounts are both allowed; each needs its own typed ARM DEMO / ARM REAL",
        "phrase, and each keeps its own ledger and daily budget.",
    ):
        print("  " + line)
    for note in caps.notes:
        print("  NOTE " + note)
    answer = input(f"\nType {ACCEPT_PHRASE!r} to continue: ").strip()
    if answer != ACCEPT_PHRASE:
        raise SetupError("Cancelled before binding a port. Nothing was started.")

    origin, cloud = resolve_origin()
    print("\nRegister this exact redirect URL in your Deriv app (no trailing slash):")
    print(origin + "/auth/callback", flush=True)
    if cloud:
        print("Google assigns this preview address per session; re-register it after a restart.")

    saved = {k: v for k, v in dotenv_values(HOME / "app-ids.env", interpolate=False).items() if v}
    client_id, pat_app_id = _prompt_ids(saved)
    print(
        "\nAllowlisted account IDs (comma separated). Real and demo can both be listed;\n"
        "each is verified by Deriv after sign-in. Press Enter only for a first sign-in, when\n"
        "the worker cannot start until you relaunch with the verified IDs."
    )
    accounts = getpass("Account IDs [hidden]: ").strip()
    pin = getpass(
        "Approved model hash (optional, 64 hex; Enter uses the account's .approved file) [hidden]: "
    ).strip()

    try:
        cfg = configure_live(
            origin,
            HOME,
            caps,
            client_id=client_id,
            pat_app_id=pat_app_id,
            accounts=accounts,
            pin=pin,
        )
    except LiveConfigError as err:
        raise SetupError(str(err)) from None

    # Persist only public registration IDs, never a credential or an account ID.
    public_ids = {"DERIV_CLIENT_ID": client_id, "DERIV_PAT_APP_ID": pat_app_id}
    _remember(HOME, {key: value for key, value in public_ids.items() if value})
    if cloud:
        verify_private(origin)

    print("\nExecution: real · demo lock: off · Autostart: off (manual arm only)")
    print("Observation:", "allowlisted" if cfg.meridian_accounts else "locked until you add IDs")
    print("Model approval:", "pinned in this run" if cfg.meridian_model_hash else "account .approved file")
    print("Stop with Ctrl+C, then sign out. Disarming does not close an open contract.")
    serve(cfg, origin, cloud)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Explicit real-money launcher for one private Meridian worker.",
        epilog=(
            "Read docs/live-trading.md first. This only makes the process capable of an "
            "order; the dashboard still needs a typed ARM REAL <id> grant."
        ),
    )
    parser.add_argument("--accept-real-money", action="store_true")
    parser.add_argument("--stake", default=None, help="maximum per entry (<= 1.00)")
    parser.add_argument("--daily-cap", dest="daily", default=None, help="daily gross cap (<= 3.00)")
    parser.add_argument("--arm-seconds", dest="arm", default=None, help="grant window (10-300)")
    args = parser.parse_args()
    try:
        main(
            accept=args.accept_real_money,
            stake=args.stake,
            daily=args.daily,
            arm=args.arm,
        )
    except SetupError as err:
        sys.exit(str(err))
    except (KeyboardInterrupt, EOFError):
        sys.exit("Real-money worker stopped.")
