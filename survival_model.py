"""Frozen prequential predictions and window-normalised online updates. No execution policy."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass

import numpy as np
from scipy.special import betaincinv, erfcx, expit, log_ndtr

from window_clock_and_matrix import Cell, Frame, Market, ResearchPlan, archetypes

EPS = 1e-7
BINS = 4


def first_passage(distance, drift, sigma, horizon):
    """One-sided survival for an arithmetic Wiener process, in price/second units."""
    if distance <= 0:
        return 0.0
    if horizon <= 0:
        return 1.0
    if sigma == 0:
        return float(max(0.0, drift * horizon) < distance)
    if sigma < 0:
        raise ValueError("Negative volatility")
    scale = sigma * math.sqrt(horizon)
    a = (distance - drift * horizon) / scale
    b = (distance + drift * horizon) / scale
    left = float(log_ndtr(a))
    if b >= 0:
        # Exp(2md/s²) * Phi(-b) without ever forming the exploding exponential.
        right = -0.5 * a * a + math.log(float(erfcx(b / math.sqrt(2))) / 2)
    else:
        right = 2 * (drift / sigma) * (distance / sigma) + float(log_ndtr(-b))
    return max(0.0, min(1.0, math.exp(left) * -math.expm1(min(0.0, right - left))))


def context(market: Market, frame: Frame, cell: Cell):
    # Shared parent evidence is subtracted for this child before shrinkage.
    parent = f"{market.family}|{frame.regime}|{cell.side}|{cell.kind}"
    distance_bucket = math.floor(math.log2(float(abs(cell.offset) / market.pip)))
    child = f"{market.symbol}|{parent}|{distance_bucket}|{frame.band}|{cell.tenor}|{math.floor(math.log2(cell.length))}"
    tags = archetypes(frame, cell)
    return parent, child + "|" + ",".join(tags)


def clip(x, low=-4.0, high=4.0):
    return min(high, max(low, x))


def predictive_credibility(log_weights, participants):
    """Normalise window-frozen Hedge credit over the participating predictors only."""
    weights = {
        i: math.exp(clip(log_weights.get(i, 0.0), -20.0, 0.0)) for i in sorted(set(participants))
    }
    total = sum(weights.values())
    return {i: w / total for i, w in weights.items()}


def design(frame, offset, horizon):
    sigma = frame.sigma
    drift = frame.velocity * (1 if offset > 0 else -1)
    std = max(1e-12, sigma * math.sqrt(horizon))
    d = abs(float(offset))
    x = (
        1.0,
        clip(math.log(max(d / std, 1e-8))),
        clip(drift * horizon / std),
        clip(math.log(max(frame.vol_ratio if frame.vol_ratio is not None else 1, 1e-8))),
        2 * ((frame.hurst if frame.hurst is not None else 0.5) - 0.5),
        float(frame.cross_shock),
    )
    return d, drift, sigma, x


def hazards(frame, offset, horizon, jump_rate, theta):
    d, m, s, x = design(frame, offset, horizon)
    prev = 1.0
    path = []
    remaining = 1.0
    for j in range(BINS):
        t = horizon * (j + 1) / BINS
        surv = first_passage(d, m, s, t) * math.exp(-jump_rate * t)
        base = clip(1 - surv / max(prev, 1e-300), EPS, 1 - EPS)
        xx = (*x, j / (BINS - 1) - 0.5)
        h = float(
            expit(math.log(base / (1 - base)) + sum(a * b for a, b in zip(theta, xx, strict=True)))
        )
        path.append((h, xx))
        remaining *= 1 - h
        prev = surv
    return prev, remaining, path


@dataclass(frozen=True)
class Estimate:
    parent: str
    child: str
    fpt: float | None
    empirical: float
    hazard: float | None
    p: float | None
    lower: float | None
    evidence_mass: float


def calibration(blocks, w, embargo, min_windows):
    """Fit blend on older prequential cohorts; estimate its error on disjoint later cohorts."""
    rows = sorted(
        (int(k), v) for k, v in blocks.items() if int(k) + 300 + embargo <= w and v[0] > 0
    )
    if len(rows) < min_windows:
        return 0.5, None
    validation = rows[len(rows) // 2 :]
    training = [v for k, v in rows if k + 300 + embargo <= validation[0][0]]
    if len(training) < 2 or len(validation) < 2:
        return 0.5, None
    den = sum(r[2] / r[0] for r in training)
    weight = clip(sum(r[1] / r[0] for r in training) / den, 0.0, 1.0) if den > 1e-10 else 0.5
    # Block bootstrap of *window-level* residuals. A block never jumps a missing window.
    length = max(2, round(len(validation) ** (1 / 3)))
    chains = []
    for i, (k, _) in enumerate(validation):
        block = []
        for j, (later, r) in enumerate(validation[i : i + length]):
            if later != k + 300 * j:
                break
            block.append((r[3] - weight * r[4] - (1 - weight) * r[5]) / r[0])
        chains.append(block)
    rng = random.Random(w)
    means = []
    for _ in range(128):
        sample = []
        while len(sample) < len(validation):
            sample.extend(rng.choice(chains))
        means.append(sum(sample[: len(validation)]) / len(validation))
    return weight, min(0.0, float(np.quantile(means, 0.05)))


class SurvivalModel:
    def __init__(self, state: dict, plan: ResearchPlan, asof: int):
        self.state = state
        self.plan = plan
        self.parents = state.setdefault("parents", {})
        self.children = state.setdefault("children", {})
        self.theta = state.setdefault("theta", [0.0] * 7)
        self.hedge = state.setdefault("hedge", {})
        self.blocks = state.setdefault("blocks", {})
        self.w, self.haircut = calibration(self.blocks, asof, plan.max_horizon, plan.min_windows)
        self.priors = {}
        self.gram = np.array(state.get("quote_gram", np.zeros((5, 5))), dtype=float)
        self.reward = np.array(state.get("quote_reward", np.zeros(5)), dtype=float)
        self.inv = np.linalg.inv(self.gram + np.eye(5))

    @staticmethod
    def quote_features(frame, offset, length, fpt):
        return np.array(
            [
                1.0,
                1.0 if offset > 0 else -1.0,
                min(1.0, math.log1p(length) / 7),
                fpt,
                clip((frame.vol_ratio or 1.0) - 1, -2.0, 2.0) if frame is not None else 0.0,
            ]
        )

    def priority(self, frame, cell, fpt):
        x = self.quote_features(frame, cell.offset, cell.length, fpt)
        return float(x @ self.inv @ self.reward + 0.5 * math.sqrt(max(0.0, x @ self.inv @ x)))

    def posterior(self, parent, child):
        if child not in self.priors:
            py, pn = self.parents.get(parent, (0.0, 0.0))
            cy, cn, share_y, share_n = self.children.get(child, (0.0, 0.0, 0.0, 0.0))
            parent_mean = (1 + max(0.0, py - share_y)) / (2 + max(0.0, pn - share_n))
            a = self.plan.prior_strength * parent_mean + cy
            b = self.plan.prior_strength * (1 - parent_mean) + max(0.0, cn - cy)
            self.priors[child] = (a / (a + b), float(betaincinv(a, b, 0.05)), cn)
        return self.priors[child]

    def predict(self, frame, market, cell):
        parent, child = context(market, frame, cell)
        emp, lo, n = self.posterior(parent, child)
        if (
            frame.sigma is None
            or frame.velocity is None
            or (cell.kind == "ticks" and not frame.tick_rate)
        ):
            return Estimate(parent, child, None, emp, None, None, None, n)
        horizon = cell.length if cell.kind == "seconds" else cell.length / frame.tick_rate
        fpt, haz, _ = hazards(frame, cell.offset, horizon, self.plan.jump_rate, self.theta)
        p = self.w * emp + (1 - self.w) * haz
        lcb = (
            None
            if n < self.plan.min_windows or self.haircut is None
            else clip(self.w * lo + (1 - self.w) * haz + self.haircut, 0.0, p)
        )
        return Estimate(parent, child, fpt, emp, haz, p, lcb, n)

    def decay_to(self, at):
        current = at // 300
        last = self.state.get("decay_clock", current)
        factor = self.plan.decay ** max(0, current - last)
        if factor < 1:
            self.gram *= factor
            self.reward *= factor
            self.inv = np.linalg.inv(self.gram + np.eye(5))
            for table in (self.parents, self.children):
                for row in table.values():
                    for i in range(len(row)):
                        row[i] *= factor
            for table in self.hedge.values():
                for a in table:
                    table[a] *= factor
        self.state["decay_clock"] = current

    def observe(self, s, frame, outcome, group_sizes, votes, gradient):
        # Denominators are fixed over ALL eligible origin-window cells, including pending
        # outcomes. Late rolling labels can't give a cohort a second unit of evidence.
        y = int(outcome["state"] == "survived")
        ng, np_, nc = group_sizes
        a = self.parents.setdefault(s["parent"], [0.0, 0.0])
        c = self.children.setdefault(s["child"], [0.0, 0.0, 0.0, 0.0])
        a[0] += y / np_
        a[1] += 1 / np_
        c[0] += y / nc
        c[1] += 1 / nc
        c[2] += y / np_
        c[3] += 1 / np_
        h = s["length"] if s["kind"] == "seconds" else s["length"] / frame.tick_rate
        _, _, path = hazards(frame, float(s["offset"]), h, self.plan.jump_rate, self.theta)
        final = (
            BINS - 1
            if y
            else -1
            if outcome["event_fraction"] is None
            else min(BINS - 1, max(0, math.ceil(outcome["event_fraction"] * BINS) - 1))
        )
        for j, (haz, x) in enumerate(path[: final + 1]):
            for k, v in enumerate(x):
                gradient[k] += (haz - int(not y and j == final)) * v / ng
        e, haz, p = s["empirical"], s["hazard"], clip(s["p"], EPS, 1 - EPS)
        vals = (
            1,
            (e - haz) * (y - haz),
            (e - haz) ** 2,
            y,
            e,
            haz,
            (p - y) ** 2,
            (s["fpt"] - y) ** 2,
            -math.log(p if y else 1 - p),
        )
        if outcome.get("hold_pnl") is not None and s["ask"] is not None:
            x = self.quote_features(frame, float(s["offset"]), s["length"], s["fpt"])
            self.gram += np.outer(x, x) / ng
            self.reward += x * clip(float(outcome["hold_pnl"]) / float(s["ask"]), -1.0, 3.0) / ng
        block = self.blocks.setdefault(str(s["w"]), [0.0] * len(vals))
        for i, v in enumerate(vals):
            block[i] += v / ng
        weights = self.hedge.setdefault(frame.regime, {})
        for agent, v, nvotes in votes:
            weights[str(agent)] = max(
                -20.0, weights.get(str(agent), 0.0) - 0.5 * (v - y) ** 2 / nvotes
            )

    def finish(self, gradient, mass):
        for i, g in enumerate(gradient):
            self.theta[i] = clip(self.theta[i] - 0.05 * (clip(g) + 0.001 * self.theta[i] * mass))
        self.state["quote_gram"] = self.gram.tolist()
        self.state["quote_reward"] = self.reward.tolist()
        for key in sorted(self.blocks, key=int)[:-512]:
            del self.blocks[key]
        self.priors.clear()

    def credibility(self, regime, participants):
        return predictive_credibility(
            {int(i): w for i, w in self.hedge.get(regime, {}).items()}, participants
        )
