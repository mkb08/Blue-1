# Sign in to the private Meridian worker

**Phone only, no worker computer?** Use the [free Google Cloud Shell quick start](google-cloud-shell.md) instead of configuring a host below. It prints your exact callback and runs one supervised, demo-only worker behind Google sign-in with trading off by default. For opt-in demo orders, see [Autostart](google-cloud-shell.md#optional-turn-demo-trading-on-and-off-from-the-phone). [Codespaces](phone-demo.md) is an alternative.

**Where to sign in:** Open your private worker in its own browser tab and select **Connect Deriv**. **Sign in with Deriv** opens Deriv’s OAuth consent screen. If you cancel, the code expires, or the callback fails, the dashboard returns to the sign-in dialog. Select **Use a personal access token (PAT) instead** only if you want to try that method. An OAuth failure never submits a token for you. If the header says **Worker setup** on the [public site](https://meridian-m5-blue1.vercel.app/), you are looking at the replay, not a broker login.

## 1. Configure the private host

Use a machine that stays online, with persistent disk, one worker process and outbound HTTPS/WSS access to Deriv. For phone use, put an **operator-authenticated HTTPS gateway** or a private VPN with HTTPS in front of it; it must support WebSocket upgrades on `/ws`. Use a clean checkout of `arena/d76fd6dd-blue-1`. Do not use the Arena development preview or a stateless Vercel Function for account sessions. Don't enable URL/query, request-body, header or WebSocket-frame logging in any proxy, monitoring or analytics system on this route.

On the worker only, create `.env.meridian` (do not overwrite an existing file):

```sh
umask 077
test -e .env.meridian || cp .env.example .env.meridian
```

| Worker setting | What to enter |
|---|---|
| `PUBLIC_ORIGIN` | The exact private HTTPS origin you will open on the phone. For a first sign-in on the **same computer**, use `http://localhost:8000`. A phone’s `localhost` is the phone itself. |
| `DERIV_MODE` | `pkce` for a current Deriv OAuth registration. `v3` is only for a legacy numeric registration using `DERIV_APP_ID`. |
| `DERIV_CLIENT_ID` | Public app ID of your **OAuth** registration. Register exactly `PUBLIC_ORIGIN` **plus `/auth/callback`** in Deriv, no trailing slash. Leave `DERIV_REDIRECT_URI` blank to derive it; if set for PKCE it must equal that URI. Do not register the Vercel replay URL. |
| `DERIV_PAT_APP_ID` | Public app ID of your **separate PAT app**, **not the PAT**. Either sign-in can be configured independently. `/auth/pat` uses only the current Options API, even alongside legacy OAuth. |
| `EXECUTION_MODE` | **`off`** for sign-in and live observation. The supplied Compose file forces this setting. No arming, purchases or sales are needed for acceptance. |
| `MERIDIAN_ACCOUNTS` | Comma-separated verified account IDs allowed to start observation. If unknown, leave empty for the first sign-in: the account mirror works, but the research worker will not start. Then allowlist your demo account privately, restart and sign in again. |
| `GEMINI_API_KEYS`, `GROQ_API_KEYS`, `NVIDIA_NIM_API_KEYS` | Optional server-side **advisory** model keys (`NVIDIA_API_KEYS` is also accepted). Configure in the worker’s secret manager/environment if you want agent annotations. Values on Vercel are not inherited by a separate host. No key is needed for OAuth/PAT or the deterministic council. |

For both Deriv registrations enable the **`trade` scope** needed to list existing Options accounts and obtain the account WebSocket ticket; payment and account-management scopes are not needed. Generate any PAT yourself in Deriv for the matching PAT app. **Do not put a PAT in an environment variable, command line, URL, Git, screenshot or chat.** Use the masked field only on your verified worker. [Deriv OAuth](https://developers.deriv.com/docs/intro/oauth/) · [PAT headers](https://developers.deriv.com/docs/intro/authentication/) · [Required Options scopes](https://developers.deriv.com/docs/options/).

## 2. Start one worker

**With Docker Compose** on your private host, from the repository root:

```sh
docker compose -f compose.worker.yaml build
docker compose -f compose.worker.yaml run --rm --no-deps worker python -m scripts.check_meridian_worker
docker compose -f compose.worker.yaml up -d
docker compose -f compose.worker.yaml ps
```

Only loopback port `8000` is published. Route your private HTTPS gateway there, not directly to a public container port. The process runs as a non-root user, with a read-only root filesystem and one named ledger volume at `/data`. Keep and back up that volume; **do not use `down -v`** for restarts. After changing settings run `up -d --force-recreate` on this Compose file. Sessions and credentials intentionally do not survive a restart.

**Without Docker**, use Python 3.11+ in a private virtual environment:

```sh
python -m pip install -r requirements.txt
python -m scripts.check_meridian_worker
python -m uvicorn app:create_app --factory --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
```

This preflight is the **sign-in** check and expects `off`. A real-money run has its own preflight: `python -m scripts.check_live_readiness` with the [live-trading runbook](live-trading.md). The sign-in preflight reports the callback, whether each registration/provider is configured, and execution mode. It makes **zero network requests** and doesn't print keys. It expects both app registrations and `off` for this two-method acceptance check. The process liveness probe is `GET /healthz`; `GET /runtime.json` on this worker must say `websocket`. Neither endpoint proves Deriv has accepted your registration or token.

**Optional link from Vercel:** Only once the worker works at its stable HTTPS origin, and only if you want that **hostname visible to replay visitors**, set `MERIDIAN_WORKER_ORIGIN` on **`meridian-m5-blue1`** to that bare HTTPS origin and deploy this revision of `terminal/`. The replay still reports `archive`. **Private worker → Open private worker** navigates to a new tab; no PAT, code, cookie or account request goes through Vercel. Without this setting use the worker’s own bookmark. The offline download never offers a credential form.

## 3. Verify with your own demo account

1. Open the **worker origin**, approve OAuth on Deriv and return to the clean dashboard URL. Confirm the verified demo ID, currency and balance agree with Deriv. The account header can be live while the chart still says **Synthetic replay**.
2. Select your allowlisted demo account → **Worker settings → Start observing**. Wait for **Worker feed**, newly timestamped frames and live account updates. A lack of fresh data is reported; do not interpret replay as a live feed. In **War room**, inspect an agent. **Request a model annotation** is optional and can consume provider quota; it cannot place an order.
3. **Stop worker** and **Sign out**. Start OAuth again, cancel it at Deriv, then explicitly select the PAT fallback. Repeat the demo balance and observation checks. A 401 is a rejected/expired credential or mismatched PAT app ID; a 403 calls for checking scope/account permissions. A state error requires a fresh OAuth attempt in the **same browser on the same origin**. No retry switches protocols automatically.
4. Sign out and revoke the test PAT in Deriv if you no longer need it. Logout discards the worker’s in-memory copy and closes the account sockets; it **does not revoke the PAT at Deriv**. No real-money order is part of this checklist.

**Automated evidence:** `tests/test_meridian_sign_in.py` runs the private API through PKCE exchange or PAT, account discovery, an account-specific OTP socket, a research frame and logout with a loopback exchange. For the real mobile-browser-to-worker path, install `playwright-core` on Node’s module path, set `BROWSER_EXECUTABLE` to Chromium, and run `MERIDIAN_BROWSER_TEST=1 python -m pytest -q -s tests/test_meridian_browser_sign_in.py`. The browser drives the actual worker over local HTTP/WS; consent, broker and credentials are fixtures. It is not a live Deriv sign-in.
