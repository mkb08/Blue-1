"""Point-in-time research inputs. Never hand an agent a broker, SQL connection or finished tensor."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal

from research_store import ResearchStore, digest
from window_clock_and_matrix import (
    SYMBOL,
    Frame,
    Market,
    ResearchPlan,
    Tick,
    WindowClock,
    condition,
    quantity,
    signed,
)


@dataclass(frozen=True, slots=True)
class Price:
    row_id: int
    at: float
    ask: Decimal
    payout: Decimal
    stake: Decimal
    currency: str
    origin: str
    spot_time: int
    spot: Decimal | None


@dataclass(frozen=True, slots=True)
class Candidate:
    id: int
    tenor: str
    offset: Decimal
    kind: str
    length: int
    eligible: bool
    veto: str | None
    pricing: str
    price: Price | None
    p: float | None
    lower: float | None
    fpt: float | None
    empirical: float
    hazard: float | None
    ev: float | None
    lower_ev: float | None
    evidence_mass: float
    opening_breakeven: float | None
    tags: tuple[str, ...]

    @property
    def side(self):
        return 1 if self.offset > 0 else -1

    def rank(self):
        # Prefer a risk-admissible LCB over a tempting point forecast, a quoted
        # observation over an invented price, and use stable ties across replays.
        return (
            self.veto is None,
            self.eligible,
            self.price is not None,
            self.lower_ev if self.lower_ev is not None else float("-inf"),
            self.ev if self.ev is not None else float("-inf"),
            -self.id,
        )


@dataclass(frozen=True, slots=True)
class Peer:
    symbol: str
    open: bool
    quality: str | None
    vol_ratio: float | None
    best_lower_ev: float | None


@dataclass(frozen=True, slots=True)
class Episode:
    w: int
    end: int
    regime: str
    survived: bool
    clearance: float
    mae: float
    pnl: Decimal | None
    ask: Decimal | None
    origin: str | None
    edge: float | None
    veto: str | None
    hurst: float | None
    ratio: float | None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Lesson:
    id: int
    window: int
    version: int
    kind: str
    # Only named numeric facts; never the journal's free text or an account reference.
    facts: tuple[tuple[str, int | float | str | None], ...]


@dataclass(frozen=True, slots=True)
class Position:
    at: float
    epoch: int | None
    symbol: str
    status: str
    sellable: bool
    spot: Decimal | None
    entry: Decimal | None
    barrier: Decimal | None
    bid: Decimal | None
    buy: Decimal | None
    payout: Decimal | None
    expiry: int | None
    tick_count: int | None
    tick_passed: int | None
    currency: str | None
    interrupted: bool


@dataclass(frozen=True)
class Evidence:
    epoch: int
    symbol: str
    clock: WindowClock
    plan: ResearchPlan
    frame: Frame
    frame_id: int | None
    model_id: int
    model_hash: str
    plan_hash: str
    hedge: tuple[tuple[int, float], ...]
    market: Market | None
    peers: tuple[Peer, ...]
    cells: tuple[Candidate, ...]
    subject: Candidate | None
    best: Candidate | None
    ticks: tuple[Tick, ...]
    gaps: tuple[tuple[float, float], ...]
    inspected_windows: int
    history: tuple[Episode, ...]
    lessons: tuple[Lesson, ...]
    position: Position | None
    mark_ticks: tuple[Tick, ...]
    mark_gaps: tuple[tuple[float, float], ...]

    @property
    def horizon(self):
        c = self.subject
        if c is None:
            return None
        if c.kind == "seconds":
            return float(c.length)
        return c.length / self.frame.tick_rate if self.frame.tick_rate else None


@contextmanager
def consistent_read(db):
    """One WAL snapshot, or join the current owner's transaction without committing it."""
    owned = not db.in_transaction
    if owned:
        db.execute("BEGIN")
    try:
        yield
    finally:
        if owned:
            db.rollback()


def path_data(db, symbol, start, end, asof):
    ticks = tuple(
        Tick(t, quantity(p), at, i)
        for i, t, p, at in db.execute(
            "SELECT id,epoch,price,at FROM ticks WHERE symbol=? AND epoch BETWEEN ? AND ? AND at<=? ORDER BY epoch,id",
            (symbol, start, end, asof),
        )
    )
    gaps = tuple(
        tuple(row)
        for row in db.execute(
            "SELECT start,end FROM gaps WHERE symbol=? AND start<=? AND end>=? AND at<=?",
            (symbol, end, start, asof),
        )
    )
    return ticks, gaps


