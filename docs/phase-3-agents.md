# Phase 3 · The NOTOUCH agent desk

Twenty specialists answer one question at a time: **what evidence was available for this NOTOUCH cell at this exchange second?** They do not place orders. A `support` from a clock is not a probability, a conditional survival forecast is not a profitable quote, and the arbiter cannot override a risk veto. No council loop, automatic exits, new web endpoint or hosting is enabled in this phase.

## Try it without credentials

From the repository root, using Python 3.11+ and `requirements.txt`:

```sh
mkdir -p var/phase3
python -m agents_notouch roster
python -m examples.make_agent_replay > var/phase3/synthetic.jsonl
python -m data_collector replay --db var/phase3/synthetic.sqlite3 \
  --plan examples/research-plan.json var/phase3/synthetic.jsonl
python -m agents_notouch inspect --db var/phase3/synthetic.sqlite3 \
  --symbol R_10 --epoch 1800000120 --tenor 10s --offset +0.20
python -m agents_notouch scorecard --db var/phase3/synthetic.sqlite3
```

Use a fresh, separate database for this fixture. Its input generator reads **only the synthetic prefix**, seals second 120, computes two actual panels, and assigns illustrative completion delays of 0.25s and 1.25s. These are simulated receipts, not measured processing times. **Do not time-stamp a retrospective analysis as a live vote.**

For the `+0.20 / 10s` cell at second 120, the synthetic ask is 1.00 USD, total payout 1.90 USD, break-even about 52.63% before any additional costs. The first-passage benchmark is about 70.82%. **There is still no conservative edge established:** no earlier comparable windows, no current account attestation, and the adverse-jump stress fails. The fractional-Kelly steward returns a stake of zero. In the scorecard one round was on time and one late. Roles 4, 7 and 10 each have one resolved forecast on the *same* path; the equal Brier scores (about 0.08517 here) are not three independent successes. No contract was opened.

```sh
# Omit tenor AND offset to inspect the leading research cell; no claim of executability.
python -m agents_notouch window --db var/phase3/synthetic.sqlite3 \
  --symbol R_10 --start 1800000000 > var/phase3/m5-panels.jsonl
python -m agents_notouch scorecard --db var/phase3/synthetic.sqlite3 --before 1800000121
```

`window` emits **180 panels / 3,600 opinions** for a fully sealed M5. This is a historical inspection and writes **no votes**. The earlier scorecard still has pending, not resolved, targets. `inspect` also works during recon (no subject, no votes) and during the four-second expiry guard (shadow only). For a negative offset use e.g. `--offset=-0.02`.

## What each role actually measures

| # | Specialist | Tool result or refusal |
|---|---|---|
| 1 | M5 chronometrist | Computes elapsed/remaining seconds and half-open bands. Recon is observation; incomplete opening coverage or the expiry guard blocks entry. |
| 2 | Opening trap mapper | Reports observed opening extrema, timestamps and reversals; checks whether the candidate barrier is *beyond* the extreme on its own side. |
| 3 | NOTOUCH universe scanner | Reconstructs the received catalogue as of the decision. Ranks open symbols with usable, admissible conservative quotes; reports coverage rather than ranking imaginary prices. |
| 4 | First-passage mathematician | Forecasts one-sided survival using distance, signed drift, realised volatility and actual contractual horizon, with the configured jump haircut. Tick time is an estimate. |
| 5 | Barrier and payout optimizer | Compares signed offsets and allowed tenors at observed terms. Reports quote origin/age, break-even, opening comparison, point and lower-bound EV. A stale, interrupted, unmatched or missing quote has no inferred price. |
| 6 | Kinetic exhaustion analyst | Projects motion under the measured acceleration, bounded by the remaining horizon. Tests whether it would decelerate short of the barrier; it is a scenario, not a speed limit. |
| 7 | Directional drift analyst | Compares recent velocity with displacement since the last opening print. Only matching slopes contribute drift to its FPT forecast; conflicting slopes give zero directional drift. |
| 8 | Liquidity magnet mapper | Asks whether a revisit to the most-printed opening price or an unbroken extreme would traverse the proposed barrier. No hidden order book is assumed. |
| 9 | Theta timing specialist | Computes the effect of one second less exposure at fixed dynamics for **aligned** expiry; a new rolling or tick contract does not get that decay. Compares observed break-even against recon. |
| 10 | Volatility regime specialist | Uses the window-frozen hazard forecast and reports opening/current volatility, arrivals, regime and Hurst (possibly unidentified). Shares an evidence family with FPT. |
| 11 | Historical pattern miner | Retrieves prior comparable windows using regime, setup tags, Hurst and volatility-ratio distance. Forecast is the frozen, shrunk posterior; sparse child mass or too few neighbours means abstain. |
| 12 | Cross-asset shock sentinel | Flags measured peer expansion (recent/opening volatility ≥2.5) on the same second. No measured peers means *unknown*, not “quiet.” |
| 13 | Adversarial barrier breaker | Repeats the largest observed adverse tick, increases drift toward the barrier and stresses volatility (default 1.5× the larger of opening/current). A breach or nonpositive stress EV vetoes. Stress is **not** a graded forecast. |
| 14 | Last-500-window sandbox verifier | Checks prior tick replays of this exact cell and setup. Reports candidates inspected, complete and matched paths, purged overlaps, block-effective count, survival, worst clearance, and origin-matched priced results. Insufficient effective evidence abstains. |
| 15 | EV and fractional Kelly steward | Uses conservative survival, actual total payout/ask and costs. Caps the fraction at risk, cash, open exposure and absolute stake. Unknown capital, an unmatched buy, or an ask above budget means **zero**, not an invented smaller quote. |
| 16 | Open-contract guardian | For a specific confirmed position, compares a fresh sellable bid (net of remaining sale cost) to a hold-only conditional value (net of remaining hold cost). Reports profit/proximity triggers; no current bid means no resale opinion. |
| 17 | Forensic autopsy analyst | Relays committed window and actual-contract lessons: pending vs mature, missed priced gains/avoided losses, actual P&L vs hold basis, clearance, MAE and comparable quoted second where known. Never reads the current window's final result. |
| 18 | Strategy evolution researcher | Evaluates five stricter mutations of the positive-lower-EV entry rule on prior quoted cohorts. Selects in training, reports later held-out paired excess return and drawdown. Even a passing challenger is **offline review only**. |
| 19 | OAuth, sync and latency auditor | Requires reconciled selected account, nonexpired authority, completed socket RTT **strictly below 100ms** (or a tighter configured limit), recent ping and fresh account-bound pricing. Rejects stale, consumed, wrong-account, changed-generation or differently priced terms. |
| 20 | Consensus arbiter | Requires all 19 source opinions. Applies frozen per-regime Hedge weights *within* predictive families and equal shares *across* participating families. Reports weights, disagreement and blockers. The strongest possible result is `review_only`. |

