# Meridian M5 · Phase 4 operator runbook

**Two surfaces, different authority.** The hosted Meridian M5 terminal (`meridian-m5-blue1`) is designed to serve a synthetic replay. It cannot log in to Deriv, read someone's ledger, take a stake, or keep a broker socket open. To observe your accounts, run the **private Meridian worker** and open its own dashboard. The two surfaces do not proxy, synchronise cookies, or exchange credentials. The older Vercel application is not a dependency.

## Try the replay first

**If the preview says “Sandbox not found”:** that message is from the preview gateway, before the dashboard loads. [Download the standalone replay](https://github.com/mkb08/Blue-1/raw/refs/heads/arena/d76fd6dd-blue-1/downloads/Meridian-M5-Replay.zip). On Android, open **Files → Downloads**, extract the ZIP, then open `Meridian-M5-Replay.html` with a browser rather than a document viewer. If you already have the HTML from Arena, skip extraction. The first view is **Market overview → Synthetic replay**, with R_25 selected. No login, server, connection to a worker or internet access is needed after download.

The ZIP contains one file: the same interface, icons and synthetic tape as the static build, inlined for mobile browsers that block sibling file reads. Its document policy disallows all fetch and WebSocket connections. It is a download on this branch, **not another deployment**. To reproduce the download from the repository root:

```sh
node scripts/export_meridian_replay.mjs
python -m zipfile -c downloads/Meridian-M5-Replay.zip downloads/Meridian-M5-Replay.html
```

To serve just the seven normal static assets instead:

```sh
node terminal/build.mjs
python -m http.server 8080 --bind 127.0.0.1 --directory terminal/public
```

Open `http://localhost:8080`. **Overview** shows the M5 clock, reference spot, tick trace or five-second candles, and the current ruling. Scrub or play the recorded checkpoints, switch between R_25 and R_10, and select a barrier/tenor in **Contract matrix**. `—` means unknown, not zero. The barrier line is the selected cell's *hypothetical* barrier, not a held contract. The plot retains chronological OHLC per observed second; the worker keeps the raw ticks. **War room** contains all five debate turns, the 20 inspectable reports, and local questions about the displayed evidence. **Positions** never invents holdings. **Learning journal** reads preceding published windows; it does not count later maturity revisions as independent cohorts.

The first displayed tape is **2026-11-27 09:15:00 UTC**, not live market data. At its default checkpoint (R_25, 09:18:15), the 5-tick +0.6 cell has an observed synthetic ask of 1.00 USD and total payout of 2.04. The model estimate is ~86.3%, but there is **no conservative EV**, the adverse-tick scenario has negative EV, and there is no account attestation. The ruling is **stand aside**. No order or estimated return is credited for displaying it.

To regenerate the static fixture from scratch after installing the Python requirements:

```sh
python -m examples.build_terminal_replay --output terminal/replay.json
```

The compiler has no input-database option. It generates paths and scripted price observations in memory, runs the Phase 2 reducer and Phase 3 tools, and projects 18 as-of checkpoints for each asset. It does not export an operator's database or stamp a synthetic review with an actual live completion time.

## Run the private worker (observe only)

1. Use a private machine or an operator-authenticated HTTPS gateway with durable storage. Use one process, not multiple Uvicorn workers or serverless invocations. Do not publish the worker or its directory as a static site. The entry point listens on port 8000; for loopback-only service use `uvicorn app:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log`.
2. Install and configure a **new** environment for this application. Do not copy secrets from another Vercel project:

   ```sh
   python -m venv .venv
   . .venv/bin/activate
   python -m pip install -r requirements.txt
   umask 077
   cp .env.example .env.meridian  # first setup only; do not overwrite a configured file
   python -m app
   ```

3. Open `http://localhost:8000` (or the **exact** `PUBLIC_ORIGIN`). Use Meridian's own Deriv registration and callback ending in `/auth/callback`. The original [v3 / PKCE setup](../README.md#run-the-legacy-account-console-locally) applies, but `app.py` reads `.env.meridian`, **not** `.env`. Process environment overrides the file. Disable credential-bearing request/URL/body logging at every proxy. Never paste a token into the static site or share a callback URL in chat.
4. Leave **`EXECUTION_MODE=off`**. Set `MERIDIAN_ACCOUNTS` locally to the verified IDs allowed to start a worker. Empty means nobody may start it. Set `MERIDIAN_SYMBOLS` to 1–8 symbols (default R_10,R_25), `MERIDIAN_QUOTE_BUDGET` to 0–8 probes/second (default 1); these are ceilings, not guaranteed coverage. Restart after changing environment settings.
5. On the private dashboard choose **Connect Deriv**. Verify each Demo/Real balance and currency against Deriv. In **Worker settings → Start observing**, claim the single operator lease. The data source changes to the live worker; until a frame arrives the screen says so. The WebSocket carries account updates; `/api/desk/live` serves only that session's latest sealed frames, lessons and short audit tail. A missed second is not backfilled as a timely vote.
6. Switch or sign out to stop the old worker. A later visit with the same verified account reopens its own ledger. A discovery-only account cannot become the execution pointer. Each account has a different file under `MERIDIAN_HOME` (default `var/meridian-m5-blue1/`); currency/plan mismatch fails instead of silently resetting the budget. **Do not point it at old experiments or restore one account's ledger into another.** Preserve its private data, salt and writer lease. A pseudonymous filename is not encryption. Protect/backup it like account statements.

The private dashboard has the isolated HttpOnly cookie `meridian_m5_session`. Same-origin JSON controls: `/api/desk/control` accepts only `start`, `stop`, `arm`, `disarm`; `/api/desk/note` accepts a current snapshot and role. No HTTP route accepts an order, quote ID, contract ID to sell, price, stake, account override or database path. Opt-in provider annotations use the existing allowlisted facts, not account records. They cannot vote, change the model or authorise execution. Replay chat needs no provider key. The credentials-free archive makes **no** API or WS requests to a worker.

## From a motion to an order

`deliberate` requires the ordered 20-role panel and the same cell, price row, frame, plan and model. It presents a motion (#5), FPT thesis (#4), adverse-tick challenge (#13), historical verification (#14) and ruling (#20). It never calls an LLM or broker. Recon observes; the final four seconds are shadow-only. Incomplete data, no price, a veto or missing mandatory support binds. Even a Phase 3 `review_only` handoff must be the leading quoted candidate, clear a conservative net-EV margin of 2% of ask, and have ≥6 supports and ≥2 supports per opposing/veto vote. These are explicit prototype policies, **not validated trading thresholds**.

**Qualified is not permission.** The default configuration supplies neither permission nor a model approval. If, after independent blocked validation and demo forward review, an operator elects to test a grant:

- Restrict the process to demo (`EXECUTION_MODE=demo`); never use a synthetic tape as validation. Real accounts require a separate deliberate `real` configuration. Use read-only for real-account acceptance. This project has not established an investment edge or live latency SLA.
- Approve an exact validated model out of band. `MERIDIAN_MODEL_HASH` is a fixed pin. Alternatively leave it blank; **Worker settings → Local model approval** displays the account-specific `.approved` filename under `MERIDIAN_HOME`. A local operator may atomically place exactly one lowercase 64-hex hash in that private regular file (optional final newline). It is read on an explicit arm request only. No browser writes a pin. **Learning journal → Inspect version** identifies the frozen model; displaying a hash is not validating it.
- The worker must be observing a fresh panel on a reconciled allowlisted account, with trade scope, an unexpired credential and a completed authenticated RTT strictly below `min(100, MAX_PING_MS)` ms. Type the exact displayed `ARM DEMO <verified-id>` or `ARM REAL <verified-id>` phrase. This is not OAuth consent. The grant is tied to the account generation, broker wire epoch, market segment, model and current M5. It lasts **at most** `MERIDIAN_ARM_S` (300s default), never past that M5 boundary. It cannot claim a decision second that began before issuance.
- The collector must have committed the same fingerprint at its **actual** `on_time` receipt, from the original private price sample. A copied public quote, even an identical separately requested private quote, is insufficient. The broker must still own the unconsumed proposal. Both wall and exchange clocks must be within the decision second; spot, tenor, expiry and TTL still have to match. The same frozen conservative probability drives fractional Kelly, cash, stake and exposure limits. Any open position or unreconciled buy blocks a new entry.
- The sole WAL writer reserves before sending. Only one entry attempt per account/M5, across all symbols; earlier acknowledged purchases must be officially closed. `MERIDIAN_DAILY_CAP` defaults to **3.00 of that account's currency** and caps gross reserved ask + research cost per UTC day, **including rejected reservations**. It is a ceiling, not a target or a guarantee about account-wide losses. A final guard runs **after request pacing and immediately before the socket write**. New market/quote evidence, a changed balance/transaction/position, revocation, staleness or a failed latency check can still block it.
- Select **Disarm worker** or **Stop worker** to revoke future sends. Disarming cannot undo a request already written or close an open position. Closing a browser tab or viewing replay **is not disarming**: an existing grant can run until expiry. Sign-out, session expiry, replacement/switch, reconnect, model/window change and process restart do not auto-rearm.

### Guardian, missing ACKs and recovery

The guardian runs on a separate position-receipt queue, not the entry/chat queue. The account mirror may show manual contracts, but automation manages **only** a council purchase with a broker-acknowledged ID and an officially matched signal: purchase time/window, actual barrier relative to entry, horizon, underlying, currency and price/payout must match. Nonmatching terms stay in the account mirror without attribution to a chosen opportunity.

An early-sale review needs an open, sellable NOTOUCH contract, a fresh observed bid, intact path, remaining horizon, a predeclared profit/proximity trigger, and net bid above conditional hold-only value. The hold alternative excludes future sale optionality. The worker checks a live, unsuperseded mark, the account mirror, a direct broker POC refresh, its durable owner/mark reservation, and the same grant again at send. The minimum sale price is the **observed bid**, not zero. A rejection is not a fill; the same stored mark cannot be retried. A different fresh, independently assessed mark can be considered. No manual position adoption or flatten-all action exists.

`council_rounds` stores the debate and receipt grade for subject-bearing panels. `council_intents` stores the private reservation and `pending`, `ack`, `rejected` or `uncertain` state. Durable `pending` after a crash is as blocking as `uncertain`; neither an empty mirror, reconnect, sign-in, expiry, nor process restart clears it. There is deliberately **no automatic retry, force-unlock, or inference of a fill from a matching later price**. If an ACK is ambiguous, disarm, manage any open contract directly on Deriv, save the ledger and reconcile against official contract IDs and the statement. Keep this worker observation-only until a reviewed, backed-up reconciliation is completed. Do not delete the book to bypass the fence. No automated recovery from an ambiguous live order is claimed.

The Phase 2 collector remains the authority on official settlements and delayed learning. A sold P&L is not a survival label. An unpriced retrospective opportunity is not missed money. The research `data_collector live --agents` command still forces execution **off** and never installs a council.

## Hosting without mixing projects

| Setting | Meridian M5 only |
|---|---|
| Project name | `meridian-m5-blue1` — create fresh or use only its subsequently verified project ID |
| Git repository | `mkb08/Blue-1`; use the tested commit on the active branch |
| Vercel Root Directory | **`terminal`** (not the repository root) |
| Framework / install | Other / no dependency install |
| Build / output | `node build.mjs` / `public` |
| Runtime | Static `runtime.json` → `archive`. No functions, Python, broker worker, shared ledger or account authentication |
| Environment / domains | No project secrets, inherited credential copies, custom-domain transfers or alias changes to any other app |

The build allowlists `index.html`, `desk.css`, `desk.js`, `icons.svg`, `meridian.svg`, `replay.json`, `runtime.json`. It refuses unexpected outputs instead of publishing an arbitrary directory. For deployment, scope **both** the team and the newly verified project ID; do not rely on a local `.vercel` link or an existing deployment ID. On a name conflict or source-access error, stop. Do not update/rename another project, redeploy the older app, or change its environment. The local and hosted replay builds do not need a Deriv OAuth callback. Register a new callback only for the private worker origin.

### First-release status and handoff

The dedicated **`meridian-m5-blue1` project was created and its identity verified**. Its Vercel-provided hostname is reserved; the last production attempt did **not** create a deployment. The connector reported that Vercel did not receive the required first-deployment `projectSettings` object, including on the file-upload path. No other Vercel project was used as a fallback. Do not treat a reserved hostname as a live dashboard.

To submit the tested revision from your own signed-in Vercel CLI (v68 with `vercel api`), use a checkout containing commit `e85ed1ff7f6ba86e23039893ca41b454636f9d59` and the handoff script on this branch. First run `vercel login` locally if needed. No access token belongs in code or chat.

```sh
python -m scripts.publish_meridian                 # dry run, no network
python -m scripts.publish_meridian --publish \
  --team "$VERIFIED_TEAM_ID" --project "$VERIFIED_PROJECT_ID"
```

The helper reads **nine named source files from the tested Git commit** (not from your working tree), never links the checkout, and uses the native API through the authenticated CLI. It verifies both IDs, name, static build settings, the single Vercel-provided hostname and an empty deployment history before submitting exactly once with an explicit `projectSettings` object. It does not create projects, copy environment variables, modify domains or start a worker. After submission, confirm **READY** in this project's Deployments tab and confirm `/runtime.json` says `archive` before sharing the URL. If there is an error or a deployment already exists, inspect that project; do not switch to the older application.

## Acceptance checks

- `pytest -q` exercises the warm, measured two-asset fixture, honest 20-role consensus and real protocol messages against a **loopback** broker. It covers acknowledgement and confirmed linkage, guardian minimum bid, repricing/post-pacing races, missed deadlines, same-terms/wrong-ID proposals, session/model fences, one-attempt slots, daily cap, unresolved restart, private-account isolation, research-socket reconnect and the static build allowlist. Official schema flags are documented in the [README](../README.md#verification).
- Optional Chromium smoke: install `playwright-core` in a development environment and set `BROWSER_EXECUTABLE` to your Chromium binary. `node tests/browser/meridian.cjs` checks the mobile archive and a mocked desktop worker. To exercise the **actual** file and server too, after exporting and starting the static server run `node tests/browser/meridian.cjs downloads/Meridian-M5-Replay.html http://127.0.0.1:8080`. The file runs with networking disabled; the loopback server must supply the real index, icons, scripts, runtime and tape. Neither path contacts an account. A passing loopback test does **not** verify an external preview gateway.
- For actual operator acceptance leave execution **off**. Check balance/currency, timestamps and official external Demo positions against Deriv, interrupt/recover the data connection, switch accounts, sign out and confirm the worker stops. Only a dedicated persistent host can establish real throughput/latency and durable operation. The automated tests do not sign in to a live account, call a provider model, validate a profitable strategy, or move money.
