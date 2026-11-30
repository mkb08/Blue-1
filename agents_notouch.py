"""Twenty advisory NOTOUCH specialists. Local tools are synchronous and capability-free.

`python -m agents_notouch roster` or `python -m agents_notouch inspect --help`.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import math
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from statistics import fmean
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_evidence import Evidence, consistent_read, load_evidence, mark_path, position_at
from agent_risk import AccountCheck, AgentPolicy, guardian, inspect_account, kelly_cap
from agent_validation import challenge, sandbox
from research_store import ResearchStore, digest, pack
from survival_model import first_passage, predictive_credibility
from window_clock_and_matrix import quantity, signed

BINDING_ROLES = frozenset({1, 3, 5, 12, 13, 14, 15, 19})

Status = Literal["observe", "support", "oppose", "abstain", "veto"]
Scalar = str | int | float | bool | None


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)


class Fact(Frozen):
    key: str
    value: Scalar


class Finding(Frozen):
    status: Status
    reason: str
    summary: str
    p_survive: float | None = Field(default=None, ge=0, le=1)
    facts: tuple[Fact, ...] = ()

    def metrics(self):
        return {f.key: f.value for f in self.facts}


class Opinion(Finding):
    agent: int = Field(ge=1, le=20)
    name: str
    family: str


class Panel(Frozen):
    protocol: Literal["notouch-agents/1"] = "notouch-agents/1"
    contract_type: Literal["NOTOUCH"] = "NOTOUCH"
    symbol: str
    epoch: int
    window: int
    phase: str
    frame_id: int | None
    signal_id: int | None
    tenor: str | None
    offset: str | None
    quote_row: int | None
    model_version: int
    model_hash: str
    plan_hash: str
    policy_hash: str
    lesson_ids: tuple[int, ...]
    opinions: tuple[Opinion, ...] = Field(min_length=20, max_length=20)

    @property
    def fingerprint(self):
        return digest(self.model_dump_json())

    def forecast_bodies(self):
        if self.signal_id is None:
            return ()
        return tuple(
            {
                "symbol": self.symbol,
                "epoch": self.epoch,
                "tenor": self.tenor,
                "offset": self.offset,
                "agent": o.agent,
                "p": o.p_survive,
            }
            for o in self.opinions
            if o.p_survive is not None
        )


@dataclass(frozen=True)
class Brief:
    x: Evidence
    account: AccountCheck
    policy: AgentPolicy
    previous: tuple[Opinion, ...] = ()


@dataclass(frozen=True)
class Specialist:
    number: int
    name: str
    family: str
    mandate: str
    tool: Callable[[Brief], Finding]
    predictive: bool = False


_roles = []


def role(number, name, family, mandate, *, predictive=False):
    def register(tool):
        if number != len(_roles) + 1:
            raise ValueError("Role order must be stable")
        _roles.append(Specialist(number, name, family, mandate, tool, predictive))
        return tool

    return register


def say(status, reason, summary, *, p=None, **facts):
    return Finding(
        status=status,
        reason=reason,
        summary=summary,
        p_survive=p,
        facts=tuple(
            Fact(key=k, value=str(v) if isinstance(v, Decimal) else v) for k, v in facts.items()
        ),
    )


def unavailable(reason="no_eligible_cell"):
    return say("abstain", reason, "No sufficiently observed, admissible cell for this tool.")


def usable(x):
    return (
        x.subject is not None
        and x.subject.eligible
        and x.frame.quality == "ok"
        and x.horizon is not None
    )


@role(
    1,
    "M5 chronometrist",
    "clock",
    "Enforce the exchange-aligned opening observation period and final expiry guard. Do not propose an entry during either.",
)
def chronometrist(b):
    x = b.x
    g = x.clock
    status = (
        "observe"
        if not g.candidate
        else "veto"
        if not g.entry_gate or not x.frame.recon_complete
        else "support"
    )
    return say(
        status,
        "observation_only"
        if not g.candidate
        else "expiry_guard"
        if not g.entry_gate
        else "opening_incomplete"
        if not x.frame.recon_complete
        else "entry_band_open",
        "Clock boundaries control eligibility, not the probability of survival.",
        elapsed=g.elapsed,
        remaining=g.remaining,
        band=g.phase,
        opening_complete=x.frame.recon_complete,
    )


@role(
    2,
    "Opening trap mapper",
    "structure",
    "Compare the frozen opening range and observed reversals to the candidate barrier; distinguish a sweep from mere proximity.",
)
def opening_traps(b):
    x = b.x
    f = x.frame
    if f.opening_high is None:
        return unavailable("no_opening_ticks")
    facts = {
        "high": f.opening_high,
        "low": f.opening_low,
        "high_epoch": f.opening_high_epoch,
        "low_epoch": f.opening_low_epoch,
        "opening_ticks": f.opening_ticks,
        "upper_reversal": f.recon_high_reversal or f.swept_high,
        "lower_reversal": f.recon_low_reversal or f.swept_low,
    }
    if not f.recon_complete or x.subject is None:
        return say(
            "observe",
            "mapping_open",
            "The opening map is provisional until 120 seconds are observed.",
            **facts,
        )
    c = x.subject
    upper = c.side > 0
    extreme = quantity(f.path_high if upper else f.path_low)
    barrier = quantity(f.spot) + c.offset
    buffer = c.side * (barrier - extreme)
    matched = facts["upper_reversal" if upper else "lower_reversal"] and buffer > 0
    return say(
        "support" if matched else "observe",
        "behind_reversed_extreme" if matched else "no_confirmed_trap",
        "Compare the hypothetical barrier with the extreme already printed on that side.",
        barrier_reference=barrier,
        beyond_extreme=buffer,
        **facts,
    )


@role(
    3,
    "NOTOUCH universe scanner",
    "market",
    "Scan the observed NOTOUCH catalogue, identify eligible symbols and report the strongest comparable conservative quote.",
)
def scanner(b):
    x = b.x
    peers = x.peers
    present = next((r for r in peers if r.symbol == x.symbol), None)
    ranked = sorted(
        (r for r in peers if r.open and r.quality == "ok" and r.best_lower_ev is not None),
        key=lambda r: (-r.best_lower_ev, r.symbol),
    )
    valid = bool(
        present
        and present.open
        and x.market
        and (
            not x.clock.candidate
            or (
                x.subject
                and x.subject.veto not in ("unsupported_contract", "market_closed")
                and any(
                    o.admits(x.subject.offset, x.subject.tenor, x.clock.elapsed)
                    for o in x.market.offers
                )
            )
        )
    )
    return say(
        "support" if valid else "veto",
        "notouch_available" if valid else "unavailable_market",
        "Coverage is limited to received discovery and quotes; unobserved markets are not ranked.",
        discovered=len(peers),
        open_markets=sum(r.open for r in peers),
        rankable=len(ranked),
        leader=ranked[0].symbol if ranked else None,
        symbol_rank=next((i for i, r in enumerate(ranked, 1) if r.symbol == x.symbol), None),
    )


@role(
    4,
    "First-passage mathematician",
    "dynamics",
    "Compute a one-sided Wiener NOTOUCH survival benchmark with drift toward the selected barrier. Explain the discrete-tick and jump limitations.",
    predictive=True,
)
def fpt_mathematician(b):
    x = b.x
    c = x.subject
    f = x.frame
    if not usable(x):
        return unavailable()
    d = float(abs(c.offset))
    drift = c.side * f.velocity
    raw = first_passage(d, drift, f.sigma, x.horizon)
    stress = raw * math.exp(-x.plan.jump_rate * x.horizon)
    return say(
        "observe",
        "one_sided_fpt",
        "Continuous-path benchmark, not a broker or empirical probability.",
        p=stress,
        drift_toward=drift,
        sigma=f.sigma,
        horizon_seconds=x.horizon,
        tick_clock_estimate=c.kind == "ticks",
        no_jump_survival=raw,
        distance=d,
    )


@role(
    5,
    "Barrier and payout optimizer",
    "pricing",
    "Compare allowed signed offsets and tenors by conservative net EV at received total-payout quotes, never by payout alone.",
)
def optimizer(b):
    x = b.x
    c = x.subject
    best = x.best
    if not c:
        return unavailable("no_matrix_slice")
    priced = [v for v in x.cells if v.price and v.eligible]
    facts = {
        "base_cells": len(x.cells),
        "priced_eligible": len(priced),
        "unquoted": sum(v.pricing == "unquoted_shadow" for v in x.cells),
        "policies_per_cell": len(x.plan.policies),
    }
    if not c.price:
        return say(
            "abstain",
            c.pricing,
            "A path hypothesis without matching terms has no observed return.",
            **facts,
        )
    facts.update(
        ask=c.price.ask,
        currency=c.price.currency,
        pricing_origin=c.price.origin,
        quote_age_s=x.epoch - c.price.at,
        spot_age_s=x.epoch - c.price.spot_time,
        total_payout=c.price.payout,
        break_even=float((c.price.ask + x.plan.cost) / c.price.payout),
        opening_break_even=c.opening_breakeven,
        expected_value=c.ev,
        lower_ev=c.lower_ev,
        leading_offset=signed(best.offset),
        leading_tenor=best.tenor,
    )
    if c.veto or c.lower_ev is None or c.lower_ev <= 0:
        return say(
            "veto",
            c.veto or "no_positive_bound",
            "The quote does not clear the conservative research gates.",
            **facts,
        )
    return say(
        "support" if c.id == best.id else "oppose",
        "leading_quote" if c.id == best.id else "better_quoted_alternative",
        "Ranked at this second only; no historical quote can be purchased.",
        **facts,
    )


@role(
    6,
    "Kinetic exhaustion analyst",
    "kinetics",
    "Test whether current directional velocity is decelerating before the barrier. Treat stopping distance as a scenario, not a physical limit.",
)
def exhaustion(b):
    x = b.x
    c = x.subject
    f = x.frame
    if not usable(x) or f.acceleration is None:
        return unavailable("kinematics_unavailable")
    v = c.side * f.velocity
    a = c.side * f.acceleration
    t = min(x.horizon, -v / a) if v > 0 and a < 0 else x.horizon
    reach = max(0.0, v * t + 0.5 * a * t * t)
    fits = v > 0 and a < 0 and reach < float(abs(c.offset))
    return say(
        "support" if fits else "observe",
        "decelerating_short" if fits else "no_stopping_evidence",
        "Projected excursion assumes unchanged acceleration; an adverse jump can exceed it.",
        velocity_toward=v,
        acceleration_toward=a,
        evaluated_seconds=t,
        projected_excursion=reach,
        sweep_exhaustion="sweep_exhaustion" in c.tags,
    )


@role(
    7,
    "Directional drift analyst",
    "dynamics",
    "Check recent and opening-to-now drift on the barrier axis. Forecast using a shrinkage drift, not a claimed directional certainty.",
    predictive=True,
)
def drift(b):
    x = b.x
    f = x.frame
    c = x.subject
    if not usable(x) or f.opening_last is None:
        return unavailable()
    opening = [t for t in x.ticks if t.epoch < x.clock.start + 120 and t.at < x.clock.start + 120]
    if not opening or x.ticks[-1].epoch < x.clock.start + 120:
        return unavailable("no_post_opening_print")
    post = x.ticks[-1].epoch - opening[-1].epoch
    displacement = float(quantity(f.spot) - quantity(f.opening_last))
    long = displacement / post
    # Opposing slopes are not confirmation. Use the smaller signed slope, or zero.
    slope = math.copysign(min(abs(long), abs(f.velocity)), long) if long * f.velocity > 0 else 0.0
    m = c.side * slope
    prob = first_passage(float(abs(c.offset)), m, f.sigma, x.horizon) * math.exp(
        -x.plan.jump_rate * x.horizon
    )
    return say(
        "support" if m < 0 else "oppose" if m > 0 else "observe",
        "drift_away" if m < 0 else "drift_towards" if m > 0 else "mixed_drift",
        "Both time scales must agree before attributing directional drift.",
        p=prob,
        recent_drift=f.velocity,
        post_opening_drift=long,
        confirmed_toward=m,
    )


@role(
    8,
    "Liquidity magnet mapper",
    "structure",
    "Map observed high-occupancy prices and unbroken extremes, without claiming hidden liquidity or access to an order book.",
)
def magnets(b):
    x = b.x
    f = x.frame
    c = x.subject
    if not f.opening_ticks or f.most_visited_opening_price is None:
        return unavailable("no_opening_map")
    mode = quantity(f.most_visited_opening_price)
    facts = {"mode_price": str(mode), "opening_high": f.opening_high, "opening_low": f.opening_low}
    if not c or not f.recon_complete:
        return say(
            "observe",
            "opening_occupancy",
            "Counting prints; this is not order-book depth.",
            **facts,
        )
    spot = quantity(f.spot)
    extreme = quantity(f.opening_high if c.side > 0 else f.opening_low)
    distance = abs(c.offset)
    unbroken = quantity(f.path_high) <= extreme if c.side > 0 else quantity(f.path_low) >= extreme
    # Would revisiting a known level from this side traverse the proposed barrier?
    through_mode = c.side * (mode - spot) >= distance
    through_extreme = unbroken and c.side * (extreme - spot) >= distance
    return say(
        "oppose" if through_mode or through_extreme else "observe",
        "level_beyond_barrier" if through_mode or through_extreme else "levels_mapped",
        "A revisit is a stress path, not a prediction of a revisit.",
        mode_traverses=through_mode,
        unbroken_extreme_traverses=through_extreme,
        **facts,
    )


@role(
    9,
    "Theta timing specialist",
    "timing",
    "Separate aligned time decay from rolling or tick expiry. Compare one second less exposure at fixed dynamics and the opening price reference.",
)
def theta(b):
    x = b.x
    c = x.subject
    f = x.frame
    if not usable(x):
        return unavailable()
    h = x.horizon
    m = c.side * f.velocity
    d = float(abs(c.offset))

    def survival(t):
        return first_passage(d, m, f.sigma, t) * math.exp(-x.plan.jump_rate * t)

    short = max(0, h - 1) if c.tenor == "aligned" else h
    gain = survival(short) - survival(h)
    be = float((c.price.ask + x.plan.cost) / c.price.payout) if c.price else None
    return say(
        "support" if "theta_compression" in c.tags else "observe",
        "aligned_decay" if c.tenor == "aligned" else "new_entry_resets_tenor",
        "Waiting shortens only an aligned contract; the next ask and barrier reference are unknown.",
        horizon_seconds=h,
        one_second_survival_change=gain,
        break_even_change=be - c.opening_breakeven
        if be is not None and c.opening_breakeven is not None
        else None,
        compressed=f.regime == "compressed",
    )


@role(
    10,
    "Volatility regime specialist",
    "dynamics",
    "Contrast recent and opening realised variance, Hurst and arrival rate. Use the window-frozen online hazard forecast.",
    predictive=True,
)
def regimes(b):
    x = b.x
    f = x.frame
    c = x.subject
    if not usable(x) or c.hazard is None:
        return unavailable("no_volatility_frame")
    return say(
        "observe",
        "frozen_hazard",
        "The finite-sample tick-time Hurst estimate can be unidentified; it is not a regime guarantee.",
        p=c.hazard,
        regime=f.regime,
        volatility_ratio=f.vol_ratio,
        sigma_open=f.sigma_open,
        sigma_recent=f.sigma,
        hurst=f.hurst,
        arrivals_per_second=f.tick_rate,
        model_version=x.model_id,
    )


@role(
    11,
    "Historical pattern miner",
    "historical",
    "Retrieve comparable prior episodes by regime, opening-to-recent volatility and Hurst. Distinguish child evidence from a prior.",
    predictive=True,
)
def historical_miner(b):
    x = b.x
    c = x.subject
    f = x.frame
    if not usable(x):
        return unavailable()

    def distance(r):
        def apart(a, z):
            return abs(a - z) if a is not None and z is not None else float(a != z)

        def log_ratio(v):
            return math.log(max(v, 1e-6)) if v is not None else None

        return (
            apart(r.hurst, f.hurst)
            + min(4.0, apart(log_ratio(r.ratio), log_ratio(f.vol_ratio)))
            + len(set(r.tags) ^ set(c.tags))
        )

    peers = sorted(
        (r for r in x.history if r.regime == f.regime), key=lambda r: (distance(r), -r.w)
    )[: max(8, x.plan.min_windows)]
    facts = {
        "retrieved": len(peers),
        "nearest_window": peers[0].w if peers else None,
        "nearest_survived": peers[0].survived if peers else None,
        "mean_mae": fmean(r.mae for r in peers) if peers else None,
        "window_equivalent_mass": c.evidence_mass,
        "shrunk_mean": c.empirical,
    }
    if c.evidence_mass < x.plan.min_windows or len(peers) < x.plan.min_windows:
        return say(
            "abstain",
            "sparse_history",
            "The pooled prior is not enough independent experience for a historical vote.",
            **facts,
        )
    return say(
        "observe",
        "historical_posterior",
        "Frozen hierarchical posterior; the nearest earlier windows are explanatory examples.",
        p=c.empirical,
        **facts,
    )


@role(
    12,
    "Cross-asset shock sentinel",
    "systemic",
    "Flag simultaneous expansions among observed peer assets; never infer independence or absence of shocks from an empty feed.",
)
def shock_sentinel(b):
    x = b.x
    peers = [
        r
        for r in x.peers
        if r.symbol != x.symbol and r.open and r.quality == "ok" and r.vol_ratio is not None
    ]
    hot = sorted((r for r in peers if r.vol_ratio >= 2.5), key=lambda p: (-p.vol_ratio, p.symbol))
    hit = x.frame.cross_shock or bool(hot)
    return say(
        "veto" if hit else "support" if peers else "abstain",
        "peer_shock" if hit else "peers_quiet" if peers else "no_measured_peers",
        "Simultaneity is a stress flag, not evidence that one asset causes another to move.",
        measured_peers=len(peers),
        shocked=len(hot),
        strongest=hot[0].symbol if hot else None,
        peak_ratio=max((p.vol_ratio for p in peers), default=None),
    )


@role(
    13,
    "Adversarial barrier breaker",
    "stress",
    "Challenge the proposed side using the largest observed adverse tick, faster adverse drift and expanded volatility; do not recast stress as a forecast.",
)
def barrier_breaker(b):
    x = b.x
    c = x.subject
    f = x.frame
    if not usable(x):
        return unavailable()
    recent = [t for t in x.ticks if t.epoch >= x.epoch - 30]
    jump = max(
        (c.side * float(v.price - u.price) for u, v in itertools.pairwise(recent)), default=0.0
    )
    jump = max(0.0, jump)
    d = max(0, float(abs(c.offset)) - jump)
    vol = max(f.sigma, f.sigma_open or 0) * b.policy.sigma_stress
    drift = max(0, c.side * f.velocity) + vol / math.sqrt(30)
    stress = first_passage(d, drift, vol, x.horizon) * math.exp(-x.plan.jump_rate * x.horizon)
    ev = float(c.price.payout) * stress - float(c.price.ask + x.plan.cost) if c.price else None
    fails = d <= 0 or (ev is not None and ev <= 0)
    return say(
        "veto" if fails else "support" if ev is not None else "abstain",
        "stress_breach"
        if d <= 0
        else "stress_ev_nonpositive"
        if fails
        else "stress_unpriced"
        if ev is None
        else "stress_cleared",
        "Repeat the largest adverse tick immediately, then stress drift and volatility. This is a scenario.",
        adverse_tick=jump,
        remaining_distance=d,
        stressed_sigma=vol,
        stressed_survival=stress,
        stressed_ev=ev,
    )


@role(
    14,
    "Last-500-window sandbox verifier",
    "historical",
    "Validate exactly this second, offset, tenor and regime against previously mature path replays in the last 500 observed M5 windows.",
    predictive=True,
)
def sandbox_verifier(b):
    x = b.x
    c = x.subject
    if not usable(x):
        return unavailable()
    stats = sandbox(x.history, x.frame.regime, c.price.origin if c.price else None, c.tags)
    stats.update(inspected=x.inspected_windows, complete_paths=len(x.history), limit=500)
    if stats["effective_windows"] < x.plan.min_windows:
        return say(
            "abstain",
            "sandbox_underpowered",
            "Incomplete, unmatched or overlapping evidence is not counted as independent validation.",
            **stats,
        )
    ev = (
        stats["lower"] * float(c.price.payout) - float(c.price.ask + x.plan.cost)
        if c.price
        else None
    )
    return say(
        "oppose" if ev is not None and ev <= 0 else "support" if ev is not None else "observe",
        "sandbox_nonpositive"
        if ev is not None and ev <= 0
        else "sandbox_priced"
        if ev is not None
        else "sandbox_path_only",
        "Cached equality-touch replays; lower-bound EV uses the current terms, not fictional past fills.",
        p=stats["survival"],
        sandbox_lower_ev=ev,
        **stats,
    )


@role(
    15,
    "EV and fractional Kelly steward",
    "capital",
    "Compute net value and capped fractional Kelly on a conservative probability. Refuse sizing without verified capital, quote and exposure.",
)
def capital(b):
    x = b.x
    c = x.subject
    if not c or not c.price or c.lower is None or c.veto:
        return say(
            "veto",
            c.veto if c and c.veto else "missing_conservative_terms",
            "No risk allocation without admissible priced evidence.",
            advisory_stake="0",
        )
    price = c.price
    ev = Decimal(str(c.lower)) * price.payout - price.ask - x.plan.cost
    frac, cap = kelly_cap(price.ask, price.payout, x.plan.cost, c.lower, b.policy, b.account)
    fits = ev > 0 and price.ask <= cap
    reason = (
        "capped_quote_fits"
        if fits
        else b.account.reason
        if b.account.reason != "bound_and_fresh"
        else b.account.capital_fault or "kelly_budget_too_small"
    )
    return say(
        "support" if fits else "veto",
        reason,
        "The quote either fits the capped budget or gets zero; a smaller stake would need a different quote.",
        lower_ev=ev,
        risk_fraction=frac,
        advisory_stake=str(price.ask) if fits else "0",
    )


@role(
    16,
    "Open-contract guardian",
    "resale",
    "Independently assess one confirmed open NOTOUCH mark. Compare a fresh sellable bid with hold-only continuation; never infer a resale price from spot.",
)
def position_guardian(b):
    x = b.x
    reason, facts = guardian(x.position, x.mark_ticks, x.mark_gaps, x.epoch, x.plan, b.policy)
    return say(
        "observe" if reason in ("review_early_sale", "continue_observation") else "abstain",
        reason,
        "Position surveillance only. A review flag is not a sell, and a hold-only benchmark excludes future resale optionality.",
        **facts,
    )


@role(
    17,
    "Forensic autopsy analyst",
    "lessons",
    "Relay published prior-window and contract lessons, separating actual profit, conditional results, missed priced gains and unresolved paths.",
)
def forensic(b):
    lessons = b.x.lessons
    if not lessons:
        return say(
            "abstain", "no_published_autopsy", "No prior autopsy was committed for this opening."
        )
    facts = {}
    for l in lessons:
        prefix = "trade" if l.kind == "contract" else "window"
        facts[prefix + "_lesson"] = l.id
        facts[prefix + "_origin"] = l.window
        facts.update({prefix + "_" + k: v for k, v in l.facts})
    return say(
        "observe",
        "prior_lessons",
        "Hindsight belongs to the originating lesson, not to the current decision path.",
        **facts,
    )


@role(
    18,
    "Strategy evolution researcher",
    "challenger",
    "Evaluate bounded stricter entry-rule mutations on purged training and later held-out quoted cohorts. Never promote a mutation or weaken a veto.",
)
def evolution(b):
    x = b.x
    c = x.subject
    if not c or not c.price:
        return unavailable("no_matched_pricing_origin")
    reason, facts = challenge(x.history, c.price.origin, x.plan.min_windows, x.plan.max_horizon)
    return say(
        "abstain"
        if reason in ("too_few_priced_windows", "insufficient_purged_fold")
        else "observe",
        reason,
        "Offline challenger comparison; the frozen model and active risk rules are unchanged.",
        **facts,
    )


@role(
    19,
    "OAuth, sync and latency auditor",
    "operations",
    "Require an authenticated reconciled account, unconsumed same-generation proposal, matching terms and fresh spot, with measured RTT strictly below 100 ms.",
)
def latency_auditor(b):
    a = b.account
    return say(
        "support" if a.reason == "bound_and_fresh" else "veto",
        a.reason,
        "No token, account identifier or executable proposal is exposed to an agent.",
        ping_ms=a.ping_ms,
        proposal_age_s=a.quote_age_s,
    )


@role(
    20,
    "Consensus arbiter",
    "handoff",
    "Summarise distinct evidence families with frozen Hedge weights and binding vetoes. Return a review disposition, not an order or a debate outcome.",
)
def arbiter(b):
    x = b.x
    ops = b.previous
    if tuple(s.agent for s in ops) != tuple(range(1, 20)):
        return say(
            "abstain",
            "incomplete_panel",
            "Review needs all nineteen source opinions in roster order.",
            received_roles=len(ops),
            eligible_for_debate=False,
        )
    blocked = [
        s for s in ops if s.status == "veto" or (s.agent in BINDING_ROLES and s.status != "support")
    ]
    families = defaultdict(list)
    for s in ops:
        if s.p_survive is not None:
            families[s.family].append(s)
    means = []
    shares = {}
    for members in families.values():
        weights = predictive_credibility(dict(x.hedge), [s.agent for s in members])
        means.append(sum(s.p_survive * weights[s.agent] for s in members))
        shares.update({f"weight_agent_{i}": w / len(families) for i, w in weights.items()})
    avg = fmean(means) if means else None
    c = x.subject
    positive = bool(
        c
        and c.price
        and avg is not None
        and avg * float(c.price.payout) > float(c.price.ask + x.plan.cost)
    )
    ready = not blocked and len(means) >= 2 and positive
    return say(
        "support" if ready else "veto" if blocked else "abstain",
        "review_only" if ready else "binding_gates" if blocked else "insufficient_agreement",
        "One equal share per evidence family; within-family probabilities use frozen credibility. No majority overrides a gate.",
        family_mean_p=avg,
        families=len(means),
        family_spread=max(means) - min(means) if means else None,
        blocking_roles=",".join(str(s.agent) for s in blocked),
        dissenting_roles=",".join(str(s.agent) for s in ops if s.status == "oppose"),
        eligible_for_debate=ready,
        **shares,
    )


ROSTER = tuple(_roles)


def evaluate(
    x: Evidence, *, policy: AgentPolicy | None = None, session=None, proposal=None
) -> Panel:
    """Local panel; optional Phase 1 objects are projected once and never passed to a specialist."""
    return _panel(x, policy or AgentPolicy(), inspect_account(x, session, proposal))


async def evaluate_async(
    x: Evidence, *, policy: AgentPolicy | None = None, session=None, proposal=None
) -> Panel:
    """Project live state on its own event loop; give only the projection to the CPU worker."""
    check = inspect_account(x, session, proposal)
    return await asyncio.to_thread(_panel, x, policy or AgentPolicy(), check)


def _panel(x: Evidence, policy: AgentPolicy, a: AccountCheck) -> Panel:
    brief = Brief(x, a, policy)
    opinions = []
    for specialist in ROSTER:
        finding = specialist.tool(
            brief if specialist.number != 20 else Brief(x, a, policy, tuple(opinions))
        )
        if finding.p_survive is not None and (
            not specialist.predictive or finding.status in ("veto", "abstain")
        ):
            raise ValueError("Non-predictive role supplied a survival vote")
        opinions.append(
            Opinion(
                agent=specialist.number,
                name=specialist.name,
                family=specialist.family,
                **{k: getattr(finding, k) for k in Finding.model_fields},
            )
        )
    c = x.subject
    return Panel(
        symbol=x.symbol,
        epoch=x.epoch,
        window=x.clock.start,
        phase=x.clock.phase,
        frame_id=x.frame_id,
        signal_id=c.id if c else None,
        tenor=c.tenor if c else None,
        offset=signed(c.offset) if c else None,
        quote_row=c.price.row_id if c and c.price else None,
        model_version=x.model_id,
        model_hash=x.model_hash,
        plan_hash=x.plan_hash,
        policy_hash=digest(policy.model_dump_json()),
        lesson_ids=tuple(l.id for l in x.lessons),
        opinions=tuple(opinions),
    )


def review(
    store,
    symbol,
    epoch,
    *,
    tenor=None,
    offset=None,
    contract_ref=None,
    policy=None,
    session=None,
    proposal=None,
):
    return evaluate(
        load_evidence(store, symbol, epoch, tenor=tenor, offset=offset, contract_ref=contract_ref),
        policy=policy,
        session=session,
        proposal=proposal,
    )


def review_position(store, symbol, ref, at, policy=None):
    """Guardian alone, also during recon and between decision seconds. No entry/LLM queue."""
    with consistent_read(store.db):
        if not math.isfinite(at) or not 0 <= at <= float(store.meta("received", -1)):
            raise ValueError("Position cutoff not observed")
        mark = position_at(store.db, symbol, ref, at)
        ticks, gaps = mark_path(store.db, mark, at)
    reason, facts = guardian(mark, ticks, gaps, at, store.plan, policy or AgentPolicy())
    return say(
        "observe" if reason in ("review_early_sale", "continue_observation") else "abstain",
        reason,
        "Observed NOTOUCH mark; no order is submitted.",
        **facts,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only Phase 3 NOTOUCH agent desk")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("roster")
    scores = sub.add_parser("scorecard")
    scores.add_argument("--db", required=True)
    scores.add_argument("--before", type=int)
    for cmd in ("inspect", "window", "guardian"):
        p = sub.add_parser(cmd)
        p.add_argument("--db", required=True)
        p.add_argument("--symbol", required=True)
        if cmd == "guardian":
            p.add_argument("--contract-ref", required=True)
            p.add_argument("--at", required=True, type=float)
            continue
        p.add_argument("--tenor")
        p.add_argument("--offset")
        p.add_argument("--contract-ref")
        if cmd == "inspect":
            p.add_argument("--epoch", required=True, type=int)
            p.add_argument("--explain-agent", type=int, choices=range(1, 21), metavar="1..20")
        else:
            p.add_argument("--start", required=True, type=int)
    args = parser.parse_args(argv)
    if args.cmd == "roster":
        for r in ROSTER:
            print(
                pack(
                    {
                        "agent": r.number,
                        "name": r.name,
                        "family": r.family,
                        "predictive": r.predictive,
                        "mandate": r.mandate,
                    }
                )
            )
        return
    with ResearchStore(args.db, read_only=True) as store:
        if args.cmd == "scorecard":
            from agent_feedback import scorecard

            print(pack(scorecard(store, args.before)))
            return
        if args.cmd == "guardian":
            print(review_position(store, args.symbol, args.contract_ref, args.at).model_dump_json())
            return
        if args.cmd == "window":
            if args.start % 300 or args.start + 299 > int(store.meta("sealed", -1)):
                raise ValueError("Expected an aligned, fully sealed window")
            epochs = range(args.start + 120, args.start + 300)
        else:
            epochs = (args.epoch,)
        for epoch in epochs:
            panel = review(
                store,
                args.symbol,
                epoch,
                tenor=args.tenor,
                offset=args.offset,
                contract_ref=args.contract_ref,
            )
            if getattr(args, "explain_agent", None):
                from agent_commentary import explain_cli

                note = asyncio.run(explain_cli(panel, args.explain_agent))
                print(pack({"panel": panel.model_dump(), "commentary": note}))
            else:
                print(panel.model_dump_json())


if __name__ == "__main__":
    try:
        main()
    except (ValueError, sqlite3.Error) as exc:
        raise SystemExit(f"Agent analysis unavailable: {exc}") from None
