# Supervised live trading (real money)

**Read this before you start anything.** This project is a research prototype. It has not
established an investment edge, a live latency SLA or a positive expectancy. Enabling
`EXECUTION_MODE=real` lets the worker spend **real funds** on a verified Deriv account once you
type a confirmation phrase. Everything below exists to make that a deliberate, bounded,
reversible act rather than a switch you flip once and forget.

Three independent acknowledgements are required, and none of them implies the next:

1. **Configuration** — `EXECUTION_MODE=real`, `DERIV_DEMO_ONLY=false`, a non-empty account
   allowlist, and ceilings inside the reviewed envelope.
2. **Process** — the terminal phrase `I ACCEPT REAL-MONEY RISK`, typed in the launcher, or the
   equivalent settings file on a persistent host.
3. **Dashboard** — the exact phrase `ARM REAL <verified-id>` for the selected account, which
   creates a grant lasting at most `MERIDIAN_ARM_S` and never past the current M5 boundary.

The demo launchers (`./demo`, `scripts/cloud_shell_demo.py`, `scripts/phone_demo.py`) remain
demo-only on purpose. Live trading uses `scripts/live_worker.py` on the phone preview, or
`python -m app` with `.env.meridian` on a stable host. `scripts/check_meridian_worker.py` is a
**sign-in** check and exits non-zero when execution is `real`; that is expected, not a fault.

## Step 1 · Register the OAuth app

In your Deriv application registration:

| Field | Value |
|---|---|
| Type | Current OAuth client (PKCE), **not** a legacy numeric app |
| Redirect URI | `<PUBLIC_ORIGIN>/auth/callback` exactly, no trailing slash |
| Scope | `trade` (this is what lists Options accounts and mints the account WebSocket ticket) |

`PUBLIC_ORIGIN` is the browser origin of the **private worker**, never the Vercel replay
(`https://meridian-m5-blue1.vercel.app`) and never the redirected URL you paste. On Google Cloud
Shell the origin is `https://8000-<your-web-host>.cloudshell.dev`, and it changes when Google
gives you a new preview host.

Optionally register a second, separate app for PAT fallback and put its public ID in
`DERIV_PAT_APP_ID`. Never generate or paste a PAT anywhere except the worker's own masked field.

## Step 2 · Choose the host honestly

| Host | Verdict |
|---|---|
| Persistent VPS / home server with a stable HTTPS origin | **Recommended.** Callback is stable, disk survives, the order fence survives. |
| Google Cloud Shell | Workable for short supervised sessions. The preview host changes, the session dies after idle timeout, and `$HOME` is the only durable place. Read the caveats below. |
| Vercel | **Impossible.** The deployment is a static replay: `framework: null`, `connect-src 'self'`, no functions, no Python, no broker socket. Do not try to add secrets there. |
| Multiple worker processes / replicas | **Refused by design.** One process owns one ledger and one execution pointer. |

### Cloud Shell caveats (you said this is where you are)

- **The callback changes per session.** Google assigns a new `WEB_HOST`. Re-register
  `<origin>/auth/callback` in Deriv each time, or the OAuth state/callback fails closed. A stale
  registration fails; it never silently trades.
- **The worker dies when the session ends** (idle timeout or closed tab). If that happens while a
  buy or sell is in flight, Deriv may have accepted it while the worker never saw the
  acknowledgement. The durable ledger records `pending`, which blocks the next entry. That block
  is correct. Reconcile on Deriv before you clear it — see *Recovering from an ambiguous order*.
- **Back up `var/meridian-live/`.** Losing the ledger loses the reservation fence and the learning
  history. It is not reconstructible from Deriv.
- **The preview URL is gated by your Google account.** Do not share the link, and do not put the
  worker behind a public tunnel. The launcher verifies that a signed-out visitor is denied before
  it starts.
- **No WebSocket through the preview proxy.** The Cloud Shell adapter polls the worker over
  HTTPS, so the dashboard updates later than a WebSocket dashboard would. Entry latency is not the
  browser's: the worker measures its own authenticated round trip to Deriv (`ping_ms`). A busy
  Cloud Shell VM can still fail the `min(100, MAX_PING_MS)` ms gate. That is a feature — when the
  worker cannot attest low latency, arming and entries fail instead of filling on stale prices.