## Evidence and timing contract

- One SQLite read transaction supplies each local panel. The panel identifies symbol, epoch, window, frame/signal/quote row, frozen model version/hash, plan/policy hashes, and lesson IDs. `Panel.fingerprint` hashes the report. These are provenance links, **not authorisation signatures**.
- The default subject is the leading cell at that second: prefer an unvetoed, eligible, priced candidate, then conservative EV, point EV and a stable tie break. If every candidate fails, the desk still explains one; it never manufactures an opportunity. Supply both tenor and offset to challenge any other cell. Asset availability, model eligibility, quote validity and operational readiness are separate facts.
- Tick **exchange and receipt** cutoffs both apply. Catalogue changes and manual decisions are read as of the second, not from today's projection. Settlement at a window boundary precedes freezing the new window's model. A discontinuity received *after* that boundary can quarantine subsequent use; it cannot rewrite the earlier report. No final matrix tensor, mutable contract snapshot, or current-window outcome is an entry input.
- All roles share the same immutable context. It includes the latest preceding window/maturity lesson and contract autopsy available at the opening, not revisions published during the current window. Contract lesson timestamps use whole seconds, so the ambiguous boundary second is conservatively excluded. Broader history remains queryable via the Phase 2 outbox.
- Role 14 inspects **at most 500 preceding M5 keys**, not the latest 500 wins or cells. Requires complete recon and decision coverage, the same symbol, second, signed offset, tenor/length, regime and setup tags, an already resolved path, and no known intervening gap. Retains one row per window and drops paths whose actual end overlaps the next retained window's conditioning. Within three-M5 time blocks it treats members as dependent: `n_eff = n² / Σ(block_count²)`. Uses a one-sided Wilson haircut with this count and requires `n_eff >= plan.min_windows` before issuing a forecast. This is a conservative diagnostic, **not** a selection-adjusted confidence guarantee. Unpriced paths can establish survival, never historical profit.
- Role 18 matches pricing origin, normalises each observed conditional return by its ask, purges overlaps, and separates earlier training from later validation by a full-window-plus-maximum-horizon embargo. A fixed neighbourhood raises the minimum lower-EV/ask (0, 2%, 5%) and/or suppresses expanded regimes. A block-level one-sided paired bound accounts for five comparisons; selection penalises drawdown. No learning of new stakes, relaxation of vetoes or model promotion follows from this test.
- The arbiter requires support from clock, market, quote optimizer, peer sentinel, stress test, sandbox, capital and account checks; any veto blocks. It also needs at least two predictive families and positive value at the observed terms. Missing required evidence is not consent. This is a **research handoff**, not the Phase 4 debate or production risk policy.

## Python and live-worker interfaces

