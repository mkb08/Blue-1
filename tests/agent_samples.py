"""Synthetic fixtures shared by the Phase 3 tests."""

from pathlib import Path

from data_collector import Record
from examples.make_replay import START
from window_clock_and_matrix import ResearchPlan

PLAN = ResearchPlan.model_validate_json(
    (Path(__file__).resolve().parents[1] / "examples/research-plan.json").read_text()
)
EPOCH = START + 120


def events(rows):
    return [
        Record(r["kind"], r["at"], r["data"], "test", i)
        for i, r in enumerate(sorted(rows, key=lambda r: r["at"]))
    ]


def op(panel, n):
    return panel.opinions[n - 1]
