// Headless check of the public jam guest page against `wrangler dev --local` (never deploys). Run it on a PC with Chrome/Edge:
// npm i ws@8 puppeteer-core@23 in a scratch folder, set BROWSER to the browser path, then node guest-page-browser.mjs.
import { spawn } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import WebSocket from "ws";
import puppeteer from "puppeteer-core";

const here = path.dirname(fileURLToPath(import.meta.url));
const PORT = 8787;
const BASE = `http://127.0.0.1:${PORT}`;
const CHROME = process.env.BROWSER || "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const VID_NOW = "jNQXAC9IVRw";
const VID_FOUND = "dQw4w9WgXcQ";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const out = [];
const check = (name, ok, extra = "") => { out.push(ok); console.log((ok ? "PASS " : "FAIL ") + name + (extra ? " - " + extra : "")); };

const wrangler = spawn("npx", ["wrangler", "dev", "--local", "--port", String(PORT), "--ip", "127.0.0.1",
  "--persist-to", mkdtempSync(path.join(tmpdir(), "jamcheck-state-"))], { cwd: process.env.RELAY_DIR || path.resolve(here, ".."), shell: true, stdio: "ignore", detached: process.platform !== "win32" });
// kill the whole wrangler tree (not only the shell) however this script ends
const killWrangler = () => { try { if (process.platform === "win32") spawn("taskkill", ["/PID", String(wrangler.pid), "/T", "/F"]); else process.kill(-wrangler.pid, "SIGKILL"); } catch {} };
process.on("exit", killWrangler);
for (const sig of ["SIGINT", "SIGTERM"]) process.on(sig, () => { killWrangler(); process.exit(1); });
let browser, host;
try {
  for (let i = 0; ; i++) {                     // wait until the local worker answers
    try { await fetch(BASE + "/"); break; } catch { if (i > 120) throw new Error("wrangler dev did not start"); await sleep(1000); }
  }
  const room = await (await fetch(BASE + "/api/rooms", { method: "POST", headers: { "content-type": "application/json" }, body: "{}" })).json();
  check("room created", !!room.code && !!room.secret);

  const seen = { pending: [], search: [], add: [], askai: [] };
  let playing = Date.now();
  host = new WebSocket(`ws://127.0.0.1:${PORT}/api/rooms/${room.code}/ws?role=host`, { headers: { Authorization: "Bearer " + room.secret } });
  await new Promise((res, rej) => { host.on("open", res); host.on("error", rej); });
  const publish = () => host.readyState === 1 && host.send(JSON.stringify({ t: "state", play: { vid: VID_NOW, title: "Me at the zoo", artist: "jawed",
    pos: (Date.now() - playing) / 1000, dur: 19, state: "playing", idx: 0, t: Date.now() / 1000 }, queue: [{ id: VID_NOW, title: "Me at the zoo", artist: "jawed" }] }));
  publish();
  const pubTimer = setInterval(publish, 1000);
  host.on("message", (raw) => {
    const m = JSON.parse(raw.toString());
    if (m.t === "roster") for (const p of m.pending || []) if (!seen.pending.includes(p.id)) { seen.pending.push(p.id); host.send(JSON.stringify({ t: "accept", id: p.id })); }
    if (m.t === "search") { seen.search.push(m.q); host.send(JSON.stringify({ t: "results", to: m.from, rid: m.rid, items: [{ id: VID_FOUND, title: "Never Gonna", artist: "Rick Test", duration: 213 }] })); }
    if (m.t === "add") seen.add.push(m.vid);
    if (m.t === "askai") seen.askai.push(m.text);
  });

  browser = await puppeteer.launch({ executablePath: CHROME, headless: true, args: ["--no-sandbox", "--autoplay-policy=no-user-gesture-required"] });
  const page = await browser.newPage();
  const pageErrors = [];
  page.on("pageerror", (e) => pageErrors.push(String(e.message || e)));
  await page.goto(`${BASE}/r/${room.code}`, { waitUntil: "domcontentloaded" });
  await page.waitForSelector("#name", { timeout: 15000 });
  check("guest page loads with the join form", true);
  await page.type("#name", "Browser Check");
  await page.click("#b-join");
  const joined = await page.waitForFunction(() => !document.getElementById("v-main").hidden, { timeout: 30000 }).then(() => true, () => false);
  check("guest joins after the host accepts (host saw the request)", joined && seen.pending.length === 1);
  check("guest hears the host's track title", await page.waitForFunction(
    () => (document.getElementById("np-title").textContent || "").includes("Me at the zoo"), { timeout: 20000 }).then(() => true, () => false));
  await page.click("#b-listen").catch(() => {});
  const iframe = await page.waitForSelector("iframe[src*=\"youtube.com/embed\"]", { timeout: 20000 }).then(() => true, () => false);
  let diag = "";
  if (!iframe) diag = await page.evaluate(() => JSON.stringify({ err: document.getElementById("yt-err").textContent, ytApi: typeof window.YT,
    listenVisible: !!document.getElementById("listen-card") && !document.getElementById("listen-card").hidden,
    scripts: [...document.scripts].map((x) => x.src).filter(Boolean) }));
  check("YouTube IFrame player is created for the host's song", iframe, iframe ? "" : "diag " + diag);
  await page.type("#q", "calm piano");
  await page.click("#b-search");
  const results = await page.waitForFunction(() => /Never Gonna/.test(document.getElementById("results").textContent), { timeout: 20000 }).then(() => true, () => false);
  check("search goes to the host and results come back", results && seen.search.includes("calm piano"));
  await page.evaluate(() => { var b = [...document.querySelectorAll("#results button")].find((x) => /add/i.test(x.textContent)); if (b) b.click(); });
  await sleep(2000);
  check("add reaches the host as the chosen song", seen.add.includes(VID_FOUND), JSON.stringify(seen.add));
  await page.type("#ask-q", "calm piano to read to");
  await page.click("#b-ask");
  await sleep(2000);
  check("ask reaches the host (suggestions come from the host's machine)", seen.askai.includes("calm piano to read to"));
  check("no page errors", pageErrors.length === 0, pageErrors.slice(0, 3).join(" | "));
  clearInterval(pubTimer);
} catch (e) {
  check("run finished without an exception", false, String(e && e.message || e));
} finally {
  if (browser) await browser.close().catch(() => {});
  if (host) host.close();
  killWrangler();
}
const ok = out.length > 0 && out.every(Boolean);
console.log(ok ? `ALL ${out.length} CHECKS PASSED` : `FAILED: ${out.filter((x) => !x).length} of ${out.length}`);
process.exit(ok ? 0 : 1);
