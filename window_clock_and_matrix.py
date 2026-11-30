"""Causal, exchange-time M5 features and a finite, factorised NOTOUCH research matrix."""

from __future__ import annotations

import itertools
import math
import re
from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from functools import cached_property
from statistics import fmean

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

WINDOW = 300
RECON = 120
TENOR = re.compile(r"([1-9][0-9]{0,5})([smhdt])\Z")
SYMBOL = re.compile(r"[A-Za-z0-9_]{2,30}\Z")


def window_start(epoch: int) -> int:
    return epoch - epoch % WINDOW


def phase(epoch: int) -> str:
    second = epoch % WINDOW
    if second < RECON:
        return "recon"
    if second < 180:
        return "early"
    if second < 240:
        return "mid"
    return "theta" if second < 296 else "guard"


@dataclass(frozen=True, slots=True)
class WindowClock:
    start: int
    elapsed: int
    remaining: int
    phase: str
    candidate: bool
    entry_gate: bool

    @classmethod
    def read(cls, epoch):
        at = math.floor(epoch)
        second = at % WINDOW
        return cls(
            window_start(at),
            second,
            WINDOW - second,
            phase(at),
            second >= RECON,
            RECON <= second < 296,
        )


def quantity(value) -> Decimal:
    try:
        result = Decimal(str(value))
        if (
            result.is_finite()
            and abs(result) < Decimal("1e18")
            and result.as_tuple().exponent >= -18
        ):
            return result
    except (ValueError, InvalidOperation):
        pass
    raise ValueError("Invalid decimal market value")


def signed(value: Decimal) -> str:
    return format(value.normalize(), "+f")


def duration(tenor: str, second: int) -> tuple[str, int]:
    if tenor == "aligned":
        return "seconds", WINDOW - second
    match = TENOR.fullmatch(tenor)
    if not match:
        raise ValueError("Invalid duration")
    n, unit = int(match[1]), match[2]
    return (
        ("ticks", n)
        if unit == "t"
        else ("seconds", n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit])
    )


