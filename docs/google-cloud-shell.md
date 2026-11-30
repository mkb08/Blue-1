# Phone demo on Google Cloud Shell

**Google runs the worker while you use it.** Cloud Shell itself is [free with a Google Cloud account](https://cloud.google.com/shell/pricing). This setup uses its [owner-only HTTPS Web Preview](https://docs.cloud.google.com/shell/docs/using-web-preview). It does **not** create a paid VM, deploy Cloud Run, enable billing, or use GitHub Codespaces. Trading is **off**, real accounts are excluded, and no paid AI keys are used.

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
