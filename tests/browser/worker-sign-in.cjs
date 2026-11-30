// Run by test_meridian_browser_sign_in.py against its short-lived loopback worker.
// Only Deriv's consent page is substituted in the browser. No live credentials.
const assert = require("node:assert/strict");
const { chromium } = require("playwright-core");
const origin = process.argv[2];
assert(/^http:\/\/127\.0\.0\.1:\d+$/.test(origin));
async function main() {
  const browser = await chromium.launch({
    executablePath: process.env.BROWSER_EXECUTABLE,
    headless: true,
    args: ["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
  });
  try {
    for (const method of ["OAuth", "PAT"]) {
      const ctx = await browser.newContext({
        viewport: { width: 390, height: 844 },
        isMobile: true,
        hasTouch: true,
      });
      const p = await ctx.newPage(),
        errors = [],
        states = [];
      p.setDefaultTimeout(6500);
      p.on("pageerror", (err) => errors.push(err.message));
      p.on("websocket", (socket) => {
        assert.equal(socket.url(), origin.replace("http:", "ws:") + "/ws");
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
      await p.goto(origin);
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
      await button("settings").click();
      await button("start").click();
      await p
        .locator("#mode")
        .filter({ hasText: "Worker feed" })
        .waitFor({ timeout: 11000 });
      await p.locator("#trace").waitFor();
      assert.equal(await p.locator("#seek").count(), 0);
      await button("account").click();
      await button("logout").click();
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
