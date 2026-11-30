// Run by test_meridian_browser_sign_in.py against its short-lived loopback worker.
// Only Deriv's consent page is substituted in the browser. No live credentials.
const assert = require("node:assert/strict");
const { chromium } = require("playwright-core");
const origin = process.argv[2];
assert(/^https?:\/\/127\.0\.0\.1:\d+$/.test(origin));
const preview = origin.startsWith("https:");
const fixtureEpoch = Number(process.argv[3]),
  offset = fixtureEpoch - Date.now();
async function main() {
  const browser = await chromium.launch({
    executablePath: process.env.BROWSER_EXECUTABLE,
    headless: true,
    args: ["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
  });
  try {
    if (preview) {
      const ctx = await browser.newContext({ ignoreHTTPSErrors: true }); // fixture certificate only
      const p = await ctx.newPage();
      await p.route("**/api/session/check", async (route) => {
        // Model a preview that rewrites Origin. Use the actual worker's rejection.
        const r = await route.fetch({
          headers: { ...route.request().headers(), origin: "null" },
        });
        assert.equal(r.status(), 403);
        await route.fulfill({ response: r });
      });
      await p.goto(origin + "/preview/check");
      await p
        .getByRole("status")
        .filter({ hasText: "Connection check failed" })
        .waitFor();
      assert.equal(p.url(), origin + "/preview/check");
      assert.equal(await p.locator("input,form").count(), 0);
      await ctx.close();
    }
    for (const method of ["OAuth", "PAT"]) {
      const ctx = await browser.newContext({
        viewport: { width: 390, height: 844 },
        isMobile: true,
        hasTouch: true,
        ignoreHTTPSErrors: preview, // test origin is strictly an ephemeral loopback port
      });
      const p = await ctx.newPage(),
        errors = [],
        states = [];
      if (fixtureEpoch)
        await ctx.clock.setSystemTime(new Date(Date.now() + offset));
      p.setDefaultTimeout(6500);
      p.on("pageerror", (err) => errors.push(err.message));
      if (preview)
        p.on("response", async (r) => {
          if (r.url() === origin + "/api/state" && r.ok())
            states.push(await r.text().catch(() => "")); // navigation may cancel a poll
        });
      p.on("websocket", (socket) => {
        assert(!preview, "Cloud Shell uses the authenticated HTTP feed");
        assert.equal(socket.url(), origin.replace(/^http/, "ws") + "/ws");
        socket.on("framereceived", (f) => states.push(String(f.payload)));
      });
      await p.route("**/*", async (route) => {
        const u = new URL(route.request().url());
        assert.equal(u.origin, origin);
        if (u.pathname !== "/auth/login") return route.continue();
        const redirect = await route.fetch({ maxRedirects: 0 });
        assert.equal(redirect.status(), 303);
        const consent = new URL(redirect.headers().location),
          q = consent.searchParams;
        assert.equal(
          consent.origin + consent.pathname,
          "https://auth.deriv.com/oauth2/auth",
        );
        assert.equal(q.get("redirect_uri"), origin + "/auth/callback");
        assert.equal(q.get("code_challenge_method"), "S256");
        assert.equal(q.get("scope"), "trade");
        const callback = new URL(q.get("redirect_uri"));
        callback.searchParams.set("state", q.get("state"));
        callback.searchParams.set(
          method === "OAuth" ? "code" : "error",
          method === "OAuth" ? "browser-code" : "access_denied",
        );
        // Deliver the provider's simulated decision to the real callback route.
        return route.fulfill({
          response: redirect,
          headers: { ...redirect.headers(), location: callback.href },
        });
      });
      const button = (a) =>
        p.locator(`button[data-action="${a}"]:visible`).last();
      await p.goto(origin + (preview ? "/preview/check" : "/"), {
        waitUntil: "domcontentloaded",
      });
      await p
        .getByText("Connect Deriv", { exact: true })
        .waitFor({ state: "attached" });
      await button("account").click();
      const cookie = async () =>
        (await ctx.cookies(origin)).find(
          (c) => c.name === "meridian_m5_session",
        ).value;
      const before = await cookie();
      await p.getByRole("link", { name: /Sign in with Deriv/ }).click();
      if (method === "PAT") {
        await p
          .locator("#auth-notice")
          .filter({ hasText: "not granted" })
          .waitFor();
        const token = p.getByLabel("Deriv personal access token");
        assert.equal(await token.getAttribute("type"), "password");
        await token.fill("browser-rejected");
        await p.getByRole("button", { name: "Sign in with PAT" }).click();
        await p
          .locator("#auth-notice")
          .filter({ hasText: "rejected the credential" })
          .waitFor();
        assert.equal(await token.inputValue(), "");
        await token.fill("browser-pat");
        await p.getByRole("button", { name: "Sign in with PAT" }).click();
      }
      await p.locator(".balance").filter({ hasText: "55" }).waitFor();
      assert.notEqual(await cookie(), before);
      assert.equal(new URL(p.url()).search, "");
      await button("account").click();
      assert.match(
        await p.locator("dialog").innerText(),
        new RegExp("via " + method),
      );
      assert.equal(await p.locator("dialog .accountrow").count(), 1);
      assert.doesNotMatch(await p.locator("dialog").innerText(), /DOT99/);
      if (fixtureEpoch) {
        await button("close").click();
        assert.equal(await p.locator("#auto-state").textContent(), "Off");
        await button("auto-review").click();
        await p
          .getByRole("heading", { name: "Turn on demo automation?" })
          .waitFor();
        await button("close").click(); // cancel must not even start observation
        const state = async () =>
          (await (await ctx.request.get(origin + "/api/state")).json()).desk;
        assert.equal((await state()).owned, false);
        await button("auto-review").click();
        const input = p.getByLabel("Type ARM DEMO DOT44");
        await input.fill("ARM REAL DOT44");
        await p.getByRole("button", { name: "Confirm On" }).click();
        await p
          .locator("#auto-error")
          .filter({ hasText: "confirmation" })
          .waitFor();
        assert.equal((await state()).owned, false);
        await input.fill("ARM DEMO DOT44");
        await p.getByRole("button", { name: "Confirm On" }).click();
        await p
          .locator('#auto-panel[data-state="on"]')
          .waitFor({ timeout: 14000 })
          .catch(async (err) => {
            const d = await state();
            throw Error(
              `Demo fixture (${method}): ${d.autoNotice || d.fault || d.state}`,
              { cause: err },
            );
          });
        assert((await state()).armed);
        const lease = (await state()).lease;
        await p.reload({ waitUntil: "domcontentloaded" });
        await p.locator('#auto-panel[data-state="on"]').waitFor();
        assert.equal((await state()).lease, lease);
      } else {
        assert(await p.locator("#auto-panel").isHidden());
        await button("settings").click();
        await button("start").click();
      }
      await p
        .locator("#mode")
        .filter({ hasText: "Worker feed" })
        .waitFor({ timeout: 11000 });
      await p.locator("#trace").waitFor();
      assert.equal(await p.locator("#seek").count(), 0);
      if (fixtureEpoch) {
        await p.locator("#auto-off").click();
        await p.locator('#auto-panel[data-state="off"]').waitFor();
        await p
          .locator("#mode")
          .filter({ hasText: "Synthetic replay" })
          .waitFor();
        const { desk, mirror } = await (
          await ctx.request.get(origin + "/api/state")
        ).json();
        assert(
          !desk.armed &&
            !desk.owned &&
            !desk.autoStarting &&
            mirror.active === "DOT44",
        );
      }
      await button("account").click();
      if (preview && method === "PAT") {
        // Sign out elsewhere in the same browser. A denied poll must also clear
        // the still-open account dialog and stale balance on the original tab.
        const r = await ctx.request.post(origin + "/auth/logout", {
          headers: { Origin: origin },
          data: {},
        });
        assert.equal(r.status(), 200);
        await p.locator("dialog[open]").waitFor({ state: "detached" });
      } else await button("logout").click();
      await p
        .locator("#connect-label")
        .filter({ hasText: "Connect Deriv" })
        .waitFor({ state: "attached" });
      assert.equal(await p.locator(".balance").count(), 0);
      assert(states.some((v) => v.includes('"active":"DOT44"')));
      assert(
        !states.some((v) => /browser-(?:code|pat|bearer|rejected|otp)/.test(v)),
      );
      assert.deepEqual(errors, []);
      await ctx.close();
    }
    console.log(
      "Passed mobile worker: OAuth and denied OAuth → manual PAT, live balance and research frame, rotated session and logout. Broker is loopback.",
    );
  } finally {
    await browser.close();
  }
}
main().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
