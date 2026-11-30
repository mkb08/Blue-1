# Run Meridian from your phone with GitHub Codespaces

**Don't want Codespaces?** Use the [Google Cloud Shell instructions](google-cloud-shell.md) instead. No Codespaces plan is needed.

The **Codespace is your worker computer**. GitHub sign-in protects its dashboard. Deriv sign-in lets that dashboard show your demo balance. You don't need your own server or the public replay. This launcher doesn't import Vercel keys or call paid AI services. **Trading stays off.**

## 1. Start the computer

1. Check your [GitHub usage and billing](https://github.com/settings/billing/usage). Compute counts while the Codespace runs; storage counts while you keep it. [About the monthly allowance](https://docs.github.com/en/billing/concepts/product-billing/github-codespaces).
2. In your phone browser, [create the Meridian Codespace](https://codespaces.new/mkb08/Blue-1/tree/arena/d76fd6dd-blue-1). Check the branch is **`arena/d76fd6dd-blue-1`**, choose the smallest machine offered (2 cores if available), then tap **Create codespace**. You can skip the app-ID fields for now.
3. When setup finishes, open **☰ → Terminal → New Terminal** in the editor. Type this and press Enter:

   ```sh
   ./demo
   ```

## 2. Connect your demo account

1. **Copy the first URL** the terminal prints. It ends in **`/auth/callback`**: it's where Deriv sends your browser after sign-in. In another tab at [Deriv](https://developers.deriv.com/), open **Registered apps**. Create or edit an **OAuth 2.0** app and save that exact URL as its redirect URL. Enable the **`trade`** scope for the account list and connection; no payment or account-management scope is needed.
2. **Answer the terminal prompts.** Enter your OAuth app's **public ID**. For the fallback, create or edit a **separate PAT app** at Deriv with `trade` scope and enter its **public ID**, **not a token**. Leave the second ID blank if you only want to try OAuth for now. Typing is hidden. At **Verified demo account ID**, press **Enter** this first time.
3. **Check privacy.** In the editor's **Ports** tab, port **8000** must stay **Private**, not Organization or Public, for the whole session. The launcher checks this before serving. If GitHub's CLI cannot read visibility, it asks you to confirm the Ports row and tests for a GitHub sign-in challenge. If 8000 is missing, tap **Add port → 8000**, set **Private**, then run `./demo` again. Leave the internal protocol **HTTP**; the phone uses **HTTPS**.
4. **Open the second URL** (no `/auth/callback`) in a new tab of the same browser, signed in to GitHub. A signed-out browser should **not** see Meridian. If it does, stop and fix port visibility before continuing. Tap **Connect Deriv → Sign in with Deriv**. Check the demo ID, currency and balance against Deriv. Real accounts are excluded. On this first run you can see the balance, but observation is locked.

**If OAuth fails:** Check the registered callback and retry in the same browser. Or choose **Use a personal access token (PAT) instead**. Enter a Deriv Options PAT issued for your PAT app **only in the masked field on the private dashboard**. Never put a PAT, password or callback code in chat, a terminal, Codespaces settings, Git or Vercel. [How the two Deriv registrations differ](https://developers.deriv.com/docs/intro/authentication/).

## 3. Observe, then stop

- **To observe:** Note your verified demo ID, **Sign out**, and return to the editor. Stop the command with **Ctrl+C** (or the terminal's trash icon, then **New Terminal**). Run `./demo` again. Press Enter to keep the saved app IDs; this time enter the demo account ID. Sign in again → **Worker settings → Start observing**. Look for **Worker feed** and fresh timestamps. **Synthetic replay** is not live data.
- **To finish:** **Stop worker → Sign out**, then [Your codespaces](https://github.com/codespaces) → **⋯ → Stop codespace**. Closing a browser tab does not stop it. Revoke an unneeded PAT at Deriv; signing out doesn't revoke it.
- **Next time:** Resume the **same** Codespace and run `./demo`. A new Codespace needs a new callback. Sessions are not saved; typed public app IDs and the private ledger stay under `var/meridian-phone/`, outside Git. Deleting the Codespace deletes its local data. It can sleep when idle, so this is for supervised use, not 24/7 monitoring.
