"""Check the private worker's local sign-in configuration without retrieving or using credentials."""

from __future__ import annotations

import sys

from pydantic import ValidationError

from config import Settings


def check(cfg: Settings) -> bool:
    print("Private worker configuration only (no network requests).")
    print("Register this OAuth callback with Deriv:", cfg.public_origin + "/auth/callback")
    print(
        f"OAuth ({cfg.deriv_mode}):",
        "configured" if cfg.oauth_ready else "check app ID and exact callback",
    )
    print("Options PAT:", "configured" if cfg.deriv_pat_app_id else "missing DERIV_PAT_APP_ID")
    print(
        "Account allowlist:",
        "configured" if cfg.meridian_accounts else "empty; sign-in only, no observation lease",
    )
    print(
        "Advisory providers configured:",
        ", ".join(
            name
            for name, keys in (
                ("Gemini", cfg.gemini_api_keys),
                ("Groq", cfg.groq_api_keys),
                ("NVIDIA NIM", cfg.nvidia_api_keys),
            )
            if keys
        )
        or "none (not required to sign in)",
    )
    print("Execution:", cfg.execution_mode)
    return bool(cfg.oauth_ready and cfg.deriv_pat_app_id and cfg.execution_mode == "off")


if __name__ == "__main__":
    try:
        ok = check(Settings.load(".env.meridian"))
    except (ValidationError, OSError):
        sys.exit(
            "Invalid worker configuration; check .env.meridian on the private host. No values printed."
        )
    if not ok:
        sys.exit(
            "First sign-in check: configure both app registrations and use EXECUTION_MODE=off."
        )
