"use strict";
const $ = (id) => document.getElementById(id),
  embeddedTape = $("meridian-offline-tape"),
  iconPrefix = embeddedTape ? "#m5-icon-" : "/icons.svg#",
  esc = (v) =>
    String(v ?? "—").replace(
      /[&<>"']/g,
      (c) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#39;",
        })[c],
    ),
  icon = (id) =>
    `<svg aria-hidden="true"><use href="${iconPrefix}${id}"/></svg>`,
  txt = (v) => String(v ?? "unknown").replaceAll("_", " "),
  num = (n, d = 2) =>
    n == null
      ? "—"
      : Number(n).toLocaleString("en-US", {
          minimumFractionDigits: d,
          maximumFractionDigits: d,
        }),
  pct = (n, d = 1) => (n == null ? "—" : num(100 * n, d) + "%"),
  signed = (n, d = 2) =>
    n == null ? "—" : (n >= 0 ? "+" : "−") + num(Math.abs(n), d),
  utc = (t) => new Date(t * 1000).toISOString().slice(11, 19),
  mmss = (s) =>
    [Math.floor(s / 60), s % 60]
      .map((i) => String(i).padStart(2, "0"))
      .join(":"),
  tag = (s, c = "") => `<span class="tag ${c}">${esc(s)}</span>`,
  dotTag = (s, c) => `<span class="tag ${c}"><i></i>${esc(s)}</span>`,
  act = (a, label, cls = "outline") =>
    `<button class="${cls}" data-action="${a}">${label}</button>`;
const pages = {
  overview: [
    "Market overview",
    "Market telemetry and council intelligence for the active M5 window.",
    "Research terminal",
    "Overview",
  ],
  room: [
    "War room",
    "Trace the motion, the challenge, and the evidence behind the ruling.",
    "Council intelligence",
    "War room",
  ],
  matrix: [
    "Contract matrix",
    "Compare signed barrier distances and observed NOTOUCH terms.",
    "Opportunity research",
    "Contract matrix",
  ],
  positions: [
    "Positions",
    "Official account positions and transactions, separate from shadow outcomes.",
    "Account monitor",
    "Positions",
  ],
  learning: [
    "Learning journal",
    "Published lessons and prequential model performance from prior windows.",
    "Model intelligence",
    "Learning journal",
  ],
};
const state = {
  tape: null,
  runtime: "archive",
  workerOrigin: null,
  source: "replay",
  symbol: "R_25",
  idx: 0,
  chart: "line",
  heat: "survival",
  filter: "all",
  ledger: "positions",
  page: "overview",
  api: {},
  live: { frames: {}, learning: {}, audit: [] },
  playing: false,
  poller: null,
  connected: false,
  liveRev: -1,
  busy: false,
  loading: false,
  chat: [],
  agentFilter: "all",
  modal: null,
  toastTime: null,
};
let sock = null,
  retry = 700,
  tear = false,
  rerun = 0;
function notify(text) {
  const e = $("toast");
  e.textContent = text;
  e.hidden = false;
  clearTimeout(state.toastTime);
  state.toastTime = setTimeout(() => (e.hidden = true), 4200);
}
function symbols() {
  return state.source === "replay"
    ? Object.keys(state.tape?.frames || {})
    : Object.keys(state.live.frames);
}
function frame() {
  return state.source === "live"
    ? state.live.frames[state.symbol]
    : state.tape?.frames[state.symbol]?.[state.idx];
}
const agent = (n) => state.tape?.roster.find((a) => a.id === n),
  shortName = (n) =>
    ({
      1: "Chronometrist",
      2: "Opening trap mapper",
      3: "Universe scanner",
      4: "First-passage analyst",
      5: "Barrier optimizer",
      6: "Kinetic analyst",
      7: "Drift analyst",
      8: "Magnet mapper",
      9: "Theta specialist",
      10: "Regime specialist",
      11: "Pattern miner",
      12: "Shock sentinel",
      13: "Barrier breaker",
      14: "Sandbox verifier",
      15: "Capital steward",
      16: "Contract guardian",
      17: "Forensic analyst",
      18: "Evolution researcher",
      19: "Session auditor",
      20: "Consensus arbiter",
    })[n] || "Council",
  av = (n) =>
    `<span class="avatar av${+n}">A${String(n).padStart(2, "0")}</span>`,
  symname = (s) => (/^R_\d+$/.test(s) ? `Volatility ${s.slice(2)} Index` : s);