def _lessons(db, symbol, w):
    result = []
    for kinds in [("window", "maturity"), ("contract", "contract")]:
        # Close/maturity publication is on an integer exchange checkpoint. Contract
        # events use floored receipt times, so exclude the ambiguous boundary second.
        bound = w - 1 if kinds[0] == "contract" else w
        row = db.execute(
            """SELECT id,w,version,kind,payload FROM lessons_outbox WHERE symbol=? AND w<? AND at<=? AND kind IN (?,?) ORDER BY at DESC,id DESC LIMIT 1""",
            (symbol, w, bound, *kinds),
        ).fetchone()
        if row is None:
            continue
        d = json.loads(row["payload"])
        if row["kind"] == "contract":
            facts = {
                k: d.get(k)
                for k in (
                    "actual_status",
                    "actual_pnl",
                    "currency",
                    "hold_basis",
                    "sale_net_minus_hold",
                    "settlement_disagrees",
                    "pending",
                )
            }
            facts.update(
                hold_state=d["shadow_hold_to_expiry"]["state"],
                mae=d["to_exit"].get("mae"),
                closest_epoch=d["to_exit"].get("closest_epoch"),
                clearance=d["to_exit"].get("clearance"),
                better_quoted_second=(d.get("comparable_quoted_second") or {}).get("second"),
            )
        else:
            facts = {
                k: d["counts"].get(k, 0)
                for k in (
                    "survived",
                    "touched",
                    "pending",
                    "unknown",
                    "skipped_quoted_gain",
                    "skipped_quoted_loss",
                )
            }
            facts.update(
                brier=d["brier"],
                fpt_brier=d["fpt_brier"],
                hindsight_second=(d.get("hindsight_quoted") or {}).get("second"),
                gap_count=d["gap_count"],
            )
        result.append(
            Lesson(row["id"], row["w"], row["version"], row["kind"], tuple(facts.items()))
        )
    return tuple(result)


def _history(db, symbol, w, second, c):
    # One *cached Phase 2 tick replay* per preceding M5, not 500 adjacent seconds
    # and not the latest 500 profitable rows. Include only complete recon/decision
    # coverage, the exact horizon and a path that was already resolved at W.
    rows = db.execute(
        """WITH recent AS (SELECT w FROM windows WHERE symbol=:sym AND w<:w ORDER BY w DESC LIMIT 500)
        SELECT r.w, f.data, o.end_epoch, o.state,o.clearance,o.mae,o.hold_pnl,q.ask,q.origin,s.lower_ev,s.archetypes,coalesce(s.veto,CASE WHEN d.verdict IN ('skip','veto') THEN d.verdict END) veto,
          (s.eligible=1 AND o.state IN ('survived','touched') AND o.resolved<=:w AND o.end_epoch<=:w
           AND json_extract(last.data,'$.quality')='ok' AND NOT EXISTS
             (SELECT 1 FROM gaps g WHERE g.symbol=:sym AND g.start<=max(r.w+299,o.end_epoch) AND g.end>=r.w AND g.at<=:w)) valid
        FROM recent r LEFT JOIN features f ON f.symbol=:sym AND f.epoch=r.w+:second
        LEFT JOIN signals s ON s.frame=f.id AND s.tenor=:tenor AND s.offset=:offset AND s.length=:length
        LEFT JOIN features last ON last.symbol=:sym AND last.epoch=r.w+299
        LEFT JOIN decisions d ON d.signal=s.id AND d.at<f.epoch+1
        LEFT JOIN outcomes o ON o.signal=s.id LEFT JOIN quotes q ON q.id=s.quote ORDER BY r.w""",
        {
            "sym": symbol,
            "w": w,
            "second": second,
            "tenor": c.tenor,
            "offset": signed(c.offset),
            "length": c.length,
        },
    ).fetchall()
    history = []
    for row in rows:
        if not row["valid"]:
            continue
        f = json.loads(row["data"])
        priced = row["hold_pnl"] is not None
        history.append(
            Episode(
                row["w"],
                row["end_epoch"],
                f["regime"],
                row["state"] == "survived",
                float(row["clearance"]),
                float(row["mae"]),
                quantity(row["hold_pnl"]) if priced else None,
                quantity(row["ask"]) if priced else None,
                row["origin"] if priced else None,
                row["lower_ev"],
                row["veto"],
                f["hurst"],
                f["vol_ratio"],
                tuple(json.loads(row["archetypes"])),
            )
        )
    return len(rows), tuple(history)


