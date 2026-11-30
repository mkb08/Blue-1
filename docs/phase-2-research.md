# Phase 2 · NOTOUCH research worker

This worker answers two separate questions: **did the observed path touch the barrier?** and **was there a contemporaneous price at which that outcome had value?** A yes on the first question does not supply missing evidence for the second. The worker records predictions, matures their labels and changes future model versions. It has no order, promotion, agent-debate or deployment loop.

**Phase 3 integration:** the optional `live --agents` desk reads committed decision frames and can append versioned `agent_round` receipts. See [the agent runbook](phase-3-agents.md) for its 20 roles, strict voting deadlines, account and resale checks. The default collector still has no order or LLM path.

## Reproduce a window without credentials

From the repository root, with the Python 3.11+ environment in the [README](../README.md):

```sh
mkdir -p var
python examples/make_replay.py > var/synthetic.jsonl
python -m data_collector replay --db var/example.sqlite3 --plan examples/research-plan.json var/synthetic.jsonl
python -m data_collector report --db var/example.sqlite3 --symbol R_10 --window 1800000000
python -m data_collector matrix --db var/example.sqlite3 --symbol R_10 --epoch 1800000120
python -m data_collector lessons --db var/example.sqlite3 --after 0
# Simulate a restart: identical source bytes must leave counts, labels and versions unchanged.
python -m data_collector replay --db var/example.sqlite3 var/synthetic.jsonl
```

`report --window` returns the autopsy and its 300-second trace. `matrix` emits JSONL: one row per base cell × exit policy, including missing prices. These are point-in-time predictions **alongside** later observations, not a causal input to a backtest. `lessons --after ID` reads up to 100 messages; use the last delivered ID to continue. The example's ticks, five prices/attempts and votes are scripted. The first window produces 2,880 base rows (14 eligible combinations plus 2 unsupported ones per second), not 2,880 independent trials. Several horizons are still pending in its first lesson. The later revisions are not duplicate trades. The next, partially observed window is *not* closed just because the file ended.

## Collect market data (read-only)

```sh
# No OAuth, model key, or app ID required for public Options market data.
# Start small; repeat --symbol for a watchlist, omit it to discover all open NOTOUCH markets.
python -m data_collector live --db var/public.sqlite3 --symbol R_100 --quote-budget 1
# Registered legacy v3 app, same NOTOUCH-only worker (requires numeric DERIV_APP_ID).
python -m data_collector live --legacy --db var/v3.sqlite3 --symbol R_100 --quote-budget 0
# In another terminal, a WAL reader can inspect a running worker.
python -m data_collector report --db var/public.sqlite3
```

The symbols in these examples are filters, **not** guarantees of a current offering. A fresh mid-window connection cannot produce a complete opening recon for that window. Leave the process running across subsequent M5 boundaries. Public pricing may be unavailable or differ from account pricing. `--quote-budget 0` records paths only; `1` (default) to `8` limits new price requests per second **across the universe**, also bounding pending requests. Socket pacing and provider cooldowns still apply. Scheduling rotates symbols and samples finite cells using discounted linear-UCB features, recent-quote coverage and a uniform exploration floor. The logged propensity is conditional on the selected symbol and remaining eligible cells in that scheduling slot; it is not a fill probability. Late scheduling work is discarded. No monetary exploration.

Optional private evidence: run `python -m data_collector live --account --db var/private.sqlite3 --symbol R_100` in a **local interactive terminal**. This uses the configured `DERIV_MODE` and existing Phase 1 sign-in adapter, with execution forcibly off. The hidden prompt takes a registered v3 token/legacy redirect, or a current bearer/PAT for its matching registration. Do not put credentials in argv, JSONL, SQLite, Git or chat. `run_live(writer, cfg, session=...)` can instead attach to an already signed-in `DerivSession` on a dedicated account socket. It rebinds on switch; a currency mismatch stops capture rather than mixing stake units. POC subscription plus portfolio/recent-statement lookups recover confirmed NOTOUCH snapshots for the observed universe. Not every broker statement has a usable shortcode; this is **not** a complete historical account export. Account P&L is reported separately by opaque owner and currency. Manual trades are never guessed to belong to a signal.

