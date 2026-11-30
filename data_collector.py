"""Phase 2 research worker. `python -m data_collector --help`. No order submission paths."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from research_store import ResearchStore, digest, pack
from self_learning_engine import LearningEngine
from survival_model import SurvivalModel
from window_clock_and_matrix import (
    SYMBOL,
    Market,
    ResearchPlan,
    Tick,
    archetypes,
    condition,
    duration,
    matrix_slice,
    quantity,
    signed,
    window_start,
)

# Strict allowlist: don't put broker envelopes, identity, balance or OAuth data in a training record.
POC_FIELDS = [
    "contract_type",
    "contract_id",
    "underlying_symbol",
    "underlying",
    "purchase_time",
    "date_start",
    "entry_spot_time",
    "entry_tick_time",
    "date_expiry",
    "expiry_time",
    "current_spot",
    "current_spot_time",
    "barrier",
    "entry_spot",
    "entry_tick",
    "bid_price",
    "buy_price",
    "payout",
    "currency",
    "status",
    "sell_time",
    "exit_spot_time",
    "exit_tick_time",
    "date_settlement",
    "sell_price",
    "profit",
    "is_valid_to_sell",
    "is_expired",
    "is_sold",
    "tick_count",
    "tick_passed",
    "commission",
    "commision",
    "transaction_ids",
]


EVENT_FIELDS = {
    "tick": ("symbol", "epoch", "price"),
    "inactive": ("symbol",),
    "advance": (),
    "segment": ("start", "end", "reason"),
    "gap": ("symbol", "start", "end", "reason"),
    "quote": (
        "symbol",
        "tenor",
        "offset",
        "target",
        "state",
        "reason",
        "id",
        "spot_time",
        "spot",
        "start",
        "expiry",
        "ask",
        "payout",
        "currency",
        "stake",
        "propensity",
        "origin",
    ),
    "vote": ("symbol", "epoch", "tenor", "offset", "agent", "p"),
    "decision": ("symbol", "epoch", "tenor", "offset", "verdict", "reason"),
}


@dataclass(frozen=True)
class Record:
    kind: str
    at: float
    body: dict
    source: str
    seq: int
    mono_ns: int | None = None


def integer(v):
    if type(v) is not int or v < 0:
        raise ValueError("Expected a nonnegative integer")
    return v


def term(value):
    return None if value is None else str(quantity(value))


def market_rows(market):
    return [
        {
            "contract_type": "NOTOUCH",
            "market": market.family,
            "barriers": 1,
            "start_type": o.start_type,
            "expiry_type": o.expiry_type,
            "trading_period": {"restricted": True} if o.restricted_period else {},
            "expired_barriers": [signed(x) for x in o.expired],
            "min_contract_duration": o.min_duration,
            "max_contract_duration": o.max_duration,
            "barrier": signed(o.default) if o.default else None,
            **(
                {"available_barriers": [signed(x) for x in o.offsets]}
                if o.offsets is not None
                else {}
            ),
        }
        for o in market.offers
    ]


class DataCollector:
    """Synchronous, serial reducer, also used on a dedicated writer thread by live collection."""

    def __init__(self, store: ResearchStore):
        self.store = store
        self.db = store.db
        self.plan = store.plan
        self.learner = LearningEngine(store)
        self.models = {}
        self.manifests = {}

    @property
    def cursor(self):
        return int(self.store.meta("sealed", -1))

    def _safe_event(self, record):
        """Canonical replayable event; never journal a raw broker/private envelope."""
        b = record.body
        kind = record.kind
        if not isinstance(b, dict):
            raise TypeError("Expected an event object")
        if kind == "market":
            m = Market.from_deriv(b["symbol"], b["pip"], b["contracts"])
            body = {
                "symbol": m.symbol,
                "pip": str(m.pip),
                "contracts": market_rows(m),
                "open": bool(b.get("open", True)),
            }
        elif kind == "agent_round":
            from agent_feedback import Receipt

            body = Receipt.model_validate(b).model_dump()
        elif kind == "contract":
            if b.get("contract_type") != "NOTOUCH":
                return replace(record, body={"contract_type": None})
            body = {
                k: b[k]
                for k in POC_FIELDS
                if k not in ("transaction_ids", "contract_id") and b.get(k) is not None
            }
            if "scope" in b:
                body["owner_ref"] = self.store.pseudonym(b["scope"])
                body["contract_ref"] = self.store.pseudonym(b["scope"], integer(b["contract_id"]))
                body["tx_refs"] = {
                    action: self.store.pseudonym(b["scope"], str(tx))
                    for action, tx in (b.get("transaction_ids") or {}).items()
                    if action in ("buy", "sell") and tx
                }
            else:
                refs = {k: b[k] for k in ("owner_ref", "contract_ref")}
                tx = b.get("tx_refs", {})
                if set(tx) - {"buy", "sell"} or not all(
                    isinstance(v, str) and re.fullmatch(r"[a-f0-9]{64}", v)
                    for v in (*refs.values(), *tx.values())
                ):
                    raise ValueError("Invalid opaque contract reference")
                body.update(refs, tx_refs=tx)
            if link := b.get("link"):
                body["link"] = {k: link[k] for k in ("epoch", "tenor", "offset")}
        else:
            allowed = EVENT_FIELDS.get(kind)
            if allowed is None:
                raise ValueError("Unknown research record type")
            body = {k: b[k] for k in allowed if k in b}
            if kind == "quote" and body.get("state", "quoted") != "quoted":
                for key in ("id", "ask", "payout", "spot", "spot_time", "start", "expiry"):
                    body.pop(key, None)
        return replace(record, body=body)

    def ingest(self, records, through=None):
        """Atomic batch. Replaying exact (source,seq) is a no-op, even after restarting."""
        try:
            with self.db:
                last = float(self.store.meta("received", -1))
                changed = False
                for record in records:
                    at = record.at
                    b = record.body
                    if (
                        not math.isfinite(at)
                        or at < 0
                        or at >= 10_000_000_000
                        or not re.fullmatch("[A-Za-z0-9_.:-]{1,128}", record.source)
                    ):
                        raise ValueError("Invalid capture envelope")
                    key = digest(pack([record.kind, at, b, record.mono_ns]))
                    integer(record.seq)
                    if record.mono_ns is not None:
                        integer(record.mono_ns)
                    row = self.db.execute(
                        "SELECT hash FROM ingest WHERE source=? AND seq=?",
                        (record.source, record.seq),
                    ).fetchone()
                    if row:
                        if row[0] != key:
                            raise ValueError("Conflicting duplicate event")
                        continue
                    if at < last or (
                        at <= self.cursor
                        and record.kind
                        not in ("agent_round", "vote", "decision", "gap", "contract", "advance")
                    ):
                        raise ValueError(
                            "Cannot insert observations behind the sealed receipt watermark"
                        )
                    record = self._safe_event(record)
                    b = record.body
                    if self.cursor < 0:
                        self.store.set_meta("sealed", window_start(int(at)) - 1)
                    # Registering the first market mid-window still accounts for all unobserved seconds.
                    if (
                        record.kind == "market"
                        and not self.db.execute("SELECT 1 FROM markets LIMIT 1").fetchone()
                    ):
                        self._market(b, at)
                        self._advance(math.ceil(at) - 1)
                    else:
                        # Seal strictly earlier seconds first. A newly received gap or
                        # late tick must not change a model/lesson at an earlier cutoff.
                        self._advance(math.ceil(at) - 1)
                        self._record(record)
                    self.db.execute(
                        "INSERT INTO ingest VALUES(?,?,?,?,?,?,?)",
                        (record.source, record.seq, at, key, record.kind, record.mono_ns, pack(b)),
                    )
                    last = at
                    changed = True
                if through is not None:
                    through = integer(through)
                    if through < self.cursor:
                        raise ValueError("Watermark cannot move backwards")
                    self._advance(through)
                    last = max(last, through)
                    changed = True
                if changed:
                    self.store.set_meta("received", last)
        except BaseException:
            self.models.clear()
            self.manifests.clear()
            raise

    def _record(self, r):
        b = r.body
        at = r.at
        kind = r.kind
        if kind == "market":
            self._market(b, at)
            return
        if kind == "segment":
            for row in self.db.execute("SELECT symbol FROM markets"):
                self._record(replace(r, kind="gap", body={**b, "symbol": row[0]}))
            return
        if kind == "advance":
            self._advance(int(at))
            return
        if kind == "contract":
            self._contract(b, at)
            return
        symbol = b["symbol"]
        if not self.db.execute("SELECT 1 FROM markets WHERE symbol=?", (symbol,)).fetchone():
            raise ValueError("Register NOTOUCH market before data")
        if kind == "tick":
            epoch = integer(b["epoch"])
            price = quantity(b["price"])
            if price <= 0 or epoch > at + 1:
                raise ValueError("Invalid tick price or exchange clock")
            prev = self.db.execute(
                "SELECT epoch FROM ticks WHERE symbol=? ORDER BY epoch DESC LIMIT 1", (symbol,)
            ).fetchone()
            if prev and epoch < prev[0]:
                self._gap(symbol, epoch, max(prev[0], at), "out_of_order_tick", at)
            if at - epoch > self.plan.max_gap_s:
                self._gap(symbol, epoch, at, "late_tick", at)
            self.db.execute(
                "INSERT INTO ticks(symbol,epoch,price,at,mono_ns,source,seq) VALUES(?,?,?,?,?,?,?)",
                (symbol, epoch, str(price), at, r.mono_ns, r.source, r.seq),
            )
        elif kind == "gap":
            end = float(b.get("end", at))
            start = float(b["start"])
            reason = b["reason"]
            if not (0 <= start <= end <= at) or reason not in {
                "disconnect",
                "overflow",
                "clock_skew",
                "restart",
                "exchange_closed",
                "source_gap",
                "missing_tick",
                "overload",
            }:
                raise ValueError("Invalid gap interval or reason")
            self._gap(symbol, start, end, reason, at)
        elif kind == "inactive":
            self.db.execute("UPDATE markets SET enabled=0 WHERE symbol=?", (symbol,))
        elif kind == "quote":
            self._quote(b, at)
        elif kind == "agent_round":
            from agent_feedback import record_receipt

            if b["epoch"] > at:
                raise ValueError("Future agent frame")
            self._advance(b["epoch"])
            record_receipt(self.store, b, at)
        elif kind in ("vote", "decision"):
            epoch = integer(b["epoch"])
            if not epoch <= at < epoch + 1:
                raise ValueError("A forecast cannot be backdated")
            if self.db.execute(
                "SELECT 1 FROM ticks WHERE symbol=? AND epoch>? AND at<=? LIMIT 1",
                (symbol, epoch, at),
            ).fetchone():
                raise ValueError("Forecast arrived after a potential entry tick")
            self._advance(epoch)
            sid = self.signal_id(symbol, epoch, b["tenor"], b["offset"])
            if kind == "vote":
                agent = integer(b["agent"])
                p = float(b["p"])
                if not 1 <= agent <= 20 or not 0 <= p <= 1:
                    raise ValueError("Invalid predictive vote")
                self.db.execute("INSERT INTO votes VALUES(?,?,?,?)", (sid, agent, p, at))
            else:
                if b["verdict"] not in ("skip", "veto", "shortlist") or not re.fullmatch(
                    r"[a-z_]{1,50}", b["reason"]
                ):
                    raise ValueError("Invalid research decision")
                self.db.execute(
                    "INSERT INTO decisions VALUES(?,?,?,?)", (sid, b["verdict"], b["reason"], at)
                )
        else:
            raise ValueError("Unknown research record type")

    def _market(self, b, at):
        m = Market.from_deriv(b["symbol"], b["pip"], b["contracts"])
        rows = pack(market_rows(m))
        enabled = int(bool(b.get("open", True)))
        self.db.execute(
            "INSERT INTO markets VALUES(?,?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET pip=excluded.pip,offers=excluded.offers,enabled=excluded.enabled",
            (m.symbol, at, str(m.pip), rows, enabled),
        )

    def _gap(self, symbol, start, end, reason, at):
        self.db.execute(
            "INSERT INTO gaps(symbol,start,end,at,reason) VALUES(?,?,?,?,?)",
            (symbol, start, end, at, reason),
        )
        # Never silently keep a champion trained on a path later invalidated by the source.
        affected = self.db.execute(
            "SELECT 1 FROM signals s JOIN outcomes o ON o.signal=s.id WHERE s.symbol=? AND s.eligible=1 AND o.state IN ('survived','touched') AND s.w<=? AND o.end_epoch>=? LIMIT 1",
            (symbol, end, start),
        ).fetchone()
        if affected and not self.store.meta("quarantined"):
            msg = "Late evidence overlaps published labels or conditioning. Rebuild from a corrected capture."
            self.store.set_meta("quarantined", msg)
            self.store.emit(
                symbol,
                window_start(int(start)),
                "quarantine",
                int(at),
                self._version(int(at)),
                msg,
                {"reason": reason},
                "quarantine:gap",
            )

    def _quote(self, b, at):
        symbol = b["symbol"]
        tenor = b["tenor"]
        if tenor not in self.plan.tenors:
            raise ValueError("Quote tenor is outside the frozen plan")
        offset = signed(quantity(b["offset"]))
        if quantity(offset) == 0:
            raise ValueError("Zero barrier offset")
        target = b.get("target")
        if (tenor == "aligned") != (target is not None):
            raise ValueError("Aligned quotes require their exact requested window end")
        if target is not None:
            integer(target)
        state = b.get("state", "quoted")
        reason = b.get("reason")
        prop = b.get("propensity")
        if prop is not None and not 0 < float(prop) <= 1:
            raise ValueError("Invalid sampling probability")
        if state not in ("quoted", "provider_rejected", "unavailable") or (
            reason is not None and not re.fullmatch(r"[A-Za-z0-9_]{1,64}", reason)
        ):
            raise ValueError("Invalid quote state")
        if b.get("origin", "capture") not in (
            "capture",
            "public_options",
            "public_v3",
            "demo_options",
            "demo_v3",
            "real_options",
            "real_v3",
        ):
            raise ValueError("Invalid pricing origin")
        if state == "quoted" and (
            not re.fullmatch(r"[\w-]{32,128}", b["id"])
            or quantity(b["ask"]) <= 0
            or quantity(b["payout"]) <= 0
        ):
            raise ValueError("Invalid quote")
        quote_id = self.db.execute(
            """INSERT INTO quotes(symbol,tenor,offset,target,at,state,reason,broker_id,spot_time,spot,start,expiry,ask,payout,currency,stake,propensity,origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                symbol,
                tenor,
                offset,
                target,
                at,
                state,
                reason,
                b.get("id"),
                b.get("spot_time"),
                term(b.get("spot")),
                b.get("start"),
                b.get("expiry"),
                term(b.get("ask")),
                term(b.get("payout")),
                b["currency"],
                term(b["stake"]),
                prop,
                b.get("origin", "capture"),
            ),
        ).lastrowid
        if state == "quoted" and int(at) % 300 < 120:
            self.db.execute("INSERT INTO control_queue VALUES(?)", (quote_id,))

    def signal_id(self, symbol, epoch, tenor, offset):
        row = self.db.execute(
            "SELECT id FROM signals WHERE symbol=? AND w=? AND second=? AND tenor=? AND offset=?",
            (symbol, window_start(epoch), epoch % 300, tenor, signed(quantity(offset))),
        ).fetchone()
        if row is None:
            raise ValueError("Unknown matrix cell")
        return row[0]

    def _contract(self, b, at):
        if b.get("contract_type") != "NOTOUCH":
            return
        symbol = b.get("underlying_symbol") or b.get("underlying")
        if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol):
            raise ValueError("Missing contract underlying")
        ref = b["contract_ref"]
        start = integer(b.get("purchase_time", b.get("date_start")))
        if start > at + 1:
            raise ValueError("Future purchase time")
        entry_time = b.get("entry_spot_time", b.get("entry_tick_time"))
        expiry = b.get("date_expiry", b.get("expiry_time"))
        spot = term(b.get("current_spot"))
        barrier = term(b.get("barrier"))
        entry = term(b.get("entry_spot", b.get("entry_tick")))
        epoch = integer(b.get("current_spot_time", int(at)))
        status = b.get("status", "open")
        if status not in ("open", "sold", "won", "lost", "cancelled"):
            raise ValueError("Unknown NOTOUCH disposition")
        closed = status != "open"
        sellable = (
            not closed
            and b.get("current_spot_time") is not None
            and b.get("is_valid_to_sell") == 1
            and b.get("is_sold") != 1
            and b.get("is_expired") != 1
            and 0 <= at - epoch <= self.plan.max_gap_s
        )
        end = (
            b.get("sell_time")
            or b.get("exit_spot_time")
            or b.get("exit_tick_time")
            or b.get("date_settlement")
        )
        buy = term(b.get("buy_price"))
        sell = term(b.get("sell_price"))
        sid = None
        if link := b.get("link"):
            sid = self.signal_id(symbol, integer(link["epoch"]), link["tenor"], link["offset"])
            if not 0 <= start - link["epoch"] <= self.plan.quote_ttl_s or window_start(
                start
            ) != window_start(link["epoch"]):
                raise ValueError("Fill does not match signal time")
            if (
                entry is None
                or barrier is None
                or quantity(barrier) - quantity(entry) != quantity(link["offset"])
            ):
                raise ValueError("Unconfirmed linked fill barrier")
            kind, n = duration(link["tenor"], link["epoch"] % 300)
            if (kind == "seconds" and expiry != link["epoch"] + n) or (
                kind == "ticks" and b.get("tick_count") != n
            ):
                raise ValueError("Unconfirmed linked fill horizon")
            if b.get("currency") != self.plan.currency:
                raise ValueError("Unconfirmed linked fill currency")
        old = self.db.execute(
            "SELECT status,signal,symbol,start FROM contracts WHERE ref=?", (ref,)
        ).fetchone()
        if old and (
            old["symbol"] != symbol
            or old["start"] != start
            or (old["signal"] and sid and old["signal"] != sid)
        ):
            raise ValueError("Conflicting contract identity")
        if (
            sid
            and (not old or old["signal"] is None)
            and self.db.execute("SELECT 1 FROM learning_targets WHERE signal=?", (sid,)).fetchone()
        ):
            # This fill was unknown when the version was issued. Do not silently
            # relabel a shadow as broker truth or credit the outcome a second time.
            self._quarantine_fill(
                symbol,
                start,
                at,
                "A confirmed fill was linked after its shadow label was learned. Reconcile before reuse.",
            )
        if old and old["status"] != "open" and not closed:
            return
        cols = [
            "ref",
            "owner",
            "symbol",
            "signal",
            "start",
            "entry_epoch",
            "expiry",
            "entry",
            "barrier",
            "buy_price",
            "payout",
            "currency",
            "tick_count",
            "commission",
            "status",
            "exit_epoch",
            "sell_price",
            "profit",
        ]
        values = (
            ref,
            b["owner_ref"],
            symbol,
            sid,
            start,
            entry_time,
            expiry,
            entry,
            barrier,
            buy,
            term(b.get("payout")),
            b.get("currency"),
            b.get("tick_count"),
            term(b.get("commission", b.get("commision"))),
            status,
            end if closed else None,
            sell if closed else None,
            term(b.get("profit")) if closed else None,
        )
        self.db.execute(
            f"INSERT INTO contracts({','.join(cols)}) VALUES({','.join('?' for _ in cols)}) ON CONFLICT(ref) DO UPDATE SET "
            + ",".join(f"{k}=coalesce(excluded.{k},contracts.{k})" for k in cols[3:]),
            values,
        )
        bid = term(b.get("bid_price"))
        mark = digest(pack([ref, epoch, spot, bid, sellable, status]))
        mark_row = self.db.execute(
            "INSERT OR IGNORE INTO contract_updates(ref,epoch,at,spot,bid,sellable,key) VALUES(?,?,?,?,?,?,?)",
            (ref, epoch, at, spot, bid, int(sellable), mark),
        )
        if sellable and bid is not None and mark_row.rowcount:
            contract = self.db.execute("SELECT * FROM contracts WHERE ref=?", (ref,)).fetchone()
            self.learner.mark_value(
                contract, mark_row.lastrowid, at, epoch, spot, bid, b.get("tick_passed")
            )
        for action, txid in b["tx_refs"].items():
            if action in ("buy", "sell") and txid:
                self.db.execute(
                    "INSERT OR IGNORE INTO transactions VALUES(?,?,?,?,?)",
                    (
                        txid,
                        ref,
                        action,
                        start if action == "buy" else end or epoch,
                        buy if action == "buy" else sell,
                    ),
                )
        if sid:
            self.db.execute(
                "INSERT OR IGNORE INTO decisions VALUES(?,?,?,?)",
                (sid, "taken", "confirmed_contract", at),
            )
        if closed:
            bound = sid or (old["signal"] if old else None)
            if bound:
                self.db.execute(
                    "INSERT OR IGNORE INTO learning_queue SELECT s.id FROM signals s JOIN outcomes o ON o.signal=s.id LEFT JOIN learning_targets t ON t.signal=s.id WHERE s.id=? AND s.eligible=1 AND t.signal IS NULL",
                    (bound,),
                )
            if bound and status in ("won", "lost"):
                learned = self.db.execute(
                    "SELECT y FROM learning_targets WHERE signal=?", (bound,)
                ).fetchone()
                if learned and learned[0] != int(status == "won"):
                    self._quarantine_fill(
                        symbol,
                        start,
                        at,
                        "Delayed settlement contradicts committed training evidence; review the linked fill.",
                    )
            self.learner.trade_autopsy(
                self.db.execute("SELECT * FROM contracts WHERE ref=?", (ref,)).fetchone(),
                int(at),
                self._version(int(at)),
            )

    def _quarantine_fill(self, symbol, start, at, message):
        if not self.store.meta("quarantined"):
            self.store.set_meta("quarantined", message)
            self.store.emit(
                symbol,
                window_start(start),
                "quarantine",
                int(at),
                self._version(int(at)),
                message,
                {"reason": "late_fill"},
                "quarantine:fill",
            )

    def _version(self, cutoff):
        return self.db.execute(
            "SELECT id FROM model_versions WHERE published<=? ORDER BY id DESC LIMIT 1", (cutoff,)
        ).fetchone()[0]

    def _model(self, version, w):
        key = version, w
        if key not in self.models:
            if len(self.models) > 4:
                self.models.clear()
            state = json.loads(
                self.db.execute(
                    "SELECT state FROM model_versions WHERE id=?", (version,)
                ).fetchone()[0]
            )
            self.models[key] = SurvivalModel(state, self.plan, w)
            self.models[key].decay_to(w)
        return self.models[key]

    def _advance(self, target):
        cursor = self.cursor
        if target <= cursor:
            return
        if not self.db.execute("SELECT 1 FROM markets LIMIT 1").fetchone():
            self.store.set_meta("sealed", target)
            return
        if target - cursor > max(1200, self.plan.max_horizon + 600):
            # A dark weekend must not materialise millions of fictional opportunities.
            last_boundary = window_start(cursor) + 300
            next_start = window_start(target)
            for row in self.db.execute("SELECT symbol FROM markets"):
                self._gap(row[0], cursor + 1, target, "unobserved_interval", target)
                self.store.emit(
                    row[0],
                    last_boundary,
                    "outage",
                    target,
                    self._version(cursor),
                    f"No observations between {cursor + 1} and {target}; no continuous-path inference.",
                    {
                        "from": cursor + 1,
                        "to": target,
                        "whole_unobserved_windows": max(0, (next_start - last_boundary) // 300),
                    },
                    f"gap:{row[0]}:{cursor}:{target}",
                )
            self._range(cursor + 1, last_boundary - 1)
            self.learner.settle(next_start)
            cursor = next_start - 1
        self._range(cursor + 1, target)
        self.store.set_meta("sealed", target)

    def _range(self, start, end):
        for epoch in range(start, end + 1):
            if epoch % 30 == 0:
                self.learner.settle(epoch)
            w = window_start(epoch)
            if epoch % 300 < 120 and epoch != w:
                continue
            frames = []
            for row in self.db.execute("SELECT * FROM markets ORDER BY symbol").fetchall():
                symbol = row["symbol"]
                manifest = self.db.execute(
                    "SELECT manifest,model FROM windows WHERE symbol=? AND w=?", (symbol, w)
                ).fetchone()
                if not manifest:
                    encoded = pack(
                        {
                            "pip": row["pip"],
                            "rows": json.loads(row["offers"]),
                            "since": row["since"],
                            "enabled": row["enabled"],
                        }
                    )
                    version = self._version(w)
                    self.db.execute(
                        "INSERT INTO windows(symbol,w,model,manifest) VALUES(?,?,?,?)",
                        (symbol, w, version, encoded),
                    )
                else:
                    encoded, version = manifest
                if epoch % 300 < 120:
                    continue
                key = symbol, encoded
                if key not in self.manifests:
                    m = json.loads(encoded)
                    self.manifests[key] = (
                        Market.from_deriv(symbol, m["pip"], m["rows"]),
                        m["since"],
                        m["enabled"],
                    )
                market, since, enabled = self.manifests[key]
                model = self._model(version, w)
                if epoch == w + 120 or not manifest:
                    self.db.execute(
                        """INSERT OR IGNORE INTO recon_prices SELECT symbol,?,tenor,offset,origin,count(*),avg((CAST(ask AS REAL)+?)/CAST(payout AS REAL)) FROM quotes WHERE symbol=? AND at>=? AND at<? AND state='quoted' AND currency=? AND CAST(stake AS REAL)=? AND spot_time<=at AND at-spot_time<=? GROUP BY tenor,offset,origin""",
                        (
                            w,
                            float(self.plan.cost),
                            symbol,
                            w,
                            w + 120,
                            self.plan.currency,
                            float(self.plan.stake),
                            self.plan.quote_ttl_s,
                        ),
                    )
                # A symbol first discovered mid-gate gets explicit missing-second rows.
                if not manifest:
                    for missed in range(w + 120, epoch):
                        self._slice(
                            market,
                            condition(symbol, missed, [], since, [], self.plan.max_gap_s),
                            model,
                            False,
                        )
                ticks = [
                    Tick(r[0], quantity(r[1]), r[2], r[3])
                    for r in self.db.execute(
                        "SELECT epoch,price,at,id FROM ticks WHERE symbol=? AND epoch BETWEEN ? AND ? AND at<=? ORDER BY epoch,id",
                        (symbol, w, epoch, epoch),
                    )
                ]
                gaps = self.db.execute(
                    "SELECT start,end FROM gaps WHERE symbol=? AND start<=? AND end>=? AND at<=?",
                    (symbol, epoch, w, epoch),
                ).fetchall()
                f = condition(symbol, epoch, ticks, since, gaps, self.plan.max_gap_s)
                frames.append(
                    (
                        market,
                        f,
                        model,
                        enabled
                        and row["enabled"]
                        and row["pip"] == str(market.pip)
                        and json.loads(row["offers"]) == market_rows(market),
                    )
                )
            shocks = {
                m.symbol
                for m, f, _, _ in frames
                if f.quality == "ok" and f.vol_ratio is not None and f.vol_ratio >= 2.5
            }
            for m, f, model, enabled in frames:
                self._slice(m, replace(f, cross_shock=bool(shocks - {m.symbol})), model, enabled)

    def _slice(self, market, frame, model, enabled):
        epoch = frame.epoch
        w = window_start(epoch)
        qbook = {}
        for q in self.db.execute(
            "SELECT * FROM quotes WHERE symbol=? AND at BETWEEN ? AND ? ORDER BY at,id",
            (market.symbol, epoch - self.plan.quote_ttl_s, epoch),
        ):
            qbook[q["tenor"], q["offset"], q["target"]] = q
        fid = self.db.execute(
            "INSERT INTO features(symbol,w,epoch,data) VALUES(?,?,?,?)",
            (market.symbol, w, epoch, pack(frame.json())),
        ).lastrowid
        rows = []
        quarantine = self.store.meta("quarantined")
        recon = {
            (r[0], r[1], r[2]): r[3]
            for r in self.db.execute(
                "SELECT tenor,offset,origin,mean_breakeven FROM recon_prices WHERE symbol=? AND w=?",
                (market.symbol, w),
            )
        }
        for cell in matrix_slice(market, epoch, self.plan):
            off = signed(cell.offset)
            score = model.predict(frame, market, cell)
            q = qbook.get((cell.tenor, off, w + 300 if cell.tenor == "aligned" else None))
            pricing = q["state"] if q else "unquoted_shadow"
            ev = lev = be = None
            if pricing == "quoted":
                if self.db.execute(
                    "SELECT 1 FROM gaps WHERE symbol=? AND start<=? AND end>=? AND at<=? LIMIT 1",
                    (market.symbol, epoch, q["at"], epoch),
                ).fetchone():
                    pricing = "interrupted_quote"
                elif (
                    q["spot_time"] is None
                    or not 0 <= epoch - q["spot_time"] <= self.plan.quote_ttl_s
                ):
                    pricing = "stale_quote"
                elif (
                    q["currency"] != self.plan.currency
                    or quantity(q["stake"]) != self.plan.stake
                    or (
                        q["expiry"]
                        and cell.kind == "seconds"
                        and q["expiry"] != epoch + cell.length
                    )
                    or (q["start"] and q["start"] > epoch)
                ):
                    pricing = "terms_mismatch"
                else:
                    ask = float(q["ask"])
                    payout = float(q["payout"])
                    cost = ask + float(self.plan.cost)
                    be = cost / payout
                    if score.p is not None:
                        ev = score.p * payout - cost
                    if score.lower is not None:
                        lev = score.lower * payout - cost
            eligible = enabled and cell.allowed and frame.quality == "ok" and score.p is not None
            veto = (
                "unsupported_contract"
                if not cell.allowed
                else "market_closed"
                if not enabled
                else frame.quality
                if frame.quality != "ok"
                else "expiry_guard"
                if frame.band == "guard"
                else "cross_asset_shock"
                if frame.cross_shock
                else pricing
                if pricing != "quoted"
                else "stake_cap"
                if quantity(q["ask"]) > self.plan.stake
                else "insufficient_evidence"
                if lev is None
                else "nonpositive_ev"
                if lev <= 0
                else None
            )
            if quarantine:
                veto = "quarantined"
                eligible = False
            rows.append(
                (
                    fid,
                    w,
                    market.symbol,
                    epoch - w,
                    cell.tenor,
                    off,
                    cell.kind,
                    cell.length,
                    int(eligible),
                    veto,
                    q["id"] if q else None,
                    pricing,
                    score.parent,
                    score.child,
                    score.fpt,
                    score.empirical,
                    score.hazard,
                    score.p,
                    score.lower,
                    ev,
                    lev,
                    be,
                    pack(archetypes(frame, cell)),
                    score.evidence_mass,
                    recon.get((cell.tenor, off, q["origin"])) if q else None,
                )
            )
        self.db.executemany(
            "INSERT INTO signals(frame,w,symbol,second,tenor,offset,kind,length,eligible,veto,quote,pricing,parent,child,fpt,empirical,hazard,p,lower_p,ev,lower_ev,breakeven,archetypes,evidence_mass,opening_breakeven) VALUES("
            + ",".join("?" for _ in range(25))
            + ")",
            rows,
        )


def replay(store, path):
    import hashlib

    with open(path, "rb") as f:
        source = "capture:" + hashlib.file_digest(f, "sha256").hexdigest()
    collector = DataCollector(store)
    batch = []
    last = None
    with open(path, encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            if not line.strip():
                continue
            r = json.loads(line)
            last = r["at"]
            batch.append(Record(r["kind"], last, r.get("data", {}), source, i, r.get("mono_ns")))
            if len(batch) == 128:
                collector.ingest(batch)
                batch = []
        collector.ingest(
            batch, through=max(collector.cursor, int(last)) if last is not None else None
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description="NOTOUCH read-only research worker")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("live", "replay", "report", "lessons", "matrix", "export"):
        p = sub.add_parser(name)
        p.add_argument("--db", default="var/research.sqlite3")
        p.add_argument("--plan", type=Path, help="JSON ResearchPlan; immutable for a given ledger")
        if name == "export":
            p.add_argument(
                "--plan-output",
                type=Path,
                help="Optionally create a new JSON plan file alongside the JSONL export",
            )
        if name == "report":
            p.add_argument("--symbol")
            p.add_argument("--window", type=int)
        if name == "matrix":
            p.add_argument("--symbol", required=True)
            p.add_argument("--epoch", type=int, required=True)
        if name == "replay":
            p.add_argument("capture", type=Path)
        if name == "live":
            p.add_argument(
                "--agents",
                action="store_true",
                help="Run the 20 local shadow specialists; journal on-time predictive votes. No orders or LLM calls.",
            )
            p.add_argument(
                "--symbol",
                action="append",
                help="Repeat to filter the discovered universe; default: all open NOTOUCH symbols",
            )
            p.add_argument(
                "--legacy",
                action="store_true",
                help="Use registered v3 instead of the public Options socket",
            )
            p.add_argument(
                "--account",
                action="store_true",
                help="Attach a read-only account session using a hidden local credential prompt",
            )
            p.add_argument("--quote-budget", type=int, default=1, choices=range(9), metavar="0..8")
        if name == "lessons":
            p.add_argument("--after", type=int, default=0)
    args = parser.parse_args(argv)
    plan = ResearchPlan.model_validate_json(args.plan.read_text()) if args.plan else None
    if args.command == "live":
        from research_feed import live_cli

        asyncio.run(live_cli(args, plan))
        return
    with ResearchStore(
        args.db, plan, read_only=args.command in ("lessons", "report", "matrix", "export")
    ) as store:
        if args.command == "replay":
            replay(store, args.capture)
        if args.command == "export":
            if args.plan_output:
                with args.plan_output.open("x", encoding="utf-8") as f:
                    print(store.plan.model_dump_json(indent=2), file=f)
            for event in store.capture():
                print(pack(event))
        elif args.command == "matrix":
            for cell in store.tensor(args.symbol, args.epoch):
                print(pack(cell))
        elif args.command == "report" and args.window is not None:
            row = store.db.execute(
                "SELECT report FROM autopsies WHERE symbol=? AND w=?", (args.symbol, args.window)
            ).fetchone()
            if row is None:
                raise ValueError("Window not found or still open")
            print(
                pack(
                    {
                        "autopsy": json.loads(row[0]),
                        "seconds": store.trace(args.symbol, args.window),
                    }
                )
            )
        elif args.command == "lessons":
            for lesson in store.lessons(args.after):
                print(pack(lesson))
        else:
            counts = {
                t: store.db.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                for t in (
                    "windows",
                    "ticks",
                    "features",
                    "signals",
                    "quotes",
                    "controls",
                    "outcomes",
                    "learning_targets",
                    "contracts",
                    "lessons_outbox",
                )
            }
            print(
                pack(
                    {
                        "counts": counts,
                        "model_version": store.db.execute(
                            "SELECT MAX(id) FROM model_versions"
                        ).fetchone()[0],
                        "realized_by_owner": store.outcomes_by_currency(),
                        "watermark": int(store.meta("sealed", -1)),
                        "quarantine": store.meta("quarantined"),
                        "latest_lessons": [
                            r[0]
                            for r in store.db.execute(
                                "SELECT message FROM lessons_outbox ORDER BY id DESC LIMIT 3"
                            )
                        ],
                    }
                )
            )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (ValueError, KeyError, TypeError) as exc:
        sys.exit(f"Invalid research input ({type(exc).__name__}). Check the capture and plan.")
