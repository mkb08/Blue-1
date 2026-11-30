"""Maturity-aware path replay, forensic lessons and transactional model publication."""

from __future__ import annotations

import bisect
import json
import math
from collections import defaultdict
from decimal import Decimal

from research_store import ResearchStore, digest, pack
from survival_model import SurvivalModel, first_passage
from window_clock_and_matrix import (
    Frame,
    Tick,
    condition,
    duration,
    kinematics,
    phase,
    quantity,
    uninterrupted,
    window_start,
)


def missing(reason):
    return {"state": "unknown", "reason": reason}


class IndexedPath:
    """Extrema segment tree with earliest-equality breach search in O(log n) per cell."""

    def __init__(self, ticks: list[Tick], gaps, max_gap, now):
        self.ticks = sorted(
            (t for t in ticks if t.at <= now and t.epoch <= now), key=lambda t: (t.epoch, t.seq)
        )
        self.times = [t.epoch for t in self.ticks]
        self.gaps = gaps
        self.max_gap = max_gap
        self.now = now
        self.breaks = [
            b for a, b in zip(self.times, self.times[1:], strict=False) if b - a > max_gap
        ]
        n = self.size = 1 << (max(1, len(self.ticks)) - 1).bit_length()
        self.low = [(Decimal("Infinity"), n)] * (2 * n)
        self.high = [(Decimal("Infinity"), n)] * (2 * n)
        for i, t in enumerate(self.ticks):
            self.low[n + i] = (t.price, i)
            self.high[n + i] = (-t.price, i)
        for i in range(n - 1, 0, -1):
            self.low[i] = min(self.low[2 * i], self.low[2 * i + 1])
            self.high[i] = min(self.high[2 * i], self.high[2 * i + 1])

    def _broken(self, start, end, first, last):
        return (
            any(a <= end and b >= start for a, b in self.gaps)
            or self.times[first] - start > self.max_gap
            or bisect.bisect_right(self.breaks, self.times[last])
            > bisect.bisect_right(self.breaks, self.times[first])
        )

    def measure(self, i, j, entry, barrier):
        upper = barrier > entry
        tree = self.high if upper else self.low
        threshold = -barrier if upper else barrier
        left, right = i + self.size, j + 1 + self.size
        front = []
        back = []
        while left < right:
            if left % 2:
                front.append(left)
                left += 1
            if right % 2:
                right -= 1
                back.append(right)
            left //= 2
            right //= 2
        nodes = front + back[::-1]
        _, closest = min(tree[k] for k in nodes)
        first = None
        for k in nodes:
            if tree[k][0] <= threshold:
                while k < self.size:
                    k = 2 * k if tree[2 * k][0] <= threshold else 2 * k + 1
                first = k - self.size
                break
        sign = 1 if upper else -1
        extreme = self.ticks[closest].price
        return {
            "state": "survived" if first is None else "touched",
            "barrier": str(barrier),
            "closest_epoch": self.times[closest],
            "clearance": str(sign * (barrier - extreme)),
            "mae": str(max(Decimal(0), sign * (extreme - entry))),
            "touch_epoch": self.times[first] if first is not None else None,
        }, first

    def shadow(self, start, offset, kind, length, tick_timeout):
        # Hypothetical spot entry = first exchange tick strictly after the decision second.
        # All same-second ticks are retained; tick 1 is the entry tick, not 1 second.
        i = bisect.bisect_right(self.times, start)
        if kind == "ticks":
            j = i + length - 1
            if j >= len(self.times):
                return (
                    missing("tick_horizon_gap")
                    if self.now >= start + tick_timeout
                    or any(a <= self.now and b >= start for a, b in self.gaps)
                    else None
                )
            end = self.times[j]
            witness = j
            if end > start + tick_timeout:
                return missing("tick_horizon_timeout")
        else:
            end = start + length
            if end > self.now:
                return None
            witness = bisect.bisect_right(self.times, end)
            j = witness - 1
            if witness == len(self.times):
                return missing("missing_expiry_witness") if self.now > end + self.max_gap else None
            if self.times[witness] - end > self.max_gap:
                return missing("expiry_gap")
        if i > j:
            return missing("no_entry_tick")
        if self._broken(start, end, i, witness):
            return missing("incomplete_path")
        entry = self.ticks[i].price
        result, first = self.measure(i, j, entry, entry + offset)
        result.update(
            entry_epoch=self.times[i],
            end_epoch=end,
            event_fraction=None
            if first is None
            else (first - i + 1) / length
            if kind == "ticks"
            else (self.times[first] - start) / length,
        )
        return result

    def actual_ticks(self, start, count, entry, barrier, timeout):
        if None in (start, entry, barrier) or entry == barrier:
            return missing("missing_contract_terms")
        i, reason = self.entry_index(start, entry)
        if i is None:
            return missing(reason)
        j = i + count - 1
        if j >= len(self.times):
            return (
                missing("tick_horizon_gap") if self.now >= start + timeout else {"state": "pending"}
            )
        if self.times[j] - start > timeout or self._broken(start, self.times[j], i, j):
            return missing("incomplete_path")
        return self.measure(i, j, entry, barrier)[0]

    def entry_index(self, start, entry):
        matches = [
            i
            for i in range(
                bisect.bisect_left(self.times, start), bisect.bisect_right(self.times, start)
            )
            if self.ticks[i].price == entry
        ]
        return (
            (matches[0], None)
            if len(matches) == 1
            else (None, "ambiguous_entry_tick" if matches else "missing_entry_tick")
        )

    def actual(self, start, end, entry, barrier):
        if None in (start, end, entry, barrier) or entry == barrier:
            return missing("missing_contract_terms")
        if end > self.now:
            return {"state": "pending"}
        i, reason = self.entry_index(start, entry)
        if i is None:
            return missing(reason)
        k = bisect.bisect_right(self.times, end)
        if k == len(self.times) and self.now <= end + self.max_gap:
            return {"state": "pending"}
        if (
            i >= k
            or k >= len(self.times)
            or self.times[k] - end > self.max_gap
            or self._broken(start, end, i, k)
        ):
            return missing("incomplete_path")
        return self.measure(i, k - 1, entry, barrier)[0]