class ResearchPlan(BaseModel):
    """Versioned at database creation. Changing the experiment requires a different DB."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    pip_steps: tuple[int, ...] = (5, 20, 50)
    tenors: tuple[str, ...] = ("aligned", "1m", "2m", "3m", "30s", "5t")
    # Cartesian product plus HOLD. Both are fractions, not percentage points.
    take_profits: tuple[float, ...] = (0.1, 0.25)
    proximity_fractions: tuple[float, ...] = (0.15, 0.35)
    stake: Decimal = Field(default=Decimal(1), gt=0, max_digits=16, decimal_places=8)
    currency: str = Field(default="USD", pattern=r"^[A-Z0-9]{2,20}$")
    cost: Decimal = Field(default=Decimal(0), ge=0, max_digits=16, decimal_places=8)
    max_gap_s: int = Field(default=8, ge=1, le=60)
    quote_ttl_s: float = Field(default=3, gt=0, le=15)
    tick_timeout_s: int = Field(default=300, ge=10, le=1800)
    jump_rate: float = Field(default=0, ge=0, le=1)
    min_windows: int = Field(default=12, ge=4, le=250)
    prior_strength: float = Field(default=4, ge=1, le=100)
    decay: float = Field(default=0.995, gt=0, le=1)

    @field_validator("tenors", mode="before")
    @classmethod
    def expand_horizons(cls, items):
        if not isinstance(items, (tuple, list)):
            return items  # let Pydantic give a typed field error
        result = []
        for item in items:
            match = re.fullmatch(r"(\d{1,4})\.\.(\d{1,4})([st])", str(item))
            if match:
                low, high = int(match[1]), int(match[2])
                if not 1 <= low <= high <= 1800:
                    raise ValueError("Invalid exact-duration range")
                result.extend(f"{n}{match[3]}" for n in range(low, high + 1))
            else:
                result.append(item)
        return tuple(result)

    @model_validator(mode="after")
    def finite_grid(self):
        for xs in (self.pip_steps, self.tenors, self.take_profits, self.proximity_fractions):
            if not 1 <= len(xs) <= (3604 if xs is self.tenors else 64) or len(set(xs)) != len(xs):
                raise ValueError("Matrix axes must be nonempty, bounded and unique")
        if any(x <= 0 or x > 1000000 for x in self.pip_steps):
            raise ValueError("Offsets must be positive integer pip multiples")
        if any(not 0 < x <= 1 for x in self.proximity_fractions) or any(
            not 0 < x <= 10 for x in self.take_profits
        ):
            raise ValueError("Invalid resale thresholds")
        for t in self.tenors:
            if t != "aligned" and (
                not re.fullmatch(r"[1-9]\d{0,3}[smt]", t) or duration(t, 0)[1] > 1800
            ):
                raise ValueError("Use aligned, or a short s/m/t duration (at most 1800 units)")
        return self

    @cached_property
    def policies(self) -> tuple[tuple[float, float] | None, ...]:
        return (None, *itertools.product(self.take_profits, self.proximity_fractions))

    @property
    def max_horizon(self):
        return max(
            self.tick_timeout_s if k == "ticks" else n
            for k, n in (duration(t, 0) for t in self.tenors)
        )


@dataclass(frozen=True)
class Offer:
    min_duration: str | None
    max_duration: str | None
    offsets: tuple[Decimal, ...] | None  # None = provider does not enumerate relative choices
    start_type: str
    default: Decimal | None = None
    expiry_type: str = ""
    restricted_period: bool = False
    expired: tuple[Decimal, ...] = ()

    def admits(self, offset, tenor, second):
        if self.start_type not in ("spot", "") or (
            self.offsets is not None and offset not in self.offsets
        ):
            return False
        kind, n = duration(tenor, second)
        if (
            not self.min_duration
            or not self.max_duration
            or self.restricted_period
            or offset in self.expired
        ):
            return False
        if self.expiry_type and self.expiry_type != ("tick" if kind == "ticks" else "intraday"):
            return False
        lo = duration(self.min_duration, second) if self.min_duration else None
        hi = duration(self.max_duration, second) if self.max_duration else None
        kinds = {b[0] for b in (lo, hi) if b is not None}
        if kinds and kind not in kinds:
            return False
        # No conversion between tick count and a contractual number of seconds.
        return not ((lo and lo[0] == kind and n < lo[1]) or (hi and hi[0] == kind and n > hi[1]))


@dataclass(frozen=True)
class Market:
    symbol: str
    pip: Decimal
    family: str
    offers: tuple[Offer, ...]

    @classmethod
    def from_deriv(cls, symbol, pip, rows):
        pip = quantity(pip)
        if not SYMBOL.fullmatch(symbol) or pip <= 0:
            raise ValueError("Invalid market symbol or price increment")
        offers, family = [], "unknown"
        for r in rows:
            if r.get("contract_type") != "NOTOUCH" or r.get("barriers", 1) != 1:
                continue
            lo, hi = r.get("min_contract_duration"), r.get("max_contract_duration")
            if any(x is not None and not TENOR.fullmatch(x) for x in (lo, hi)):
                continue  # do not make unparseable constraints look unrestricted
            choices = r.get("available_barriers", r.get("barrier_choices"))
            offsets = None
            if choices is not None:
                values = [
                    v.get("barrier", v.get("offset")) if isinstance(v, dict) else v for v in choices
                ]
                # Unsigned prices are not relative upper/lower offsets. Don't invent their opposites.
                offsets = tuple(
                    sorted(
                        {
                            quantity(v)
                            for v in values
                            if re.fullmatch(r"[+-]\d+(?:\.\d+)?", str(v)) and quantity(v) != 0
                        }
                    )
                )
            default = r.get("barrier")
            default = (
                quantity(default) if re.fullmatch(r"[+-]\d+(?:\.\d+)?", str(default)) else None
            )
            expired = tuple(
                sorted(
                    {
                        quantity(v)
                        for v in r.get("expired_barriers", ())
                        if re.fullmatch(r"[+-]\d+(?:\.\d+)?", str(v))
                    }
                )
            )
            offers.append(
                Offer(
                    lo,
                    hi,
                    offsets,
                    r.get("start_type", ""),
                    default,
                    r.get("expiry_type", ""),
                    bool(r.get("trading_period")),
                    expired,
                )
            )
            family = r.get("market") or family
        if not offers:
            raise ValueError("No usable one-barrier NOTOUCH offering")
        return cls(symbol, pip, family, tuple(offers))

    def offsets(self, plan):
        grid = set()
        for offer in self.offers:
            if offer.default and offer.offsets is None:
                grid.add(offer.default)
            grid.update(
                offer.offsets
                if offer.offsets is not None
                else (sgn * n * self.pip for sgn in (-1, 1) for n in plan.pip_steps)
            )
        return sorted(grid)


@dataclass(frozen=True, slots=True)
class Tick:
    epoch: int
    price: Decimal
    at: float  # server-aligned receipt time; never use a not-yet-received tick
    seq: int  # stable arrival ordering for ties (ledger row ID on read)


@dataclass(frozen=True)
class Frame:
    symbol: str
    epoch: int
    band: str
    spot: str | None
    age: float | None
    opening_high: str | None
    opening_low: str | None
    opening_ticks: int
    recon_complete: bool
    sigma_open: float | None
    sigma: float | None
    vol_ratio: float | None
    tick_rate: float | None
    velocity: float | None
    acceleration: float | None
    hurst: float | None
    swept_high: bool
    swept_low: bool
    regime: str
    quality: str
    cross_shock: bool = False
    opening_first: str | None = None
    opening_last: str | None = None
    opening_high_epoch: int | None = None
    opening_low_epoch: int | None = None
    most_visited_opening_price: str | None = None
    recon_high_reversal: bool = False
    recon_low_reversal: bool = False
    path_high: str | None = None
    path_low: str | None = None
    matching_regime: str = "unknown"

    def json(self):
        return asdict(self)


def uninterrupted(points, start, end, maximum):
    times = [start, *(t.epoch for t in points), end]
    return len(points) >= 2 and all(b - a <= maximum for a, b in itertools.pairwise(times))


def kinematics(points):
    if len(points) < 2 or not (dt := points[-1].epoch - points[0].epoch):
        return None, None, None
    diffs = [float(b.price - a.price) for a, b in itertools.pairwise(points)]
    return (math.sqrt(sum(d * d for d in diffs) / dt), sum(diffs) / dt, len(diffs) / dt)


def variance_regime(current, prior):
    if current is None or not prior:
        return "unknown"
    ratio = current / prior
    return "compressed" if ratio < 0.70 else "expanded" if ratio > 1.50 else "normal"


def estimate_hurst(points):
    # Lagged-increment variogram in tick time; short/constant series do not identify H.
    if len(points) < 32:
        return None
    logs = []
    for lag in (1, 2, 4, 8):
        inc = [float(b.price - a.price) for a, b in zip(points, points[lag:], strict=False)]
        mean = fmean(inc)
        var = fmean((x - mean) ** 2 for x in inc)
        if var <= 0:
            return None
        logs.append(math.log(var))
    x = [math.log(k) for k in (1, 2, 4, 8)]
    xm = fmean(x)
    ym = fmean(logs)
    return max(
        0.0,
        min(
            1.0,
            sum((a - xm) * (b - ym) for a, b in zip(x, logs, strict=True))
            / (2 * sum((a - xm) ** 2 for a in x)),
        ),
    )


def condition(
    symbol: str, epoch: int, ticks: list[Tick], observed_from: float, gaps, max_gap: int
) -> Frame:
    w = window_start(epoch)
    known = sorted(
        (t for t in ticks if w <= t.epoch <= epoch and t.at <= epoch),
        key=lambda t: (t.epoch, t.seq),
    )
    opening = [t for t in known if t.epoch < w + RECON and t.at < w + RECON]
    recent = [t for t in known if t.epoch >= epoch - 30]
    previous = [t for t in known if epoch - 60 <= t.epoch < epoch - 30]
    ohi = max((t.price for t in opening), default=None)
    olo = min((t.price for t in opening), default=None)
    complete = (
        epoch >= w + RECON
        and observed_from <= w
        and uninterrupted(opening, w, w + RECON, max_gap)
        and not any(a < w + RECON and b >= w for a, b in gaps)
    )
    base, _, _ = kinematics(opening)
    vol, drift, rate = kinematics(recent)
    pvol, prior, _ = kinematics(previous)
    post_vol, _, _ = kinematics([t for t in recent if t.epoch >= w + RECON])
    ratio = post_vol / base if post_vol is not None and base else None
    regime = (
        "unknown"
        if ratio is None
        else "compressed"
        if ratio < 0.70
        else "expanded"
        if ratio > 1.50
        else "normal"
    )
    spot = known[-1].price if known else None
    age = epoch - known[-1].epoch if known else None
    post = [t.price for t in known if t.epoch >= w + RECON]
    quality = (
        "no_spot"
        if spot is None
        else "partial_recon"
        if not complete
        else "stale_tick"
        if age > max_gap
        else "feed_gap"
        if any(a <= epoch and b >= w for a, b in gaps)
        or not uninterrupted(known, w, epoch, max_gap)
        else "insufficient_velocity"
        if vol is None
        else "ok"
    )
    first = [t.price for t in opening if t.epoch < w + 60]
    second = [t.price for t in opening if t.epoch >= w + 60]
    return Frame(
        symbol,
        epoch,
        phase(epoch),
        str(spot) if spot is not None else None,
        age,
        str(ohi) if ohi is not None else None,
        str(olo) if olo is not None else None,
        len(opening),
        complete,
        base,
        vol,
        ratio,
        rate,
        drift,
        (drift - prior) / 30 if drift is not None and prior is not None else None,
        estimate_hurst(known[-128:]),
        bool(post and ohi is not None and max(post) > ohi and spot < ohi),
        bool(post and olo is not None and min(post) < olo and spot > olo),
        regime,
        quality,
        opening_first=str(opening[0].price) if opening else None,
        opening_last=str(opening[-1].price) if opening else None,
        opening_high_epoch=next((t.epoch for t in opening if t.price == ohi), None),
        opening_low_epoch=next((t.epoch for t in opening if t.price == olo), None),
        most_visited_opening_price=str(Counter(t.price for t in opening).most_common(1)[0][0])
        if opening
        else None,
        recon_high_reversal=bool(first and second and max(second) > max(first) > second[-1]),
        recon_low_reversal=bool(first and second and min(second) < min(first) < second[-1]),
        path_high=str(max(t.price for t in known)) if known else None,
        path_low=str(min(t.price for t in known)) if known else None,
        matching_regime=variance_regime(vol, pvol),
    )


@dataclass(frozen=True, slots=True)
class Cell:
    offset: Decimal
    tenor: str
    kind: str
    length: int
    allowed: bool

    @property
    def side(self):
        return 1 if self.offset > 0 else -1


def archetypes(f: Frame, cell: Cell):
    """Causal hypothesis tags, not forecasts or exceptions to a veto."""
    if not f.recon_complete or f.spot is None or f.velocity is None:
        return ()
    tags = []
    upper = cell.side > 0
    barrier = quantity(f.spot) + cell.offset
    sweep = (
        (f.swept_high or f.recon_high_reversal) if upper else (f.swept_low or f.recon_low_reversal)
    )
    beyond = barrier > quantity(f.path_high) if upper else barrier < quantity(f.path_low)
    if (
        sweep
        and beyond
        and (
            cell.side * f.velocity <= 0
            or (f.acceleration is not None and cell.side * f.acceleration < 0)
        )
    ):
        tags.append("sweep_exhaustion")
    if (
        cell.side * f.velocity < 0
        and cell.side * (quantity(f.spot) - quantity(f.opening_last)) <= 0
    ):
        tags.append("drift_away")
    if cell.kind == "seconds" and cell.length <= 60 and f.regime == "compressed":
        tags.append("theta_compression")
    return tuple(tags)


def matrix_slice(market: Market, epoch: int, plan: ResearchPlan, *, recon_probe=False):
    """Lazy base tensor for a second. Each base row represents *all* plan.policies."""
    second = epoch % WINDOW
    if second < RECON and not recon_probe:
        return
    for offset, tenor in itertools.product(market.offsets(plan), plan.tenors):
        kind, n = duration(tenor, second)
        yield Cell(
            offset, tenor, kind, n, any(o.admits(offset, tenor, second) for o in market.offers)
        )


def full_matrix(market: Market, start: int, plan: ResearchPlan):
    if start != window_start(start):
        raise ValueError("Expected aligned window start")
    for at in range(start + RECON, start + WINDOW):
        for cell in matrix_slice(market, at, plan):
            for policy in plan.policies:
                yield at, cell, policy
