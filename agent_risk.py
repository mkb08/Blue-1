"""Transient account attestation, sizing arithmetic and per-mark NOTOUCH diagnostics. No orders."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from agent_evidence import Evidence, Position
from deriv_oauth_and_ws import DerivSession, Proposal
from survival_model import first_passage
from window_clock_and_matrix import ResearchPlan, Tick, kinematics, quantity, uninterrupted


class AgentPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    kelly_multiplier: float = Field(default=0.25, gt=0, le=1)
    max_cash_fraction: float = Field(default=0.01, gt=0, le=0.1)
    max_open_fraction: float = Field(default=0.03, gt=0, le=0.25)
    sigma_stress: float = Field(default=1.5, ge=1, le=5)
    # Select from the frozen plan, not retrospectively from profitable exits.
    resale_pair: tuple[float, float] | None = None

    def thresholds(self, plan):
        tp, near = self.resale_pair or (plan.take_profits[0], plan.proximity_fractions[0])
        if tp not in plan.take_profits or near not in plan.proximity_fractions:
            raise ValueError("Resale pair is outside the frozen research plan")
        return tp, near

    # Costs still ahead *at the mark*. Do not charge the sunk purchase on one side only.
    sale_cost: Decimal = Field(default=Decimal(0), ge=0, max_digits=16, decimal_places=8)
    hold_cost: Decimal = Field(default=Decimal(0), ge=0, max_digits=16, decimal_places=8)


@dataclass(frozen=True, slots=True)
class AccountCheck:
    reason: str
    ping_ms: float | None = None
    quote_age_s: float | None = None
    cash: Decimal | None = field(default=None, repr=False)
    exposure: Decimal | None = field(default=None, repr=False)
    cap: Decimal | None = None
    capital_fault: str | None = None


def inspect_account(
    x: Evidence, session: DerivSession | None, proposal: Proposal | None
) -> AccountCheck:
    """Call synchronously on the session owner's event loop after loading the sealed slice.

    The projection contains no token, ID, wire, request/response or reusable capability.
    A second account quote must match the subject's actual terms; a public proposal alone
    can never satisfy this check. This is a snapshot, not a reusable execution lease.
    """
    if not session or not session.active_id:
        return AccountCheck("no_session")
    feed = session.feeds.get(session.active_id)
    mono = time.monotonic()
    now = time.time()
    if not feed or feed.status != "live" or not feed.wire or feed.wire.closed.is_set():
        return AccountCheck("mirror_not_reconciled")
    if not session.identity.selectable(feed.account.id) or feed.account.id != session.active_id:
        return AccountCheck("identity_unverified")
    if session.orders_uncertain:
        return AccountCheck("uncertain_acknowledgement")
    if session.identity.expires is not None and mono >= session.identity.expires:
        return AccountCheck("credential_expired")
    ping = feed.ping_ms
    if (
        ping is None
        or not 0 <= ping < min(session.cfg.max_ping_ms, 100.0)
        or not 0 <= mono - feed.last_ping <= 35
    ):
        return AccountCheck(
            "latency_gate", ping if ping is not None and math.isfinite(ping) else None
        )
    if not proposal or not session.owns_current_quote(proposal):
        return AccountCheck("proposal_not_bound", ping)
    age = mono - proposal.received
    ttl = min(x.plan.quote_ttl_s, session.cfg.quote_ttl_s)
    if not 0 <= now - x.epoch < 1:
        return AccountCheck("slice_not_current", ping, age)
    if (
        not 0 <= age <= ttl
        or type(proposal.spot_time) is not int
        or not 0 <= now - proposal.spot_time <= ttl
    ):
        return AccountCheck("proposal_stale", ping, age)
    c = x.subject
    s = proposal.spec
    if c is None or not c.price or x.frame.spot is None:
        return AccountCheck("no_comparable_price", ping, age)
    terms = (
        s.symbol == x.symbol
        and quantity(s.barrier) == c.offset
        and feed.account.currency == c.price.currency == x.plan.currency
        and proposal.spot is not None
        and proposal.spot == c.price.spot == quantity(x.frame.spot)
        and s.stake == c.price.stake == x.plan.stake
        and proposal.ask == c.price.ask
        and proposal.payout == c.price.payout
        and (
            proposal.date_start is None
            or (type(proposal.date_start) is int and proposal.date_start <= now)
        )
        and (
            proposal.date_expiry is None
            or (type(proposal.date_expiry) is int and proposal.date_expiry > now)
        )
        and (
            c.kind != "seconds"
            or proposal.date_expiry is None
            or proposal.date_expiry == x.epoch + c.length
        )
    )
    timing = (
        s.date_expiry == x.clock.start + 300
        if c.tenor == "aligned"
        else s.date_expiry is None and f"{s.duration}{s.unit}" == c.tenor
    )
    if (
        not terms
        or not timing
        or not 0 <= now - c.price.at <= ttl
        or not 0 <= now - c.price.spot_time <= ttl
    ):
        return AccountCheck("reprice_required", ping, age)
    if (
        "trade" not in feed.account.scopes
        or session.cfg.execution_mode == "off"
        or (not feed.account.demo and session.cfg.execution_mode != "real")
    ):
        return AccountCheck("read_only_permission", ping, age)

    def unknown(reason):
        return AccountCheck("bound_and_fresh", ping, age, capital_fault=reason)

    try:
        cash = quantity(feed.account.balance)
        exposure = Decimal(0)
        # A buy transaction can reach the mirror ahead of its POC update. Do
        # not briefly treat its unknown open stake as zero during that race.
        buys = {t.get("contract_id") for t in feed.activity.values() if t.get("action") == "buy"}
        sells = {t.get("contract_id") for t in feed.activity.values() if t.get("action") == "sell"}
        if None in buys or buys - sells - feed.positions.keys():
            return unknown("exposure_unreconciled")
        for pos in feed.positions.values():
            if pos.get("currency") != feed.account.currency or quantity(pos.get("buy_price")) < 0:
                return unknown("exposure_unknown")
            exposure += quantity(pos["buy_price"])
    except ValueError:
        return unknown("capital_unknown")
    if cash <= 0:
        return unknown("no_available_cash")
    return AccountCheck(
        "bound_and_fresh", ping, age, cash, exposure, min(session.cfg.max_stake, x.plan.stake)
    )


def kelly_cap(ask, payout, cost, lower, p: AgentPolicy, account: AccountCheck):
    # f is the fraction of cash *at risk*, including incremental costs. Never
    # present a scaled price as a resized executable proposal.
    loss = ask + cost
    b = (payout - loss) / loss
    if b <= 0:
        return 0.0, Decimal(0)
    f = max(0.0, float((Decimal(str(lower)) * (1 + b) - 1) / b))
    fraction = min(p.max_cash_fraction, p.kelly_multiplier * f)
    if account.reason != "bound_and_fresh" or account.capital_fault:
        return fraction, Decimal(0)
    capacity = min(
        account.cash * Decimal(str(fraction)),
        account.cash * Decimal(str(p.max_open_fraction)) - account.exposure,
        account.cash,
    )
    return fraction, max(Decimal(0), min(account.cap, capacity - cost))


def guardian(
    mark: Position | None,
    ticks: tuple[Tick, ...],
    gaps,
    asof,
    plan: ResearchPlan,
    policy: AgentPolicy,
):
    """One event, no I/O. A resale-review opinion is neither a fill nor a sell instruction."""
    if mark is None:
        return "no_confirmed_mark", {}
    if mark.status != "open":
        return "not_open", {"position_status": mark.status}
    if mark.currency != plan.currency:
        return "currency_mismatch", {}
    if (
        mark.interrupted
        or not mark.sellable
        or mark.epoch is None
        or mark.bid is None
        or mark.bid < 0
        or not 0 <= mark.at - mark.epoch <= plan.quote_ttl_s
        or not 0 <= asof - mark.at <= plan.quote_ttl_s
        or not 0 <= asof - mark.epoch <= plan.quote_ttl_s
    ):
        return "no_fresh_sellable_bid", {}
    if (
        None in (mark.spot, mark.entry, mark.barrier, mark.buy, mark.payout)
        or mark.entry == mark.barrier
        or min(mark.buy, mark.payout, mark.spot, mark.entry, mark.barrier) <= 0
    ):
        return "unknown_position_terms", {}
    direction = 1 if mark.barrier > mark.entry else -1
    clearance = direction * (mark.barrier - mark.spot)
    if clearance <= 0:
        return "breach_requires_reconciliation", {"clearance": str(clearance)}
    if any(
        type(t) is not int or t < 0
        for t in (mark.expiry, mark.tick_count, mark.tick_passed)
        if t is not None
    ):
        return "unknown_position_terms", {}
    if mark.expiry is not None and mark.expiry <= asof:
        return "expiry_requires_reconciliation", {}
    # Freeze the information set at bid receipt, not at a later analysis instant.
    start = mark.epoch - 30
    known = [t for t in ticks if start <= t.epoch <= mark.epoch and t.at <= mark.at]
    if not uninterrupted(known, start, mark.epoch, plan.max_gap_s) or any(
        a <= mark.epoch and b >= start for a, b in gaps
    ):
        return "insufficient_mark_path", {}
    sigma, vel, rate = kinematics(known)
    h = (
        (mark.tick_count - mark.tick_passed) / rate
        if mark.tick_count
        and mark.tick_passed is not None
        and 0 <= mark.tick_passed < mark.tick_count
        and rate
        else (mark.expiry - mark.at if mark.expiry and not mark.tick_count else None)
    )
    if sigma is None or h is None or h <= 0:
        return "uncertain_remaining_horizon", {}
    prob = first_passage(float(clearance), direction * vel, sigma, h) * math.exp(
        -plan.jump_rate * h
    )
    hold = mark.payout * Decimal(str(prob)) - policy.hold_cost
    sale = mark.bid - policy.sale_cost
    proximity = clearance / abs(mark.barrier - mark.entry)
    gain = (sale - mark.buy) / mark.buy
    tp, near = policy.thresholds(plan)
    trigger = (
        "profit"
        if gain >= Decimal(str(tp))
        else "proximity"
        if proximity <= Decimal(str(near))
        else "none"
    )
    facts = {
        "observed_bid": str(mark.bid),
        "net_bid": str(sale),
        "hold_only_value": str(hold),
        "hold_only_p": prob,
        "seconds_estimate": h,
        "break_even_hold_probability": float((sale + policy.hold_cost) / mark.payout),
        "triggered_pairs": sum(
            gain >= Decimal(str(target)) or proximity <= Decimal(str(limit))
            for target in plan.take_profits
            for limit in plan.proximity_fractions
        ),
        "clearance": str(clearance),
        "distance_fraction": float(proximity),
        "net_return_if_filled": float(gain),
        "trigger": trigger,
        "take_profit_threshold": tp,
        "proximity_threshold": near,
    }
    return (
        "review_early_sale" if trigger != "none" and sale > hold else "continue_observation"
    ), facts
