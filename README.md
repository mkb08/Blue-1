# NOTOUCH · Trading & Research Syndicate

**Phases 1–3 — account gateway, learning worker and 20-agent NOTOUCH research desk.** The FastAPI console mirrors Deriv accounts. A separate SQLite-backed worker observes and replays opportunities. Twenty local specialists can assess each sealed decision second, record timely survival forecasts, and explain why a trade should be skipped. The desk never buys or sells; a research opinion is not evidence of a profitable edge.

Start with the [Self-Learning Architecture Council](docs/learning-council.md): seven mathematical approaches, latency and sample-efficiency trade-offs, the selected hybrid, labels for rejected signals/early exits, and the phased engineering plan. The [protocol decision record](docs/protocols.md) links the official documents and wire schemas reviewed before implementation.

## Run a Phase 2 experiment

After installing the requirements below, run a credential-free replay:

```sh
mkdir -p var
python examples/make_replay.py > var/synthetic.jsonl
python -m data_collector replay --db var/example.sqlite3 --plan examples/research-plan.json var/synthetic.jsonl
python -m data_collector lessons --db var/example.sqlite3
```

The [Phase 2 runbook](docs/phase-2-research.md) covers live read-only collection, matrix queries, capture format, model/exit attribution, restart semantics and the limits of the evidence. Keep synthetic experiments in their own database, separate from operator captures.

## Inspect the Phase 3 agents

Using the synthetic Phase 2 database above:

```sh
python -m agents_notouch inspect --db var/example.sqlite3 --symbol R_10 \
  --epoch 1800000120 --tenor 10s --offset +0.20
```

This returns all 20 opinions with evidence, abstentions and vetoes. No API keys are required. The [Phase 3 runbook](docs/phase-3-agents.md) maps the roles to their tools, gives a synthetic on-time **and late** voting example, and covers the guardian, account auditor, optional model commentary and `live --agents` shadow collector. **Phase 4's debate, execution loop and dashboard are not enabled.**

## Run the account console locally

Python 3.11+; one long-lived worker. From the repository root:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python -m phase1_api
```

Open **http://localhost:8000** (use `localhost`, not a different hostname when setting cookies/Origin). The unauthenticated console works without any keys. Register your own application, set its ID in `.env`, restart, then use **Sign in with Deriv**. Use a demo account first. No Deriv password or account token belongs in `.env`, Git, a screenshot or chat. Do not put LLM keys in the browser.

| Your registration | Settings and sequence |
|---|---|
| Legacy multi-account/v3 | `DERIV_MODE=v3`, numeric `DERIV_APP_ID`, register `http://localhost:8000/auth/callback` (or the exact deployed HTTPS URL) with Deriv. Enable read + trading information; execution also needs trade. Authenticate on Deriv. Backend pairs numbered fields, verifies identities, calls `account_list`, and subscribes to official streams. If a registered redirect lands elsewhere, **paste the full URL or one v3 token** into the masked form. A bare token does not grant access to other accounts' credentials. |
| Current OAuth | `DERIV_MODE=pkce`, `DERIV_CLIENT_ID`, exact `DERIV_REDIRECT_URI`. The backend binds a 10-minute state/S256 verifier to the browser, requests only `trade`, exchanges the code, then lists Options accounts and mints account-specific WebSocket OTPs. If pasting a code redirect, initiate sign-in in this same session first. When the bearer expires, sign in again. For a manually pasted current PAT, set `DERIV_PAT_APP_ID` to its matching registration. |

Set `PUBLIC_ORIGIN` to the exact browser origin (HTTPS except on loopback); it is **not** the redirected URL you paste. POST and downstream WebSocket requests check Origin. Browser state uses an opaque HttpOnly SameSite=Lax cookie; tokens, PKCE verifiers and OTP URLs are not sent to the dashboard, written to disk, or included in model prompts. Cookies rotate on authentication. Logout/expiry closes sockets. Disable URL/query, body, header and frame logging in **every** reverse proxy/APM in front of this service; the legacy provider puts secrets in the initial callback URL by design. Our callback immediately redirects to a clean path with no-store/no-referrer. Use a private machine or an operator-authenticated HTTPS gateway; do not expose this local foundation as a public trading service.

## What actually runs

