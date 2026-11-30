"use strict";
const $ = (id) => document.getElementById(id);
const node = (tag, text, cls) => {
  const n = document.createElement(tag);
  n.textContent = text;
  if (cls) n.className = cls;
  return n;
};
let data = {},
  tab = "positions",
  socket,
  retry = 500,
  switching = false,
  lastNotice;
function warn(text) {
  $("notice").textContent = text || "";
  $("notice").hidden = !text;
}
async function post(path, value) {
  const r = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(value),
  });
  if (!r.ok) throw new Error((await r.json()).detail || "Request failed.");
}
function ledger() {
  for (const name of ["positions", "transactions"])
    $(name).setAttribute("aria-pressed", String(name === tab));
  const pos = tab === "positions",
    cols = pos
      ? ["contract_id", "contract_type", "status", "buy_price", "bid_price"]
      : ["transaction_id", "action", "contract_id", "currency", "amount"];
  const table = document.createElement("table"),
    head = table.createTHead().insertRow(),
    body = table.createTBody();
  for (const col of cols) head.append(node("th", col.replaceAll("_", " ")));
  const rows = data.mirror?.[tab] || [];
  for (const item of rows) {
    const row = body.insertRow();
    for (const col of cols) row.insertCell().textContent = item[col] ?? "—";
  }
  if (!rows.length) {
    const cell = body.insertRow().insertCell();
    cell.colSpan = cols.length;
    cell.className = "zero";
    cell.textContent = data.mirror
      ? pos
        ? "No open positions on this account."
        : "No recent transactions on this account."
      : "Connect an account to view broker records.";
  }
  $("ledger").replaceChildren(table);
}
function headerBalances(accounts, disconnected = false) {
  const list = $("header-balances"),
    items = document.createDocumentFragment();
  for (const kind of ["real", "demo"]) {
    for (const a of accounts.filter((item) => item.kind === kind)) {
      const label = `${kind.toUpperCase()} · ${a.id}`;
      const box = node("div", "", "header-balance"),
        status = disconnected ? "disconnected" : a.status;
      box.append(
        node("small", label),
        node("strong", `${a.balance ?? "—"} ${a.currency}`),
      );
      if (status !== "live") box.append(node("span", status));
      items.append(box);
    }
  }
  list.replaceChildren(items);
  list.hidden = !list.childElementCount;
  $("terminal-label").hidden = !list.hidden;
}
function paint(d) {
  data = d;
  const m = d.mirror,
    feed = m?.accounts.find((a) => a.id === m.active);
  $("protocol").textContent =
    d.protocol === "v3" ? "Legacy v3" : "OAuth · PKCE";
  $("mode").textContent = d.execution_mode.toUpperCase();
  if (!d.login_configured && d.protocol === "v3") {
    $("access-note").textContent =
      "Set your registered DERIV_APP_ID in .env and restart the worker to enable sign-in. Order execution is off by default.";
    $("credential").disabled = true;
    $("paste").querySelector("button").disabled = true;
  }
  headerBalances(m?.accounts || []);
  $("logout").hidden = !m;
  $("active").textContent = m?.active || "—";
  $("ping").textContent = m?.ping_ms != null ? `${m.ping_ms} ms` : "—";
  $("status").textContent = feed?.status || "Not connected";
  $("status").className = "badge" + (feed?.status === "live" ? " live" : "");
  if (d.notice !== lastNotice) {
    warn(d.notice);
    lastNotice = d.notice;
  }
  if (m?.orders_uncertain)
    warn(
      "Order acknowledgement lost. Check your official statement before signing in again.",
    );
  if (m) {
    const groups = document.createDocumentFragment();
    for (const kind of ["demo", "real", "unknown"]) {
      const accounts = m.accounts.filter((a) => a.kind === kind);
      if (!accounts.length) continue;
      groups.append(
        node("div", `${kind.toUpperCase()} ACCOUNTS`, "eyebrow accounts-title"),
      );
      for (const a of accounts) {
        const b = node(
          "button",
          "",
          `account ${a.id === m.active ? "selected" : ""}`,
        );
        b.disabled = switching || !a.selectable;
        b.setAttribute("aria-pressed", String(a.id === m.active));
        b.append(
          node("strong", a.id),
          node("small", a.status),
          node("span", `${a.balance ?? "—"} ${a.currency}`, "value"),
        );
        if (a.error) b.title = a.error;
        b.onclick = async () => {
          if (switching) return;
          switching = true;
          paint(data);
          try {
            await post("/api/switch", { account_id: a.id });
            await refresh();
          } catch (e) {
            warn(e.message);
          } finally {
            switching = false;
            paint(data);
          }
        };
        groups.append(b);
      }
    }
    $("accounts").replaceChildren(groups);
  }
  ledger();
}
async function refresh() {
  const r = await fetch("/api/state");
  if (!r.ok) throw new Error("Session unavailable. Reload this page.");
  paint(await r.json());
}
function connect() {
  const url = new URL("/ws", location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  socket = new WebSocket(url);
  socket.onmessage = (e) => {
    retry = 500;
    paint(JSON.parse(e.data));
  };
  socket.onclose = () => {
    if (data.mirror) {
      headerBalances(data.mirror.accounts, true);
      $("status").textContent = "Feed disconnected";
      $("status").className = "badge";
    }
    setTimeout(async () => {
      try {
        await refresh();
        connect();
      } catch (e) {
        warn(e.message);
      }
    }, retry);
    retry = Math.min(retry * 2, 10000);
  };
}
$("paste").onsubmit = async (e) => {
  e.preventDefault();
  const input = $("credential"),
    btn = e.target.querySelector("button");
  btn.disabled = true;
  const value = input.value;
  input.value = "";
  try {
    await post("/auth/fallback", { value });
    location.replace("/");
  } catch (e) {
    warn(e.message);
  } finally {
    btn.disabled = false;
  }
};
$("logout").onclick = async () => {
  try {
    await post("/auth/logout", {});
    location.replace("/");
  } catch (e) {
    warn(e.message);
  }
};
for (const name of ["positions", "transactions"])
  $(name).onclick = () => {
    tab = name;
    ledger();
  };
function clock() {
  $("utc").textContent = new Date().toISOString().slice(11, 19) + " UTC";
}
clock();
setInterval(clock, 1000);
ledger();
refresh()
  .then(() => {
    if (data.mirror) connect();
  })
  .catch((e) =>
    warn(
      window.self !== window.top
        ? "Open this console in its own tab to enable its session cookie."
        : e.message,
    ),
  );