Discovery checks `active_symbols`, then `contracts_for` per symbol, with a periodic refresh. v3 `pip` and Options `pip_size` on **active symbols** are price increments. A **tick's** `pip_size` is a display precision; its `id` can be shared by every update on the subscription. `ticks` requests route `tick` replies. The capture sequence, raw exchange epoch, exchange-aligned receipt time and monotonic nanoseconds distinguish arrivals, including equal prices in the same second. Deriv `time` has whole-second precision: server time at the RPC midpoint plus monotonic elapsed time is an estimate, **not a sub-100ms timestamp guarantee**. Excessive time RPC delay/skew, missing tick fields, queue overflow and reconnects fence capture segments. Keepalives and a bounded 8,192-item queue precede a serial database/compute thread. Gaps are not filled with interpolated prices.

## The experiment

| Decision | Implementation |
|---|---|
| Window | `W = floor(epoch/300) × 300`. Seconds 0–119 observe; every second 120–299 has a candidate slice. Bands start at 120, 180, 240 and 296. The last four seconds remain evaluated but vetoed for entry. All times UTC/exchange epoch. |
| Recon | Freeze first/last price, extrema and their times, most-visited price, first-minute extreme reversals, realised volatility and tick count. Only observations received **before** the recon cutoff enter the opening range. Freeze observed mean break-even `(ask + cost) / total_payout` by tenor, offset and price origin; this reference never becomes an executable quote. |
| Decision frame | Use only exchange ticks **and receipts** no later than the second. Record spot age, signed velocity, change in velocity, arrival rate, recent volatility/opening volatility, rolling tick-time variogram Hurst estimate, sweeps back inside the opening extremes, and other observed symbols' volatility shocks. Short/constant samples can have no Hurst estimate. These are features, not proof of a liquidity pool. |
| Setups | `sweep_exhaustion`: barrier beyond the observed path extreme after a reversal with slowing/receding motion. `drift_away`: opposite-side barrier with drift/displacement away. `theta_compression`: a short *actual horizon* in a compressed regime. A late rolling 3m contract is **not** a 5-second contract. Mid-contract hold vs rescue is a separate bid-evidence problem. |
| Matrix | Symbol × candidate second × signed offset × tenor, with hold plus profit/proximity exit-policy pairs factorised per base row. Enumerated signed choices take precedence (explicit empty/absolute-only choices do not create fallback offsets). Otherwise use a finite pip grid and signed provider default if present. Reject forward starts, unmatched duration/expiry types, expired offsets and unsupported predefined periods. Missing duration bounds are not authorisation. Only a successful matching broker proposal supplies a price. |
| Horizons | `aligned` requests the next M5 boundary as `date_expiry`; rolling `1m`, `2m`, `3m`, exact seconds and tick counts use their own keys and duration units. Plans can specify e.g. `"10..30s"` or `"2..5t"`. A tick horizon is evaluated by **sequence**; only the FPT benchmark converts count/rate to an approximate clock horizon. |
| Economics | Keep unavailable/rejected attempts, unquoted shadows, stale/interrupted/terms-mismatched quotes and unsupported cells distinct. Store ask, **total** payout, break-even, probability, `p × payout − ask − cost`, and its conservative version when supported. `eligible` denotes path/model eligibility; it does **not** mean executable. `veto` and `pricing` are separate. Even a positive `best_cell(symbol, epoch)` is just an as-of research ranking, never a fresh order authorisation. |

