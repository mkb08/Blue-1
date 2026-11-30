"""Bounded, offline tests of hypotheses on prior M5 clusters; never mutate the champion."""

from __future__ import annotations

import math
from collections import defaultdict
from statistics import fmean, stdev

from scipy.stats import t as student

from agent_evidence import Episode


def purged(rows):
    # No label may run into the *conditioning* of the next sampled window.
    # Use observed tick-horizon endpoints, not a mean seconds-per-tick guess.
    kept = []
    last = -1
    for r in rows:
        if r.w > last:
            kept.append(r)
            last = max(r.w + 299, r.end)
    return kept


def sandbox(rows: tuple[Episode, ...], regime: str, origin: str | None, tags: tuple[str, ...] = ()):
    matched = [r for r in rows if r.regime == regime and r.tags == tags]
    peers = purged(matched)
    n = len(peers)
    counts_info = {"matched": len(matched), "overlaps_removed": len(matched) - n}
    if not n:
        return {
            **counts_info,
            "windows": 0,
            "blocks": 0,
            "effective_windows": 0.0,
            "survival": None,
            "lower": None,
            "priced": 0,
            "mean_quoted_pnl": None,
            "worst_clearance": None,
        }
    counts = defaultdict(int)
    for r in peers:
        counts[r.w // 900] += 1
    # Treat all observations in each 3-M5 time block as dependent. Descriptive
    # Wilson haircut using this effective count, not an i.i.d. cell p-value.
    ess = n * n / sum(x * x for x in counts.values())
    p = sum(r.survived for r in peers) / n
    z = 1.644853626951
    lower = (p + z * z / (2 * ess) - z * math.sqrt(p * (1 - p) / ess + z * z / (4 * ess * ess))) / (
        1 + z * z / ess
    )
    priced = [
        float(r.pnl)
        for r in peers
        if r.pnl is not None and origin is not None and r.origin == origin
    ]
    return {
        **counts_info,
        "windows": n,
        "blocks": len(counts),
        "effective_windows": ess,
        "survival": p,
        "lower": max(0.0, lower),
        "priced": len(priced),
        "mean_quoted_pnl": fmean(priced) if priced else None,
        "worst_clearance": min(r.clearance for r in peers),
    }


# Fixed small neighbourhood of the existing positive lower-EV rule. Each change
# can only remove entries. No unpriced alternatives, new stakes or evolved vetoes.
MUTATIONS = ((0.0, False), (0.02, False), (0.05, False), (0.0, True), (0.02, True), (0.05, True))


def _payoff(r, threshold, avoid_expansion):
    take = (
        r.veto is None
        and r.edge is not None
        and r.edge > float(r.ask) * threshold
        and not (avoid_expansion and r.regime == "expanded")
    )
    return float(r.pnl / r.ask) if take else 0.0, int(take)


def _fitness(rows, rule):
    blocks = defaultdict(list)
    equity = peak = drawdown = 0.0
    taken = changed = 0
    for r in rows:
        ret, hit = _payoff(r, *rule)
        base, was = _payoff(r, *MUTATIONS[0])
        blocks[r.w // 900].append(ret - base)
        equity += ret
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        taken += hit
        changed += hit != was
    means = [fmean(x) for x in blocks.values()]
    lower = None
    if len(means) >= 2:
        lower = fmean(means) - float(
            student.ppf(1 - 0.05 / (len(MUTATIONS) - 1), len(means) - 1)
        ) * stdev(means) / math.sqrt(len(means))
    return {
        "paired_lower": lower,
        "max_drawdown_units": drawdown,
        "blocks": len(means),
        "taken": taken,
        "changed": changed,
        "windows": len(rows),
    }


def challenge(history, origin, min_windows, embargo):
    rows = purged(
        r
        for r in history
        if r.pnl is not None and r.ask and r.origin == origin and r.edge is not None
    )
    if len(rows) < 2 * min_windows:
        return "too_few_priced_windows", {"priced_windows": len(rows)}
    test = rows[len(rows) * 3 // 5 :]
    train = [r for r in rows if r.w + 300 + embargo < test[0].w and r.w // 900 < test[0].w // 900]
    info = {
        "train_windows": len(train),
        "validation_windows": len(test),
        "embargo_seconds": embargo,
        "challengers": len(MUTATIONS) - 1,
    }
    if min(len(train), len(test)) < min_windows:
        return "insufficient_purged_fold", info
    ranked = []
    for rule in MUTATIONS[1:]:
        f = _fitness(train, rule)
        if f["blocks"] >= 3 and f["taken"] and f["changed"] and f["paired_lower"] > 0:
            ranked.append((f["paired_lower"] - 0.01 * f["max_drawdown_units"] / len(train), rule))
    if not ranked:
        return "retain_baseline", info
    _, rule = max(ranked)
    score = _fitness(test, rule)
    reference = _fitness(test, MUTATIONS[0])
    info.update(
        min_lower_ev_per_ask=rule[0],
        avoid_expanded=rule[1],
        validation_lower=score["paired_lower"],
        validation_blocks=score["blocks"],
        validation_drawdown=score["max_drawdown_units"],
    )
    passes = (
        score["blocks"] >= 3
        and score["changed"]
        and score["taken"]
        and score["paired_lower"] > 0
        and score["max_drawdown_units"] <= reference["max_drawdown_units"]
    )
    return ("offline_review_only" if passes else "validation_failed"), info
