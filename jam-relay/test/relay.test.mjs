// Integration tests: starts `wrangler dev --local` itself (never deploys, never
// logs in), runs everything against it, then kills it. Two phases run one after
// the other so only one wrangler process exists at any time:
//   1. main suite with default settings
//   2. expiry suite with tiny idle / grace / alarm values
import { test, describe, before, after } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:net";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function freePort() {
  return new Promise((res, rej) => {
    const s = createServer();
    s.listen(0, "127.0.0.1", () => {
      const p = s.address().port;
      s.close(() => res(p));
    });
    s.on("error", rej);
  });
}

// ---------- wrangler process ----------
// Every wrangler we start is a process group (npx > wrangler > workerd, esbuild). Whatever happens to the test run (a failed hook, a
// timeout, Ctrl+C, a crash) the groups are killed when node exits, so nothing is left running.
const WRANGLERS = new Set();
function killGroup(pid, sig) {
  try {
    process.kill(-pid, sig);
  } catch {}
}
function killAllWranglers() {
  for (const pid of WRANGLERS) killGroup(pid, "SIGKILL");
  WRANGLERS.clear();
}
process.on("exit", killAllWranglers);
for (const sig of ["SIGINT", "SIGTERM", "SIGHUP"]) process.on(sig, () => { killAllWranglers(); process.exit(1); });
process.on("uncaughtException", (e) => { killAllWranglers(); throw e; });

async function startWrangler(vars = {}) {
  const port = await freePort();
  const persist = mkdtempSync(join(tmpdir(), "jam-relay-"));
  const env = { ...process.env, WRANGLER_SEND_METRICS: "false", CI: "1" };
  delete env.CLOUDFLARE_API_TOKEN;
  delete env.CLOUDFLARE_ACCOUNT_ID;
  const args = ["wrangler", "dev", "--local", "--port", String(port), "--ip", "127.0.0.1", "--persist-to", persist];
  for (const [k, v] of Object.entries(vars)) args.push("--var", `${k}:${v}`);
  const child = spawn("npx", args, { cwd: ROOT, env, detached: true, stdio: ["ignore", "pipe", "pipe"] });
  WRANGLERS.add(child.pid);
  let out = "";
  child.stdout.on("data", (d) => (out += d));
  child.stderr.on("data", (d) => (out += d));
  const base = `http://127.0.0.1:${port}`;
  const deadline = Date.now() + 90000;
  for (;;) {
    if (child.exitCode !== null) { killGroup(child.pid, "SIGKILL"); WRANGLERS.delete(child.pid); throw new Error("wrangler exited early:\n" + out); }
    if (Date.now() > deadline) { killGroup(child.pid, "SIGKILL"); WRANGLERS.delete(child.pid); throw new Error("wrangler not ready:\n" + out); }
    try {
      await fetch(base + "/ready-probe");
      break;
    } catch {
      await sleep(300);
    }
  }
  return {
    port,
    base,
    ws: `ws://127.0.0.1:${port}`,
    stop() {
      killGroup(child.pid, "SIGTERM"); // our own process group only
      setTimeout(() => { killGroup(child.pid, "SIGKILL"); WRANGLERS.delete(child.pid); }, 3000).unref();
      rmSync(persist, { recursive: true, force: true });
    },
  };
}

// ---------- ws client ----------
class Client {
  constructor(url, headers) {
    this.q = [];
    this.waiters = [];
    this.code = null;
    this.isClosed = false;
    this.ws = new WebSocket(url, { headers });
    this.opened = new Promise((res, rej) => {
      this.ws.onopen = () => res(this);
      this.ws.onerror = () => rej(new Error("ws error"));
    });
    this.opened.catch(() => {});
    this.closed = new Promise((res) => {
      this.ws.onclose = (e) => {
        this.code = e.code;
        this.isClosed = true;
        for (const w of this.waiters.splice(0)) w.rej(new Error("closed while waiting"));
        res(e.code);
      };
    });
    this.ws.onmessage = (e) => {
      const m = JSON.parse(e.data);
      for (let i = 0; i < this.waiters.length; i++) {
        if (this.waiters[i].pred(m)) {
          const [w] = this.waiters.splice(i, 1);
          clearTimeout(w.timer);
          return w.res(m);
        }
      }
      this.q.push(m);
    };
  }
  send(o) {
    this.ws.send(typeof o === "string" ? o : JSON.stringify(o));
  }
  wait(pred, ms = 5000) {
    const i = this.q.findIndex(pred);
    if (i >= 0) return Promise.resolve(this.q.splice(i, 1)[0]);
    if (this.isClosed) return Promise.reject(new Error("closed"));
    return new Promise((res, rej) => {
      const w = { pred, res, rej };
      w.timer = setTimeout(() => {
        this.waiters = this.waiters.filter((x) => x !== w);
        rej(new Error("timeout waiting for message; queue=" + JSON.stringify(this.q.map((m) => m.t))));
      }, ms);
      this.waiters.push(w);
    });
  }
  type(t, ms) {
    return this.wait((m) => m.t === t, ms);
  }
  async none(pred, ms = 400) {
    await sleep(ms);
    assert.equal(this.q.filter(pred).length, 0, "unexpected message");
  }
  close() {
    try {
      this.ws.close();
    } catch {}
  }
}