The first writer freezes a `ResearchPlan` in the database. Defaults use ±5/20/50 pip multiples when needed, a 1 USD requested stake, zero **incremental** cost, a 3s quote TTL, an 8s maximum path gap, a 300s tick-horizon timeout and at least 12 window-equivalents of child evidence. The example uses a smaller explicit grid. Change assumptions by starting a **new** ledger. A quote budget is an observation constraint, not a claim to have historical prices at every coordinate.

## Labels, publication and inspection

- **Shadow convention:** entry is the first exchange tick strictly after the decision second. It counts as tick 1. On clock contracts include monitoring ticks through expiry and require a subsequent coverage witness. Equality touches. The extrema index finds signed minimum clearance, closest approach, earliest touch and nonnegative maximum adverse excursion. Tick timeouts, missing entry/witness and interrupted paths remain unknown. These conventions approximate observed monitoring; the broker's settlement is authoritative for an actual contract.
- **Maturity:** at window close and at subsequent 30-second checkpoints, settle only completed horizons. An authenticated linked open trade waits for broker evidence. A confirmed won/lost label takes precedence; a sale's profit or loss is **not** a survival label. A sold trade can teach survival only through an observed, unambiguous follow-up path to its original horizon. Longer outages produce an explicit outage lesson instead of millions of invented opportunities.
- **Exit value:** POC snapshots retain valid-to-sell flags and observed bids. A fresh sellable mark records the hold-only break-even `bid/payout` and, when the remaining horizon/volatility are observable, an FPT continuation benchmark. Entry stake is sunk on both sides. This ignores the option to sell later, fees beyond the plan and possible slippage; it is not Agent 16 or an instruction to sell. On close compare first *observed* profit/proximity triggers to settlement (if held) or shadow hold follow-up (if sold). No bid means no synthetic resale return. `exit_history(symbol, policy, before)` aggregates prior observed excess returns per window; missing/untriggered paths are not zero-return wins. The official sale result, sale-minus-hold, replay discrepancy and better comparable quoted second stay separate.
- **Learning:** replay supplies labels, a decaying hierarchical Beta estimate pools related cells without reusing the child's parent contribution, and a four-bin shock-stressed FPT-offset hazard learns on at-risk intervals. Normalise contribution per origin window, including its still-pending labels in denominators. Prequential predictions are frozen for the entire window. Fit the convex blend on earlier purged cohorts and a calibration-error haircut on disjoint later blocks by resampling contiguous windows. The lower estimate combines child uncertainty and this aggregate haircut; it is not a guaranteed coverage interval for a selected trade. Bounded regime-specific Hedge updates score only supplied predictive votes. No model calls or invented agent votes.
- **Lessons:** each closed window (including skips) gets an autopsy, followed by revisions for newly mature evidence. Inspect quote coverage, vetoes, missed conditional gains/avoided losses, Brier/log loss, FPT/empirical baselines, reliability bins, band breakdown and constrained hindsight. Earlier-minute shadow controls are paired without replacement on symbol/window, signed distance, tenor, exact duration, causal volatility regime, price origin and 5-percentage-point break-even bin. Report the number of matches; zero pairs establishes nothing about timing. Never add all shadow P&Ls together as a portfolio.
- **Durability:** single writer lease + SQLite WAL, foreign keys and full synchronous commits. A batch writes labels, versioned model state/hash and outbox together. A crash rolls back the incomplete batch. Identical `(source, seq)` is a no-op; conflicting or backdated observations fail. Published versions and lessons are retained. Late evidence invalidating already learned paths quarantines the ledger: do not promote it; rebuild a fresh ledger with corrected source/gap records. A new fit is **not** a promotion to trade. The design/promotion gates remain in the [council record](learning-council.md).

Example agent-side reads (no account credentials, available before Phase 3):

```python
from research_store import ResearchStore

with ResearchStore("var/example.sqlite3", read_only=True) as ledger:
    lessons = ledger.lessons(after=0)
    peers = ledger.history("R_10", 1800000488, 120, "+0.2", "10s")
    cells = list(ledger.tensor("R_10", 1800000120))
    evidence = ledger.support(cells[0]["id"], before=1800000488)
```

