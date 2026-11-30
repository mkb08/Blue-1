"""Small, credential-free exchange between the local agent desk and the sole ledger writer."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_store import digest, pack
from window_clock_and_matrix import quantity, signed, window_start

if TYPE_CHECKING:
    from agents_notouch import Panel

PREDICTIVE = frozenset({4, 7, 10, 11, 14})
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Ballot(Strict):
    agent: int = Field(ge=1, le=20)
    status: Literal["observe", "support", "oppose", "abstain", "veto"]
    reason: str = Field(pattern="^[a-z][a-z0-9_]{0,63}$")
    p: float | None = Field(ge=0, le=1)


class Receipt(Strict):
    protocol: Literal["notouch-agents/1"]
    symbol: str = Field(pattern="^[A-Za-z0-9_]{2,30}$")
    epoch: int = Field(ge=0, le=9999999999)
    tenor: str = Field(pattern=r"^(aligned|[1-9]\d{0,3}[smt])$")
    offset: str = Field(pattern=r"^[+-]\d+(\.\d+)?$", max_length=40)
    model: int = Field(ge=0)
    model_hash: Hash
    plan_hash: Hash
    policy_hash: Hash
    snapshot: Hash
    opinions: list[Ballot] = Field(min_length=20, max_length=20)

    @model_validator(mode="after")
    def roster(self):
        if (
            self.epoch % 300 < 120
            or signed(quantity(self.offset)) != self.offset
            or not quantity(self.offset)
        ):
            raise ValueError("Invalid NOTOUCH decision key")
        for i, o in enumerate(self.opinions, 1):
            if o.agent != i or (
                o.p is not None and (i not in PREDICTIVE or o.status in ("veto", "abstain"))
            ):
                raise ValueError("Invalid role or abstention in research panel")
        return self


def receipt_for(panel: Panel):
    if panel.signal_id is None:
        return None
    return {
        "protocol": panel.protocol,
        "symbol": panel.symbol,
        "epoch": panel.epoch,
        "tenor": panel.tenor,
        "offset": panel.offset,
        "model": panel.model_version,
        "model_hash": panel.model_hash,
        "plan_hash": panel.plan_hash,
        "policy_hash": panel.policy_hash,
        "snapshot": panel.fingerprint,
        "opinions": [
            {"agent": o.agent, "status": o.status, "reason": o.reason, "p": o.p_survive}
            for o in panel.opinions
        ],
    }


def record_receipt(store, b, at):
    """Called ONLY inside DataCollector.ingest's transaction, after sealing the frame."""
    db = store.db
    epoch = b["epoch"]
    symbol = b["symbol"]
    if at < epoch:
        raise ValueError("Agent panel predates its input")
    row = db.execute(
        """SELECT s.id,s.eligible,w.model,m.hash FROM features f JOIN signals s ON s.frame=f.id JOIN windows w ON w.symbol=f.symbol AND w.w=f.w JOIN model_versions m ON m.id=w.model WHERE f.symbol=? AND f.epoch=? AND s.tenor=? AND s.offset=?""",
        (symbol, epoch, b["tenor"], b["offset"]),
    ).fetchone()
    if not row:
        raise ValueError("Agent panel references a missing signal")
    if b["plan_hash"] != digest(store.plan.model_dump_json()) or (row["model"], row["hash"]) != (
        b["model"],
        b["model_hash"],
    ):
        raise ValueError("Agent panel version mismatch")
    state = "on_time"
    if at >= epoch + 1:
        state = "late"
    elif store.meta("quarantined"):
        state = "quarantine"
    elif not row["eligible"]:
        state = "ineligible"
    elif db.execute(
        "SELECT 1 FROM gaps WHERE symbol=? AND start<=? AND end>=? AND at<=? LIMIT 1",
        (symbol, at, window_start(epoch), at),
    ).fetchone():
        state = "interrupted"
    elif db.execute(
        "SELECT 1 FROM ticks WHERE symbol=? AND epoch>? AND at<=? LIMIT 1", (symbol, epoch, at)
    ).fetchone():
        state = "after_entry_tick"
    existing = db.execute(
        "SELECT 1 FROM agent_rounds WHERE signal=? AND state='on_time'", (row["id"],)
    ).fetchone()
    if state == "on_time" and existing:
        state = "duplicate"
    inserted = db.execute(
        "INSERT OR IGNORE INTO agent_rounds(signal,snapshot,at,state) VALUES(?,?,?,?)",
        (row["id"], b["snapshot"], at, state),
    )
    if not inserted.rowcount or state != "on_time":
        return
    credited = []
    for o in b["opinions"]:
        if (
            o["p"] is not None
            and db.execute(
                "INSERT OR IGNORE INTO votes VALUES(?,?,?,?)", (row["id"], o["agent"], o["p"], at)
            ).rowcount
        ):
            credited.append(o["agent"])
    db.execute(
        "UPDATE agent_rounds SET credited_agents=? WHERE signal=? AND snapshot=?",
        (pack(credited), row["id"], b["snapshot"]),
    )


def scorecard(store, before=None):
    """Prequential, window-balanced diagnostics for *this desk's credited* forecasts only."""
    from agent_evidence import consistent_read

    with consistent_read(store.db):
        watermark = float(store.meta("received", -1))
        now = watermark if before is None else min(before, watermark)
        if not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_rounds'"
        ).fetchone():
            return {"through": now, "receipts": {}, "agents": []}
        states = dict(
            store.db.execute(
                "SELECT state,count(*) FROM agent_rounds WHERE at<=? GROUP BY state", (now,)
            )
        )
        rows = store.db.execute(
            """WITH by_window AS (SELECT v.agent,s.symbol,s.w,count(*) forecasts,count(t.signal) resolved,
          avg((v.p-t.y)*(v.p-t.y)) brier,avg((s.fpt-t.y)*(s.fpt-t.y)) baseline
          FROM agent_rounds r JOIN json_each(r.credited_agents) j JOIN votes v ON v.signal=r.signal AND v.agent=j.value
          JOIN signals s ON s.id=v.signal LEFT JOIN learning_targets t ON t.signal=s.id AND t.observed<=:cutoff
          WHERE r.state='on_time' AND r.at<=:cutoff GROUP BY v.agent,s.symbol,s.w)
          SELECT agent,sum(forecasts) forecasts,sum(resolved) resolved,count(brier) scored_symbol_windows,
          avg(brier) window_brier,avg(baseline) same_sample_fpt_brier FROM by_window GROUP BY agent ORDER BY agent""",
            {"cutoff": now},
        )
        return {"through": now, "receipts": states, "agents": [dict(row) for row in rows]}
