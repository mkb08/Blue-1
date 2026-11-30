"""Single-owner SQLite WAL ledger. Prices/offsets/money use decimal text, never SQL REAL sums."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from pathlib import Path

from window_clock_and_matrix import ResearchPlan


def pack(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


DDL = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ingest(source TEXT, seq INTEGER, at REAL NOT NULL, hash TEXT NOT NULL, kind TEXT NOT NULL, mono_ns INTEGER, data TEXT NOT NULL, PRIMARY KEY(source,seq));
CREATE INDEX IF NOT EXISTS agent_market_journal ON ingest(json_extract(data,'$.symbol'),at) WHERE kind IN ('market','inactive');
CREATE INDEX IF NOT EXISTS agent_poc_journal ON ingest(json_extract(data,'$.contract_ref'),at) WHERE kind='contract';
CREATE TABLE IF NOT EXISTS markets(symbol TEXT PRIMARY KEY, since REAL NOT NULL, pip TEXT NOT NULL, offers TEXT NOT NULL, enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ticks(id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, epoch INTEGER NOT NULL, price TEXT NOT NULL, at REAL NOT NULL, mono_ns INTEGER, source TEXT NOT NULL, seq INTEGER NOT NULL, UNIQUE(source,seq));
CREATE INDEX IF NOT EXISTS tick_path ON ticks(symbol,epoch,id);
CREATE TABLE IF NOT EXISTS gaps(id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, start REAL NOT NULL, end REAL NOT NULL, at REAL NOT NULL, reason TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS discontinuities ON gaps(symbol,end,start);
CREATE TABLE IF NOT EXISTS quotes(id INTEGER PRIMARY KEY, symbol TEXT, tenor TEXT, offset TEXT, target INTEGER, at REAL, state TEXT NOT NULL, reason TEXT, broker_id TEXT, spot_time INTEGER, spot TEXT, start INTEGER, expiry INTEGER, ask TEXT, payout TEXT, currency TEXT, stake TEXT, propensity REAL, origin TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS quote_book ON quotes(symbol,at);
CREATE TABLE IF NOT EXISTS model_versions(id INTEGER PRIMARY KEY, published INTEGER NOT NULL, hash TEXT NOT NULL, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS windows(symbol TEXT, w INTEGER, model INTEGER NOT NULL REFERENCES model_versions(id), manifest TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0, finished INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(symbol,w));
CREATE INDEX IF NOT EXISTS open_horizons ON windows(finished,w);
CREATE TABLE IF NOT EXISTS recon_prices(symbol TEXT,w INTEGER,tenor TEXT,offset TEXT,origin TEXT,samples INTEGER,mean_breakeven REAL,PRIMARY KEY(symbol,w,tenor,offset,origin));
CREATE TABLE IF NOT EXISTS features(id INTEGER PRIMARY KEY, symbol TEXT, w INTEGER, epoch INTEGER, data TEXT NOT NULL, UNIQUE(symbol,epoch), FOREIGN KEY(symbol,w) REFERENCES windows(symbol,w));
CREATE TABLE IF NOT EXISTS signals(id INTEGER PRIMARY KEY, frame INTEGER NOT NULL REFERENCES features(id), w INTEGER NOT NULL, symbol TEXT NOT NULL, second INTEGER NOT NULL, tenor TEXT NOT NULL, offset TEXT NOT NULL, kind TEXT NOT NULL, length INTEGER NOT NULL, eligible INTEGER NOT NULL, veto TEXT, quote INTEGER REFERENCES quotes(id), pricing TEXT NOT NULL, parent TEXT NOT NULL, child TEXT NOT NULL, fpt REAL, empirical REAL, hazard REAL, p REAL, lower_p REAL, ev REAL, lower_ev REAL, breakeven REAL, archetypes TEXT NOT NULL,evidence_mass REAL NOT NULL,opening_breakeven REAL, UNIQUE(frame,tenor,offset));
CREATE INDEX IF NOT EXISTS pending_window ON signals(symbol,w,second);
CREATE INDEX IF NOT EXISTS cluster_size ON signals(w,eligible,parent,child);
CREATE TABLE IF NOT EXISTS votes(signal INTEGER REFERENCES signals(id), agent INTEGER, p REAL NOT NULL, at REAL NOT NULL, PRIMARY KEY(signal,agent));
CREATE TABLE IF NOT EXISTS agent_rounds(signal INTEGER REFERENCES signals(id),snapshot TEXT NOT NULL,at REAL NOT NULL,state TEXT NOT NULL,credited_agents TEXT NOT NULL DEFAULT '[]',PRIMARY KEY(signal,snapshot));
CREATE TABLE IF NOT EXISTS decisions(signal INTEGER PRIMARY KEY REFERENCES signals(id), verdict TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS outcomes(signal INTEGER PRIMARY KEY REFERENCES signals(id), state TEXT NOT NULL, reason TEXT, entry_epoch INTEGER, end_epoch INTEGER, barrier TEXT, closest_epoch INTEGER, clearance TEXT, mae TEXT, touch_epoch INTEGER, event_fraction REAL, hold_pnl TEXT, resolved INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS learning_targets(signal INTEGER PRIMARY KEY REFERENCES signals(id), y INTEGER NOT NULL, source TEXT NOT NULL, observed INTEGER NOT NULL, version INTEGER NOT NULL REFERENCES model_versions(id));
CREATE TABLE IF NOT EXISTS learning_queue(signal INTEGER PRIMARY KEY REFERENCES signals(id));
CREATE TABLE IF NOT EXISTS control_queue(quote INTEGER PRIMARY KEY REFERENCES quotes(id));
CREATE TABLE IF NOT EXISTS controls(quote INTEGER PRIMARY KEY REFERENCES quotes(id), w INTEGER, symbol TEXT, state TEXT, pnl TEXT, resolved INTEGER,regime TEXT, length INTEGER);
CREATE TABLE IF NOT EXISTS autopsies(symbol TEXT, w INTEGER, revision INTEGER NOT NULL, report TEXT NOT NULL, PRIMARY KEY(symbol,w));
CREATE TABLE IF NOT EXISTS lessons_outbox(id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, w INTEGER NOT NULL, kind TEXT NOT NULL, at INTEGER NOT NULL, version INTEGER NOT NULL REFERENCES model_versions(id), message TEXT NOT NULL, payload TEXT NOT NULL, key TEXT NOT NULL UNIQUE);
CREATE INDEX IF NOT EXISTS agent_lessons ON lessons_outbox(symbol,kind,at);
CREATE TABLE IF NOT EXISTS consumers(name TEXT PRIMARY KEY,last_id INTEGER NOT NULL);
-- Execution evidence is separate from forecasts: keyed by salted opaque references, not account IDs.
CREATE TABLE IF NOT EXISTS contracts(ref TEXT PRIMARY KEY, owner TEXT NOT NULL, symbol TEXT NOT NULL, signal INTEGER REFERENCES signals(id), start INTEGER NOT NULL, entry_epoch INTEGER, expiry INTEGER, entry TEXT, barrier TEXT, buy_price TEXT, payout TEXT, currency TEXT,tick_count INTEGER,commission TEXT, status TEXT NOT NULL, exit_epoch INTEGER, sell_price TEXT, profit TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_linked_fill ON contracts(signal) WHERE signal IS NOT NULL;
CREATE TABLE IF NOT EXISTS contract_updates(id INTEGER PRIMARY KEY, ref TEXT NOT NULL REFERENCES contracts(ref), epoch INTEGER NOT NULL, at REAL NOT NULL, spot TEXT, bid TEXT, sellable INTEGER NOT NULL, key TEXT NOT NULL UNIQUE);
CREATE INDEX IF NOT EXISTS bid_path ON contract_updates(ref,epoch,id);
CREATE TABLE IF NOT EXISTS mark_values(mark INTEGER PRIMARY KEY REFERENCES contract_updates(id), breakeven REAL, hold_only_fpt REAL, hold_only_value REAL);
CREATE TABLE IF NOT EXISTS transactions(tx TEXT PRIMARY KEY, ref TEXT NOT NULL REFERENCES contracts(ref), action TEXT NOT NULL, epoch INTEGER NOT NULL, amount TEXT);
CREATE TABLE IF NOT EXISTS exit_evidence(ref TEXT REFERENCES contracts(ref), policy TEXT, symbol TEXT, w INTEGER, observed INTEGER, delta TEXT, relative_delta REAL NOT NULL, PRIMARY KEY(ref,policy,observed));
CREATE TABLE IF NOT EXISTS trade_autopsies(ref TEXT PRIMARY KEY REFERENCES contracts(ref), report TEXT NOT NULL);
"""


