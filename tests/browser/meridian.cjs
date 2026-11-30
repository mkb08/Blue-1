// Optional browser acceptance. The worker is always simulated. Extra arguments
// exercise the actual archive: a local HTML file (offline) or a loopback static server.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { chromium } = require("playwright-core");
const root = path.join(__dirname, "../../terminal");
const read = (n) => fs.readFileSync(path.join(root, n));
const tape = JSON.parse(read("replay.json"));
const csp = JSON.parse(read("vercel.json")).headers[0].headers.find(
  (x) => x.key === "Content-Security-Policy",
).value;
async function main() {
  const browser = await chromium.launch({
    executablePath: process.env.BROWSER_EXECUTABLE,
    headless: true,
    args: ["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
  });
  const errors = [];
  try {
    const extra = process.argv
      .slice(2)
      .map((arg) =>
        /^http:\/\/127\.0\.0\.1:\d+\/?$/.test(arg)
          ? new URL(arg)
          : pathToFileURL(path.resolve(arg)),
      );
    for (const target of ["archive", "worker", ...extra]) {
      const mocked = typeof target === "string";
      const url = mocked ? new URL("http://meridian.test/") : target;
      const file = url.protocol === "file:";
      const live = target === "worker";
      const ctx = await browser.newContext({
        offline: file,
        isMobile: !live,
        hasTouch: !live,
        viewport: live
          ? { width: 1340, height: 900 }
          : { width: 390, height: 844 },
      });
      const p = await ctx.newPage();
      p.setDefaultTimeout(4000);
      p.on("pageerror", (e) => errors.push(e.message));
      p.on("console", (m) => {
        if (m.type() === "error") errors.push(m.text());
      });
      const events = [];
      let pushed = null;
      const snap = {
        execution_mode: "off",
        protocol: "v3",
        login_configured: true,
        desk: {
          owned: false,
          permitted: true,
          armed: false,
          revision: 0,
          lease: null,
          state: "idle",
          dailyCap: "3",
          armSeconds: 300,
        },
        mirror: {
          active: "VRTC1",
          accounts: [
            {
              id: "VRTC1",
              kind: "demo",
              balance: "1000.00",
              currency: "USD",
              selectable: true,
              status: "live",
            },
            {
              id: "CR2",
              kind: "real",
              balance: "25.00",
              currency: "EUR",
              selectable: true,
              status: "live",
            },
          ],
          transactions: [
            {
              action: "buy",
              amount: "-1",
              contract_id: "123",
              transaction_id: "999",
              currency: "USD",
            },
          ],
          positions: [],
        },
      };
      await p.routeWebSocket("**/*", (ws) => {
        assert(live && ws.url() === "ws://meridian.test/ws");
        pushed = ws;
        ws.send(JSON.stringify(snap));
      });
      p.on("request", (req) => {
        if (file && req.url() !== url.href && !req.url().startsWith("data:"))
          errors.push(
            `Standalone file requested another resource: ${req.url()}`,
          );
      });
      await p.route("**/*", async (r) => {
        const u = new URL(r.request().url());
        if (file && u.href === url.href) return r.continue();
        if (file || u.origin !== url.origin)
          throw Error("Unexpected request: " + u.href);
        const uri = u.pathname;
        events.push(uri);
        if (target === "archive" && uri === "/runtime.json") {
          return r.fulfill({
            json: {
              service: "meridian-m5-blue1",
              transport: "archive",
              workerOrigin: "https://private-worker.example.test",
            },
          });
        }
        if (live) {
          const json = (v) => r.fulfill({ json: v });
          if (uri === "/runtime.json")
            return json({
              service: "meridian-m5-blue1",
              transport: "websocket",
            });
          if (uri === "/api/bootstrap" || uri === "/api/state")
            return json(snap);
          if (uri === "/api/switch") {
            assert.equal(r.request().postDataJSON().account_id, "CR2");
            snap.mirror.active = "CR2";
            return json({ ok: true });
          }
          if (uri === "/api/desk/control") {
            const a = r.request().postDataJSON().action;
            assert(["start", "stop"].includes(a));
            const owned = a === "start";
            Object.assign(snap.desk, {
              state: owned ? "observing" : "idle",
              owned,
              streamLive: owned,
              lease: owned ? 1 : null,
              revision: snap.desk.revision + 1,
            });
            return json(snap.desk);
          }
          if (uri === "/api/desk/live")
            return json({
              lease: 1,
              revision: snap.desk.revision,
              frames: { R_25: tape.frames.R_25[9] },
              learning: tape.learning,
              audit: [],
            });
        }
        const name = uri === "/" ? "index.html" : uri.slice(1);
        assert(
          [
            "index.html",
            "icons.svg",
            "meridian.svg",
            "desk.js",
            "desk.css",
            "replay.json",
            "runtime.json",
          ].includes(name),
          `Unexpected ${name}`,
        );
        if (!mocked) return r.continue();
        return r.fulfill({
          headers: {
            "Content-Security-Policy": csp,
            "Content-Type": {
              css: "text/css",
              html: "text/html",
              js: "application/javascript",
              svg: "image/svg+xml",
              json: "application/json",
            }[name.split(".").pop()],
          },
          body: read(name),
        });
      });
      await p.goto(url.href);
      await p.waitForSelector("#trace");
      const button = (a) =>
        p.locator(`button[data-action="${a}"]:visible`).last();
      if (!live) {
        assert.match(await p.locator("#mode").innerText(), /synthetic replay/i);
        assert.equal(await p.locator("#symbol").inputValue(), "R_25");
        assert.match(await p.locator("#page").innerText(), /Stand aside/);
        assert(
          await p
            .locator(".metric-title use")
            .first()
            .evaluate((el) => el.getBBox().width > 0),
          "The icon sprite must render, including on file://",
        );
        assert(
          await p.evaluate(
            () => document.documentElement.scrollWidth <= innerWidth,
          ),
        );
        await button("account").click();
        assert.match(
          await p.locator("dialog").innerText(),
          /credential-free replay/,
        );
        assert.equal(await p.locator("input[type=password]").count(), 0);
        assert(await p.locator("#auto-panel").isHidden());
        if (target === "archive")
          assert.equal(
            await p
              .getByRole("link", { name: /Open private worker/ })
              .getAttribute("href"),
            "https://private-worker.example.test/",
          );
        await button("close").click();
        await p.locator("[data-chart=candles]").click();
        assert((await p.locator("#trace rect").count()) > 8);
        await p.locator("#symbol").selectOption("R_10");
        await button("reset").click();
        assert.match(await p.locator("#page").innerText(), /Opening recon/);
        await button("play").click();
        await p.locator('#seek:not([value="0"])').waitFor();
        await button("play").click();
        await p.locator("#seek").focus();
        await p.keyboard.press("End");
        assert.match(await p.locator("#page").innerText(), /Expiry guard/);
        await button("menu").click();
        await p.locator("[data-nav=room]").click();
        await button("ask-risk").click();
        assert.match(await p.locator("#tape").innerText(), /Blocking roles/);
        await p.locator("#question").fill("What does agent 14 say?");
        await p.locator("#question").press("Enter");
        assert.match(await p.locator("#tape").innerText(), /Sandbox verifier/);
        assert.equal(await p.locator(".agentbtn").count(), 20);
        await p.locator('[data-agent="14"]').click();
        await button("close").click();
        await button("menu").click();
        await p.locator("[data-nav=matrix]").click();
        await p.locator(".heatcell[data-cell]").first().click();
        assert.match(
          await p.locator("#dialog-body").innerText(),
          /not an order ticket/,
        );
        await button("close").click();
        await p.locator("#filter").selectOption("priced");
        await button("menu").click();
        await p.locator("[data-nav=positions]").click();
        assert.match(
          await p.locator("#page").innerText(),
          /No account connected/,
        );
        await button("menu").click();
        await p.locator("[data-nav=learning]").click();
        await button("model").click();
        await button("close").click();
        assert.equal(
          events.some((u) => /^\/(api|auth)\//.test(u)),
          false,
        );
      } else {
        await p.locator(".balance").filter({ hasText: "1000.00" }).waitFor();
        await button("account").click();
        await p.locator("[data-switch=CR2]").click();
        await p.locator("[data-switch=CR2]:disabled").waitFor();
        await button("close").click();
        await p.locator("[data-nav=positions]").click();
        await p.locator("[data-ledger=transactions]").click();
        assert.match(await p.locator("tbody").innerText(), /999/);
        await button("settings").click();
        await button("start").click();
        await p.locator("dialog").waitFor({ state: "hidden" });
        await p.locator("[data-nav=overview]").click();
        await p.waitForSelector("#trace");
        assert.equal(await p.locator("#seek").count(), 0);
        snap.mirror.accounts[1].balance = "26.20";
        pushed.send(JSON.stringify(snap));
        await p.locator(".balance").filter({ hasText: "26.20" }).waitFor();
        await button("settings").click();
        assert.equal(await p.locator("[data-action=arm-form]").count(), 0);
        await button("stop").click();
        await p
          .locator("#mode")
          .filter({ hasText: "Synthetic replay" })
          .waitFor();
        assert(events.includes("/api/desk/live"));
      }
      if (!mocked && !file) {
        assert(
          events.includes("/replay.json") && events.includes("/runtime.json"),
        );
      }
      await ctx.close();
      assert.deepEqual(errors, []);
      if (!mocked)
        console.log(
          `Passed: ${file ? "offline file" : "served replay"} ${url.href}`,
        );
    }
    console.log(
      "Passed: mobile archive, all five views, replay controls, chat/matrix/model inspection, isolated operator controls, WS balance updates and account switch.",
    );
  } finally {
    await browser.close();
  }
}
main().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
