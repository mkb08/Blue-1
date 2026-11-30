"""Optional material-change commentary. Language output cannot vote, price, size, veto or order."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import TYPE_CHECKING

from brain_router import BrainUnavailable, CognitiveBrainRouter
from config import Settings
from research_store import pack

if TYPE_CHECKING:
    from agents_notouch import Panel


# Positive allowlist for data leaving the desk. In particular, no account balances,
# proposal IDs, contract refs, P&L, raw position marks, private lessons or rows.
PUBLIC_METRICS = frozenset(
    (
        "elapsed",
        "remaining",
        "band",
        "opening_complete",
        "opening_ticks",
        "upper_reversal",
        "lower_reversal",
        "discovered",
        "open_markets",
        "rankable",
        "distance",
        "sigma",
        "horizon_seconds",
        "no_jump_survival",
        "base_cells",
        "priced_eligible",
        "unquoted",
        "velocity_toward",
        "acceleration_toward",
        "confirmed_toward",
        "mode_traverses",
        "unbroken_extreme_traverses",
        "one_second_survival_change",
        "compressed",
        "regime",
        "volatility_ratio",
        "hurst",
        "retrieved",
        "window_equivalent_mass",
        "measured_peers",
        "shocked",
        "stressed_survival",
        "effective_windows",
        "windows",
        "priced",
        "advisory_only",
        "families",
        "family_spread",
        "eligible_for_debate",
        "validation_blocks",
        "priced_windows",
    )
)


class AnalystNotes:
    def __init__(self, router: CognitiveBrainRouter, *, interval_s=30.0, timeout_s=4.0):
        if not (0 < interval_s <= 3600 and 0 < timeout_s <= 60):
            raise ValueError("Invalid note budget")
        self.router = router
        self.interval = interval_s
        self.timeout = timeout_s
        self.seen = OrderedDict()
        self.busy = set()

    async def explain(self, panel: Panel, agent: int):
        from agents_notouch import ROSTER

        if type(agent) is not int or not 1 <= agent <= 20:
            raise ValueError("Unknown agent")
        role = ROSTER[agent - 1]
        op = panel.opinions[agent - 1]
        snapshot = panel.fingerprint
        key = panel.symbol, agent
        material = (
            panel.window,
            panel.model_hash,
            panel.policy_hash,
            op.metrics().get("regime"),
            min(9, int(op.p_survive * 10)) if op.p_survive is not None else None,
            panel.phase,
            panel.offset,
            panel.tenor,
            op.status,
            op.reason,
        )
        base = {"agent": agent, "snapshot": snapshot, "advisory_only": True}
        if key in self.busy:
            return dict(base, status="in_flight")
        prior = self.seen.get(key)
        now = time.monotonic()
        if prior and (prior[1] == material or now - prior[0] < self.interval):
            return dict(base, status="suppressed")
        self.seen[key] = now, material
        self.seen.move_to_end(key)
        if len(self.seen) > 512:
            self.seen.popitem(last=False)
        metrics = {f.key: f.value for f in op.facts if f.key in PUBLIC_METRICS}
        metrics.update(status=op.status, reason=op.reason)
        req = {
            "snapshot": snapshot,
            "role": role.name,
            "contract_type": "NOTOUCH",
            "symbol": panel.symbol,
            "phase": panel.phase,
            "epoch": panel.epoch,
            "facts": metrics,
        }
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["snapshot", "observation", "limitation", "cited_fact"],
            "properties": {
                "snapshot": {"type": "string", "enum": [snapshot]},
                "cited_fact": {"type": "string", "enum": sorted(metrics)},
                "observation": {"type": "string", "minLength": 1, "maxLength": 360},
                "limitation": {"type": "string", "minLength": 1, "maxLength": 240},
            },
        }
        self.busy.add(key)
        try:
            async with asyncio.timeout(self.timeout):
                reply = await self.router.generate(
                    pack(req),
                    schema,
                    system=f"{role.mandate} Explain only this frozen tool result and one limitation. No orders, overrides or invented measurements.",
                )
            return dict(
                base,
                status="annotation",
                provider=reply.provider,
                model=reply.model,
                observation=reply.data["observation"],
                limitation=reply.data["limitation"],
                cited_fact=reply.data["cited_fact"],
            )
        except (BrainUnavailable, TimeoutError):
            return dict(base, status="unavailable")
        finally:
            self.busy.discard(key)


async def explain_cli(panel, agent):
    async with CognitiveBrainRouter(Settings.load()) as router:
        return await AnalystNotes(router).explain(panel, agent)
