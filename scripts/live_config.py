"""Offline rules for the explicit real-money worker. No I/O, no credentials.

This module is the single place that decides what a *live* configuration is
allowed to look like. It deliberately does not import ``app`` or any broker
code, so it can be audited and tested without a socket.

The ceilings here are the reviewed envelope the rest of the project was tested
against. A live run may choose *smaller* numbers; raising the ceilings is a
deliberate source change, not an environment variable.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

# Hard ceilings for a supervised real-money run. Smaller values are always allowed.
MAX_STAKE = Decimal("1.00")
MAX_DAILY = Decimal("3.00")
MAX_ARM_S = 300
MIN_ARM_S = 10

# Conservative starting point; the operator may tighten (never widen) these.
DEFAULT_STAKE = Decimal("0.35")
DEFAULT_DAILY = Decimal("1.00")
DEFAULT_ARM_S = 120

# Typed at the terminal before the process binds a port. Not OAuth consent and
# not the in-dashboard ARM REAL phrase; three separate acknowledgements.
ACCEPT_PHRASE = "I ACCEPT REAL-MONEY RISK"

ACCOUNT_RE = re.compile(r"[A-Za-z0-9_]{2,30}")
PIN_RE = re.compile(r"[a-f0-9]{64}")
MONEY_RE = re.compile(r"\d{1,3}(?:\.\d{1,8})?")


class LiveConfigError(ValueError):
    """Operator-facing problem with a live setting. Never contains a secret."""


@dataclass(frozen=True)
class Caps:
    """Bounded real-money ceilings for one live process."""

    stake: Decimal = DEFAULT_STAKE
    daily: Decimal = DEFAULT_DAILY
    arm_s: int = DEFAULT_ARM_S

    def __post_init__(self):
        if not isinstance(self.stake, Decimal):
            raise LiveConfigError("Stake must be parsed with parse_money().")
        if not 0 < self.stake <= MAX_STAKE:
            raise LiveConfigError(f"Stake must be greater than 0 and at most {MAX_STAKE}.")
        if not 0 < self.daily <= MAX_DAILY:
            raise LiveConfigError(f"Daily cap must be greater than 0 and at most {MAX_DAILY}.")
        if self.daily < self.stake:
            raise LiveConfigError("Daily cap must be at least the stake, or no entry can pass.")
        if type(self.arm_s) is not int or not MIN_ARM_S <= self.arm_s <= MAX_ARM_S:
            raise LiveConfigError(
                f"Grant window must be a whole number of seconds from {MIN_ARM_S} to {MAX_ARM_S}."
            )

    def describe(self) -> str:
        return (
            f"stake {self.stake} · daily gross cap {self.daily} · grant window {self.arm_s}s"
        )

    @property
    def notes(self) -> tuple[str, ...]:
        """Non-blocking observations for the operator."""
        notes = []
        if self.stake == MAX_STAKE:
            notes.append("Stake is at the reviewed ceiling of 1.00 per entry.")
        if self.daily == MAX_DAILY:
            notes.append("Daily cap is at the reviewed ceiling of 3.00 per UTC day.")
        if self.arm_s == MAX_ARM_S:
            notes.append("A grant can stay armed for the full 300s window.")
        return tuple(notes)


def parse_money(value: str | Decimal | None, label: str, default: Decimal) -> Decimal:
    """Parse a capped amount without accepting floats, signs or exponents."""
    if value is None or value == "":
        return default
    text = str(value).strip()
    if not MONEY_RE.fullmatch(text):
        raise LiveConfigError(f"{label} must be a plain number such as 0.35 (no signs or exponents).")
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise LiveConfigError(f"{label} is not a valid amount.") from None
    if not amount.is_finite() or amount <= 0:
        raise LiveConfigError(f"{label} must be greater than zero.")
    return amount


def parse_caps(
    stake: str | Decimal | None = None,
    daily: str | Decimal | None = None,
    arm_s: str | int | None = None,
) -> Caps:
    """Build validated ceilings from operator input, applying conservative defaults."""
    if arm_s is None or arm_s == "":
        window = DEFAULT_ARM_S
    else:
        try:
            window = int(str(arm_s).strip())
        except ValueError:
            raise LiveConfigError("Grant window must be a whole number of seconds.") from None
    return Caps(
        stake=parse_money(stake, "Stake", DEFAULT_STAKE),
        daily=parse_money(daily, "Daily cap", DEFAULT_DAILY),
        arm_s=window,
    )


def parse_accounts(value: str | None | tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Deduplicate verified account IDs. Empty is allowed for a first sign-in only."""
    if not value:
        return ()
    items = value if isinstance(value, (tuple, list)) else str(value).split(",")
    cleaned = tuple(dict.fromkeys(str(item).strip() for item in items if str(item).strip()))
    if len(cleaned) > 64 or not all(ACCOUNT_RE.fullmatch(item) for item in cleaned):
        raise LiveConfigError("Account IDs must be 2-30 letters, digits or underscores each.")
    return cleaned


def looks_like_pin(value: str | None) -> bool:
    return bool(value) and bool(PIN_RE.fullmatch(str(value).strip()))


def check_pin(value: str | None) -> str:
    """A blank pin is valid: it defers to the account's private .approved file."""
    text = (value or "").strip()
    if text and not looks_like_pin(text):
        raise LiveConfigError("A model pin must be exactly 64 lowercase hex characters.")
    return text


def pin_path(home: str | Path, account: str) -> Path:
    """The exact private file the worker reads at arm time for one verified account."""
    digest = hashlib.sha256(("meridian-m5:" + account).encode()).hexdigest()
    return Path(home) / f"{digest}.approved"