function statusAt(f) {
  return f.debate.posture === "qualified"
    ? "Qualified"
    : f.debate.posture === "observe"
      ? "Observing"
      : "Stand aside";
}
function autoPanel(d, m) {
  const panel = $("auto-panel"),
    acc = m?.accounts.find((a) => a.id === m.active);
  panel.hidden = !(
    state.runtime !== "archive" &&
    d.demoAutostart &&
    (acc?.kind === "demo" || d.owned)
  );
  if (panel.hidden) return;
  const label = !state.connected
    ? "Unknown"
    : d.armed
      ? "On"
      : d.autoStarting
        ? "Starting"
        : "Off";
  panel.dataset.state = label.toLowerCase();
  $("auto-state").textContent = label;
  $("auto-on").disabled = !(
    state.connected &&
    acc?.kind === "demo" &&
    acc.status === "live" &&
    d.permitted &&
    d.autoTicket &&
    !d.armed &&
    !d.autoStarting
  );
  // Off is safe even when a prior On reply (or poll) was lost. Never require a new confirmation to stop.
  $("auto-off").disabled = !d.permitted && !d.owned;
  const text = !state.connected
    ? "Cannot verify worker status. Reconnect or use Turn off."
    : d.armed
      ? "Demo trading is armed for this window. Only qualifying signals can place an order."
      : d.autoStarting
        ? "Starting the live feed and checking the trading grant. No order authority yet."
        : d.fault ||
          d.autoNotice ||
          (!d.permitted
            ? "Select the demo ID allowed by this worker."
            : acc?.status !== "live"
              ? "Waiting for a reconciled demo account connection."
              : d.owned
                ? "Observation only. Trading is off; Turn off also stops the feed."
                : "Turn on starts the live feed, council and trading checks together.");
  if ($("auto-reason").textContent !== text)
    $("auto-reason").textContent = text;
}
function reviewAuto() {
  const d = state.api.desk,
    m = state.api.mirror,
    a = m?.accounts.find((v) => v.id === m.active);
  if (
    state.runtime === "archive" ||
    !state.connected ||
    !d?.demoAutostart ||
    !d.permitted ||
    !d.autoTicket ||
    a?.kind !== "demo" ||
    a.status !== "live" ||
    d.armed ||
    d.autoStarting
  )
    return;
  dialog(
    "Turn on demo automation?",
    `<p>Starts the private worker and 20-agent council for <b>${esc(a.id)}</b>. It will try once to arm trading with <b>demo funds only</b>. The live model must match your local approval.</p>
    ${facts({ "Maximum stake": `${d.stakeCap} ${a.currency}`, "Daily gross cap": `${d.dailyCap} ${a.currency}`, Grant: `Up to ${d.armSeconds}s, ending at this M5 boundary` })}
    <p class="callout warn">No automatic renewal. Closing the tab is not a stop command. Turn off stops new orders; it does not cancel or sell positions already open.</p>
    <form id="auto-form" data-ticket="${esc(d.autoTicket)}"><label for="auto-confirm">Type ARM DEMO ${esc(a.id)}</label>
      <input class="field" id="auto-confirm" required autocomplete="off" autocapitalize="off" spellcheck="false"><p id="auto-error" class="amber" role="alert"></p>
      <div class="actionrow"><button class="primary" type="submit">Confirm On</button></div></form>`,
    "autostart",
  );
}
function header() {
  const m = state.api.mirror,
    d = state.api.desk || {};
  const fresh =
    state.connected &&
    d.streamLive &&
    Date.now() / 1000 - (frame()?.epoch ?? 0) < 4;
  $("mode").classList.toggle("live", state.source === "live" && fresh);
  $("mode").innerHTML =
    `<i></i>${state.source === "live" ? (fresh ? "Worker feed" : "Awaiting fresh frame") : "Synthetic replay"}`;
  autoPanel(d, m);
  $("kill-switch").hidden = !d.armed && !d.autoStarting;
  $("kill-switch").dataset.action = d.demoAutostart ? "auto-off" : "disarm";
  $("kill-switch").textContent = d.demoAutostart ? "Turn off" : "Disarm worker";
  $("connect-label").textContent = m
    ? "Accounts"
    : state.runtime === "archive"
      ? state.workerOrigin
        ? "Private worker"
        : "Worker setup"
      : "Connect Deriv";
  $("balances").innerHTML = (m?.accounts || [])
    .filter((a) => ["demo", "real"].includes(a.kind))
    .map(
      (a) =>
        `<button class="balance" data-action="account" title="${esc(a.id)} · ${esc(a.status)}"><b>${esc(a.kind.toUpperCase())}</b> ${esc(a.balance ?? "—")} ${esc(a.currency)}${state.connected && a.status === "live" ? "" : " · stale"}</button>`,
    )
    .join("");
  $("engine-mode").textContent = d.armed
    ? "Council armed"
    : state.source === "replay"
      ? "Research engine"
      : "Worker engine";
  $("engine-info").textContent =
    state.source === "replay"
      ? d.armed
        ? "Worker still armed"
        : "Replay · no orders"
      : `Session · ${d.armed ? "armed" : d.state || "offline"}`;
  $("foot-source").textContent =
    state.source === "replay"
      ? "Synthetic observations · No orders"
      : `Account worker · ${d.armed ? "Armed" : "Not armed"}`;
}
function selectors() {
  let syms = symbols();
  if (!syms.includes(state.symbol)) state.symbol = syms[0] || "R_25";
  $("symbol").innerHTML = syms
    .map(
      (s) =>
        `<option value="${esc(s)}" ${s === state.symbol ? "selected" : ""}>${esc(s.replace("_", " "))} · ${esc(symname(s))}</option>`,
    )
    .join("");
  $("symbol").disabled = !syms.length;
}
function nav() {
  const hash = location.hash.slice(1);
  state.page = Object.hasOwn(pages, hash) ? hash : "overview";
  const [t, s, e, c] = pages[state.page];
  $("title").textContent = t;
  $("subtitle").textContent = s;
  $("eyebrow").textContent = e;
  $("crumb").textContent = c;
  document.title = `${c} · Meridian M5`;
  for (const el of document.querySelectorAll("[data-nav]")) {
    if (el.dataset.nav === state.page) el.setAttribute("aria-current", "page");
    else el.removeAttribute("aria-current");
  }
  drawer(false);
  render();
}
function drawer(open) {
  $("rail").classList.toggle("open", open);
  $("scrim").hidden = !open;
  document
    .querySelector("[data-action=menu]")
    .setAttribute("aria-expanded", String(open));
}
function head(title, sub, suffix = "", ic = "") {
  return `<div class="head"><div><div class="name">${ic ? icon(ic) : ""}<h2>${title}</h2></div>${sub ? `<p class="sub">${sub}</p>` : ""}</div>${suffix}</div>`;
}
function empty(title, body, extra = "", ic = "archive") {
  return `<div class="empty">${icon(ic)}<h3>${title}</h3><p>${body}</p>${extra}</div>`;
}
function metric(label, ic, big, small, extra = "") {
  return `<article class="metric"><div class="metric-title">${icon(ic)}${label}</div><div class="big">${big}</div><div class="micro">${small}</div>${extra}</article>`;
}
function spark(arr) {
  if (arr.length < 2) return "";
  let y = arr.slice(-38).map((a) => a[1]),
    mi = Math.min(...y),
    mx = Math.max(...y);
  return `<svg class="spark" viewBox="0 0 62 24" aria-hidden="true"><polyline fill="none" stroke="var(--green)" stroke-width="1.6" points="${y.map((v, i) => `${(i / (y.length - 1)) * 62},${22 - (20 * (v - mi)) / (mx - mi || 1)}`).join(" ")}"/></svg>`;
}
function kpis(f) {
  const first = f.series[0]?.[1],
    change = first ? Number(f.spot) / first - 1 : null,
    phase =
      {
        recon: "Opening recon",
        early: "Early decision",
        mid: "Mid decision",
        theta: "Theta band",
        guard: "Expiry guard",
      }[f.phase] || f.phase;
  return `<div class="metrics">${metric("Reference spot", "wave", num(f.spot), `<span class="${change < 0 ? "red" : "mint"}">${change == null ? "—" : signed(change * 100) + "%"}</span> in window`, spark(f.series))}${metric("Window remaining", "clock", mmss(f.remaining), `<span class="violet">${esc(phase)}</span> · M5`)}${metric("Agent council", "users", `${f.opinions.length}<small>/ 20</small>`, `<span class="ticksbar">${'<i class="on"></i>'.repeat(10)}</span> Reports in`)}${metric("Council posture", "shield", `<span class="${f.debate.posture === "qualified" ? "mint" : "amber"}">${statusAt(f)}</span>`, `${f.debate.blockers.length} blocking roles${f.receipt ? " · " + esc(txt(f.receipt)) : ""}`)}</div>`;
}
function player(f) {
  return state.source === "replay"
    ? `<div class="player">${act("play", icon(state.playing ? "pause" : "play"), "iconbutton")}<label for="seek">REPLAY</label><input id="seek" type="range" min="0" max="${state.tape.frames[state.symbol].length - 1}" value="${state.idx}" aria-label="Replay checkpoint"><small>${mmss(f.second)} / 05:00</small>${act("reset", icon("reset"), "iconbutton")}</div>`
    : `<div class="player"><span class="playhint">${icon("dotnet")} Sealed exchange frame</span><small>${utc(f.epoch)} UTC</small></div>`;
}
function chartSvg(f) {
  const pts = f.series;
  if (!pts.length)
    return empty(
      "Awaiting first print",
      "No price is inferred during feed gaps.",
    );
  const c = f.matrix.find((r) => r.id === f.subject),
    bar = c && f.spot != null ? Number(f.spot) + Number(c.offset) : null;
  const L = 8,
    R = 639,
    T = 18,
    B = 181,
    end = Math.max(30, f.second + 5),
    ys = pts.map((a) => a[1]);
  if (bar != null) ys.push(bar);
  const lo = Math.min(...ys),
    hi = Math.max(...ys),
    span = hi - lo || 0.01,
    min = lo - span * 0.09,
    max = hi + span * 0.16,
    X = (s) => L + (s / end) * (R - L),
    Y = (v) => B - ((v - min) / (max - min)) * (B - T),
    cod = (a) => `${X(a[0]).toFixed(2)} ${Y(a[1]).toFixed(2)}`,
    last = pts.at(-1),
    axis = Array.from({ length: 5 }, (_, i) => {
      let y = T + ((B - T) * i) / 4;
      return `<path d="M${L} ${y}H${R}" stroke="#2b3139" stroke-dasharray="3 5"/><text x="648" y="${y + 3}">${num(max - ((max - min) * i) / 4)}</text>`;
    }).join("");
  let plot;
  if (state.chart === "line") {
    const runs = [];
    for (const point of pts) {
      const prior = runs.at(-1)?.at(-1);
      if (
        !prior ||
        point[0] - prior[0] > f.maxGap ||
        f.gaps.some(([a, b]) => a <= point[0] && b >= prior[0])
      )
        runs.push([]);
      runs.at(-1).push(point);
    }
    plot = runs
      .map((run) => {
        const line = run.map((a, i) => (i ? "L" : "M") + cod(a)).join(" ");
        return `<path d="${line} L${X(run.at(-1)[0])} ${B}H${X(run[0][0])}Z" fill="url(#area)"/><path d="${line}" fill="none" stroke="#b5f18d" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>`;
      })
      .join("");
  } else {
    const bars = new Map();
    for (const [t, p] of pts) {
      const k = Math.floor(t / 5);
      let b = bars.get(k);
      if (!b) bars.set(k, (b = [p, p, p, p]));
      b[1] = Math.max(b[1], p);
      b[2] = Math.min(b[2], p);
      b[3] = p;
    }
    plot = [...bars]
      .map(([k, [o, h, l, c]]) => {
        const x = X(Math.min(f.second, k * 5 + 2)),
          cl = c >= o ? "#a9e78f" : "#c48e9b",
          w = Math.min(10, (3 / end) * (R - L));
        return `<path d="M${x} ${Y(h)}V${Y(l)}" stroke="${cl}"/><rect x="${x - w / 2}" y="${Math.min(Y(o), Y(c))}" width="${w}" height="${Math.max(1, Math.abs(Y(o) - Y(c)))}" fill="${cl}" rx=".6"/>`;
      })
      .join("");
  }
  const cut = X(Math.min(120, f.second)),
    ticks = Array.from({ length: 5 }, (_, i) => Math.floor((i * f.second) / 4));
  return `<svg id="trace" viewBox="0 0 712 209" preserveAspectRatio="none" role="img" aria-label="${esc(symname(f.symbol))} captured price path; ${f.arrivals} prints"><defs><linearGradient id="area" x1="0" y1="0" x2="0" y2="1" gradientUnits="objectBoundingBox"><stop stop-color="#a7eb80" stop-opacity=".23"/><stop offset="1" stop-color="#96d382" stop-opacity=".015"/></linearGradient></defs><rect x="${L}" y="${T}" width="${Math.max(0, cut - L)}" height="${B - T}" fill="#ada0f2" opacity=".035"/>${axis}${ticks.map((t) => `<path d="M${X(t)} ${T}V${B}" stroke="#2c323b" stroke-dasharray="2 7"/><text x="${X(t)}" y="202" text-anchor="${t === 0 ? "start" : "middle"}">${utc(f.window + t)}</text>`).join("")}${f.second >= 120 ? `<path d="M${cut} ${T}V${B}" stroke="#968aab" stroke-dasharray="3 4" opacity=".65"/><text class="labeltext" x="${cut - 6}" y="13" text-anchor="end">RECON END</text>` : ""}${bar != null ? `<path d="M${L} ${Y(bar)}H${R}" stroke="#c6a46b" stroke-dasharray="5 5" opacity=".8"/>` : ""}${plot}<path d="M${X(last[0])} ${Y(last[1])}H${R}" stroke="#adce92" stroke-dasharray="2 2"/><circle cx="${X(last[0])}" cy="${Y(last[1])}" r="3.2" fill="#b5f18d" stroke="#263024" stroke-width="1.5"/><rect x="641" y="${Y(last[1]) - 8}" width="68" height="16" rx="3" fill="#b5f18d"/><text class="readout" x="675" y="${Y(last[1]) + 3}" text-anchor="middle">${num(last[1])}</text></svg><span id="charttip" class="charttip" hidden></span>`;
}
function chart(f) {
  return `<section class="card plot-card">${head("Price telemetry", `${esc(symname(f.symbol))} <span aria-hidden="true">·</span> ${new Date(f.epoch * 1000).toISOString().slice(0, 10)} UTC`, `<div class="seg" aria-label="Chart style"><button data-chart="line" class="${state.chart === "line" ? "on" : ""}" aria-label="Line chart">${icon("line")}</button><button data-chart="candles" class="${state.chart === "candles" ? "on" : ""}" aria-label="Five-second candles">${icon("candles")}</button></div>`, "wave")}<div class="charttop"><span class="pill">${esc(f.symbol)} &nbsp; / &nbsp; M5${f.quality !== "ok" ? " · " + esc(txt(f.quality)) : ""}</span><div class="legend"><span><i></i>Spot</span><span><i class="dashed"></i>Reference barrier</span></div></div><div class="chart">${chartSvg(f)}</div>${player(f)}</section>`;
}
function stream(f, full = false) {
  const turns = full
    ? f.debate.turns
    : f.debate.turns.filter((t) => [5, 13, 20].includes(t.agent));
  return `<section class="card stream">${head(full ? "Council deliberation" : "Council stream", full ? "Structured debate on a single sealed cell." : "Evidence from the current round.", dotTag("20 agents", "purple"), "room")}<div class="streambody">${turns.map((t) => `<div class="feeditem">${av(t.agent)}<div class="feedcontent"><div class="feedline"><b>${shortName(t.agent)}</b><span class="stage">${esc(t.stage)}</span></div><p>${esc(t.text)}</p></div></div>`).join("")}</div><div class="streamfoot">${full ? `<span class="micro">${utc(f.epoch)} UTC · ${f.debate.support} support · ${f.debate.dissent} oppose / veto</span>` : `<a class="textbtn" href="#room">Open war room ${icon("arrow")}</a>`}</div></section>`;
}
function heatmap(f, wide = false) {
  const tenors = [...new Set(f.matrix.map((c) => c.tenor))]
      .sort((a, b) => a.localeCompare(b))
      .slice(0, 8),
    offsets = [...new Set(f.matrix.map((c) => c.offset))]
      .sort((a, b) => Number(b) - Number(a))
      .slice(0, wide ? 16 : 6);
  const lookup = new Map(f.matrix.map((c) => [`${c.tenor}|${c.offset}`, c]));
  let cells =
    '<span class="axis offset">BARRIER</span>' +
    tenors
      .map((t) => `<span class="axis">${esc(t.toUpperCase())}</span>`)
      .join("");
  for (const off of offsets) {
    cells += `<span class="axis offset">${esc(off)}</span>`;
    for (const t of tenors) {
      const c = lookup.get(`${t}|${off}`);
      if (!c) {
        cells += '<span class="heatcell"></span>';
        continue;
      }
      const p = state.heat === "survival" && c.eligible ? c.p : null,
        v =
          state.heat === "survival"
            ? p == null
              ? "—"
              : pct(p, 0)
            : c.lev == null
              ? "—"
              : signed(c.lev),
        level =
          state.heat === "survival"
            ? p == null
              ? 0
              : 1 + Math.min(4, Math.floor(p * 5))
            : c.lev == null
              ? 0
              : c.lev > 0
                ? 5
                : 1;
      cells += `<button class="heatcell h${level} ${c.id === f.subject ? "subject" : ""}" title="Inspect ${esc(off)} / ${esc(t)}" data-cell="${c.id}">${v}</button>`;
    }
  }
  return `<section class="card">${head(wide ? "Barrier × duration" : "Opportunity matrix", "Select a cell to inspect its price and evidence.", `<div class="seg"><button class="${state.heat === "survival" ? "on" : ""}" data-heat="survival">Survival</button><button class="${state.heat === "ev" ? "on" : ""}" data-heat="ev">LCB EV</button></div>`, "matrix")}${f.matrix.length ? `<div class="pad"><div class="heatgrid" data-cols="${tenors.length}">${cells}</div><div class="heatlegend"><span>${state.heat === "survival" ? "Model estimate" : "Conservative net value"} · — unknown</span><span class="scale">Low ${[1, 2, 3, 4, 5].map((i) => `<b class="h${i}"></b>`).join("")} High</span></div></div>` : empty("Reconnaissance in progress", "The first 120 seconds map the opening path. No entry cells exist yet.")}${wide ? "" : `<div class="cardfooter"><a class="textbtn" href="#matrix">Explore matrix ${icon("arrow")}</a></div>`}</section>`;
}
function interlocks(f) {
  const roles = [
    [1, "Window timing"],
    [13, "Barrier stress"],
    [14, "Historical evidence"],
    [15, "Capital budget"],
    [19, "Account & latency"],
  ];
  return `<section class="card">${head("Risk interlocks", "A majority cannot override a failed gate.", icon("shield"))}<div class="pad">${roles
    .map(([id, name]) => {
      let op = f.opinions[id - 1],
        ok = op.status === "support";
      return `<div class="interlock"><span class="${ok ? "mint" : op.status === "abstain" ? "muted" : "amber"}">${icon(ok ? "check" : op.status === "abstain" ? "minus" : "lock")}</span>${name}<button data-agent="${id}" class="tag ${ok ? "green" : op.status === "abstain" ? "" : "amber"}">${ok ? "Clear" : op.status === "abstain" ? "Unproven" : "Blocked"}</button></div>`;
    })
    .join("")}</div></section>`;
}
function table(f) {
  const rows = f.matrix.filter(
    (c) =>
      state.filter === "all" ||
      (state.filter === "priced" ? c.ask != null : c.eligible),
  );
  return `<section class="card listcard">${head("Cell ledger", `${rows.length} displayed of ${f.matrixTotal} research cells.`, `<select id="filter" aria-label="Cell filter">${["all", "priced", "eligible"].map((v) => `<option value="${v}" ${state.filter === v ? "selected" : ""}>${v[0].toUpperCase() + v.slice(1)}</option>`).join("")}</select>`)}<div class="scrolltable"><table><thead><tr>${["Barrier", "Tenor", "Survival", "Ask", "Payout", "Net EV", "Gate"].map((v) => `<th>${v}</th>`).join("")}</tr></thead><tbody>${rows.map((c) => `<tr><td><button class="rowbtn" data-cell="${c.id}">${esc(c.offset)}</button></td><td>${esc(c.tenor)}</td><td class="numeric">${pct(c.p)}</td><td>${esc(c.ask)}</td><td>${esc(c.payout)}</td><td>${signed(c.ev)}</td><td>${esc(txt(c.veto || "clear"))}</td></tr>`).join("")}</tbody></table></div>${rows.length ? "" : empty("No matching cells", "Try another checkpoint or filter.")}</section>`;
}
function room(f) {
  const messages = state.chat
    .filter((a) => a.source === state.source && a.sym === state.symbol)
    .slice(-8);
  return `<div class="deck">${stream(f, true)}<section class="card">${head("Desk chat", "Ask about the displayed evidence.", tag("Local", "green"), "terminal")}<div class="pad"><div class="tape" id="tape">${messages.length ? messages.map((a) => `<div class="bubble user"><small>YOU · ${utc(a.epoch)}</small>${esc(a.q)}</div><div class="bubble"><small>MERIDIAN DESK</small>${esc(a.a)}</div>`).join("") : `<p class="small">Ask why the council is holding, what a quote costs, or which gate needs more evidence.</p>`}</div><div class="actionrow">${act("ask-why", "Why stand aside?", "pill")}${act("ask-risk", "Which gates failed?", "pill")}</div><form class="chat" id="chat-form"><input id="question" maxlength="320" autocomplete="off" placeholder="Ask the desk…" aria-label="Question for council"><button class="iconbutton" aria-label="Send question">${icon("send")}</button></form></div></section></div><section class="card listcard">${head("Agent roster", "Inspect a specialist’s mandate, evidence, and verdict.", `<select id="agent-filter" aria-label="Filter roster">${["all", "support", "observe", "oppose", "abstain", "veto"].map((v) => `<option value="${v}" ${state.agentFilter === v ? "selected" : ""}>${v === "all" ? "All roles" : v}</option>`).join("")}</select>`)}<div class="agentgrid pad">${
    f.opinions
      .filter(
        (o) => state.agentFilter === "all" || o.status === state.agentFilter,
      )
      .map(
        (o) =>
          `<button class="agentbtn" data-agent="${o.agent}">${av(o.agent)}<span><b>${shortName(o.agent)}</b><small>${esc(o.status)}${o.p == null ? "" : " · " + pct(o.p)}</small></span></button>`,
      )
      .join("") || '<span class="small">No roles with this verdict.</span>'
  }</div></section>`;
}
function positions() {
  let m = state.api.mirror,
    rows = m?.[state.ledger] || [],
    isPos = state.ledger === "positions",
    cols = isPos
      ? [
          "contract_id",
          "contract_type",
          "status",
          "buy_price",
          "bid_price",
          "currency",
        ]
      : ["transaction_id", "action", "contract_id", "amount", "currency"];
  return `<div class="statstrip">${metric("Selected account", "wallet", esc(m?.active || "Not linked"), "Verified broker identity")}${metric("Open contracts", "layers", m ? m.positions.length : "—", "Official account mirror")}${metric("Guardian", "shield", state.api.desk?.armed ? "Armed" : "Disarmed", "Managed NOTOUCH only")}</div><section class="card listcard">${head("Account ledger", "Includes external/manual activity on the selected account.", `<div class="seg">${["positions", "transactions"].map((k) => `<button class="${k === state.ledger ? "on" : ""}" data-ledger="${k}">${k[0].toUpperCase() + k.slice(1)}</button>`).join("")}</div>`)}${rows.length ? `<div class="scrolltable"><table><thead><tr>${cols.map((k) => `<th>${txt(k)}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${cols.map((k) => `<td class="numeric">${esc(r[k])}</td>`).join("")}</tr>`).join("")}</tbody></table></div>` : empty(m ? "No " + state.ledger + " to display" : "No account connected", m ? "Waiting for official broker records." : "Connect your own Deriv account on the operator worker. Replay data never creates a position.", act("account", m ? "Manage account" : "Account connection", "outline"), "wallet")}</section><div class="callout">The guardian can review a fresh sellable bid independently of the entry council. Automatic exits are restricted to acknowledged Meridian contracts on a currently armed account.</div>`;
}
function learning(f) {
  let rows =
      (state.source === "live" ? state.live.learning : state.tape.learning)[
        state.symbol
      ] || [],
    r = rows[0];
  return `<div class="statstrip">${metric("Frozen model", "chip", "v" + f.model, `<button class="textbtn" data-action="model">Inspect version ${icon("arrow")}</button>`)}${metric("Scored cells", "layers", num(r?.scored, 0), "Latest published cohort")}${metric("Model Brier", "target", num(r?.brier, 4), "Lower is better")}</div><section class="card listcard gap">${head("Published windows", "Distinct preceding five-minute cohorts. Later revisions are not additional windows.", tag("Prequential", "purple"))}${rows.length ? `<div class="scrolltable"><table><thead><tr>${["Window UTC", "Model", "Survived", "Touched", "Pending", "Model Brier", "FPT Brier", "Gaps"].map((v) => `<th>${v}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${[utc(r.window), "v" + r.version, r.survived, r.touched, r.pending, num(r.brier, 4), num(r.fptBrier, 4), r.gaps].map((v) => `<td class="numeric">${esc(v)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>` : empty("Cold start", "No preceding, published cohorts for this asset.")}</section><div class="deck"><section class="card">${head("Latest lesson", "Available to all twenty roles at the window open.", "", "book")}<div class="pad">${r ? `<p>${num(r.missed, 0)} skipped quoted gains and ${num(r.avoided, 0)} avoided quoted losses in the latest cohort.</p><p class="sub">${num(r.pending, 0)} pending paths remain unscored. These are conditional payoffs, not filled trades.</p>` : '<p class="small">No lesson yet.</p>'}</div></section>${interlocks(f)}</div>`;
}
function render() {
  if (!state.tape) return;
  selectors();
  header();
  const p = $("page"),
    f = frame(),
    input = $("question"),
    draft = input?.value,
    focus = input && document.activeElement === input;
  p.innerHTML =
    state.page === "positions"
      ? positions()
      : !f
        ? `<section class="card">${empty("Waiting for a sealed frame", "The worker needs a connected market stream. The learning ledger is not replaced by a replay.", act("source", "Choose data source"), "wave")}</section>`
        : state.page === "overview"
          ? `${kpis(f)}<div class="deck">${chart(f)}${stream(f)}</div><div class="deck">${heatmap(f)}${interlocks(f)}</div>`
          : state.page === "matrix"
            ? `<div class="gap">${heatmap(f, true)}</div>${table(f)}`
            : state.page === "learning"
              ? learning(f)
              : room(f);
  document
    .querySelectorAll(".heatgrid")
    .forEach((el) => el.style.setProperty("--cols", el.dataset.cols));
  const play = document.querySelector("[data-action=play]");
  if (play)
    play.setAttribute(
      "aria-label",
      state.playing ? "Pause replay" : "Play replay",
    );
  document
    .querySelector("[data-action=reset]")
    ?.setAttribute("aria-label", "Rewind replay");
  if (draft && $("question")) $("question").value = draft;
  if (focus) $("question")?.focus();
  if ($("tape")) $("tape").scrollTop = $("tape").scrollHeight;
}
function setSource(mode) {
  pause();
  state.source = mode;
  state.idx = state.tape.frames.R_25.findIndex(
    (x) => x.second === state.tape.defaultSecond,
  );
  state.chat = [];
  render();
  closeModal();
}
function pause() {
  clearInterval(state.poller);
  state.poller = null;
  state.playing = false;
}
function playback() {
  if (state.playing) {
    pause();
    render();
    return;
  }
  const frames = state.tape.frames[state.symbol];
  if (state.idx === frames.length - 1) state.idx = 0;
  state.playing = true;
  render();
  state.poller = setInterval(() => {
    if (state.idx < frames.length - 1) state.idx++;
    if (state.idx === frames.length - 1) pause();
    render();
  }, 1400);
}
function facts(map) {
  return `<div class="factgrid">${Object.entries(map)
    .map(
      ([k, v]) =>
        `<div><small>${esc(txt(k))}</small><b>${esc(typeof v === "number" && !Number.isInteger(v) ? num(v, 4) : v)}</b></div>`,
    )
    .join("")}</div>`;
}
function dialog(title, body, type) {
  state.modal = type;
  $("dialog-body").innerHTML = `<h2>${esc(title)}</h2>${body}`;
  if (!$("modal").open) $("modal").showModal();
}
function closeModal() {
  $("modal").close();
  state.modal = null;
}
// A link only, never an API base. Ignore query strings, local storage etc.
function privateWorkerOrigin(value) {
  if (!value) return null;
  try {
    const u = new URL(value);
    return u.protocol === "https:" &&
      u.origin === value &&
      u.origin !== location.origin
      ? u.origin
      : null;
  } catch {
    return null;
  }
}
function archived() {
  if (state.workerOrigin)
    return `<div class="callout">This is the credential-free replay. Sign in only on your private worker.</div><p>Opening the worker leaves this site. Check the address before authorizing with Deriv or entering a PAT.</p><code class="code wrap">${esc(state.workerOrigin)}</code><div class="actionrow"><a class="primary" href="${esc(state.workerOrigin)}/" target="_blank" rel="noopener noreferrer">Open private worker ↗</a></div>`;
  return `<div class="callout">This is a credential-free replay workspace. No broker session or order service is running on this host.</div><p>Use the private worker for Deriv OAuth or PAT sign-in. No worker address is linked here. Never enter a token into a replay site.</p><code class="code">python -m app</code><div class="actionrow"><a class="outline" href="https://github.com/mkb08/Blue-1/blob/arena/d76fd6dd-blue-1/docs/worker-sign-in.md" rel="noreferrer" target="_blank">Worker sign-in setup ${icon("arrow")}</a></div>`;
}
function account() {
  let m = state.api.mirror;
  if (state.runtime === "archive") {
    dialog("Connect your worker", archived(), "account");
    return;
  }
  if (m) {
    dialog(
      "Your accounts",
      `<p>Signed in${state.api.auth_method ? " via " + esc(state.api.auth_method) : ""}. Balances remain in their original currencies. Switching stops and disarms the worker; committed learning is retained.</p>${(m.accounts || []).map((a) => `<div class="accountrow"><div><strong>${esc(a.id)}</strong><small>${esc(a.kind)} · ${esc(a.status)}</small></div><b>${esc(a.balance)} ${esc(a.currency)}</b><button class="outline" data-switch="${esc(a.id)}" ${!a.selectable || m.active === a.id ? "disabled" : ""}>${m.active === a.id ? "Active" : "Switch"}</button></div>`).join("")}<div class="actionrow">${act("logout", "Sign out", "outline danger")}${act("settings", "Worker settings")}</div>`,
      "account",
    );
    return;
  }
  const api = state.api,
    modern = api.protocol === "pkce";
  if (api.callback_uri !== location.origin + "/auth/callback") {
    dialog(
      "Check the worker address",
      `<p>Open this worker at its configured PUBLIC_ORIGIN before signing in. No credential is requested here.</p><code class="code wrap">${esc(api.callback_uri)}</code>`,
      "account",
    );
    return;
  }
  const oauth = api.login_configured
    ? '<a class="primary" href="/auth/login">Sign in with Deriv →</a>'
    : `<p class="callout warn">OAuth isn't configured for this worker. Check ${modern ? "DERIV_CLIENT_ID and the registered callback" : "DERIV_APP_ID"}.</p>`;
  const pat = api.pat_configured
    ? `<details ${api.notice || !api.login_configured ? "open" : ""}><summary>Use a personal access token (PAT) instead</summary><p>Use a Deriv Options PAT issued for this worker’s PAT app with the trade scope. Do not use an AI provider key.</p><form id="pat-form" method="post" action="/auth/pat"><label for="pat-token">Deriv personal access token</label><input type="password" id="pat-token" class="field" required autocomplete="off" autocapitalize="none" spellcheck="false" maxlength="4096"><div class="actionrow"><button class="outline">Sign in with PAT</button></div></form></details>`
    : '<p class="micro">PAT fallback is unavailable until DERIV_PAT_APP_ID is configured on the worker.</p>';
  const recovery = api.login_configured
    ? `<details><summary>Recover a ${modern ? "code redirect" : "v3 redirect or legacy token"}</summary><p>${modern ? "Start OAuth in this same browser first. A returned code still needs its original state and verifier." : "Use the complete legacy redirect or one v3 API token, not an Options PAT."}</p><form id="access-form" method="post" action="/auth/fallback"><label for="credential">Private ${modern ? "redirect URL" : "redirect URL or v3 token"}</label><input type="password" id="credential" class="field" required autocomplete="off" autocapitalize="none" spellcheck="false" maxlength="32768"><div class="actionrow"><button class="outline">Complete sign-in</button></div></form></details>`
    : "";
  dialog(
    "Connect Deriv",
    `<p>OAuth opens Deriv’s consent screen. Neither method arms the worker. Credentials stay in this private session.</p>${oauth}${api.callback_uri ? `<p class="micro">Registered callback</p><code class="code wrap">${esc(api.callback_uri)}</code>` : ""}<p role="alert" class="amber" id="auth-notice">${esc(api.notice || "")}</p>${pat}${recovery}`,
    "account",
  );
}
function settings() {
  const d = state.api.desk || {};
  if (state.runtime === "archive") {
    dialog("Worker settings", archived(), "settings");
    return;
  }
  let ctrl = "";
  if (!state.api.mirror) ctrl = act("account", "Connect Deriv", "primary");
  else if (!d.permitted)
    ctrl =
      '<p class="callout warn">The selected account is not on MERIDIAN_ACCOUNTS. Configure the allowlist on your own worker.</p>';
  else if (!d.owned) ctrl = act("start", "Start observing", "primary");
  else
    ctrl = `${act("stop", "Stop worker", "outline danger")} ${d.armed ? act("disarm", "Disarm now", "primary") : !d.demoAutostart && state.api.execution_mode !== "off" && d.streamLive ? act("arm-form", "Review arming", "outline") : ""}`;
  dialog(
    "Worker settings",
    `<p>Meridian has its own ledger, risk budget, and account-scoped execution grant.</p>${facts({ Worker: d.state || "idle", Execution: state.api.execution_mode || "off", Authority: d.armed ? "Armed" : "Disarmed", "Daily gross cap": d.dailyCap ?? "—", "Approval source": d.pinSource || "Not configured", Session: state.api.mirror?.active || "Not connected" })}${d.pinSource === "operator file" && d.pinFile ? `<details><summary>Local model approval</summary><p>After independent validation, the operator can place the exact hash in this account’s private MERIDIAN_HOME file. Changing the file is not an order or a grant.</p><code class="code wrap">${esc(d.pinFile)}</code></details>` : ""}<div class="actionrow">${ctrl}</div>${d.fault ? `<p class="amber">${esc(d.fault)}</p>` : ""}${
      state.live.audit?.length
        ? `<details><summary>Recent worker events</summary>${state.live.audit
            .slice(-8)
            .reverse()
            .map(
              (a) =>
                `<div class="auditline"><b>${utc(a.at)}</b> ${esc(a.text)}</div>`,
            )
            .join("")}</details>`
        : ""
    }`,
    "settings",
  );
}
function sourceModal() {
  const has = state.api.desk?.owned;
  dialog(
    "Data source",
    `<p>The tape cannot issue an order. Viewing it does not pause an independently armed worker. Use Worker settings to stop or disarm.</p><div class="accountrow"><div><strong>Reference replay</strong><small>Two assets · 18 causal checkpoints</small></div>${act("to-replay", state.source === "replay" ? "Selected" : "Open", "outline")}</div><div class="accountrow"><div><strong>Operator worker</strong><small>${has ? "Current session" : state.runtime === "archive" ? "Not attached to this deployment" : "Requires verified account"}</small></div>${act(has ? "to-live" : "settings", has ? "Open" : "Details", "outline")}</div>`,
    "source",
  );
}
function ask(q) {
  let f = frame();
  if (!f || !q.trim()) return;
  const msg = q.trim().slice(0, 320),
    lower = msg.toLowerCase(),
    c = f.matrix.find((v) => v.id === f.subject);
  let answer;
  if (/risk|gate|block/.test(lower))
    answer = `Blocking roles: ${f.debate.blockers.map(shortName).join(", ") || "none"}. The current ruling is ${txt(f.debate.reason)}.`;
  else if (/price|pay|cost|break.?even|stake/.test(lower))
    answer = c?.payout
      ? `Ask ${c.ask} ${f.currency}; total payout ${c.payout}. Before extra costs the break-even survival rate is ${pct(Number(c.ask) / Number(c.payout))}. The conservative net EV is ${c.lev == null ? "unestablished" : num(c.lev, 3)}.`
      : "No valid price at this checkpoint.";
  else if (/surviv|probab|forecast/.test(lower))
    answer = c
      ? `The frozen model estimates ${pct(c.p)} survival for ${c.tenor} at ${c.offset}. This is not proof of positive net value.`
      : "No candidate is available during recon.";
  else if (/guard|sell|position/.test(lower))
    answer =
      f.opinions[15].summary +
      " Current finding: " +
      txt(f.opinions[15].reason) +
      ".";
  else if (/why|motion|council|trade|stand|rul/.test(lower))
    answer = f.debate.turns.at(-1).text + " " + f.debate.turns[3].text;
  else if (/agent\s*\d+/.test(lower)) {
    let n = Number(lower.match(/agent\s*(\d+)/)[1]),
      o = f.opinions[n - 1];
    answer = o
      ? `${shortName(n)}: ${o.summary} Result: ${txt(o.reason)}.`
      : "The roster runs from 1 to 20.";
  } else
    answer =
      "I can inspect this frame’s ruling, price, survival, risk gates, guardian, or a numbered agent. I cannot change a gate or submit an order.";
  state.chat.push({
    q: msg,
    a: answer,
    source: state.source,
    sym: state.symbol,
    epoch: f.epoch,
  });
  state.chat = state.chat.slice(-32);
  if ($("question")) $("question").value = "";
  render();
}
async function jsonReq(url, body, signal) {
  const r = await fetch(url, {
    mode: "same-origin",
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
    signal,
    ...(body === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }),
  });
  if (!r.ok) {
    const content = await r.json().catch(() => null);
    throw Object.assign(
      Error(
        typeof content?.detail === "string"
          ? content.detail
          : "Worker request rejected.",
      ),
      { status: r.status },
    );
  }
  return r.json();
}
async function liveData() {
  if (state.loading || !state.api.desk?.owned) return;
  state.loading = true;
  try {
    const d = await jsonReq("/api/desk/live");
    if (state.api.desk?.owned && state.api.desk.lease === d.lease) {
      state.live = d;
      state.liveRev = d.revision;
      if (state.source === "live") render();
    }
  } catch (e) {
    notify(e.message);
  } finally {
    state.loading = false;
  }
}
function applyApi(v) {
  const prev = state.api;
  state.api = v;
  // Reopening an already owned demo run selects its feed, never issues a start/arm request.
  if (
    v.desk?.demoAutostart &&
    v.desk.owned &&
    !prev.desk?.owned &&
    state.source !== "live"
  )
    setSource("live");
  if (
    !v.desk?.owned ||
    (prev.desk?.owned && prev.desk.lease !== v.desk.lease)
  ) {
    state.live = { frames: {}, learning: {}, audit: [] };
    state.liveRev = -1;
    if (state.source === "live") setSource("replay");
  }
  if (
    v.desk?.owned &&
    v.desk.revision !== state.liveRev &&
    Date.now() >= rerun
  ) {
    rerun = Date.now() + 450;
    liveData();
  }
  header();
  if (
    state.page === "positions" &&
    JSON.stringify(prev.mirror) !== JSON.stringify(v.mirror)
  )
    render();
}
function sessionEnded() {
  state.connected = false;
  applyApi({});
  state.chat = [];
  closeModal();
  render();
  notify(
    "Session expired or origin rejected. Reload on the configured worker origin.",
  );
}
let lastRefresh = 0;
async function refresh() {
  const ticket = ++lastRefresh,
    abort = new AbortController();
  // A stalled mobile poll must not display a stale On indefinitely. Never retry a mutation.
  const timer = setTimeout(() => abort.abort(), 8000);
  try {
    const v = await jsonReq("/api/state", undefined, abort.signal);
    if (ticket !== lastRefresh || tear) return;
    state.connected = true;
    applyApi(v);
  } catch (e) {
    if (ticket !== lastRefresh || tear) return;
    state.connected = false;
    if (state.api.protocol && [401, 403].includes(e.status)) sessionEnded();
    else header();
  } finally {
    clearTimeout(timer);
  }
}
function ws() {
  if (tear) return;
  const u = new URL("/ws", location.href);
  u.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  sock = new WebSocket(u);
  sock.onmessage = (e) => {
    state.connected = true;
    retry = 700;
    applyApi(JSON.parse(e.data));
  };
  sock.onclose = (event) => {
    if (event.code === 1008) {
      ++lastRefresh; // invalidate any older in-flight state response
      sessionEnded();
      return;
    }
    state.connected = false;
    header();
    if (!tear) {
      setTimeout(ws, retry);
      retry = Math.min(15000, retry * 2);
    }
  };
  sock.onerror = () => sock.close();
}
async function control(action, confirmation) {
  await jsonReq("/api/desk/control", {
    action,
    ...(confirmation ? { confirmation } : {}),
  });
  await refresh();
  if (action === "start") {
    await liveData();
    setSource("live");
    notify("Observation requested. Waiting for the first sealed frame.");
  } else {
    if (action === "stop") setSource("replay");
    settings();
  }
}
async function run(fn) {
  if (state.busy) return;
  state.busy = true;
  try {
    await fn();
  } catch (e) {
    notify(e.message || "Request failed.");
  } finally {
    state.busy = false;
  }
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  const a = b.dataset.action,
    f = frame();
  if (b.dataset.chart) {
    state.chart = b.dataset.chart;
    render();
    return;
  }
  if (b.dataset.heat) {
    state.heat = b.dataset.heat;
    render();
    return;
  }
  if (b.dataset.ledger) {
    state.ledger = b.dataset.ledger;
    render();
    return;
  }
  if (b.dataset.agent) {
    let n = Number(b.dataset.agent),
      o = f.opinions[n - 1];
    dialog(
      `A${String(n).padStart(2, "0")} · ${shortName(n)}`,
      `<p>${esc(agent(n).mandate)}</p>${tag(o.status, o.status === "veto" ? "amber" : "purple")} <span class="micro">${esc(txt(o.reason))}</span><p>${esc(o.summary)}</p>${facts(o.facts)}${state.source === "live" && state.api.desk?.notesConfigured ? `<button class="outline" data-note="${n}">Request a model annotation</button><p id="annotation"></p>` : ""}`,
      "agent",
    );
    $("modal").dataset.snapshot = f.snapshot;
    return;
  }
  if (b.dataset.note) {
    const snapshot = $("modal").dataset.snapshot;
    return run(async () => {
      let r = await jsonReq("/api/desk/note", {
        agent: Number(b.dataset.note),
        snapshot,
      });
      if ($("annotation") && $("modal").dataset.snapshot === snapshot)
        $("annotation").textContent =
          r.status === "annotation"
            ? `${r.observation} ${r.limitation}`
            : txt(r.status);
    });
  }
  if (b.dataset.cell) {
    const c = f.matrix.find((c) => String(c.id) === b.dataset.cell);
    if (c)
      dialog(
        `${c.offset} barrier · ${c.tenor}`,
        `<p>${esc(f.symbol)} · ${utc(f.epoch)} UTC · hold to expiry</p>${tag(c.pricing, c.ask ? "green" : "")} ${tag(txt(c.veto || "clear"), c.veto ? "amber" : "green")}${facts({ "Survival estimate": pct(c.p), "First passage": pct(c.fpt), "Observed ask": c.ask, "Total payout": c.payout, "Point EV": signed(c.ev, 4), "Conservative EV": signed(c.lev, 4), Archetypes: c.tags.join(", ") || "None", "Contract type": "NOTOUCH" })}<p>“—” means no evidence, not a zero return. This is a cell inspection, not an order ticket.</p>`,
        "cell",
      );
    return;
  }
  if (b.dataset.switch)
    return run(async () => {
      await jsonReq("/api/switch", { account_id: b.dataset.switch });
      await refresh();
      account();
    });
  switch (a) {
    case "menu":
      drawer(true);
      break;
    case "close":
      closeModal();
      break;
    case "account":
      account();
      break;
    case "model":
      dialog(
        "Frozen model version",
        `<p>Window opening ${utc(f.window)} UTC · ${esc(f.symbol)}</p><code class="code wrap">${esc(f.hash)}</code><p>This identifies the immutable model, not a sign-off on its performance. The browser cannot approve a model.</p>`,
        "model",
      );
      break;
    case "settings":
      settings();
      break;
    case "source":
      sourceModal();
      break;
    case "to-live":
      setSource("live");
      break;
    case "to-replay":
      setSource("replay");
      break;
    case "play":
      playback();
      break;
    case "reset":
      pause();
      state.idx = 0;
      render();
      break;
    case "ask-why":
      ask("Why stand aside?");
      break;
    case "ask-risk":
      ask("Which risk gates failed?");
      break;
    case "auto-review":
      reviewAuto();
      break;
    case "auto-off":
      // Do not queue behind the UI busy flag or retry On. This also cancels a pending warm-up.
      if (state.runtime !== "archive" && state.api.desk?.demoAutostart) {
        jsonReq("/api/desk/control", { action: "auto-off" })
          .then(async () => {
            await refresh();
            notify(
              "Demo run stopped. Check Positions for any existing contracts.",
            );
          })
          .catch((err) => notify("Stop not confirmed. " + err.message));
      }
      break;
    case "start":
    case "stop":
    case "disarm":
      run(() => control(a));
      break;
    case "arm-form": {
      const m = state.api.mirror,
        acc = m.accounts.find((v) => v.id === m.active);
      dialog(
        "Confirm time-limited execution",
        `<p class="callout warn">Orders may use ${esc(acc.kind)} funds on ${esc(acc.id)}. This never adopts manual trades. The grant lasts at most ${state.api.desk.armSeconds}s and ends at the M5 boundary. Switching to replay does not disarm the worker.</p><form id="arm-form"><label for="confirmation">Type ARM ${esc(acc.kind.toUpperCase())} ${esc(acc.id)}</label><input id="confirmation" class="field" required autocomplete="off"><div class="actionrow"><button class="outline danger">Arm selected account</button></div></form>`,
        "arm",
      );
      break;
    }
    case "logout":
      run(async () => {
        await jsonReq("/auth/logout", {});
        location.assign("/");
      });
      break;
    default:
      break;
  }
});
document.addEventListener("submit", (e) => {
  if (e.target.id === "chat-form") {
    e.preventDefault();
    ask($("question").value);
  }
  if (["access-form", "pat-form"].includes(e.target.id)) {
    e.preventDefault();
    if (state.runtime === "archive" || state.busy) return;
    const pat = e.target.id === "pat-form",
      input = $(pat ? "pat-token" : "credential"),
      value = input.value;
    const button = e.target.querySelector("button");
    input.value = "";
    button.disabled = true;
    run(async () => {
      try {
        await jsonReq(
          pat ? "/auth/pat" : "/auth/fallback",
          pat ? { token: value } : { value },
        );
        location.replace("/");
      } catch (err) {
        if ($("auth-notice")) $("auth-notice").textContent = err.message;
      } finally {
        button.disabled = false;
      }
    });
  }
  if (e.target.id === "auto-form") {
    e.preventDefault();
    if (
      state.runtime === "archive" ||
      !state.api.desk?.demoAutostart ||
      state.busy
    )
      return;
    const form = e.target,
      button = form.querySelector('[type="submit"]'),
      confirmation = $("auto-confirm").value,
      ticket = form.dataset.ticket;
    button.disabled = true;
    $("auto-error").textContent = "";
    run(async () => {
      try {
        await jsonReq("/api/desk/control", {
          action: "auto-on",
          confirmation,
          ticket,
        });
        closeModal();
        await refresh();
        if (state.api.desk?.owned && state.source !== "live") setSource("live");
      } catch (err) {
        await refresh();
        if (form.isConnected) $("auto-error").textContent = err.message;
        else notify(err.message);
      } finally {
        button.disabled = false;
      }
    });
  }
  if (e.target.id === "arm-form") {
    e.preventDefault();
    run(() => control("arm", $("confirmation").value));
  }
});
document.addEventListener("change", (e) => {
  if (e.target.id === "seek") {
    pause();
    state.idx = Number(e.target.value);
    render();
    $("seek")?.focus();
  }
  if (e.target.id === "filter") {
    state.filter = e.target.value;
    render();
  }
  if (e.target.id === "agent-filter") {
    state.agentFilter = e.target.value;
    render();
  }
  if (e.target.id === "symbol") {
    pause();
    state.symbol = e.target.value;
    render();
  }
});
document.addEventListener("input", (e) => {
  if (e.target.id !== "seek") return;
  pause();
  const preview = state.tape.frames[state.symbol][Number(e.target.value)];
  e.target.closest(".player").querySelector("small").textContent =
    mmss(preview.second) + " / 05:00";
});
document.addEventListener("pointermove", (e) => {
  let trace = e.target.closest("#trace"),
    tip = $("charttip");
  if (!tip) return;
  if (!trace) {
    tip.hidden = true;
    return;
  }
  let f = frame(),
    rect = trace.getBoundingClientRect(),
    sec =
      ((((e.clientX - rect.left) / rect.width) * 712 - 8) / 631) *
      Math.max(30, f.second + 5),
    pt = f.series.reduce((a, b) =>
      Math.abs(a[0] - sec) < Math.abs(b[0] - sec) ? a : b,
    );
  tip.textContent = `${utc(f.window + pt[0])} UTC · ${num(pt[1])}`;
  tip.hidden = false;
});
$("scrim").onclick = () => drawer(false);
$("modal").addEventListener("close", () => {
  if ($("modal").open) return;
  state.modal = null;
  $("dialog-body").replaceChildren();
});
$("modal").addEventListener("close", () => {
  for (const input of $("modal").querySelectorAll('input[type="password"]'))
    input.value = "";
});
$("modal").onclick = (e) => {
  if (e.target === $("modal")) {
    const r = $("modal").getBoundingClientRect();
    if (
      e.clientX < r.left ||
      e.clientX > r.right ||
      e.clientY < r.top ||
      e.clientY > r.bottom
    )
      closeModal();
  }
};
window.addEventListener("hashchange", nav);
window.addEventListener("pagehide", () => {
  tear = true;
  sock?.close();
  pause();
});
window.addEventListener("pageshow", (e) => {
  if (e.persisted) location.reload();
});
(async () => {
  try {
    state.tape = embeddedTape
      ? JSON.parse(embeddedTape.textContent)
      : await jsonReq("/replay.json");
    state.idx = state.tape.frames[state.symbol].findIndex(
      (f) => f.second === state.tape.defaultSecond,
    );
    nav();
    // A downloaded dashboard is always an archive, regardless of its URL.
    if (embeddedTape) return;
    const cfg = await jsonReq("/runtime.json");
    if (cfg.service === "meridian-m5-blue1" && cfg.transport === "archive") {
      state.workerOrigin = privateWorkerOrigin(cfg.workerOrigin);
      header();
    }
    if (
      cfg.service === "meridian-m5-blue1" &&
      ["websocket", "poll"].includes(cfg.transport)
    ) {
      state.runtime = cfg.transport;
      applyApi(await jsonReq("/api/bootstrap"));
      if (state.api.notice && !state.api.mirror) account();
      if (state.runtime === "websocket") ws();
      else {
        // One poll at a time, even on a slow mobile connection.
        const poll = async () => {
          if (tear) return;
          await refresh();
          if (!tear) setTimeout(poll, 1800);
        };
        await poll();
      }
    }
  } catch {
    if (!state.tape)
      $("page").innerHTML = empty(
        "Workspace unavailable",
        "The research tape could not be loaded. Reload this page to retry.",
      );
    else {
      state.runtime = "archive";
      notify("Worker not connected. Using isolated replay.");
    }
  }
})();