class LearningEngine:
    def __init__(self, store: ResearchStore):
        self.store = store
        self.db = store.db
        self.plan = store.plan

    def path(self, symbol, start, until, now):
        ticks = [
            Tick(r["epoch"], Decimal(r["price"]), r["at"], r["id"])
            for r in self.db.execute(
                "SELECT id,epoch,price,at FROM ticks WHERE symbol=? AND epoch BETWEEN ? AND ? AND at<=? ORDER BY epoch,id",
                (symbol, start, until, now),
            )
        ]
        gaps = [
            tuple(r)
            for r in self.db.execute(
                "SELECT start,end FROM gaps WHERE symbol=? AND start<=? AND end>=? AND at<=?",
                (symbol, until, start, now),
            )
        ]
        return IndexedPath(ticks, gaps, self.plan.max_gap_s, now)

    def _denominators(self, w):
        parents = defaultdict(int)
        children = {}
        total = 0
        for p, c, n in self.db.execute(
            "SELECT parent,child,COUNT(*) FROM signals WHERE w=? AND eligible=1 GROUP BY parent,child",
            (w,),
        ):
            parents[p] += n
            children[c] = n
            total += n
        return total, parents, children

    def settle(self, now):
        """Called inside the writer transaction, at deterministic exchange-clock checkpoints."""
        latest = self.db.execute(
            "SELECT id,state FROM model_versions ORDER BY id DESC LIMIT 1"
        ).fetchone()
        model = SurvivalModel(json.loads(latest["state"]), self.plan, now)
        model.decay_to(now)
        grad = [0.0] * 7
        mass = 0.0
        counts = {}
        changed = []
        quarantined = self.store.meta("quarantined")
        windows = self.db.execute(
            "SELECT * FROM windows WHERE w+300<=? AND finished=0 ORDER BY w,symbol", (now,)
        ).fetchall()
        for win in windows:
            symbol, w = win["symbol"], win["w"]
            new = 0
            pending = self.db.execute(
                """SELECT s.*,q.ask,q.payout FROM signals s LEFT JOIN quotes q ON q.id=s.quote LEFT JOIN outcomes o ON o.signal=s.id WHERE s.symbol=? AND s.w=? AND o.signal IS NULL ORDER BY s.id""",
                (symbol, w),
            ).fetchall()
            path = self.path(
                symbol, w, min(now, w + 300 + self.plan.max_horizon + self.plan.max_gap_s + 1), now
            )
            insert = []
            to_learn = []
            for s in pending:
                out = (
                    missing("unsupported_contract")
                    if s["veto"] == "unsupported_contract"
                    else path.shadow(
                        w + s["second"],
                        Decimal(s["offset"]),
                        s["kind"],
                        s["length"],
                        self.plan.tick_timeout_s,
                    )
                )
                if out is None:
                    continue
                new += 1
                if out["state"] != "unknown" and s["pricing"] == "quoted":
                    out["hold_pnl"] = str(
                        (quantity(s["payout"]) if out["state"] == "survived" else Decimal(0))
                        - quantity(s["ask"])
                        - self.plan.cost
                    )
                if (
                    s["eligible"]
                    and not any(a <= w + s["second"] and b >= w for a, b in path.gaps)
                    and s["p"] is not None
                    and (
                        out["state"] != "unknown"
                        or self.db.execute(
                            "SELECT 1 FROM contracts WHERE signal=?", (s["id"],)
                        ).fetchone()
                    )
                ):
                    to_learn.append((s["id"],))
                insert.append(
                    (
                        s["id"],
                        *(
                            out.get(k)
                            for k in (
                                "state",
                                "reason",
                                "entry_epoch",
                                "end_epoch",
                                "barrier",
                                "closest_epoch",
                                "clearance",
                                "mae",
                                "touch_epoch",
                                "event_fraction",
                                "hold_pnl",
                            )
                        ),
                        now,
                    )
                )
            self.db.executemany("INSERT INTO outcomes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", insert)
            self.db.executemany("INSERT OR IGNORE INTO learning_queue VALUES(?)", to_learn)
            finished = new == len(pending)
            self.db.execute(
                "UPDATE windows SET closed=1,finished=? WHERE symbol=? AND w=?",
                (int(finished), symbol, w),
            )
            if new or not win["closed"]:
                changed.append((symbol, w))
        # Settle broker outcomes separately from shadow labels. Open linked contracts
        # wait for broker truth. A sold contract is *not* a Bernoulli win.
        fresh = []
        frames = {}
        votes = defaultdict(list)
        if not quarantined:
            touched_windows = set(changed)
            candidates = self.db.execute(
                """SELECT s.*,o.state,o.event_fraction,o.hold_pnl,q.ask,c.status,c.ref FROM signals s JOIN outcomes o ON o.signal=s.id LEFT JOIN quotes q ON q.id=s.quote LEFT JOIN contracts c ON c.signal=s.id LEFT JOIN learning_targets t ON t.signal=s.id WHERE s.id IN (SELECT signal FROM learning_queue) AND t.signal IS NULL AND s.eligible=1 AND s.p IS NOT NULL AND (o.state!='unknown' OR c.status IN ('won','lost','sold')) AND (c.status IS NULL OR c.status NOT IN ('open','cancelled')) ORDER BY s.w,s.id"""
            )
            for s in candidates:
                state = s["state"]
                fraction = s["event_fraction"]
                source = "shadow"
                pnl = s["hold_pnl"]
                if s["status"] in ("won", "lost"):
                    source = "settlement"
                    state = "survived" if s["status"] == "won" else "touched"
                    if state != s["state"]:
                        fraction = None
                        pnl = None
                elif s["status"] == "sold":
                    actual = self.db.execute(
                        "SELECT report FROM trade_autopsies WHERE ref=?", (s["ref"],)
                    ).fetchone()
                    hold = json.loads(actual[0])["shadow_hold_to_expiry"] if actual else {}
                    if hold.get("state") not in ("touched", "survived"):
                        continue
                    state = hold["state"]
                    source = "followup"
                    pnl = None
                    fraction = None
                if s["w"] not in counts:
                    counts[s["w"]] = self._denominators(s["w"])
                ng, parents, children = counts[s["w"]]
                if s["frame"] not in frames:
                    frames[s["frame"]] = Frame(
                        **json.loads(
                            self.db.execute(
                                "SELECT data FROM features WHERE id=?", (s["frame"],)
                            ).fetchone()[0]
                        )
                    )
                if s["w"] not in votes:
                    by_id = defaultdict(list)
                    for sid, agent, p, den in self.db.execute(
                        "SELECT v.signal,v.agent,v.p,count(*) OVER(PARTITION BY v.agent,json_extract(f.data,'$.regime')) FROM votes v JOIN signals s ON s.id=v.signal JOIN features f ON f.id=s.frame WHERE s.w=? AND s.eligible=1",
                        (s["w"],),
                    ):
                        by_id[sid].append((agent, p, den))
                    votes[s["w"]] = by_id
                model.observe(
                    s,
                    frames[s["frame"]],
                    {"state": state, "event_fraction": fraction, "hold_pnl": pnl},
                    (ng, parents[s["parent"]], children[s["child"]]),
                    votes[s["w"]][s["id"]],
                    grad,
                )
                if (s["symbol"], s["w"]) not in touched_windows:
                    changed.append((s["symbol"], s["w"]))
                    touched_windows.add((s["symbol"], s["w"]))
                fresh.append((s["id"], int(state == "survived"), source, now))
                mass += 1 / ng
        version = latest["id"]
        if mass:
            model.finish(grad, mass)
            encoded = pack(model.state)
            version = self.db.execute(
                "INSERT INTO model_versions(published,hash,state) VALUES(?,?,?)",
                (now, digest(encoded), encoded),
            ).lastrowid
        self.db.executemany(
            "INSERT INTO learning_targets VALUES(?,?,?,?,?)", ((*row, version) for row in fresh)
        )
        self.db.executemany("DELETE FROM learning_queue WHERE signal=?", ((r[0],) for r in fresh))
        self.controls(now)
        for symbol, w in changed:
            self.autopsy(symbol, w, now, version)
        # Financial results never stand in for survival labels (especially after a sale).
        rows = self.db.execute(
            """SELECT c.* FROM contracts c LEFT JOIN trade_autopsies t ON t.ref=c.ref WHERE c.status!='open' AND (t.ref IS NULL OR json_extract(t.report,'$.pending')=1)"""
        ).fetchall()
        for row in rows:
            self.trade_autopsy(row, now, version)
        return version

    def controls(self, now):
        # Reconnaissance has NO executable cells. Priced early probes are a separate
        # shadow control cohort for the timing hypothesis, never positive training rewards.
        qs = self.db.execute(
            """SELECT q.* FROM quotes q LEFT JOIN controls c ON c.quote=q.id WHERE q.id IN (SELECT quote FROM control_queue) AND c.quote IS NULL AND q.state='quoted' AND CAST(q.at AS INTEGER)%300<120 AND q.at<=? ORDER BY q.at""",
            (now,),
        )
        paths = {}
        for q in qs:
            epoch = math.ceil(q["at"])
            w = window_start(epoch)
            sym = q["symbol"]
            if now < w + 300:
                continue
            kind, n = duration(q["tenor"], epoch % 300)
            valid = (
                epoch % 300 < 120
                and q["currency"] == self.plan.currency
                and quantity(q["stake"]) == self.plan.stake
                and q["spot_time"] is not None
                and 0 <= epoch - q["spot_time"] <= self.plan.quote_ttl_s
                and (not q["target"] or q["target"] == w + 300)
                and (not q["expiry"] or kind == "ticks" or q["expiry"] == epoch + n)
            )
            if (sym, w) not in paths:
                paths[sym, w] = self.path(
                    sym, w, min(now, w + 300 + self.plan.max_horizon + self.plan.max_gap_s + 1), now
                )
            o = (
                paths[sym, w].shadow(
                    epoch, quantity(q["offset"]), kind, n, self.plan.tick_timeout_s
                )
                if valid
                else missing("invalid_terms")
            )
            if o is None:
                continue
            pnl = (
                None
                if o["state"] == "unknown"
                else str(
                    (quantity(q["payout"]) if o["state"] == "survived" else Decimal(0))
                    - quantity(q["ask"])
                    - self.plan.cost
                )
            )
            ticks = [t for t in paths[sym, w].ticks if t.epoch <= epoch and t.at <= epoch]
            gaps = paths[sym, w].gaps
            since = self.db.execute("SELECT since FROM markets WHERE symbol=?", (sym,)).fetchone()[
                0
            ]
            f = condition(sym, epoch, ticks, since, gaps, self.plan.max_gap_s)
            comparable = (
                since <= w
                and uninterrupted(ticks, w, epoch, self.plan.max_gap_s)
                and not any(a <= epoch and b >= w for a, b in gaps)
            )
            self.db.execute(
                "INSERT INTO controls VALUES(?,?,?,?,?,?,?,?)",
                (
                    q["id"],
                    w,
                    sym,
                    o["state"],
                    pnl,
                    now,
                    f.matching_regime if comparable else "unknown",
                    n,
                ),
            )
            self.db.execute("DELETE FROM control_queue WHERE quote=?", (q["id"],))

    def autopsy(self, symbol, w, now, version):
        rows = self.db.execute(
            """SELECT s.second,s.tenor,s.offset,s.eligible,s.veto,s.pricing,s.p,s.ev,s.lower_ev,s.fpt,s.empirical,o.state,o.hold_pnl,CASE WHEN c.ref IS NOT NULL THEN 'taken' ELSE d.verdict END AS verdict FROM signals s LEFT JOIN contracts c ON c.signal=s.id LEFT JOIN outcomes o ON o.signal=s.id LEFT JOIN decisions d ON d.signal=s.id WHERE s.symbol=? AND s.w=? ORDER BY s.second,s.id""",
            (symbol, w),
        )
        totals = defaultdict(int)
        best = None
        executable = None
        brier = baseline = loss = 0.0
        n = 0
        reliability = [[0, 0.0, 0] for _ in range(10)]
        bands = {}
        emp_loss = 0.0
        reasons = defaultdict(int)
        for s in rows:
            band = bands.setdefault(
                phase(s["second"]),
                {
                    "scored": 0,
                    "cells": 0,
                    "quoted": 0,
                    "unknown": 0,
                    "brier_sum": 0.0,
                    "ev_sum": 0.0,
                    "priced_with_ev": 0,
                },
            )
            band["cells"] += 1
            band["quoted"] += s["pricing"] == "quoted"
            band["unknown"] += s["state"] == "unknown"
            if s["veto"]:
                reasons[s["veto"]] += 1
            if s["ev"] is not None:
                band["ev_sum"] += s["ev"]
                band["priced_with_ev"] += 1
            state = s["state"] or "pending"
            totals[state] += 1
            totals["cells"] += 1
            totals[s["pricing"]] += 1
            totals[s["verdict"] or "not_traded"] += 1
            if s["verdict"] != "taken":
                totals["skipped_" + state] += 1
                if s["hold_pnl"] is not None and s["eligible"] and s["second"] < 296:
                    pnl = Decimal(s["hold_pnl"])
                    totals[
                        "skipped_quoted_gain"
                        if pnl > 0
                        else "skipped_quoted_loss"
                        if pnl < 0
                        else "skipped_quoted_flat"
                    ] += 1
            if s["hold_pnl"] is not None and s["eligible"] and s["second"] < 296:
                candidate = {
                    "second": s["second"],
                    "tenor": s["tenor"],
                    "offset": s["offset"],
                    "conditional_pnl": s["hold_pnl"],
                }
                if best is None or Decimal(s["hold_pnl"]) > Decimal(best["conditional_pnl"]):
                    best = candidate
                if (
                    s["veto"] is None
                    and s["lower_ev"] is not None
                    and s["lower_ev"] > 0
                    and s["verdict"] not in ("veto", "skip")
                    and (
                        executable is None
                        or Decimal(s["hold_pnl"]) > Decimal(executable["conditional_pnl"])
                    )
                ):
                    executable = candidate
            if s["eligible"] and state in ("touched", "survived") and s["p"] is not None:
                y = int(state == "survived")
                bucket = reliability[min(9, int(s["p"] * 10))]
                bucket[0] += 1
                bucket[1] += s["p"]
                bucket[2] += y
                band["scored"] += 1
                band["brier_sum"] += (s["p"] - y) ** 2
                emp_loss += (s["empirical"] - y) ** 2
                brier += (s["p"] - y) ** 2
                baseline += (s["fpt"] - y) ** 2
                loss -= math.log(max(1e-12, s["p"] if y else 1 - s["p"]))
                n += 1
        frame = self.db.execute(
            "SELECT data FROM features WHERE symbol=? AND w=? ORDER BY epoch LIMIT 1", (symbol, w)
        ).fetchone()
        conditioning = json.loads(frame[0]) if frame else {}
        tick_count = self.db.execute(
            "SELECT COUNT(*) FROM ticks WHERE symbol=? AND epoch>=? AND epoch<? AND at<=?",
            (symbol, w, w + 300, now),
        ).fetchone()[0]
        body = {
            "counts": dict(totals),
            "ticks": tick_count,
            "recon": {
                k: conditioning.get(k)
                for k in (
                    "recon_complete",
                    "opening_ticks",
                    "opening_high",
                    "opening_low",
                    "sigma_open",
                )
            },
            "hindsight_quoted": best,
            "hindsight_risk_admissible": executable,
            "scored_cells": n,
            "brier": brier / n if n else None,
            "fpt_brier": baseline / n if n else None,
            "log_loss": loss / n if n else None,
        }
        for band in bands.values():
            bs = band.pop("brier_sum")
            ev = band.pop("ev_sum")
            band["brier"] = bs / band["scored"] if band["scored"] else None
            band["mean_quoted_ev"] = ev / band["priced_with_ev"] if band["priced_with_ev"] else None
        body.update(
            veto_counts=dict(reasons),
            bands=bands,
            empirical_brier=emp_loss / n if n else None,
            reliability=[
                {"n": k, "mean_p": p / k, "survival": y / k} for k, p, y in reliability if k
            ],
            early_control=self.compare_early(symbol, w),
            no_trade_pnl="0",
            gap_count=self.db.execute(
                "SELECT count(*) FROM gaps WHERE symbol=? AND end>=? AND start<? AND at<=?",
                (symbol, w, w + 300, now),
            ).fetchone()[0],
            recon_quotes=[
                dict(r)
                for r in self.db.execute(
                    "SELECT tenor,offset,origin,samples,mean_breakeven FROM recon_prices WHERE symbol=? AND w=? ORDER BY tenor,offset,origin",
                    (symbol, w),
                )
            ],
        )
        message = (
            f"{symbol} M5 {w}: {totals['survived']} shadow paths survived, {totals['touched']} touched, {totals['unknown']} unknown, {totals['pending']} pending. "
            + (
                f"Best quoted hindsight second {best['second']} ({best['conditional_pnl']} conditional; not a fill)."
                if best
                else "No priced, comparable hindsight winner established."
            )
        )
        revision = self.db.execute(
            "SELECT revision FROM autopsies WHERE symbol=? AND w=?", (symbol, w)
        ).fetchone()
        rev = revision[0] + 1 if revision else 1
        self.db.execute(
            "INSERT OR REPLACE INTO autopsies VALUES(?,?,?,?)", (symbol, w, rev, pack(body))
        )
        self.store.emit(
            symbol,
            w,
            "window" if rev == 1 else "maturity",
            now,
            version,
            message,
            body,
            f"{symbol}:{w}:{rev}",
        )

    def compare_early(self, symbol, w):
        # Match only observed conditional returns at the same spot-start tenor,
        # duration, signed distance, market regime, quote origin and break-even bin.
        early = defaultdict(list)
        for row in self.db.execute(
            """SELECT q.tenor,q.offset,c.length,q.origin,c.regime,q.ask,q.payout,c.pnl FROM controls c JOIN quotes q ON q.id=c.quote WHERE c.symbol=? AND c.w=? AND c.pnl IS NOT NULL AND c.regime!='unknown' ORDER BY c.quote""",
            (symbol, w),
        ):
            key = (
                *tuple(row)[:5],
                int(20 * (quantity(row["ask"]) + self.plan.cost) / quantity(row["payout"])),
            )
            early[key].append(Decimal(row["pnl"]))
        pairs = []
        late = self.db.execute(
            """SELECT s.tenor,s.offset,s.length,q.origin,json_extract(f.data,'$.matching_regime'),s.breakeven,o.hold_pnl FROM signals s JOIN features f ON f.id=s.frame JOIN outcomes o ON o.signal=s.id JOIN quotes q ON q.id=s.quote WHERE s.symbol=? AND s.w=? AND s.eligible=1 AND s.pricing='quoted' AND s.second<296 AND o.hold_pnl IS NOT NULL ORDER BY s.second,s.id""",
            (symbol, w),
        )
        for row in late:
            key = (*tuple(row)[:5], math.floor(20 * row["breakeven"]))
            if early.get(key):
                pairs.append(Decimal(row["hold_pnl"]) - early[key].pop(0))
        return {
            "pairs": len(pairs),
            "mean_conditional_late_minus_early": str(sum(pairs) / len(pairs)) if pairs else None,
        }

    def mark_value(self, c, mark, at, epoch, spot, bid, ticks_passed):
        """As-of bid vs *hold-only* FPT benchmark. Entry stake is sunk; never a sell instruction."""
        if c["payout"] is None or quantity(c["payout"]) <= 0 or quantity(bid) < 0:
            return
        payout = float(c["payout"])
        p = None
        if spot is not None and c["entry"] is not None and c["barrier"] is not None:
            sign = 1 if quantity(c["barrier"]) > quantity(c["entry"]) else -1
            d = sign * (quantity(c["barrier"]) - quantity(spot))
            path = self.path(c["symbol"], epoch - 30, epoch, at)
            if (
                d > 0
                and not path.gaps
                and uninterrupted(path.ticks, epoch - 30, epoch, self.plan.max_gap_s)
            ):
                sigma, vel, rate = kinematics(path.ticks)
                horizon = (
                    (c["tick_count"] - ticks_passed) / rate
                    if c["tick_count"] and rate and ticks_passed is not None
                    else c["expiry"] - at
                    if not c["tick_count"] and c["expiry"]
                    else None
                )
                if sigma is not None and horizon and horizon > 0:
                    p = first_passage(float(d), sign * vel, sigma, horizon) * math.exp(
                        -self.plan.jump_rate * horizon
                    )
        self.db.execute(
            "INSERT INTO mark_values VALUES(?,?,?,?)",
            (mark, float(bid) / payout, p, p * payout if p is not None else None),
        )

    def trade_autopsy(self, c, now, version):
        start = c["start"]
        entry_time = c["entry_epoch"]
        end = c["exit_epoch"]
        expiry = c["expiry"]
        ref = c["ref"]
        entry = quantity(c["entry"]) if c["entry"] is not None else None
        barrier = quantity(c["barrier"]) if c["barrier"] is not None else None
        until = (
            max(
                (entry_time or start) + self.plan.tick_timeout_s
                if c["tick_count"]
                else expiry or start,
                end or start,
            )
            + self.plan.max_gap_s
            + 1
        )
        path = self.path(c["symbol"], entry_time or start, min(now, until), now)
        observed = path.actual(entry_time, end, entry, barrier)
        hold = (
            path.actual_ticks(entry_time, c["tick_count"], entry, barrier, self.plan.tick_timeout_s)
            if c["tick_count"]
            else path.actual(entry_time, expiry, entry, barrier)
        )
        policies = {}
        purchase = quantity(c["buy_price"]) if c["buy_price"] is not None else None
        marks = self.db.execute(
            "SELECT * FROM contract_updates WHERE ref=? AND sellable=1 AND bid IS NOT NULL AND epoch BETWEEN ? AND ? AND at<? ORDER BY at,id",
            (ref, entry_time or start, end or now, min(now + 1, end or now + 1)),
        ).fetchall()
        for thresholds in self.plan.policies[1:]:
            tp, near = (Decimal(str(x)) for x in thresholds)
            key = f"{tp}:{near}"
            result = None
            for m in marks:
                if any(a <= m["at"] and b >= start for a, b in path.gaps):
                    break
                if purchase is None or purchase <= 0:
                    break
                bid = quantity(m["bid"])
                reason = None
                if bid >= purchase * (1 + tp):
                    reason = "profit"
                elif (
                    m["spot"] is not None
                    and entry is not None
                    and barrier is not None
                    and barrier != entry
                    and (barrier - quantity(m["spot"])) / (barrier - entry) <= near
                ):
                    reason = "proximity"
                if reason:
                    result = {
                        "trigger": reason,
                        "epoch": m["epoch"],
                        "observed_bid": str(bid),
                        "conditional_pnl": str(bid - purchase - self.plan.cost),
                    }
                    break
            policies[key] = result  # null = not demonstrated, never a fabricated resale price
        profit = c["profit"]
        alt = None
        if profit is None and purchase is not None and c["sell_price"] is not None:
            profit = str(quantity(c["sell_price"]) - purchase)
        if c["signal"]:
            alt = self.db.execute(
                """SELECT s.second,o.hold_pnl FROM signals s JOIN outcomes o ON o.signal=s.id JOIN signals chosen ON chosen.id=? WHERE s.symbol=chosen.symbol AND s.w=chosen.w AND s.tenor=chosen.tenor AND s.offset=chosen.offset AND o.hold_pnl IS NOT NULL AND s.eligible=1 AND s.second<296 ORDER BY CAST(o.hold_pnl AS REAL) DESC,s.second LIMIT 1""",
                (c["signal"],),
            ).fetchone()
        w = window_start(start)
        pending = (
            hold["state"] == "pending"
            or observed["state"] == "pending"
            or (
                c["signal"] is not None
                and not self.db.execute(
                    "SELECT finished FROM windows WHERE symbol=? AND w=?", (c["symbol"], w)
                ).fetchone()[0]
            )
        )
        report = {
            "contract_ref": ref,
            "actual_status": c["status"],
            "actual_pnl": profit,
            "commission_reported": c["commission"],
            "currency": c["currency"],
            "to_exit": observed,
            "shadow_hold_to_expiry": hold,
            "bid_policy_replay": policies,
            "comparable_quoted_second": dict(alt) if alt else None,
            "pending": pending,
        }
        hold_pnl = None
        basis = None
        if c["status"] in ("won", "lost") and profit is not None:
            hold_pnl = quantity(profit) - self.plan.cost
            basis = "settlement"
        elif (
            hold["state"] in ("survived", "touched")
            and purchase is not None
            and c["payout"] is not None
        ):
            hold_pnl = (
                (quantity(c["payout"]) if hold["state"] == "survived" else Decimal(0))
                - purchase
                - self.plan.cost
            )
            basis = "observed_tick_followup"
        report.update(
            hold_basis=basis,
            hold_net=str(hold_pnl) if hold_pnl is not None else None,
            settlement_disagrees=(hold["state"] == "survived") != (c["status"] == "won")
            if c["status"] in ("won", "lost") and hold["state"] in ("survived", "touched")
            else None,
            sale_net_minus_hold=str(quantity(profit) - self.plan.cost - hold_pnl)
            if c["status"] == "sold" and profit is not None and hold_pnl is not None
            else None,
        )
        if hold_pnl is not None:
            for policy, observation in policies.items():
                if observation:
                    delta = str(quantity(observation["conditional_pnl"]) - hold_pnl)
                    observation["vs_hold"] = delta
                    last = self.db.execute(
                        "SELECT delta FROM exit_evidence WHERE ref=? AND policy=? ORDER BY observed DESC LIMIT 1",
                        (ref, policy),
                    ).fetchone()
                    if purchase and (not last or last[0] != delta):
                        self.db.execute(
                            "INSERT OR REPLACE INTO exit_evidence VALUES(?,?,?,?,?,?,?)",
                            (
                                ref,
                                policy,
                                c["symbol"],
                                w,
                                now,
                                delta,
                                float(Decimal(delta) / purchase),
                            ),
                        )
        encoded = pack(report)
        old = self.db.execute("SELECT report FROM trade_autopsies WHERE ref=?", (ref,)).fetchone()
        if old and old[0] == encoded:
            return
        self.db.execute("INSERT OR REPLACE INTO trade_autopsies VALUES(?,?)", (ref, encoded))
        self.store.emit(
            c["symbol"],
            w,
            "contract",
            now,
            version,
            f"Official {c['status']} result: {profit or 'unknown'} {c['currency'] or ''}. Hold-path evidence: {hold['state']}.",
            report,
            "contract:" + ref + ":" + digest(encoded),
        )