let ipn = 0;
const nextIp = () => `10.1.${(ipn >> 8) & 255}.${ipn++ & 255}`;

function api(S) {
  const origin = S.base;
  return {
    async create(settings, ip = nextIp()) {
      const r = await fetch(S.base + "/api/rooms", {
        method: "POST",
        headers: { "CF-Connecting-IP": ip, "content-type": "application/json" },
        body: JSON.stringify(settings ? { settings } : {}),
      });
      assert.equal(r.status, 200);
      return r.json();
    },
    async host(room) {
      const c = new Client(`${S.ws}/api/rooms/${room.code}/ws?role=host`, { Authorization: "Bearer " + room.secret });
      await c.opened;
      await c.type("hello_ok");
      await c.type("roster");
      return c;
    },
    async guest(code, ip = nextIp()) {
      const c = new Client(`${S.ws}/api/rooms/${code}/ws?role=guest`, { "CF-Connecting-IP": ip });
      await c.opened;
      return c;
    },
    // approval on: guest says hello, host accepts
    async approved(room, host, name, mode = "both") {
      const g = await this.guest(room.code);
      g.send({ t: "hello", name, mode });
      const req = await host.wait((m) => m.t === "request");
      host.send({ t: "accept", id: req.id });
      const j = await g.type("joined");
      await g.wait((m) => m.t === "state");
      return { g, id: j.id, token: j.token, name: j.name };
    },
    // approval off
    async joinNow(room, name, mode = "both") {
      const g = await this.guest(room.code);
      g.send({ t: "hello", name, mode });
      const j = await g.type("joined");
      await g.wait((m) => m.t === "state");
      return { g, id: j.id, token: j.token, name: j.name };
    },
    origin,
  };
}

const V1 = "dQw4w9WgXcQ";
const V2 = "aaaaaaaaaaa";
const V3 = "bbbbbbbbbbb";
const mkPlay = (vid, state = "playing") => ({ vid, title: "T " + vid, artist: "A", pos: 5, t: Date.now(), state, dur: 200, idx: 0, qv: 1 });
const mkQueue = () => [
  { id: V1, title: "One", artist: "Art", by: "" },
  { id: V2, title: "Two", artist: "Art", by: "Amy" },
];