## Step 3 · Configure and preflight

### Cloud Shell (interactive, values typed, nothing written to `.env`)

```sh
# The live launcher is on this branch, not the older replay branch.
cd ~/meridian-google             # the checkout in $HOME, not /tmp
git fetch origin arena/3188fd16-blue-1
git checkout arena/3188fd16-blue-1

python -m venv .venv && .venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m scripts.live_worker --accept-real-money \
    --stake 0.35 --daily-cap 1.00 --arm-seconds 120
```

This launcher exists on `arena/3188fd16-blue-1`; a checkout of the older replay branch does not
have it, so fetch/switch to this branch first. The launcher prints the exact callback to register,
asks for public app IDs only (hidden input),
the verified account IDs, and optionally a model hash. It then asks you to retype
`I ACCEPT REAL-MONEY RISK`, verifies the preview is private, and binds `127.0.0.1:8000`.

### Stable host (settings file)

```sh
umask 077
cp .env.live.example .env.meridian     # first setup only; never overwrite a configured file
$EDITOR .env.meridian                  # origin, client id, account ids, ceilings
python -m pip install -r requirements.txt
python -m scripts.check_live_readiness --accept-real-money
python -m uvicorn app:create_app --factory --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
```

`compose.worker.yaml` pins `EXECUTION_MODE: "off"` on purpose. To run live in Docker you must
remove that line deliberately; a container that restarts unattended is a poor host for an
execution pointer. `docker compose ... down -v` destroys the ledger volume — never do it.

**The preflight makes no network requests and prints no secrets.** It exits `0` only for a
configuration the live process may use, `1` for a defect, `2` when you omitted
`--accept-real-risk`. It also prints the exact `.approved` path for every allowlisted account.

## Step 4 · Sign in and allowlist

1. Open the worker origin. The header must show **the worker**, not the replay.
2. **Connect Deriv → Sign in with Deriv**, approve `trade`, and return to the clean URL.
3. Verify each Demo/Real ID, currency and balance against Deriv yourself.
4. If you launched with an empty allowlist (first sign-in), the worker **cannot start** — that is
   the fence, not a bug. Note the verified IDs, restart with `MERIDIAN_ACCOUNTS` (or the
   launcher prompt) filled in, and sign in again.
5. Real and demo accounts can both be listed. They share one process but each has its own ledger,
   its own budget and its own typed arm phrase. Only one is the execution pointer at a time, and
   switching stops and disarms the worker.

## Step 5 · Approve one model

Arming compares the live panel's model hash with your approval. Displaying a hash is not
validation. After you have independently reviewed the frozen model on the **live** feed:

- **Fixed pin:** set `MERIDIAN_MODEL_HASH` to exactly 64 lowercase hex characters.
- **Per-account file (default when the pin is blank):** write exactly one lowercase 64-hex hash
  (optional final newline) to the path the preflight printed:

  ```
  $MERIDIAN_HOME/<sha256("meridian-m5:" + ACCOUNT_ID)>.approved
  ```

  Keep it mode `0600`, replace it atomically, and never symlink it. The worker reads it **only**
  at arm time. The dashboard shows the same filename under **Worker settings → Local model
  approval** once the worker has started.

The hash you approve must match the panel currently on screen. In **Learning journal → Inspect
version** you can read the frozen model's hash; you cannot write a pin from the browser.

## Step 6 · Observe, then arm

1. **Worker settings → Start observing.** Wait for live frames with current timestamps and the
   account mirror updating. Replay is not a live feed, and an empty screen is not "no trades".
2. Confirm the panel is fresh, the account is allowlisted, the RTT is under
   `min(100, MAX_PING_MS)` ms and the credential has not expired.
3. **Review arming**, then type exactly `ARM REAL <verified-id>` (or `ARM DEMO <id>` for a virtual
   account). Nothing is armed by starting, refreshing, switching tabs or opening the replay.
4. A grant ends at `MERIDIAN_ARM_S` or at the M5 boundary, whichever comes first. Then everything
   is disarmed again and needs a fresh grant. Arming does not guarantee a trade: the council still
   needs a qualified panel with a positive conservative EV after costs, and the entry still faces
   the post-pacing final guard.

## Step 7 · Stop and kill switches

