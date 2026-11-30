// The only build setting copied to the replay is an optional PUBLIC navigation
// link. Never enumerate the environment or copy any credentials or worker code.
import {
  copyFile,
  lstat,
  mkdir,
  readFile,
  readdir,
  writeFile,
} from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
const root = dirname(fileURLToPath(import.meta.url));
const files = [
  "index.html",
  "desk.css",
  "desk.js",
  "icons.svg",
  "meridian.svg",
  "replay.json",
  "runtime.json",
];
const out = join(root, "public");
const runtime = JSON.parse(await readFile(join(root, "runtime.json"), "utf8"));
const tape = JSON.parse(await readFile(join(root, "replay.json"), "utf8"));
if (
  runtime.service !== "meridian-m5-blue1" ||
  runtime.transport !== "archive" ||
  tape.source !== "synthetic_replay" ||
  tape.brand !== "Meridian M5"
)
  throw new Error("Not a Meridian replay artifact");
const link = process.env.MERIDIAN_WORKER_ORIGIN;
let workerOrigin;
if (link) {
  try {
    const u = new URL(link);
    if (u.protocol !== "https:" || ![u.origin, u.origin + "/"].includes(link))
      throw new Error();
    workerOrigin = u.origin;
  } catch {
    throw new Error(
      "MERIDIAN_WORKER_ORIGIN must be a canonical HTTPS origin without credentials, path, query or fragment",
    );
  }
}
await mkdir(out, { recursive: true });
if (!(await lstat(out)).isDirectory())
  throw new Error("Refusing non-directory output");
for (const item of await readdir(out, { withFileTypes: true })) {
  if (!item.isFile() || !files.includes(item.name))
    throw new Error(
      "Refusing unexpected public output; use a clean build directory",
    );
}
for (const name of files) {
  if (!(await lstat(join(root, name))).isFile())
    throw new Error("Expected a regular static asset");
  if (name === "runtime.json") {
    await writeFile(
      join(out, name),
      JSON.stringify({
        service: runtime.service,
        transport: "archive",
        workerOrigin,
      }) + "\n",
    );
  } else {
    await copyFile(join(root, name), join(out, name));
  }
}
console.log(`Meridian M5: staged ${files.length} static replay assets.`);