// ================= phase 1 =================
describe("relay (default settings)", () => {
  let S, A;
  before(async () => {
    S = await startWrangler();
    A = api(S);
  });
  after(() => S && S.stop());

  test("create: two rooms, 8 char codes, distinct, secret shape", async () => {
    const a = await A.create();
    const b = await A.create();
    assert.notEqual(a.code, b.code);
    for (const r of [a, b]) {
      assert.match(r.code, /^[23456789abcdefghjkmnpqrstuvwxyz]{8}$/);
      assert.match(r.secret, /^[A-Za-z0-9_-]{43}$/);
      assert.deepEqual(r.settings, { listen: true, add: true, vote: 50, approval: true, max: 10, locked: false });
    }
    assert.notEqual(a.secret, b.secret);
  });

  test("create: settings are validated and unknown keys dropped", async () => {
    const bad = await fetch(S.base + "/api/rooms", {
      method: "POST",
      headers: { "CF-Connecting-IP": nextIp() },
      body: JSON.stringify({ settings: { vote: 500 } }),
    });
    assert.equal(bad.status, 400);
    const bad2 = await fetch(S.base + "/api/rooms", {
      method: "POST",
      headers: { "CF-Connecting-IP": nextIp() },
      body: JSON.stringify({ settings: { max: "3" } }),
    });
    assert.equal(bad2.status, 400);
    const ok = await A.create({ vote: 70, max: 3, approval: false, evil: 1 });
    assert.equal(ok.settings.vote, 70);
    assert.equal(ok.settings.max, 3);
    assert.equal(ok.settings.approval, false);
    assert.equal("evil" in ok.settings, false);
  });

  test("host auth: wrong secret rejected, right accepted, second host replaces first", async () => {
    const r = await A.create();
    const bad = new Client(`${S.ws}/api/rooms/${r.code}/ws?role=host`, { Authorization: "Bearer nope" });
    await assert.rejects(bad.opened);
    const none = new Client(`${S.ws}/api/rooms/${r.code}/ws?role=host`, {});
    await assert.rejects(none.opened);
    const other = await A.create();
    const cross = new Client(`${S.ws}/api/rooms/${r.code}/ws?role=host`, { Authorization: "Bearer " + other.secret });
    await assert.rejects(cross.opened);
    const h1 = await A.host(r);
    const h2 = await A.host(r);
    assert.equal(await h1.closed, 4001);
    h2.send({ t: "ping", c: 7 });
    const p = await h2.type("pong");
    assert.equal(p.c, 7);
    h2.close();
  });

  test("approval flow: accept A, decline B, state with queue attribution", async () => {
    const r = await A.create();
    const h = await A.host(r);
    const ga = await A.guest(r.code);
    const gb = await A.guest(r.code);
    ga.send({ t: "hello", name: "Amy", mode: "both" });
    const reqA = await h.type("request");
    assert.equal(reqA.name, "Amy");
    assert.equal((await ga.type("pending")).name, "Amy");
    gb.send({ t: "hello", name: "Bob", mode: "queue" });
    const reqB = await h.wait((m) => m.t === "request" && m.name === "Bob");
    assert.equal(reqB.mode, "queue");
    const roster = await h.wait((m) => m.t === "roster" && m.pending.length === 2);
    assert.equal(roster.members.length, 0);
    h.send({ t: "accept", id: reqA.id });
    h.send({ t: "decline", id: reqB.id });
    const joined = await ga.type("joined");
    assert.equal(joined.id, reqA.id);
    assert.equal(joined.token.length, 16);
    await gb.type("denied");
    assert.equal(await gb.closed, 1000);
    h.send({ t: "state", play: mkPlay(V1), queue: mkQueue() });
    const st = await ga.wait((m) => m.t === "state" && m.queue.length === 2);
    assert.equal(st.queue[1].by, "Amy");
    assert.equal(st.queue[0].by, "");
    assert.equal(st.play.vid, V1);
    assert.equal(st.you.name, "Amy");
    assert.deepEqual(st.members, [{ name: "Amy", mode: "both" }]);
    assert.equal(st.host_online, true);
    assert.deepEqual(Object.keys(st.settings).sort(), ["add", "listen", "locked", "vote"]);
    assert.ok(Math.abs(st.now - Date.now()) < 5000);
    h.close();
    ga.close();
  });

  test("heartbeat sends a light frame, state changes send full frames", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const { g } = await A.joinNow(r, "Hb");
    h.send({ t: "state", play: mkPlay(V1), queue: mkQueue() });
    await g.wait((m) => m.t === "state" && !m.light && m.queue.length === 2);
    h.send({ t: "state", play: mkPlay(V1) });
    const light = await g.wait((m) => m.t === "state" && m.light === true);
    assert.equal(light.play.vid, V1);
    assert.equal("queue" in light, false);
    h.close();
    g.close();
  });

  test("hostile names are carried as plain strings, control chars stripped, names unique", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const evil = "<img src=x onerror=alert(1)>";
    const one = await A.joinNow(r, evil);
    const cut = evil.slice(0, 24); // names are capped at 24 characters
    assert.equal(one.name, cut);
    const two = await A.joinNow(r, "\u0000\u0007" + evil + "\n");
    assert.equal(two.name, evil.slice(0, 22) + " 2");
    const three = await A.joinNow(r, "x".repeat(60));
    assert.equal(three.name.length, 24);
    h.send({ t: "state", play: { ...mkPlay(V1), title: "<script>alert(1)</script>" }, queue: [{ id: V1, title: "<b>x</b>", artist: "a", by: evil }] });
    const st = await one.g.wait((m) => m.t === "state" && m.queue.length === 1);
    assert.equal(st.queue[0].title, "<b>x</b>");
    assert.equal(st.queue[0].by, cut);
    assert.equal(st.play.title, "<script>alert(1)</script>");
    assert.ok(st.members.some((m) => m.name === cut));
    h.close();
  });

  test("add is forwarded to the host with the guest's name, acked, validated", async () => {
    const r = await A.create();
    const h = await A.host(r);
    const a = await A.approved(r, h, "Amy");
    a.g.send({ t: "add", vid: V2, title: "Song", artist: "Art" });
    const add = await h.type("add");
    assert.equal(add.name, "Amy");
    assert.equal(add.id, a.id);
    assert.equal(add.vid, V2);
    assert.equal(add.title, "Song");
    assert.equal((await a.g.type("ack")).what, "add");
    a.g.send({ t: "add", vid: "short", title: "x", artist: "y" });
    assert.equal((await a.g.type("error")).msg.length > 0, true);
    await h.none((m) => m.t === "add");
    h.close();
    a.g.close();
  });

  test("remove: forwarded to the host with position and video id, stale answered by the room, host's answer and notify reach the guest", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    h.send({ t: "state", play: mkPlay(V1), queue: [{ id: V1, title: "One", artist: "a", by: "lappy" }, { id: V2, title: "Two", artist: "a", by: "Amy" }] });
    const st2 = await a.g.wait((m) => m.t === "state" && !m.light && m.queue.length === 2);
    assert.deepEqual(st2.queue.map((x) => x.by), ["lappy", "Amy"]);
    a.g.send({ t: "remove", idx: 1, vid: V2 });
    const rm = await h.type("remove");
    assert.deepEqual([rm.name, rm.idx, rm.vid, rm.title], ["Amy", 1, V2, "Two"]);
    assert.equal((await a.g.type("ack")).what, "remove");
    h.send({ t: "remove_result", to: a.id, vid: V2, status: "removed", title: "Two" });
    assert.equal((await a.g.type("remove_result")).status, "removed");
    a.g.send({ t: "remove", idx: 0, vid: V2 });
    assert.equal((await a.g.type("remove_result")).status, "stale");
    h.send({ t: "notify", to: a.id, msg: "Two is not available, skipped" });
    assert.equal((await a.g.type("notify")).msg, "Two is not available, skipped");
    h.send({ t: "lock", on: true });
    await sleep(200);
    a.g.send({ t: "remove", idx: 1, vid: V2 });
    assert.match((await a.g.type("error")).msg, /locked/);
    h.close();
    a.g.close();
  });

  test("radio mode: station and flags reach guests only while on; notify carries a request status", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    h.send({ t: "settings", settings: { radio: true, station: "Night <b>radio</b>", add: true, review: true, auto: true } });
    const on = await a.g.wait((m) => m.t === "state" && !m.light && m.settings.radio === true);
    assert.equal(on.settings.station, "Night <b>radio</b>");
    assert.equal(on.settings.auto, true);
    h.send({ t: "notify", to: a.id, msg: "Song was declined", vid: V2, status: "declined" });
    const n = await a.g.type("notify");
    assert.deepEqual([n.status, n.vid], ["declined", V2]);
    h.send({ t: "settings", settings: { radio: false, station: "", auto: false } });
    const off = await a.g.wait((m) => m.t === "state" && !m.light && !("radio" in m.settings));
    assert.equal("station" in off.settings, false);
    h.close();
    a.g.close();
  });

  test("add is refused when settings.add is false and for non members", async () => {
    const r = await A.create({ add: false, approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    a.g.send({ t: "add", vid: V2, title: "S", artist: "A" });
    await a.g.type("error");
    const g2 = await A.guest(r.code);
    g2.send({ t: "add", vid: V2, title: "S", artist: "A" });
    await g2.type("error");
    await h.none((m) => m.t === "add");
    h.close();
  });

  test("vote threshold: 3 guests, vote 50 => needed 2, one skip, votes reset on vid change", async () => {
    const r = await A.create({ approval: false, vote: 50 });
    const h = await A.host(r);
    const g1 = await A.joinNow(r, "G1");
    const g2 = await A.joinNow(r, "G2");
    const g3 = await A.joinNow(r, "G3");
    h.send({ t: "state", play: mkPlay(V1), queue: mkQueue() });
    const first = await g1.g.wait((m) => m.t === "state" && m.queue.length === 2 && m.votes.needed === 2);
    assert.equal(first.votes.n, 0);
    g1.g.send({ t: "vote" });
    const s1 = await g1.g.wait((m) => m.t === "state" && m.votes.n === 1);
    assert.equal(s1.votes.mine, true);
    assert.equal(s1.votes.needed, 2);
    const s1b = await g2.g.wait((m) => m.t === "state" && m.votes.n === 1);
    assert.equal(s1b.votes.mine, false);
    await h.none((m) => m.t === "skip", 300);
    g2.g.send({ t: "vote" });
    await h.type("skip");
    await g3.g.wait((m) => m.t === "state" && m.votes.n === 0);
    await h.none((m) => m.t === "skip", 500);
    // a vote followed by a track change is cleared
    g3.g.send({ t: "vote" });
    await g3.g.wait((m) => m.t === "state" && m.votes.n === 1);
    h.send({ t: "state", play: mkPlay(V2), queue: mkQueue() });
    const cleared = await g3.g.wait((m) => m.t === "state" && m.play.vid === V2);
    assert.equal(cleared.votes.n, 0);
    assert.equal(cleared.votes.mine, false);
    h.close();
  });

  test("search is forwarded to the host and results reach only the requesting guest", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    const b = await A.joinNow(r, "Bob");
    a.g.send({ t: "search", q: "daft punk", rid: "r1" });
    const s = await h.type("search");
    assert.equal(s.q, "daft punk");
    assert.equal(s.rid, "r1");
    assert.equal(s.from, a.id);
    const items = [{ id: V2, title: "Get Lucky", artist: "Daft Punk", duration: 369 }, { id: "bad", title: "x" }];
    h.send({ t: "results", rid: "r1", to: a.id, items });
    const res = await a.g.type("results");
    assert.equal(res.rid, "r1");
    assert.deepEqual(res.items, [{ id: V2, title: "Get Lucky", artist: "Daft Punk", duration: 369 }]);
    await b.g.none((m) => m.t === "results");
    h.close();
  });

  test("search with no host answers host is offline; bad queries rejected", async () => {
    const r = await A.create({ approval: false });
    const a = await A.joinNow(r, "Amy");
    a.g.send({ t: "search", q: "x", rid: "r1" });
    assert.equal((await a.g.type("error")).msg, "host is offline");
    a.g.send({ t: "search", q: "", rid: "r2" });
    await a.g.type("error");
    a.g.send({ t: "search", q: "y".repeat(101), rid: "r3" });
    // clamped to 100 chars, not an error: host offline answers instead
    assert.equal((await a.g.type("error")).msg, "host is offline");
  });

  test("ping/pong gives a sane clock, also before joining and for the host", async () => {
    const r = await A.create();
    const h = await A.host(r);
    const g = await A.guest(r.code);
    const c0 = Date.now();
    g.send({ t: "ping", c: c0 });
    const p = await g.type("pong");
    const c1 = Date.now();
    assert.equal(p.c, c0);
    assert.ok(p.s >= c0 - 50 && p.s <= c1 + 50, "relay time within the round trip");
    h.send({ t: "ping", c: 1 });
    assert.equal((await h.type("pong")).c, 1);
    h.close();
    g.close();
  });

  test("play.t far from relay clock is replaced", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    h.send({ t: "state", play: { ...mkPlay(V1), t: Date.now() - 3600000, pos: 10 }, queue: mkQueue() });
    const st = await a.g.wait((m) => m.t === "state" && m.play.vid === V1);
    assert.ok(Math.abs(st.play.t - Date.now()) < 5000);
    h.close();
  });

  test("kick closes the guest and removes the member", async () => {
    const r = await A.create();
    const h = await A.host(r);
    const a = await A.approved(r, h, "Amy");
    const b = await A.approved(r, h, "Bob");
    h.send({ t: "kick", id: a.id });
    await a.g.type("kicked");
    assert.equal(await a.g.closed, 1000);
    const st = await b.g.wait((m) => m.t === "state" && m.members.length === 1);
    assert.equal(st.members[0].name, "Bob");
    // the kicked token no longer works
    const again = await A.guest(r.code);
    again.send({ t: "hello", name: "Amy", mode: "both", token: a.token });
    await again.type("pending");
    h.close();
  });

  test("lock refuses a new name but a token reconnect still works", async () => {
    const r = await A.create();
    const h = await A.host(r);
    const a = await A.approved(r, h, "Amy");
    h.send({ t: "lock", on: true });
    await a.g.wait((m) => m.t === "state" && m.settings.locked === true);
    const n = await A.guest(r.code);
    n.send({ t: "hello", name: "Newbie", mode: "both" });
    await n.type("locked");
    assert.equal(await n.closed, 1000);
    a.g.close();
    await a.g.closed;
    const back = await A.guest(r.code);
    back.send({ t: "hello", name: "Amy", mode: "both", token: a.token });
    const j = await back.type("joined");
    assert.equal(j.id, a.id);
    assert.equal(j.token, a.token);
    await back.wait((m) => m.t === "state" && m.you.id === a.id);
    // unlock again
    h.send({ t: "lock", on: false });
    await back.wait((m) => m.t === "state" && m.settings.locked === false);
    h.close();
  });

  test("max members is enforced", async () => {
    const r = await A.create({ approval: false, max: 2 });
    const h = await A.host(r);
    await A.joinNow(r, "A1");
    await A.joinNow(r, "A2");
    const g = await A.guest(r.code);
    g.send({ t: "hello", name: "A3", mode: "both" });
    await g.type("full");
    assert.equal(await g.closed, 1000);
    h.close();
  });

  test("host settings message merges and clamps; invalid is rejected", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    h.send({ t: "settings", settings: { vote: 80, listen: false, junk: 1 } });
    const st = await a.g.wait((m) => m.t === "state" && m.settings.vote === 80);
    assert.equal(st.settings.listen, false);
    assert.equal(st.settings.add, true);
    const ro = await h.wait((m) => m.t === "roster" && m.settings.vote === 80);
    assert.equal("junk" in ro.settings, false);
    h.send({ t: "settings", settings: { vote: 0 } });
    assert.equal((await h.type("error")).msg, "bad settings");
    h.send({ t: "settings", settings: { max: 26 } });
    await h.type("error");
    h.close();
  });

  test("oversize frame closes the socket with 1009", async () => {
    const r = await A.create();
    const g = await A.guest(r.code);
    g.send(JSON.stringify({ t: "ping", c: "x".repeat(9000) }));
    assert.equal(await g.closed, 1009);
  });

  test("garbage, unknown types and non-object frames are ignored", async () => {
    const r = await A.create({ approval: false });
    const a = await A.joinNow(r, "Amy");
    a.g.send("not json");
    a.g.send("[1,2]");
    a.g.send(JSON.stringify({ t: 5 }));
    a.g.send(JSON.stringify({ t: "wat" }));
    a.g.send(JSON.stringify({ t: "ping", c: 9 }));
    assert.equal((await a.g.type("pong")).c, 9);
    assert.equal(a.g.isClosed, false);
  });

  test("add and search rate limits trigger errors", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    for (let i = 0; i < 10; i++) a.g.send({ t: "add", vid: V2, title: "S", artist: "A" });
    for (let i = 0; i < 10; i++) await a.g.type("ack");
    a.g.send({ t: "add", vid: V2, title: "S", artist: "A" });
    assert.match((await a.g.type("error")).msg, /too many adds/);
    for (let i = 0; i < 6; i++) a.g.send({ t: "search", q: "q" + i, rid: "r" + i });
    for (let i = 0; i < 6; i++) await h.type("search");
    a.g.send({ t: "search", q: "more", rid: "r9" });
    assert.match((await a.g.type("error")).msg, /too many searches/);
    h.close();
  });

  test("per room search limit of 30 per minute", async () => {
    const r = await A.create({ approval: false, max: 25 });
    const h = await A.host(r);
    const gs = [];
    for (let i = 0; i < 6; i++) gs.push(await A.joinNow(r, "P" + i));
    let sent = 0;
    for (const g of gs) for (let i = 0; i < 5; i++) (g.g.send({ t: "search", q: "q", rid: "x" + i }), sent++);
    for (let i = 0; i < 30; i++) await h.type("search");
    gs[0].g.send({ t: "search", q: "extra", rid: "zz" });
    // gs[0] used 5 of its own 6, so the room limit is what trips here
    assert.match((await gs[0].g.type("error")).msg, /too many searches/);
    assert.equal(sent, 30);
    h.close();
  });

  test("room creation rate limit: 11th create from one IP in an hour gives 429", async () => {
    const ip = "203.0.113.77";
    const codes = new Set();
    for (let i = 0; i < 10; i++) {
      const r = await fetch(S.base + "/api/rooms", { method: "POST", headers: { "CF-Connecting-IP": ip } });
      assert.equal(r.status, 200);
      codes.add((await r.json()).code);
    }
    assert.equal(codes.size, 10);
    const r11 = await fetch(S.base + "/api/rooms", { method: "POST", headers: { "CF-Connecting-IP": ip } });
    assert.equal(r11.status, 429);
    assert.deepEqual(await r11.json(), { error: "rate limited" });
    const other = await fetch(S.base + "/api/rooms", { method: "POST", headers: { "CF-Connecting-IP": "203.0.113.78" } });
    assert.equal(other.status, 200);
  });

  test("guest websocket limit: 20 per 10 minutes per IP", async () => {
    const r = await A.create();
    const ip = "198.51.100.9";
    const open = [];
    for (let i = 0; i < 20; i++) open.push(await A.guest(r.code, ip));
    const over = new Client(`${S.ws}/api/rooms/${r.code}/ws?role=guest`, { "CF-Connecting-IP": ip });
    await assert.rejects(over.opened);
    const fine = await A.guest(r.code, "198.51.100.10");
    assert.ok(fine);
    for (const c of open) c.close();
  });

  test("Origin checks: POST and guest websocket", async () => {
    const evil = await fetch(S.base + "/api/rooms", { method: "POST", headers: { Origin: "https://evil.example", "CF-Connecting-IP": nextIp() } });
    assert.equal(evil.status, 403);
    const same = await fetch(S.base + "/api/rooms", { method: "POST", headers: { Origin: S.base, "CF-Connecting-IP": nextIp() } });
    assert.equal(same.status, 200);
    const r = await A.create();
    const bad = new Client(`${S.ws}/api/rooms/${r.code}/ws?role=guest`, { Origin: "https://evil.example", "CF-Connecting-IP": nextIp() });
    await assert.rejects(bad.opened);
    const good = new Client(`${S.ws}/api/rooms/${r.code}/ws?role=guest`, { Origin: S.base, "CF-Connecting-IP": nextIp() });
    await good.opened;
    good.send({ t: "ping", c: 1 });
    await good.type("pong");
    good.close();
    const none = await A.guest(r.code); // no Origin header is allowed
    none.close();
  });

  test("unknown room code gives ended (valid and invalid format)", async () => {
    for (const code of ["zzzzzzzz", "abc", "UPPERCASE1"]) {
      const g = new Client(`${S.ws}/api/rooms/${code}/ws?role=guest`, { "CF-Connecting-IP": nextIp() });
      await g.opened;
      await g.type("ended");
      assert.equal(await g.closed, 1000);
    }
    const h = new Client(`${S.ws}/api/rooms/zzzzzzzz/ws?role=host`, { Authorization: "Bearer x" });
    await assert.rejects(h.opened);
  });

  test("routes: 404 json, bad role, non websocket", async () => {
    const r1 = await fetch(S.base + "/nope");
    assert.equal(r1.status, 404);
    assert.deepEqual(await r1.json(), { error: "not found" });
    const r2 = await fetch(S.base + "/api/rooms", { method: "GET" });
    assert.equal(r2.status, 404);
    const r3 = await fetch(S.base + "/api/rooms/zzzzzzzz/ws?role=guest");
    assert.equal(r3.status, 426);
    const bad = new Client(`${S.ws}/api/rooms/zzzzzzzz/ws?role=root`, {});
    await assert.rejects(bad.opened);
  });

  test("host end wipes the room", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    h.send({ t: "state", play: mkPlay(V1), queue: mkQueue() });
    await a.g.wait((m) => m.t === "state" && m.queue.length === 2);
    h.send({ t: "end" });
    await a.g.type("ended");
    assert.equal(await a.g.closed, 1000);
    await h.closed;
    const late = await A.guest(r.code);
    late.send({ t: "hello", name: "Late", mode: "both" });
    await late.type("ended");
    const again = new Client(`${S.ws}/api/rooms/${r.code}/ws?role=host`, { Authorization: "Bearer " + r.secret });
    await assert.rejects(again.opened);
  });

  test("leave removes the member from the roster", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    await A.joinNow(r, "Bob");
    await h.wait((m) => m.t === "roster" && m.members.length === 2);
    a.g.send({ t: "leave" });
    assert.equal(await a.g.closed, 1000);
    const ro = await h.wait((m) => m.t === "roster" && m.members.length === 1 && m.members[0].name === "Bob");
    assert.equal(ro.members.length, 1);
    h.close();
  });

  test("state survives idle time and DO eviction (about 12 s of silence)", async () => {
    const r = await A.create({ approval: true });
    const h = await A.host(r);
    const a = await A.approved(r, h, "Amy");
    const gb = await A.guest(r.code);
    gb.send({ t: "hello", name: "Pend", mode: "queue" });
    const req = await h.wait((m) => m.t === "request" && m.name === "Pend");
    h.send({ t: "state", play: mkPlay(V1), queue: mkQueue() });
    await a.g.wait((m) => m.t === "state" && m.queue.length === 2);
    await sleep(12000); // hibernatable sockets let the object be evicted when idle
    // pending request, members, queue, play all come back from storage + attachments
    a.g.send({ t: "vote" });
    const st = await a.g.wait((m) => m.t === "state" && m.votes.n === 1);
    assert.equal(st.queue.length, 2);
    assert.equal(st.play.vid, V1);
    assert.equal(st.you.name, "Amy");
    assert.deepEqual(st.members, [{ name: "Amy", mode: "both" }]);
    h.send({ t: "accept", id: req.id });
    const j = await gb.type("joined");
    assert.equal(j.name, "Pend");
    await a.g.wait((m) => m.t === "state" && m.members.length === 2);
    h.send({ t: "ping", c: 3 });
    await h.type("pong");
    h.close();
  });

  test("guest page: served with CSP, no external script besides the YouTube API", async () => {
    for (const code of ["abcdefgh", "whatever", ""]) {
      const res = await fetch(`${S.base}/r/${code}`);
      assert.equal(res.status, 200);
      assert.match(res.headers.get("content-type"), /text\/html/);
      assert.equal(res.headers.get("cache-control"), "no-store");
      assert.equal(res.headers.get("x-content-type-options"), "nosniff");
      assert.equal(res.headers.get("referrer-policy"), "strict-origin-when-cross-origin");
      const csp = res.headers.get("content-security-policy");
      assert.match(csp, /default-src 'none'/);
      assert.match(csp, /script-src 'self' 'unsafe-inline' https:\/\/www\.youtube\.com/);
      assert.match(csp, /frame-src https:\/\/www\.youtube\.com/);
      assert.match(csp, /img-src [^;]*https:\/\/i\.ytimg\.com/);
      const html = await res.text();
      assert.match(html, /^<!doctype html>/);
      assert.equal(/<script[^>]*\ssrc=/i.test(html), false, "no static external script tag");
      const hosts = new Set([...html.matchAll(/https?:\/\/([a-z0-9.-]+)/gi)].map((m) => m[1]));
      for (const h of hosts) assert.ok(["www.youtube.com", "music.youtube.com"].includes(h), "unexpected host " + h);
      assert.ok(html.includes("https://www.youtube.com/iframe_api"));
      assert.ok(html.includes("Request to join"));
    }
  });
});