def position_at(db, symbol, ref, asof):
    if not re.fullmatch("[0-9a-f]{64}", ref):
        raise ValueError("Expected an opaque research contract reference")
    # `contracts` is a current-state projection. Its status, terms and even signal
    # link can change after asof. Use the receipt-ordered, sanitised POC journal.
    row = db.execute(
        """SELECT at,data FROM ingest WHERE kind='contract' AND json_extract(data,'$.contract_ref')=? AND at<=?
        ORDER BY CASE WHEN json_extract(data,'$.status') IN ('sold','won','lost','cancelled') OR json_extract(data,'$.is_sold')=1 OR json_extract(data,'$.is_expired')=1 THEN 1 ELSE 0 END DESC,at DESC,rowid DESC LIMIT 1""",
        (ref, asof),
    ).fetchone()
    if row is None:
        return None
    d = json.loads(row["data"])
    at = row["at"]
    if d.get("contract_type") != "NOTOUCH" or symbol != (
        d.get("underlying_symbol") or d.get("underlying")
    ):
        return None

    def money(k, other=""):
        v = d.get(k, d.get(other))
        return quantity(v) if v is not None else None

    interrupted = bool(
        db.execute(
            "SELECT 1 FROM gaps WHERE symbol=? AND start<=? AND end>=? AND at<=? LIMIT 1",
            (symbol, asof, at, asof),
        ).fetchone()
    )
    mark_epoch = d.get("current_spot_time")
    if mark_epoch is not None and not interrupted:
        interrupted = bool(
            db.execute(
                """SELECT 1 FROM ticks WHERE symbol=? AND epoch>=? AND at<=? AND (epoch>? OR at>?) LIMIT 1""",
                (symbol, mark_epoch, asof, mark_epoch, at),
            ).fetchone()
        )
    return Position(
        at,
        mark_epoch,
        symbol,
        d.get("status", "unknown"),
        d.get("is_valid_to_sell") == 1 and d.get("is_sold") != 1 and d.get("is_expired") != 1,
        money("current_spot"),
        money("entry_spot", "entry_tick"),
        money("barrier"),
        money("bid_price"),
        money("buy_price"),
        money("payout"),
        d.get("date_expiry", d.get("expiry_time")),
        d.get("tick_count"),
        d.get("tick_passed"),
        d.get("currency"),
        interrupted,
    )


def mark_path(db, mark, asof):
    if mark is None or mark.epoch is None or mark.status != "open":
        return (), ()
    # A gap reported between mark and review may invalidate the pre-mark path.
    # Never add a tick received *after* the bid to the continuation estimate.
    ticks, gaps = path_data(db, mark.symbol, mark.epoch - 30, mark.epoch, asof)
    return tuple(t for t in ticks if t.at <= mark.at), gaps


def _candidates(db, fid, epoch):
    result = []
    for s in db.execute(
        """SELECT s.*,q.at,q.ask,q.payout,q.stake,q.currency,q.origin,q.spot_time,q.spot,d.verdict
        FROM signals s LEFT JOIN quotes q ON q.id=s.quote AND q.at<=?
        LEFT JOIN decisions d ON d.signal=s.id AND d.at<=? WHERE frame=? ORDER BY s.id""",
        (epoch, epoch, fid),
    ):
        price = None
        if s["pricing"] == "quoted" and s["ask"] is not None:
            price = Price(
                s["quote"],
                s["at"],
                quantity(s["ask"]),
                quantity(s["payout"]),
                quantity(s["stake"]),
                s["currency"],
                s["origin"],
                s["spot_time"],
                quantity(s["spot"]) if s["spot"] is not None else None,
            )
        veto = s["veto"] or (s["verdict"] if s["verdict"] in ("skip", "veto", "taken") else None)
        result.append(
            Candidate(
                s["id"],
                s["tenor"],
                quantity(s["offset"]),
                s["kind"],
                s["length"],
                bool(s["eligible"]),
                veto,
                s["pricing"],
                price,
                s["p"],
                s["lower_p"],
                s["fpt"],
                s["empirical"],
                s["hazard"],
                s["ev"],
                s["lower_ev"],
                s["evidence_mass"],
                s["opening_breakeven"],
                tuple(json.loads(s["archetypes"])),
            )
        )
    return tuple(result)


