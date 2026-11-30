"""Generate a SYNTHETIC prequential capture: `python -m examples.make_agent_replay`.

The simulated desk finishes one report within the receipt second and another too
late. Never use these fixture timings to backfill votes on a real capture.
"""

from pathlib import Path

from agent_feedback import receipt_for
from agents_notouch import review
from data_collector import DataCollector, Record
from examples.make_replay import START, records
from research_store import ResearchStore, pack
from window_clock_and_matrix import ResearchPlan


def agent_records():
    epoch = START + 120
    original = [r for r in records() if r["kind"] != "vote"]
    plan = ResearchPlan.model_validate_json(
        Path(__file__).with_name("research-plan.json").read_text()
    )
    with ResearchStore(":memory:", plan) as store:
        collector = DataCollector(store)
        prefix = [
            Record(r["kind"], r["at"], r["data"], "fixture", i)
            for i, r in enumerate(original)
            if r["at"] <= epoch
        ]
        collector.ingest(prefix, through=epoch)
        rounds = [
            {
                "kind": "agent_round",
                "at": epoch + delay,
                "data": receipt_for(review(store, "R_10", epoch, tenor="10s", offset=offset)),
            }
            for offset, delay in [("+0.20", 0.25), ("+0.02", 1.25)]
        ]
    yield from sorted([*original, *rounds], key=lambda r: r["at"])


if __name__ == "__main__":
    for record in agent_records():
        print(pack(record))
