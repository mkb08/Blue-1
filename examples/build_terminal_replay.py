"""Compile the public Meridian training tape from synthetic ticks, never from an operator DB.

python -m examples.build_terminal_replay --output terminal/replay.json
"""

from __future__ import annotations

import argparse
import json
import math
import random
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from agent_evidence import load_evidence
from agents_notouch import evaluate
from data_collector import DataCollector, Record
from research_store import ResearchStore
from terminal_projection import frame_view, learning_view, roster_view
from war_room_council import deliberate
from window_clock_and_matrix import ResearchPlan

W = int(datetime(2026, 11, 27, 9, tzinfo=UTC).timestamp())
N = 3
POINTS = (30, 60, 90, 119, 120, 135, 150, 165, 180, 195, 210, 225, 240, 255, 270, 285, 296, 299)
SYMBOLS = ("R_25", "R_10")
TENORS = ("aligned", "1m", "30s", "5t")
OFFSETS = ("-2.4", "-1.2", "-0.6", "+0.6", "+1.2", "+2.4")


def records():
    rng = random.Random(1831)
    rows = []
    prices = [1248.50, 1025.24]
    last = [0.0, 0.0]

    def add(k, at, b):
        rows.append(Record(k, W + at, b, "meridian-synthetic", len(rows)))

    for sym in SYMBOLS:
        offers = [
            {
                "contract_type": "NOTOUCH",
                "barriers": 1,
                "min_contract_duration": lo,
                "max_contract_duration": hi,
                "available_barriers": OFFSETS,
                "market": "synthetic_index",
            }
            for lo, hi in [("1s", "3m"), ("2t", "8t")]
        ]
        add("market", 0, {"symbol": sym, "pip": "0.01", "contracts": offers})
    for i in range(300 * (N + 1)):
        for j, sym in enumerate(SYMBOLS):
            t = i % 300
            s = 1 if j == 0 else 0.72
            last[j] = (
                last[j] * 0.42
                + rng.gauss(0, 0.13) * s
                + math.sin((i + 18 * j) / 14) * 0.052
                + (0.026 if t < 150 else -0.013)
            )
            prices[j] += last[j]
            spot = f"{prices[j]:.2f}"
            add("tick", i, {"symbol": sym, "epoch": W + i, "price": spot})
            # Scripted public price observations at these receipts; not an achievable live sampling rate.
            if (t >= 115 and t % 15 in (13, 14)) or t in (70, 118, 194, 254, 295, 298):
                for k, off in enumerate(OFFSETS):
                    tenor = TENORS[(i // 15 + k + j) % 4]
                    payout = Decimal("1.12") + Decimal(
                        str(round(0.48 / float(abs(Decimal(off))) + 0.06 * ((k + i) % 3), 2))
                    )
                    add(
                        "quote",
                        i + 0.1 + k * 0.02,
                        {
                            "symbol": sym,
                            "offset": off,
                            "tenor": tenor,
                            "target": W + i - t + 300 if tenor == "aligned" else None,
                            "ask": "1.00",
                            "payout": str(payout),
                            "stake": "1",
                            "currency": "USD",
                            "spot_time": W + i,
                            "spot": spot,
                            "id": f"{len(rows):032x}",
                            "origin": "capture",
                        },
                    )
    return sorted(rows, key=lambda r: r.at)


def build():
    plan = ResearchPlan(tenors=TENORS, min_windows=12)
    w = W + 300 * N
    with ResearchStore(":memory:", plan) as store:
        c = DataCollector(store)
        rows = records()
        for i in range(0, len(rows), 180):
            c.ingest(rows[i : i + 180])
        c.ingest([], through=w + 299)
        frames = {}
        learning = {}
        for sym in SYMBOLS:
            frames[sym] = []
            learning[sym] = learning_view(store, sym, w)
            for sec in POINTS:
                x = load_evidence(store, sym, w + sec)
                p = evaluate(x)
                frames[sym].append(frame_view(x, p, deliberate(x, p)))
    return {
        "brand": "Meridian M5",
        "source": "synthetic_replay",
        "window": w,
        "defaultSecond": 195,
        "roster": roster_view(),
        "learning": learning,
        "frames": frames,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(build(), allow_nan=False, separators=(",", ":")) + "\n")