| Action | Effect | Does **not** do |
|---|---|---|
| **Disarm now** | Revokes future sends immediately | Close an open contract; undo a request already written |
| **Stop worker** | Stops the feed, council and guardian, disarms | Close positions |
| **Sign out / session expiry** | Closes sockets, discards the in-memory token, disarms | Revoke a PAT at Deriv |
| **Ctrl+C / process exit** | Same, plus the durable ledger stays | Repair an in-flight order |
| **Closing the tab** | **Nothing.** An existing grant keeps running until it expires | Disarm |

Close the worker before you leave, disarm before you close, and treat the Deriv app as the only
source of truth for what you actually hold.

## Recovering from an ambiguous order

If an acknowledgement is lost, the session disarms and the account is fenced. There is no retry,
no force-unlock and no inference of a fill from a later matching price.

1. Leave the worker stopped. Do not delete or "reset" the ledger to make the block go away.
2. On Deriv, check the **official statement** and the open contracts for the exact contract ID,
   time, stake and payout.
3. If a contract exists, manage or let it expire on Deriv. The worker refuses to adopt manual
   positions, so do not expect it to manage it for you.
4. Reconcile the ledger against Deriv, back it up, then sign in again. A durable `pending` or
   `uncertain` row is as blocking as an open position, across restarts.

## What is actually bounded

| Control | Value / behaviour |
|---|---|
| Per-entry stake | `MAX_STAKE` (default 1.00; the live launcher caps at 1.00 and defaults to 0.35) |
| Daily gross cap | `MERIDIAN_DAILY_CAP` of that account's currency, counting rejected reservations and research cost (default 3.00; launcher defaults to 1.00) |
| Grant window | `MERIDIAN_ARM_S` ≤ 300 s, ends at the M5 boundary |
| Entry attempts | **One** per account per M5 window, across all symbols |
| Concurrent exposure | A prior acknowledged purchase that is not closed blocks a new entry |
| Execution | `off` rejects buys and sells; `demo` permits virtual only; `real` permits both, each armed separately |
| Latency | Authenticated RTT strictly under `min(100, MAX_PING_MS)` ms, or the gate closes |
| Ambiguity | Account disarmed; no automatic retry; durable block until reconciled |
| Early sale | Minimum price is the **observed bid**, never zero; a rejection is not a fill |

A daily cap is a ceiling on **gross reserved ask**, not a promise about account-wide losses, a
guarantee of fills, or a limit on what a held contract can lose.

## Troubleshooting

| Message / code | Meaning and next step |
|---|---|
| `Execution is disabled for this account.` | `EXECUTION_MODE` is not `real`, the process is demo-only, or the token lacks `trade` scope |
| `Deriv latency gate is closed.` | No recent authenticated RTT under the threshold. Move closer to the broker or run on a stable host; do not raise the gate to force a fill |
| `ModelNotApproved` | The live panel hash does not match your pin/`.approved` file. Review the current model, then approve **that** hash |
| `AccountNotReady` | Feed not live, wire closed, credential expired, or not selectable. Reconnect and re-verify |
| `DailyBudget` | Today's gross reserved ceiling is reached. It resets at UTC midnight only |
| `Exposure` | A previous acknowledged purchase is still open |
| `EntryExpired` / `NoProof` | Quote, cash, exposure, clock or provenance changed between the decision and the send. Correct refusal, not a retry prompt |
| `AlreadyReserved` | That decision slot already had an attempt |
| `OrderUncertain` | Ambiguous acknowledgement. Reconcile on Deriv before anything else |
| OAuth state/callback error | A stale Cloud Shell origin or a different browser. Restart sign-in in the same browser on the same origin |

## Acceptance before you risk money you care about

1. Run the whole flow on a **demo** account first: sign in, observe, arm with `ARM DEMO`, confirm a
   real demo contract appears with a matching ID on Deriv, then disarm and stop.
2. Interrupt the network mid-session and confirm the worker reports the gap, reprices, and does not
   invent fills.
3. Switch between demo and real accounts and confirm each keeps its own ledger and budget.
4. Start real trading at the smallest stake that means something to you, for one supervised
   session, and reconcile the statement afterwards.
5. Keep the preflight, the ledger, and this document with the worker. If any of them is missing,
   you are not ready to run unattended.