- `GET /auth/login`, `GET /auth/callback`, same-origin JSON `POST /auth/fallback`, `POST /api/switch`, `POST /auth/logout`, `GET /api/state`, and downstream `WS /ws`. Browser requests are relative to the served origin. The signed-in header shows each verified Real/Demo account balance in its own currency, updated from the account mirror (with non-live status labelled). The directory switches accounts; the ledger shows open contracts and recent activity. A discovered-only ID is view-only. By design, all platform positions can be mirrored, but only NOTOUCH can be bought/sold by the library.
- Selectable accounts have isolated feeds. Selecting another account re-authenticates it and reconciles it **before** changing the execution pointer. Research state is not owned by a socket. One reader per connection correlates concurrent requests, routes unsolicited stream updates, performs targeted `forget`, and fails pending operations on disconnect. The supervisor reconnects with backoff, installs account-wide `transaction`/`proposal_open_contract` listeners, loads `portfolio` and the most recent 100 `statement` rows, then applies buffered deltas. Manual actions on Deriv use the same upstream feed. Reconnect is a **snapshot repair**, not a claim to recover every tick lost in a gap.
- `DerivSession.discover_notouch()` scans `active_symbols` and `contracts_for` with bounded fan-out, retaining provider metadata only for `NOTOUCH` and reporting symbol errors separately. `proposal(NoTouchSpec)` and `stream_proposals(spec)` use the account currency, signed barrier, and **either** `date_expiry` **or** `duration`+`unit`. No invented universal barrier grid. Run parallel stream contexts for different cells; each has one slot for the latest quote, not an unlimited price backlog. `contract_updates(account_id, contract_id)` is a separate, ordered NOTOUCH contract stream: consumer overflow raises an explicit gap instead of silently dropping a resale/breach update.
- Execution is a **Python-only primitive**, not a web endpoint or agent loop. `buy(quote)` requires a current, unconsumed proposal from that session/generation, a fresh spot timestamp, available funds, stake cap, scope and latency gate. `sell(account_id, contract_id, min_price=0)` checks Deriv's current contract type, ownership context and resale flags. Market sell has no guaranteed fill price. No mutation retries. An ambiguous acknowledgement disarms the account until the operator checks Deriv's official statement and signs in again. `EXECUTION_MODE=off` rejects **both** buys and sells; `demo` permits only virtual accounts; `real` deliberately enables real-money execution too. No Phase 1 process chooses any trade or stake for you.

### Reusable interfaces

For a signed-in `DerivSession` (the same object used by the console):

```python
from deriv_oauth_and_ws import NoTouchSpec


async def observe_one_quote(session, symbol, signed_barrier, seconds):
    spec = NoTouchSpec(
        symbol=symbol, barrier=signed_barrier, stake="1.00", duration=seconds, unit="s"
    )
    async with session.stream_proposals(spec) as updates:
        quote = await anext(updates)
        return {
            "ask": str(quote.ask),
            "total_payout": str(quote.payout),
            "break_even": str(quote.ask / quote.payout),
        }
```

The brain is a shared, async, **advisory-only** service. Instantiate one router per worker; callers supply only research features, never account records or tokens. Keys and model IDs are comma-separated. Gemini is first, then **only configured** Groq and NVIDIA NIM pools. Thinking-model final text is separated from thought parts. The router rotates healthy credentials, disables rejected credentials/unavailable models, budgets concurrency and RPM, respects `Retry-After` and applies a provider-wide 429 cooldown. Keys do not multiply a project's quota. Only complete, strictly validated JSON objects return: no Markdown extraction, duplicate keys, NaN, type coercion or undeclared object properties. If no valid result arrives within the deadline, the caller gets `BrainUnavailable` and must abstain.

```python
from brain_router import CognitiveBrainRouter
from config import Settings


async def research_note(features_json: str):
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"observation": {"type": "string", "maxLength": 400}},
        "required": ["observation"],
    }
    async with CognitiveBrainRouter(Settings.load()) as brain:
        reply = await brain.generate(
            features_json, schema, system="Describe the supplied observations only."
        )
        return reply.data, reply.provider, reply.model
```

`GEMINI_MODELS` accepts IDs such as `gemini-2.0-flash`, `gemini-1.5-pro` and enabled thinking models; **configurability does not resurrect retired models**. Use a currently enabled model in your own free-tier project and set budget/quota controls at the provider. Free availability is not guaranteed. See Google's [model release notes](https://ai.google.dev/gemini-api/docs/changelog) and [project rate limits](https://ai.google.dev/gemini-api/docs/rate-limits).

## Repository and phase boundaries

