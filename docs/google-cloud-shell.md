# Phone demo on Google Cloud Shell

**Google runs the worker while you use it.** Cloud Shell itself is [free with a Google Cloud account](https://cloud.google.com/shell/pricing). This setup uses its [owner-only HTTPS Web Preview](https://docs.cloud.google.com/shell/docs/using-web-preview). It does **not** create a paid VM, deploy Cloud Run, enable billing, or use GitHub Codespaces. The normal `./demo` command keeps trading **off**. Real accounts are always excluded and no paid AI keys are used. A real-money session is a different launcher with its own confirmations: see [supervised live trading](live-trading.md).

### Cloud Shell limits that matter for real money

Google recycles the preview host and ends idle sessions. The Deriv redirect URI changes with the host, so it must be re-registered each session, and an order in flight when the session dies is ambiguous by construction. Use the live launcher for short supervised sessions only, back up `var/meridian-live/`, and prefer a stable host for anything longer.

## First time on your phone

1. [Open the Google Cloud Shell terminal](https://shell.cloud.google.com/?show=terminal&ephemeral=false) in a normal browser tab and sign in to Google. Use the **regular session**, not Ephemeral mode. There is no machine plan to choose. If you're asked to add a card, start a billing trial, or upgrade, stop; none of those steps is part of this demo.
2. Paste this line into the terminal and press Enter. It downloads this branch into your private home directory. The first run also installs the Python requirements there.

   ```sh
   git clone --depth 1 --branch arena/d76fd6dd-blue-1 https://github.com/mkb08/Blue-1.git ~/meridian-google && cd ~/meridian-google && ./demo
   ```

3. The terminal prints your **redirect URL** ending in `/auth/callback`. In a second tab, open **Registered apps** at [Deriv](https://developers.deriv.com/). Save that exact URL on your **OAuth 2.0** app. Enable the **`trade`** scope needed to read the Options account list and obtain the connection ticket. No payment or account-management scope is needed.
4. Back in the terminal, enter your **OAuth app's public ID**. For the manual fallback, enter the **public ID of your separate Deriv PAT app**, also with `trade` scope. This is **not a token**; press Enter if you don't have that app yet. Typing is hidden. At **Verified demo account ID**, **press Enter** this first time.
5. Open the printed **`/preview/check`** link in a new tab of the **same browser**, signed in to the same Google account. The launcher checks that anonymous access is denied. The page then checks that your tab can send a private request and receive worker updates before taking you to Meridian. The dashboard uses ordinary HTTPS; only the worker connects to Deriv. A signed-out visitor must not see Meridian. If the check fails, don't enter credentials or make a public tunnel. Retry the latest printed link from the running session.
6. Tap **Connect Deriv → Sign in with Deriv**. Compare the demo ID, balance and currency with Deriv. If OAuth fails, check the registered redirect or explicitly choose **Use a personal access token (PAT) instead**. A matching Deriv Options PAT goes **only** in the masked field on your private worker, never in the terminal, a URL, Git, chat or the public replay.

## Observe and finish

- The first run can show your demo balance but cannot start observation. Note the verified demo account ID, **Sign out**, and press **Ctrl+C** in the terminal. Run the following line, press Enter to keep your app IDs, and enter that demo ID when prompted:

  ```sh
  cd ~/meridian-google && ./demo
  ```

- Open the new check link, sign in, then tap **Worker settings → Start observing**. Look for **Worker feed** and current timestamps. **Synthetic replay** is not the live feed. When done, select **Stop worker → Sign out**, press **Ctrl+C** in Cloud Shell and type `exit`. Revoke an unneeded PAT at Deriv; sign-out doesn't revoke it.
- On later visits use the same `cd ~/meridian-google && ./demo` command. If the printed callback changed with the VM, update it at Deriv **before** signing in. Typed public app IDs and the local research ledger stay under `~/meridian-google/var/meridian-phone/`, ignored by Git; broker tokens and sign-in sessions do not survive a restart.

**Limits:** This is a supervised web-app test, not always-on hosting. Google's [limits](https://docs.cloud.google.com/shell/docs/quotas-limits) include a default 50 hours/week, termination after 40 minutes of inactivity, and a 12-hour session cap. The normal 5 GB home disk survives ordinary sessions but may be deleted after 120 days of inactivity. Use the plain terminal link above: [third-party repo launch links](https://docs.cloud.google.com/shell/docs/open-in-cloud-shell) use a temporary environment. No keep-alive service or paid resource is needed.

## Optional: turn demo trading on and off from the phone

Already signed in? In **Accounts**, note your verified **DEMO** account ID privately. Sign out, return to the Cloud Shell terminal and press **Ctrl+C**. Update this checkout and start in demo-trading mode:

```sh
cd ~/meridian-google && git pull --ff-only && ./demo --demo-trading
```

1. Press Enter to reuse your saved app IDs. Enter your verified demo account ID (required in this mode). At **Approved live model hash**, supply only the exact 64-character hash of a model you independently evaluated on your live demo feed. Don't have one yet? **Press Enter.** You can still observe, and no order can be sent without a matching local approval.
2. Open the printed **`/preview/check`** link, sign in, and find **Autostart** above the overview cards. It starts **Off**. Tap **Turn on**, review the account and limits, type the displayed `ARM DEMO …` confirmation and tap **Confirm On**. This one request starts or reuses your live worker, runs the council and guardian, and checks once for permission to trade. Do not put your ID, tokens or callback codes in chat.
3. **Starting** means it is waiting for a fresh live panel (up to 30 seconds); it cannot place orders yet. **On** means demo trading is armed, not that a trade happened. A missing/mismatched model approval, stale connection, high latency, unresolved order or other failed check keeps it **Off**, with the reason shown. Observation can continue. Use **Worker feed → Learning journal → Inspect version** to identify the frozen live model, not the synthetic replay. After independent validation, restart with its approved hash, or use the account-local approval file from the [operator runbook](phase-4-meridian.md#from-a-motion-to-an-order). There is no browser approval of a model.
4. **Turn off** cancels a start or disarms and stops the worker; you remain signed in. It does not reverse an order already sent or sell an open contract. Check **Positions** or your Deriv demo statement for existing positions. If the connection drops, don't assume an unseen stop succeeded; reconnect and check, or stop the foreground launcher in Cloud Shell.

**Limits:** one demo account, maximum stake **1** and daily gross cap **3** in its currency, at most one entry attempt per five-minute window. The grant ends at the current window boundary or after at most 300 seconds, whichever is first. A disconnect/change of broker connection or approved model also invalidates the grant. It **never renews itself**; observation alone may continue. Signing out, changing accounts or stopping the worker ends the run. Refreshing the page only reads its status; closing the tab is **not** a stop command. The switch does not boot Google Cloud Shell, run 24/7, or enable real-money trading. Use plain `./demo` whenever you want strictly observe-only mode.