`history` returns up to 500 comparable mature observations, **not** assumed 500 independent wins. `support` counts prior contributing windows and reports descriptive decayed mass/Kish ESS (not serial-correlation-adjusted). Consumers may maintain their own outbox cursor, or use `poll(name)` / `acknowledge(name, lesson_id)` through the owner. Do not interpret a report containing a quarantine as validated evidence.

## Export a committed live capture

```sh
python -m data_collector export --db var/public.sqlite3 --plan-output var/captured-plan.json > var/captured.jsonl
python -m data_collector replay --db var/replayed.sqlite3 --plan var/captured-plan.json var/captured.jsonl
```

Export reads the committed, ordered, allowlisted event journal (including gap, clock and discovery records), not a fresh feed. `--plan-output` creates a new file and refuses to overwrite an existing one. Credentials, account IDs, raw contract/transaction IDs and broker envelopes are not exported. Pseudonymous joins survive replay, so a private export **still contains sensitive financial history**. Replay an export into a separate database; do not append raw private sessions to that reconstructed database (its pseudonymisation salt differs). The export is not a replacement for an encrypted database backup.

## Capture format and operating limits

Replay reads immutable, **receipt-ordered** JSONL. Each row has `kind`, numeric `at`, `data` and optional `mono_ns`. Source is the SHA-256 of the entire file, sequence the line number. Retry the *same bytes*; a changed or concatenated file is a new source, not a delta. For appended data use the `Record` interface with stable source/sequence. At equal integer receipts put quotes/ticks before advancing or recording a decision that seals that second.

| Kind | Data |
|---|---|
| `market` / `inactive` | `symbol`, `pip` as price increment, `contracts` as NOTOUCH availability rows, optional `open`; withdraw with `inactive` + `symbol`. |
| `tick` | `symbol`, integer exchange `epoch`, decimal `price`. Retain actual ties; do not splice undocumented `ticks_history` into a receipt-time experiment. |
| `quote` | `symbol`, `tenor`, signed `offset`, requested `stake`, `currency`; `target` required only for aligned. Successful: proposal `id`, `ask`, total `payout`, `spot_time`, optional `spot`, `start`, `expiry`. Rejected/unavailable: `state` + provider `reason`, no invented numbers. Optional `propensity` and `origin`. |
| `gap` / `advance` | `gap`: `symbol`, numeric `start`, optional `end` (default receipt), e.g. `reason: "source_gap"`. `advance` with `{}` seals the receipt second, including when no tick arrived. |
| `vote` / `decision` | `symbol`, `epoch`, `tenor`, `offset`. Vote: agent 1–20 plus `p`; decision: `verdict` = `skip`, `veto`, or `shortlist` and a short snake-case `reason`. Must arrive within the decision second, before an entry tick. |
| `contract` | Sanitised confirmed NOTOUCH POC fields and a private scope for local pseudonymisation; never credentials. Optional explicit `link` = `{epoch, tenor, offset}` is checked against the confirmed symbol, timing, barrier and currency. Without a link a manual position has its own autopsy but is not retroactively attributed to a chosen cell. |

Keep `var/` private. Use a local filesystem with reliable SQLite locks; back up a consistent SQLite backup, **not** a copy of a live database without its WAL. Disk usage grows with symbols × seconds × offsets × tenors and retained model versions. At the default fallback grid that is 6,480 base rows per active symbol per M5 before indexes and outcomes. Do not enable thousands of exact-duration combinations on an unmeasured live worker. Start with a small watchlist and plan, monitor disk, sealed watermark vs server time, gap rate and quote coverage, then scale. No latency SLA, real-money acceptance, or statistical edge follows from an offline replay or a loopback protocol test. Forward demo observation and separate held-out, selection-aware evaluation remain necessary.