```text
README.md                        runbook and public interfaces
.gitignore                       exclude local credentials, caches and ledgers
.env.example / config.py         credential-free defaults, validated settings
requirements{,-dev}.txt          runtime / test dependencies
pyproject.toml                   test and lint configuration
docs/learning-council.md         research decision + validation/promotion plan
docs/protocols.md                official API references and compatibility contract
docs/phase-2-research.md         research operations and data semantics
docs/phase-3-agents.md           20 roles, read-only review, feedback and validation runbook
deriv_auth.py                    redirect parsing, state/PKCE, directory, OTP/v3 authorisation
deriv_wire.py                    paced WebSocket RPC + subscription multiplexing
deriv_oauth_and_ws.py            scoped account feeds, discovery, quote/order lifecycle
brain_router.py                  provider pools, backoff, schema validation
phase1_api.py                    browser sessions, callback and downstream WS routes
console/session.{html,css,js}     Phase 1 access console (not the war room)
window_clock_and_matrix.py       aligned M5 clock, causal features, constraint-aware finite grid
data_collector.py                serial event reducer; live capture, replay, export, matrix and reports
research_feed.py                 read-only sockets, clock sync, budgeted sampling and fenced reconnect
research_store.py                WAL ledger, single writer, immutable plans, evidence and outbox reads
self_learning_engine.py          path index, delayed labels, exit attribution and window/contract autopsies
survival_model.py                FPT, hierarchical shrinkage, online hazards, purged blend and Hedge
agents_notouch.py                ordered tool roster, typed panel, local review and CLI
agent_evidence.py                point-in-time catalogue, prices, mature episodes, lessons and POC
agent_risk.py                    transient session audit, capped sizing and sellable-mark valuation
agent_validation.py              clustered 500-window replay checks and purged challenger tests
agent_feedback.py                typed receipt ingestion, idempotent forecast credit and scorecard
agent_commentary.py              bounded, schema-checked, optional language annotations
examples/make_replay.py          deterministic synthetic JSONL generator (no broker connection)
examples/make_agent_replay.py    synthetic prequential on-time/late agent receipts
examples/research-plan.json      small immutable sample plan
tests/conftest.py                loopback exchange + optional official wire-schema audit
tests/test_auth.py               OAuth, PKCE/OTP, config and credential pairing
tests/test_wire.py               request multiplexing, stream teardown and timeouts
tests/test_broker.py             account isolation, mirroring, pricing and order guards
tests/test_brain.py              key/model failover, deadlines, quotas and strict JSON
tests/test_console.py            browser security, callback lifecycle and end-to-end switch

tests/test_window_matrix.py       clock boundaries, opening features, setup tags and contract constraints
tests/test_shadow_learning.py    first-touch index, ambiguity/censoring, calibration and pooling
tests/test_research_ledger.py    idempotent causal replay, attribution, posteriors and outbox
tests/test_research_feed.py      loopback public/v3/private capture, overflow and reconnect
tests/test_agents_notouch.py     role semantics, cutoff invariance, warm/cold evidence and arbiter
tests/test_agent_feedback.py     receipt deadlines, learning attribution and shadow worker
tests/test_agent_risk.py         bid/hold, real socket binding on loopback and isolated commentary

Planned, not created or run in Phases 1–3:
  Phase 4: war_room_council.py         debate, risk gates, consensus and guardian
           app.py / index.html         full timer, heatmap, chat, mirror and learning dashboard
```

## Verification

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
ruff check .
```

For a wire-shape audit, add `--v3-schemas=/path/to/websockets/config/v3 --options-schemas=/path/to/deriv-api-schemas/schemas` to pytest, using the official schema revisions linked in [protocols.md](docs/protocols.md). Every outbound request captured by the loopback broker tests is then checked against its corresponding upstream schema.

Tests use synthetic credentials, scripted broker frames and HTTP transports. They do **not** sign in to Deriv, call paid model APIs, or move money. For an operator acceptance check: leave `EXECUTION_MODE=off`, register the callback, sign in to demo, confirm currency/balance against Deriv, manually open/close a small **demo** position on Deriv if desired, confirm the same contract/transaction IDs arrive, interrupt the network, then confirm portfolio repair, quote invalidation and account isolation. Test real accounts read-only. Never infer fill confirmation from a timeout.

## Hosting (after Phase 4, with approval)

No Vercel project or deployment is created here. The account console expects one persistent session process and the research ledger has one writer; multiple Uvicorn workers will not share its in-memory sessions, quote provenance, or broker sockets. A fresh hosted system needs a Vercel web/control surface, an explicitly provisioned long-running broker/learning worker, durable storage for the ledger/model versions and an authenticated channel between them. Do not use an invocation-local filesystem for a durable SQLite ledger. Give each account one fenced execution owner, and externalise encrypted session references if horizontally scaling. [Vercel Function connections have duration and instance-affinity limits](https://vercel.com/kb/guide/do-vercel-serverless-functions-support-websocket-connections); a successful frontend deploy is not evidence that an unattended trading worker can run continuously. Register the final HTTPS callback only after the host and identity boundary are agreed.
