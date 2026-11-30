"""Offline readiness check for the supervised real-money worker.

Reads settings, inspects the local ledger directory and prints the exact gates
that stand between this configuration and an order. It makes **no** network
requests and never prints a token, code or key.

Exit codes:
    0  the process is configured for bounded real-money execution
    1  a configuration defect would make the live process unsafe or unusable
    2  the report is informational only because --accept-real-risk was omitted
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from config import Settings
from scripts.live_config import (
    ACCEPT_PHRASE,
    MAX_ARM_S,
    MAX_DAILY,
    MAX_STAKE,
    Caps,
    LiveConfigError,
    check_pin,
    looks_like_pin,
    pin_path,
)


@dataclass(frozen=True)
class Report:
    lines: tuple[str, ...]
    failures: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.failures


def _approved_state(path: Path) -> str:
    if path.is_symlink():
        return "refused (symlink)"
    if not path.is_file():
        return "missing"
    try:
        data = path.read_bytes()[:67]
    except OSError:
        return "unreadable"
    text = data.rstrip(b"\r\n").decode("ascii", "replace")
    return "valid" if looks_like_pin(text) and len(data) <= 67 else "invalid"


def evaluate(cfg: Settings, *, home: Path | None = None) -> Report:
    lines: list[str] = []
    failures: list[str] = []
    warnings: list[str] = []

    def info(label: str, value: str) -> None:
        lines.append(f"{label:<24}{value}")

    info("Deriv protocol", cfg.deriv_mode)
    info("Public origin", cfg.public_origin)
    info("Registered callback", cfg.public_origin + "/auth/callback")
    info("OAuth client", "configured" if cfg.oauth_ready else "NOT configured")
    info("PAT fallback", "configured" if cfg.deriv_pat_app_id else "not configured")
    info("Execution mode", cfg.execution_mode)
    info("Demo-only lock", "on" if cfg.deriv_demo_only else "off")
    info("Demo Autostart", "on" if cfg.meridian_demo_autostart else "off")
    info("Allowlisted accounts", ", ".join(cfg.meridian_accounts) or "none")
    info("Observed symbols", ", ".join(cfg.meridian_symbols))
    info("Ledger directory", cfg.meridian_home)

    if cfg.execution_mode != "real":
        failures.append(
            f"EXECUTION_MODE is {cfg.execution_mode!r}; a real account cannot be armed unless it is 'real'."
        )
    if cfg.deriv_demo_only:
        failures.append("DERIV_DEMO_ONLY is on; it forces a demo/observe-only process.")
    if cfg.meridian_demo_autostart:
        failures.append(
            "MERIDIAN_DEMO_AUTOSTART is on; the one-tap path is demo-only. Live uses manual start plus ARM."
        )
    if cfg.deriv_mode != "pkce":
        failures.append("Use DERIV_MODE=pkce with a current OAuth client for a live run.")
    elif not cfg.oauth_ready:
        failures.append(
            "OAuth is not ready. Set DERIV_CLIENT_ID and register PUBLIC_ORIGIN + /auth/callback exactly."
        )
    if cfg.deriv_redirect_uri and cfg.deriv_redirect_uri != cfg.public_origin + "/auth/callback":
        failures.append("DERIV_REDIRECT_URI must equal PUBLIC_ORIGIN/auth/callback for PKCE.")
    if not cfg.meridian_accounts:
        failures.append(
            "MERIDIAN_ACCOUNTS is empty; no verified account may start the worker. Allowlist your IDs."
        )
    try:
        caps = Caps(stake=cfg.max_stake, daily=cfg.meridian_daily_cap, arm_s=cfg.meridian_arm_s)
    except LiveConfigError as err:
        failures.append(str(err))
        caps = None
    if caps:
        info(
            "Live ceilings",
            f"stake <= {caps.stake} · daily <= {caps.daily} · grant <= {caps.arm_s}s",
        )
        if cfg.max_stake > MAX_STAKE or cfg.meridian_daily_cap > MAX_DAILY:
            failures.append(
                f"Ceilings exceed the reviewed envelope ({MAX_STAKE} stake, {MAX_DAILY} daily)."
            )
        if cfg.meridian_arm_s > MAX_ARM_S:
            failures.append(f"Grant window exceeds the reviewed maximum of {MAX_ARM_S}s.")
        warnings.extend(caps.notes)

    try:
        pin = check_pin(cfg.meridian_model_hash)
    except LiveConfigError as err:
        failures.append(str(err))
        pin = ""
    home_dir = Path(home or cfg.meridian_home)

    if pin:
        info("Model approval", "pinned in configuration")
    else:
        info("Model approval", "operator file per account")
        if not cfg.meridian_accounts:
            warnings.append("No account is allowlisted yet, so no approval file path exists.")
        for account in cfg.meridian_accounts:
            path = pin_path(home_dir, account)
            state = _approved_state(path)
            lines.append(f"{'  ' + account:<24}{state} · {path.name}")
            if state == "valid":
                continue
            if state == "missing":
                warnings.append(
                    f"No model approval for {account}. Arming stays blocked until the exact "
                    f"current panel hash is written to {path}."
                )
            else:
                failures.append(
                    f"The approval file for {account} is {state}; the worker must refuse it. "
                    f"Replace {path} with exactly one lowercase 64-hex hash."
                )

    if str(home_dir).startswith(("/tmp", "/var/tmp", "/private/tmp")):
        warnings.append(
            "MERIDIAN_HOME is on temporary storage. The order fence and learning history will not "
            "survive a restart there; move it to a durable directory before real money."
        )
    if home_dir.exists():
        if not home_dir.is_dir():
            failures.append(f"{home_dir} exists but is not a directory.")
        elif not os.access(home_dir, os.W_OK):
            failures.append(f"{home_dir} is not writable by this process.")
        ledger_files = list(home_dir.glob("*.sqlite3"))
        info("Existing ledgers", str(len(ledger_files)) or "0")
    else:
        # Walk to the nearest existing ancestor rather than demanding the immediate parent.
        ancestor = home_dir
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        if not ancestor.exists() or not os.access(ancestor, os.W_OK):
            failures.append(f"{home_dir} cannot be created: {ancestor} is not writable.")
        else:
            warnings.append(f"{home_dir} does not exist yet; it will be created on start.")

    if cfg.deriv_demo_only and cfg.execution_mode == "off":
        lines.append(
            "This is a valid observe-only configuration. It cannot place an order by design."
        )

    return Report(tuple(lines), tuple(failures), tuple(warnings))


def print_report(report: Report) -> None:
    for line in report.lines:
        print(line)
    for warning in report.warnings:
        print("NOTE    " + warning)
    for failure in report.failures:
        print("BLOCKED " + failure)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", default=".env.meridian", help="settings file (default .env.meridian)")
    parser.add_argument(
        "--accept-real-risk",
        action="store_true",
        help="record that you accept real-money loss before a LIVE READY verdict",
    )
    args = parser.parse_args(argv)

    try:
        cfg = Settings.load(args.env)
    except FileNotFoundError:
        print(f"No settings file at {args.env}. Copy .env.live.example and fill it in.")
        return 1
    except ValidationError:
        print("Invalid settings. Fix the named fields; no values are printed here.")
        return 1

    report = evaluate(cfg)
    print_report(report)

    if not report.ok:
        print("\nNot ready. Resolve every BLOCKED line before starting a real-money process.")
        return 1
    if not args.accept_real_risk:
        print(
            f"\nConfiguration is compatible with live execution.\n"
            f"Re-run with --accept-real-risk to record: {ACCEPT_PHRASE!r}"
        )
        return 2
    print(
        "\nLIVE READY · bounded by the ceilings above.\n"
        "Still required before any order: sign in, allowlist the verified ID, start observing,\n"
        "approve the current model hash, then type ARM REAL <id> in Worker settings.\n"
        "Nothing in this check arms, buys or sells."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