// ================= pure sources (no server) =================
describe("page source and pure functions", () => {
  test("page.js never uses innerHTML, insertAdjacentHTML, outerHTML or document.write", () => {
    const src = readFileSync(join(ROOT, "src", "page.js"), "utf8");
    for (const bad of ["innerHTML", "insertAdjacentHTML", "outerHTML", "document.write", "eval(", "new Function"]) {
      assert.equal(src.includes(bad), false, bad);
    }
  });

  test("project text has no em dash, en dash or emoji", () => {
    for (const f of ["src/page.js", "src/room.js", "src/worker.js", "wrangler.toml", "README.md", "test/relay.test.mjs"]) {
      const s = readFileSync(join(ROOT, f), "utf8");
      const bad = new RegExp("[" + String.fromCharCode(0x2013, 0x2014) + "\\u{1F300}-\\u{1FAFF}\\u2600-\\u27BF]", "u");
      assert.equal(bad.test(s), false, f);
    }
  });

  test("clock offset and drift functions", async () => {
    const { PURE_JS } = await import("../src/page.js");
    const f = new Function(PURE_JS + "; return {computeOffset, targetPos, driftAction, fmtTime};")();
    // relay is 1000 ms ahead of the client, symmetric 100 ms rtt for the best sample
    const best = f.computeOffset([
      { c0: 0, s: 1300, c1: 400 },
      { c0: 1000, s: 2050, c1: 1100 },
      { c0: 2000, s: 3500, c1: 2900 },
    ]);
    assert.equal(best.rtt, 100);
    assert.equal(best.offset, 1000);
    assert.equal(f.computeOffset([]), null);
    const play = { pos: 10, t: 1000, state: "playing", dur: 100 };
    assert.equal(f.targetPos(play, 3000), 12);
    assert.equal(f.targetPos({ ...play, state: "paused" }, 9000), 10);
    assert.equal(f.targetPos({ ...play, pos: 99 }, 9000), 100);
    assert.deepEqual(f.driftAction(0.1), { kind: "none", rate: 1 });
    assert.deepEqual(f.driftAction(-0.14), { kind: "none", rate: 1 });
    assert.deepEqual(f.driftAction(0.5), { kind: "rate", rate: 0.95 });
    assert.deepEqual(f.driftAction(-0.5), { kind: "rate", rate: 1.05 });
    assert.deepEqual(f.driftAction(1.5), { kind: "rate", rate: 0.95 });
    assert.deepEqual(f.driftAction(2.5), { kind: "seek", rate: 1 });
    assert.deepEqual(f.driftAction(-3), { kind: "seek", rate: 1 });
    assert.equal(f.fmtTime(65), "1:05");
  });
});

