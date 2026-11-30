// Downloadable replay for when there is no web host. Stage and validate the
// normal public allowlist first. Nothing in downloads/ is a Vercel build input.
import "../terminal/build.mjs";
import { createHash } from "node:crypto";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";

const assets = new URL("../terminal/public/", import.meta.url);
const text = async (name) =>
  (await readFile(new URL(name, assets), "utf8")).replace(/\r\n?/g, "\n");
const [shell, css, js, logo, icons, tape] = await Promise.all(
  [
    "index.html",
    "desk.css",
    "desk.js",
    "meridian.svg",
    "icons.svg",
    "replay.json",
  ].map(text),
);
// No permissive inline policy: authorize only the two exact executable/style
// blocks in this document. Fetch, WebSocket, form submissions, etc. stay off.
const hash = (s) =>
  `'sha256-${createHash("sha256").update(s).digest("base64")}'`;
const policy = `default-src 'none'; script-src ${hash(js)}; style-src ${hash(css)}; img-src data:; connect-src 'none'; base-uri 'none'; form-action 'none'`;
if (/<\/script\b/i.test(js) || /<\/style\b/i.test(css)) {
  throw new Error("Unexpected closing tag in an inline asset");
}
const sprite = icons.replaceAll('<symbol id="', '<symbol id="m5-icon-');
const data = `<script type="application/json" id="meridian-offline-tape">${tape.replaceAll("<", "\\u003c")}</script>`;
let html = shell
  .replaceAll(
    "/meridian.svg",
    `data:image/svg+xml;base64,${Buffer.from(logo).toString("base64")}`,
  )
  .replaceAll("/icons.svg#", "#m5-icon-");
// Refuse template drift rather than shipping a download with dangling paths.
function slot(needle, replacement) {
  if (
    !html.includes(needle) ||
    html.indexOf(needle) !== html.lastIndexOf(needle)
  ) {
    throw new Error(`Expected exactly one ${needle} in index.html`);
  }
  html = html.replace(needle, () => replacement);
}
slot('<link rel="stylesheet" href="/desk.css" />', `<style>${css}</style>`);
slot('<script defer src="/desk.js"></script>', "");
slot(
  "Loading research workspace…",
  "Opening the offline replay… If no chart appears, open this HTML file in a web browser rather than a file preview.",
);
slot(
  '<meta charset="utf-8" />',
  `<meta charset="utf-8" />\n    <meta http-equiv="Content-Security-Policy" content="${policy}" />`,
);
slot(
  "</body>",
  `<div hidden aria-hidden="true">${sprite}</div>\n${data}\n<script>${js}</script>\n  </body>`,
);

const downloads = new URL("../downloads/", import.meta.url);
const output = new URL("Meridian-M5-Replay.html", downloads);
await mkdir(downloads, { recursive: true });
await writeFile(output, html);
console.log(
  `Standalone replay: ${fileURLToPath(output)} (${Buffer.byteLength(html)} bytes)`,
);