```python
from agents_notouch import review
from research_store import ResearchStore

with ResearchStore("var/phase3/synthetic.sqlite3", read_only=True) as store:
    panel = review(store, "R_10", 1800000120, tenor="10s", offset="+0.20")
    for opinion in panel.opinions:
        print(opinion.agent, opinion.status, opinion.reason, opinion.p_survive)
    print(panel.opinions[19].metrics()["blocking_roles"])
```

`load_evidence` / `evaluate_async` split the WAL read from transient session attestation. Open the read-only connection **in the thread that uses it**; project `DerivSession` and its genuine `Proposal` on their owning event loop. The numeric specialists receive immutable data, never a socket, token, router or order method. A live readiness snapshot expires; it is not a reusable execution lease. Exchange-time midpoint estimates are **not** measured account RTT or proof of clock synchronisation within 100ms.

```sh
# Read-only; persistent local WAL. Start small. This connects to Deriv if you run it.
python -m data_collector live --db var/phase3/observed.sqlite3 \
  --agents --symbol R_10 --quote-budget 1
```

`--agents` enables one bounded off-loop shadow desk, evaluating the leading cell per observed open symbol after the writer commits a decision second. Discovery, tick capture and budgeted pricing do not wait on a model call. Slow completions keep their actual receipt time; if the desk falls behind, the newest pending second replaces an older unstarted one. Do not infer complete live coverage from a retrospective `window` report. Without `--agents`, collection is unchanged.

Public mode always lacks account attestation. With `--account --agents` the same quote budget can price on the reconciled Phase 1 account wire, retaining the genuine `Proposal` transiently by receipt. No duplicate pricing probe or order is needed. The CLI still **forces execution off**. Even in the library, the auditor checks both clocks/spot reference and term equality; the capital steward additionally needs currency-matched, reconciled exposure. Defaults: quarter Kelly, ≤1% of available cash at risk per price, ≤3% open exposure, also limited by the plan and account's absolute cap. These are research ceilings, not a recommendation to risk money.

### Guard one mark, independently of entry decisions

`review_position(store, symbol, opaque_contract_ref, receipt_cutoff, policy=None)` works between seconds and during recon. The CLI equivalent is `python -m agents_notouch guardian --db … --symbol … --contract-ref … --at …`. Use the private ledger's salted `contracts.ref` (not a broker login or contract ID). The public synthetic fixture has **no positions**.

Only broker POC messages received by the cutoff count. A later close must not leak backward; a stale open packet must not resurrect a terminal contract. A newer tick, a gap, a stale/unavailable bid, missing position terms, a breach or ambiguous remaining tick count all prevent a sale review. The FPT estimate uses the path known at bid receipt. The entry price is sunk in the hold-vs-sell comparison. A trigger requires the selected threshold pair from the frozen plan (default: first declared pair; `AgentPolicy.resale_pair` can select another). `triggered_pairs` describes sensitivity across the grid. `review_early_sale` is neither a guaranteed improvement nor a sell instruction: the bid can change, a fill can fail, and holding preserves the option to sell later.

### Learning and language are different channels

The live writer accepts a compact `agent_round` journal receipt: versioned logical cell, panel fingerprint, and 20 validated role/status/reason/optional-probability records. No private panel dump or LLM prose is needed for replay. Only explicit forecasts from **4, 7, 10, 11, 14** are eligible for Brier/Hedge feedback. They must arrive in `[epoch, epoch+1)`, before a received later exchange tick, on an eligible uninterrupted signal. A late, interrupted, duplicate, ineligible or quarantined round adds no vote. A second receipt cannot overwrite an earlier `(signal,agent)` prediction. Reports and commentary never insert `decisions` or link fills. Use trusted captures; a digest cannot prove that externally supplied timestamps or forecasts were honest. Legacy Phase 2 `vote` inputs are still replayable; do not mix unrelated predictor identities in one experiment.

`scorecard` includes only predictions actually credited to these rounds, joins only matured Phase 2 targets by the requested cutoff, and averages Brier first within symbol-window, then across scored symbol-windows. Its FPT comparison uses the **same** labels. Unknown/pending paths are not losses. Inspecting a database cannot earn retroactive credit. Export/replay, backup, private-data handling and recovery are documented in the [Phase 2 runbook](phase-2-research.md).

`inspect --explain-agent 4` explicitly opts into a single advisory call through the Phase 1 `CognitiveBrainRouter`. An `AnalystNotes` instance suppresses unchanged/in-flight notes and rate-limits material changes. It sends allowlisted research facts and a snapshot digest, not credentials, balance, private marks or realised P&L. The schema requires a cited input key, observation and limitation. No keys, timeout or invalid provider output means **no model annotation**; the original arithmetic, vetoes, receipt and learning record do not change. Live evaluation never requires a provider key.

See [the learning council](learning-council.md) for promotion criteria. A successful synthetic replay, favourable point forecast, or fast loopback ping demonstrates software behaviour—not live-market latency, profitability or readiness to trade.