class ResearchStore:
    def __init__(self, path: str | Path, plan: ResearchPlan | None = None, *, read_only=False):
        self.lease = None
        if read_only:
            self.db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
            self.db.row_factory = sqlite3.Row
            try:
                self.plan = ResearchPlan.model_validate_json(self.meta("plan"))
            except BaseException:
                self.db.close()
                raise
            return
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            # Separate SQLite lock file: process-lifetime lease released on crash,
            # without blocking WAL readers or requiring a platform-specific flock.
            self.lease = sqlite3.connect(str(path) + ".writer.sqlite3", timeout=0)
            try:
                self.lease.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError:
                self.lease.close()
                raise ValueError("Another writer owns this research ledger") from None
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError("Unsupported research ledger version")
            self.db.executescript(DDL)
            with self.db:
                stored = self.meta("plan")
                if stored is None:
                    self.plan = plan or ResearchPlan()
                    self.set_meta("plan", self.plan.model_dump_json())
                    self.set_meta("salt", secrets.token_hex(32))
                    self.db.execute("PRAGMA user_version=1")
                    self.db.execute(
                        "INSERT INTO model_versions VALUES(0,-1,?,'{}')", (digest("{}"),)
                    )
                else:
                    self.plan = ResearchPlan.model_validate_json(stored)
                    if plan is not None and plan != self.plan:
                        raise ValueError(
                            "Experiment plan mismatch: use the original plan or a new database"
                        )
        except BaseException:
            self.close()
            raise

    def meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key, value):
        self.db.execute(
            "INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def pseudonym(self, *parts):
        return hmac.new(
            bytes.fromhex(self.meta("salt")), pack(parts).encode(), "sha256"
        ).hexdigest()

    def capture(self):
        """Ordered, replayable journal. Local financial data even though identities are opaque."""
        rows = self.db.execute("SELECT kind,at,mono_ns,data FROM ingest ORDER BY rowid")
        sealed = int(self.meta("sealed", -1))
        last = None
        for kind, at, ns, body in rows:
            last = at
            yield {"kind": kind, "at": at, "mono_ns": ns, "data": json.loads(body)}
        if last is not None and last < sealed:
            yield {"kind": "advance", "at": sealed, "data": {}}

    def lessons(self, after=0, limit=100):
        rows = self.db.execute(
            "SELECT id,symbol,w,kind,at,version,message,payload FROM lessons_outbox WHERE id>? ORDER BY id LIMIT ?",
            (after, min(1000, max(1, limit))),
        )
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    def poll(self, consumer):
        row = self.db.execute("SELECT last_id FROM consumers WHERE name=?", (consumer,)).fetchone()
        return self.lessons(row[0] if row else 0)

    def acknowledge(self, consumer, lesson_id):
        if not self.db.execute("SELECT 1 FROM lessons_outbox WHERE id=?", (lesson_id,)).fetchone():
            raise ValueError("Unknown lesson")
        with self.db:
            self.db.execute(
                "INSERT INTO consumers VALUES(?,?) ON CONFLICT(name) DO UPDATE SET last_id=MAX(last_id,excluded.last_id)",
                (consumer, lesson_id),
            )

    def emit(self, symbol, w, kind, at, version, message, payload, key):
        self.db.execute(
            "INSERT OR IGNORE INTO lessons_outbox(symbol,w,kind,at,version,message,payload,key) VALUES(?,?,?,?,?,?,?,?)",
            (symbol, w, kind, at, version, message, pack(payload), key),
        )

    def history(self, symbol, before, second, offset, tenor, regime=None, limit=500):
        """Only preceding, mature and comparable last-three-minute observations."""
        return [
            dict(r)
            for r in self.db.execute(
                """SELECT s.w,o.state,o.clearance,o.mae,o.hold_pnl,s.p,s.ev,s.pricing FROM signals s JOIN outcomes o ON s.id=o.signal JOIN features f ON f.id=s.frame WHERE s.symbol=? AND s.w+300<=? AND o.resolved<? AND s.second=? AND s.offset=? AND s.tenor=? AND s.eligible=1 AND o.state IN ('survived','touched') AND (? IS NULL OR json_extract(f.data,'$.regime')=?) ORDER BY s.w DESC LIMIT ?""",
                (
                    symbol,
                    before,
                    before,
                    second,
                    offset,
                    tenor,
                    regime,
                    regime,
                    max(1, min(limit, 500)),
                ),
            )
        ]

    def best_cell(self, symbol, epoch):
        if self.meta("quarantined"):
            return None
        row = self.db.execute(
            """SELECT s.* FROM signals s JOIN features f ON f.id=s.frame LEFT JOIN decisions d ON d.signal=s.id WHERE f.symbol=? AND f.epoch=? AND s.veto IS NULL AND coalesce(d.verdict,'shortlist') NOT IN ('skip','veto') AND s.lower_ev>0 ORDER BY s.lower_ev DESC,s.id LIMIT 1""",
            (symbol, epoch),
        ).fetchone()
        return dict(row) if row else None

    def exit_history(self, symbol, policy, before):
        """Per-window return difference of observed bid triggers vs holding. No policy promotion."""
        rows = self.db.execute(
            """WITH available AS (SELECT w,relative_delta,row_number() OVER(PARTITION BY ref,policy ORDER BY observed DESC) AS rev FROM exit_evidence WHERE symbol=? AND policy=? AND observed<? AND w+300<=?) SELECT w,avg(relative_delta) FROM available WHERE rev=1 GROUP BY w ORDER BY w DESC LIMIT 500""",
            (symbol, policy, before, before),
        ).fetchall()
        n = len(rows)
        return {
            "windows": n,
            "mean_excess_return": sum(r[1] for r in rows) / n if n else None,
            "underpowered": n < self.plan.min_windows,
            "quarantined": bool(self.meta("quarantined")),
        }

    def support(self, signal, before):
        """Descriptive window-level support for the exact child; no i.i.d. cell counting."""
        child = self.db.execute("SELECT child FROM signals WHERE id=?", (signal,)).fetchone()
        if child is None:
            raise ValueError("Unknown signal")
        weights = [
            learned / total * self.plan.decay ** max(0, (before - w) // 300 - 1)
            for w, total, learned in self.db.execute(
                "SELECT s.w,count(*),count(t.signal) FROM signals s LEFT JOIN learning_targets t ON t.signal=s.id AND t.observed<=? WHERE s.child=? AND s.w+300<=? AND s.eligible=1 GROUP BY s.w HAVING count(t.signal)>0",
                (before, child[0], before),
            )
        ]
        mass = sum(weights)
        return {
            "windows": len(weights),
            "decayed_mass": mass,
            "kish_ess": mass**2 / sum(w * w for w in weights) if weights else 0.0,
            "quarantined": bool(self.meta("quarantined")),
        }

    def outcomes_by_currency(self):
        """Realised contract P&L only; never sum shadow returns, currencies or accounts."""
        from decimal import Decimal

        curves = {}
        for key, cur, pnl in self.db.execute(
            "SELECT owner,currency,profit FROM contracts WHERE status!='open' AND exit_epoch IS NOT NULL AND profit IS NOT NULL AND currency IS NOT NULL ORDER BY exit_epoch,ref"
        ):
            total, peak, dd, n = curves.get((key, cur), (Decimal(0), Decimal(0), Decimal(0), 0))
            total += Decimal(pnl)
            peak = max(peak, total)
            curves[key, cur] = (total, peak, max(dd, peak - total), n + 1)
        return [
            {
                "owner_ref": owner,
                "currency": cur,
                "contracts": n,
                "realized_pnl": str(total),
                "max_closed_drawdown": str(dd),
            }
            for (owner, cur), (total, _, dd, n) in curves.items()
        ]

    def tensor(self, symbol, epoch):
        """Expand the sparse exit-policy axis on demand, without multiplying Bernoulli labels."""
        rows = self.db.execute(
            """SELECT s.*,f.data,q.ask,q.payout,o.state,o.mae,o.clearance,o.hold_pnl,t.report FROM signals s JOIN features f ON f.id=s.frame LEFT JOIN quotes q ON q.id=s.quote LEFT JOIN outcomes o ON o.signal=s.id LEFT JOIN contracts c ON c.signal=s.id LEFT JOIN trade_autopsies t ON t.ref=c.ref WHERE f.symbol=? AND f.epoch=? ORDER BY s.id""",
            (symbol, epoch),
        )
        for row in rows:
            base = dict(row)
            report = json.loads(base.pop("report") or "{}")
            base["features"] = json.loads(base.pop("data"))
            base["archetypes"] = json.loads(base["archetypes"])
            base["quarantined"] = bool(self.meta("quarantined"))
            for policy in self.plan.policies:
                k = "hold" if policy is None else f"{policy[0]}:{policy[1]}"
                exit_mark = report.get("bid_policy_replay", {}).get(k)
                yield {
                    **base,
                    "exit_policy": k,
                    "resale_evidence": exit_mark,
                    "policy_pnl": base["hold_pnl"]
                    if policy is None
                    else exit_mark["conditional_pnl"]
                    if exit_mark
                    else None,
                }

    def trace(self, symbol, w):
        """On-demand second-by-second autopsy. Empty seconds have no invented price."""
        from decimal import Decimal

        from window_clock_and_matrix import phase, window_start

        if w != window_start(w):
            raise ValueError("Expected an aligned window")
        rows = [
            {
                "second": i,
                "phase": phase(w + i),
                "ticks": 0,
                "high": None,
                "low": None,
                "last": None,
                "outcomes": {},
            }
            for i in range(300)
        ]
        for t, p in self.db.execute(
            "SELECT epoch,price FROM ticks WHERE symbol=? AND epoch>=? AND epoch<? ORDER BY epoch,id",
            (symbol, w, w + 300),
        ):
            r = rows[t - w]
            r["ticks"] += 1
            r["last"] = p
            if r["high"] is None or Decimal(p) > Decimal(r["high"]):
                r["high"] = p
            if r["low"] is None or Decimal(p) < Decimal(r["low"]):
                r["low"] = p
        for sec, state, n in self.db.execute(
            "SELECT s.second,coalesce(o.state,'pending'),count(*) FROM signals s LEFT JOIN outcomes o ON o.signal=s.id WHERE s.symbol=? AND s.w=? GROUP BY s.second,o.state",
            (symbol, w),
        ):
            rows[sec]["outcomes"][state] = n
        return rows

    def close(self):
        self.db.close()
        if self.lease:
            self.lease.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
