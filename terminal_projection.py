"""Presentation projection shared by the private worker and credential-free fixture compiler."""

from __future__ import annotations

import json
from itertools import groupby

from agents_notouch import ROSTER
from window_clock_and_matrix import signed


def roster_view():
    return [
        {
            "id": r.number,
            "name": r.name,
            "family": r.family,
            "mandate": r.mandate,
            "predictive": r.predictive,
        }
        for r in ROSTER
    ]


def chart_series(ticks, start):
    # Preserve chronological OHLC for every observed exchange second. Bound the
    # browser payload to 1,200 points per M5; the raw WAL path is unchanged.
    points = []
    for epoch, group in groupby(ticks, key=lambda t: t.epoch):
        prices = [t.price for t in group]
        indices = {0, len(prices) - 1, prices.index(min(prices)), prices.index(max(prices))}
        points.extend([epoch - start, float(prices[i])] for i in sorted(indices))
    return points


def frame_view(x, panel, ruling):
    c = x.subject
    f = x.frame
    return {
        "symbol": x.symbol,
        "epoch": x.epoch,
        "window": x.clock.start,
        "second": x.clock.elapsed,
        "phase": x.clock.phase,
        "remaining": x.clock.remaining,
        "model": x.model_id,
        "hash": x.model_hash,
        "currency": x.plan.currency,
        "quality": f.quality,
        "regime": f.regime,
        "spot": f.spot,
        "high": f.path_high,
        "low": f.path_low,
        "openingHigh": f.opening_high,
        "openingLow": f.opening_low,
        "velocity": f.velocity,
        "sigma": f.sigma,
        "rate": f.tick_rate,
        "arrivals": len(x.ticks),
        "series": chart_series(x.ticks, x.clock.start),
        "maxGap": x.plan.max_gap_s,
        "gaps": [[a - x.clock.start, b - x.clock.start] for a, b in x.gaps],
        "subject": c.id if c else None,
        "matrixTotal": len(x.cells),
        "matrix": [
            {
                "id": v.id,
                "offset": signed(v.offset),
                "tenor": v.tenor,
                "pricing": v.pricing,
                "eligible": v.eligible,
                "p": v.p,
                "fpt": v.fpt,
                "lower": v.lower,
                "lev": v.lower_ev,
                "ev": v.ev,
                "ask": str(v.price.ask) if v.price else None,
                "payout": str(v.price.payout) if v.price else None,
                "veto": v.veto,
                "tags": list(v.tags),
            }
            for v in sorted(x.cells, key=lambda v: (v.id != panel.signal_id, v.offset, v.tenor))[
                :256
            ]
        ],
        "opinions": [
            {
                "agent": o.agent,
                "status": o.status,
                "reason": o.reason,
                "summary": o.summary,
                "p": o.p_survive,
                "facts": o.metrics(),
            }
            for o in panel.opinions
        ],
        "debate": ruling.public(),
        "snapshot": panel.fingerprint,
        "peers": [
            {"symbol": p.symbol, "open": p.open, "quality": p.quality, "ratio": p.vol_ratio}
            for p in x.peers
        ],
        "lessons": [
            {"kind": l.kind, "window": l.window, "version": l.version, "facts": dict(l.facts)}
            for l in x.lessons
        ],
    }


def learning_view(store, symbol, w):
    rows = store.db.execute(
        """WITH prior AS (SELECT w,version,at,payload,row_number() OVER(PARTITION BY w ORDER BY at DESC,id DESC) n FROM lessons_outbox WHERE symbol=? AND w<? AND at<=? AND kind IN ('window','maturity')) SELECT * FROM prior WHERE n=1 ORDER BY w DESC LIMIT 12""",
        (symbol, w, w),
    ).fetchall()
    out = []
    for r in rows:
        p = json.loads(r["payload"])
        c = p["counts"]
        out.append(
            {
                "window": r["w"],
                "version": r["version"],
                "scored": p["scored_cells"],
                "survived": c.get("survived", 0),
                "touched": c.get("touched", 0),
                "pending": c.get("pending", 0),
                "unknown": c.get("unknown", 0),
                "brier": p["brier"],
                "fptBrier": p["fpt_brier"],
                "gaps": p["gap_count"],
                "missed": c.get("skipped_quoted_gain", 0),
                "avoided": c.get("skipped_quoted_loss", 0),
                "control": p.get("early_control", {}),
            }
        )
    return out