// ================= phase 2 =================
describe("expiry (tiny idle, host grace and alarm settings)", () => {
  let S, A;
  before(async () => {
    S = await startWrangler({ JAM_IDLE_HOURS: "0.002", JAM_HOST_GRACE_MINUTES: "0.02", JAM_ALARM_SECONDS: "1", JAM_MEMBER_GRACE_SECONDS: "1" });
    A = api(S);
  });
  after(() => S && S.stop());

  test("host offline longer than the grace ends the room", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    h.close();
    await h.closed;
    const t0 = Date.now();
    await a.g.type("ended", 6000);
    assert.ok(Date.now() - t0 < 6500);
    const late = await A.guest(r.code);
    late.send({ t: "hello", name: "Late", mode: "both" });
    await late.type("ended");
  });

  test("idle room ends after JAM_IDLE_HOURS; heartbeats do not count as activity", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    h.send({ t: "state", play: mkPlay(V1), queue: mkQueue() });
    await a.g.wait((m) => m.t === "state" && m.queue.length === 2);
    const t0 = Date.now();
    const beat = setInterval(() => {
      try {
        h.send({ t: "state", play: mkPlay(V1) });
      } catch {}
    }, 500);
    try {
      await a.g.type("ended", 14000);
    } finally {
      clearInterval(beat);
    }
    const took = Date.now() - t0;
    assert.ok(took > 3000 && took < 13500, "ended after " + took + " ms");
    await h.type("ended");
    const late = await A.guest(r.code);
    await late.type("ended");
  });

  test("a guest that vanished loses the seat after the member grace", async () => {
    const r = await A.create({ approval: false });
    const h = await A.host(r);
    const a = await A.joinNow(r, "Amy");
    a.g.close();
    await a.g.closed;
    await h.wait((m) => m.t === "roster" && m.members.length === 0);
    await sleep(3000);
    const back = await A.guest(r.code);
    back.send({ t: "hello", name: "Amy", mode: "both", token: a.token });
    const j = await back.type("joined");
    assert.notEqual(j.token, a.token, "old seat was purged so this is a fresh join");
    h.close();
  });
});