def load_evidence(
    store: ResearchStore, symbol: str, epoch: int, *, tenor=None, offset=None, contract_ref=None
) -> Evidence:
    if type(epoch) is not int or epoch < 0 or not SYMBOL.fullmatch(symbol):
        raise ValueError("Expected symbol and nonnegative integer exchange epoch")
    if (tenor is None) != (offset is None):
        raise ValueError("Specify both tenor and signed offset")
    with consistent_read(store.db):
        db = store.db
        clock = WindowClock.read(epoch)
        w = clock.start
        if epoch > int(store.meta("sealed", -1)):
            raise ValueError("Decision second has not been sealed")
        ticks, gaps = path_data(db, symbol, w, epoch, epoch)
        # `markets` supplies possible keys only; an unseen catalogue entry has
        # no receipt-side match. Prices rank only if allowed and not already vetoed.
        listings = db.execute(
            """SELECT m.symbol,j.data,j.kind,f.data frame,max(CASE WHEN s.veto IS NULL AND s.pricing='quoted' AND s.eligible=1 AND coalesce(d.verdict,'shortlist')='shortlist' THEN s.lower_ev END) best
            FROM markets m JOIN ingest j ON j.rowid=(SELECT rowid FROM ingest WHERE kind IN ('market','inactive') AND json_extract(data,'$.symbol')=m.symbol AND at<=:t ORDER BY at DESC,rowid DESC LIMIT 1)
            LEFT JOIN features f ON f.symbol=m.symbol AND f.epoch=:t LEFT JOIN signals s ON f.id=s.frame LEFT JOIN decisions d ON d.signal=s.id AND d.at<=:t
            GROUP BY m.symbol ORDER BY m.symbol""",
            {"t": epoch},
        ).fetchall()
        peers = []
        market = None
        for row in listings:
            name = row["symbol"]
            d = json.loads(row["data"])
            opened = row["kind"] == "market" and d.get("open", True)
            if name == symbol and row["kind"] == "market":
                market = Market.from_deriv(name, d["pip"], d["contracts"])
            f = json.loads(row["frame"] or "{}")
            peers.append(Peer(name, opened, f.get("quality"), f.get("vol_ratio"), row["best"]))
        feat = db.execute(
            "SELECT id,data FROM features WHERE symbol=? AND epoch=?", (symbol, epoch)
        ).fetchone()
        win = db.execute(
            "SELECT model,manifest FROM windows WHERE symbol=? AND w=?", (symbol, w)
        ).fetchone()
        manifest = json.loads(win["manifest"]) if win else {}
        visible = any(p.symbol == symbol for p in peers)
        if feat and visible:
            frame = Frame(**json.loads(feat["data"]))
            fid = feat["id"]
            cells = _candidates(db, fid, epoch)
        else:
            frame = condition(
                symbol,
                epoch,
                list(ticks),
                manifest.get("since", epoch + 1) if visible else epoch + 1,
                gaps,
                store.plan.max_gap_s,
            )
            fid = None
            cells = ()
        best = max(cells, key=Candidate.rank, default=None)
        subject = best
        if tenor is not None:
            off = quantity(offset)
            subject = next((c for c in cells if (c.tenor, c.offset) == (tenor, off)), None)
            if subject is None:
                raise ValueError("Requested cell does not exist in this sealed slice")
        version = db.execute(
            "SELECT id,hash,json_extract(state,'$.hedge') hedge,json_extract(state,'$.decay_clock') decay_clock FROM model_versions WHERE published<=? AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 1",
            (w, win["model"] if win else None, win["model"] if win else None),
        ).fetchone()
        if not version:
            raise ValueError("Window model is not available at its cutoff")
        decay = store.plan.decay ** max(
            0,
            w // 300 - (version["decay_clock"] if version["decay_clock"] is not None else w // 300),
        )
        hedge = tuple(
            (int(k), decay * v)
            for k, v in json.loads(version["hedge"] or "{}").get(frame.regime, {}).items()
        )
        inspected, history = _history(db, symbol, w, clock.elapsed, subject) if subject else (0, ())
        mark = position_at(db, symbol, contract_ref, epoch) if contract_ref else None
        return Evidence(
            epoch,
            symbol,
            clock,
            store.plan,
            frame,
            fid,
            version["id"],
            version["hash"],
            digest(store.plan.model_dump_json()),
            hedge,
            market,
            tuple(peers),
            cells,
            subject,
            best,
            ticks,
            gaps,
            inspected,
            history,
            _lessons(db, symbol, w),
            mark,
            *mark_path(db, mark, epoch),
        )
