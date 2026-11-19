// Room Durable Object. Uses the WebSocket hibernation API: this object can be
// evicted from memory between messages, so everything durable lives in DO
// storage (meta, play, queue, members, pending, votes) and per socket identity
// lives in serializeAttachment. The constructor rebuilds the in-memory cache.
// Message contents (names, titles, searches) are never logged.

export const CODE_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz";
export const DEFAULT_SETTINGS = { listen: true, add: true, vote: 50, approval: true, review: false, search: true, ask: true, max: 10, locked: false };

const VID = /^[A-Za-z0-9_-]{11}$/;
const MODES = ["listen", "queue", "both"];
const GUEST_FRAME_MAX = 8192;
// The host publishes the whole queue (up to 300 entries), which cannot fit in
// 8192 bytes, so the host socket gets a larger frame budget.
const HOST_FRAME_MAX = 65536;
const MAX_QUEUE = 300;
const PENDING_TTL_MS = 10 * 60 * 1000;
const enc = new TextEncoder();

// ---------- pure helpers (exported for tests and the worker) ----------

export function cleanStr(v, max) {
  if (typeof v !== "string") return "";
  const s = v.length > max * 4 ? v.slice(0, max * 4) : v;
  return Array.from(s.replace(/[\p{Cc}‎‏‪-‮⁦-⁩]/gu, ""))
    .slice(0, max)
    .join("")
    .trim();
}

// Validate settings. Returns {ok:true, settings} (merged over base, unknown keys
// dropped) or {ok:false}.
export function sanitizeSettings(input, base) {
  const out = { ...base };
  if (input === undefined || input === null) return { ok: true, settings: out };
  if (typeof input !== "object" || Array.isArray(input)) return { ok: false };
  if ("station" in input) {
    if (typeof input.station !== "string") return { ok: false };
    out.station = cleanStr(input.station, 40);
  }
  for (const k of ["listen", "add", "approval", "review", "search", "ask", "locked", "radio", "auto"]) {
    if (k in input) {
      if (typeof input[k] !== "boolean") return { ok: false };
      out[k] = input[k];
    }
  }
  const ints = { vote: [1, 100], max: [1, 25] };
  for (const k of Object.keys(ints)) {
    if (k in input) {
      const n = input[k];
      if (!Number.isInteger(n) || n < ints[k][0] || n > ints[k][1]) return { ok: false };
      out[k] = n;
    }
  }
  return { ok: true, settings: out };
}

function num(v, lo, hi, dflt) {
  if (typeof v !== "number" || !Number.isFinite(v)) return dflt;
  return Math.min(hi, Math.max(lo, v));
}

export function sanitizePlay(p, now, queueLen) {
  if (!p || typeof p !== "object" || Array.isArray(p)) return null;
  let vid = typeof p.vid === "string" && VID.test(p.vid) ? p.vid : "";
  let state = ["playing", "paused", "stopped"].includes(p.state) ? p.state : "stopped";
  if (!vid) state = "stopped";
  let t = typeof p.t === "number" && Number.isFinite(p.t) && Math.abs(p.t - now) <= 60000 ? p.t : now;
  return {
    vid,
    title: cleanStr(p.title, 200),
    artist: cleanStr(p.artist, 200),
    pos: num(p.pos, 0, 1e5, 0),
    t,
    state,
    dur: num(p.dur, 0, 1e5, 0),
    idx: Math.trunc(num(p.idx, -1, Math.max(queueLen - 1, -1), -1)),
    qv: Math.trunc(num(p.qv, 0, 2 ** 31, 0)),
    note: cleanStr(p.note, 120),
    embed: typeof p.embed === "string" && (VID.test(p.embed) || p.embed === "none") ? p.embed : "",
  };
}

export function sanitizeQueue(arr) {
  if (!Array.isArray(arr)) return null;
  const out = [];
  for (const e of arr.slice(0, MAX_QUEUE)) {
    if (!e || typeof e !== "object" || typeof e.id !== "string" || !VID.test(e.id)) continue;
    out.push({ id: e.id, title: cleanStr(e.title, 200), artist: cleanStr(e.artist, 200), by: cleanStr(e.by, 24) });
  }
  return out;
}

function sanitizeItems(arr) {
  const out = [];
  if (!Array.isArray(arr)) return out;
  for (const e of arr) {
    if (out.length >= 12) break;
    if (!e || typeof e !== "object" || typeof e.id !== "string" || !VID.test(e.id)) continue;
    out.push({
      id: e.id,
      title: cleanStr(e.title, 200),
      artist: cleanStr(e.artist, 200),
      duration: Math.trunc(num(e.duration, 0, 86400, 0)),
    });
  }
  return out;
}

export function neededVotes(members, votePct) {
  if (members <= 0) return 0;
  return Math.min(members, Math.floor((members * votePct) / 100) + 1);
}

function randomId(len) {
  // Rejection sampling keeps the alphabet uniform (248 = 31 * 8).
  let out = "";
  while (out.length < len) {
    const buf = crypto.getRandomValues(new Uint8Array(len * 2));
    for (const b of buf) {
      if (b < 248 && out.length < len) out += CODE_ALPHABET[b % 31];
    }
  }
  return out;
}

export async function sha256hex(s) {
  const d = await crypto.subtle.digest("SHA-256", enc.encode(s));
  return Array.from(new Uint8Array(d), (b) => b.toString(16).padStart(2, "0")).join("");
}

function safeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let r = 0;
  for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return r === 0;
}

class Windows {
  constructor() {
    this.m = new Map();
  }
  hit(key, limit, ms, now = Date.now()) {
    let a = this.m.get(key);
    if (!a) {
      a = [];
      this.m.set(key, a);
    }
    while (a.length && a[0] <= now - ms) a.shift();
    if (a.length >= limit) return false;
    a.push(now);
    return true;
  }
  drop(key) {
    this.m.delete(key);
  }
}

const emptyPlay = () => ({ vid: "", title: "", artist: "", pos: 0, t: Date.now(), state: "stopped", dur: 0, idx: -1, qv: 0 });
const OPEN = 1;

export class Room {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.win = new Windows();
    this.c = { meta: null };
    this.v = Date.now();
    ctx.blockConcurrencyWhile(async () => {
      this.c = await this.loadAll();
    });
  }

  async loadAll() {
    const g = await this.ctx.storage.get(["meta", "play", "queue", "members", "pending", "votes"]);
    const meta = g.get("meta");
    if (!meta) return { meta: null };
    return {
      meta,
      play: g.get("play") || emptyPlay(),
      queue: g.get("queue") || [],
      members: g.get("members") || {},
      pending: g.get("pending") || {},
      votes: g.get("votes") || [],
    };
  }

  async save(...keys) {
    const o = {};
    for (const k of keys) o[k] = this.c[k];
    await this.ctx.storage.put(o);
  }

  // ----- env knobs -----
  idleMs() {
    const h = Number(this.env.JAM_IDLE_HOURS);
    return (Number.isFinite(h) && h > 0 ? h : 4) * 3600000;
  }
  hostGraceMs() {
    const m = Number(this.env.JAM_HOST_GRACE_MINUTES);
    return (Number.isFinite(m) && m > 0 ? m : 15) * 60000;
  }
  alarmMs() {
    const s = Number(this.env.JAM_ALARM_SECONDS);
    return (Number.isFinite(s) && s > 0 ? s : 600) * 1000;
  }
  memberGraceMs() {
    const s = Number(this.env.JAM_MEMBER_GRACE_SECONDS);
    return (Number.isFinite(s) && s > 0 ? s : 120) * 1000;
  }

  // ----- sockets -----
  live(exclude) {
    const host = [];
    const guests = [];
    for (const ws of this.ctx.getWebSockets()) {
      if (ws === exclude || ws.readyState !== OPEN) continue;
      let att;
      try {
        att = ws.deserializeAttachment() || {};
      } catch {
        continue;
      }
      if (att.r === "h") host.push(ws);
      else if (att.r === "g" && att.st === "j") guests.push({ ws, att });
    }
    return { host, guests };
  }

  findGuest(id, exclude) {
    for (const ws of this.ctx.getWebSockets()) {
      if (ws === exclude || ws.readyState !== OPEN) continue;
      const att = ws.deserializeAttachment() || {};
      if (att.r === "g" && att.id === id && att.st !== "x") return { ws, att };
    }
    return null;
  }

  send(ws, obj) {
    try {
      ws.send(JSON.stringify(obj));
    } catch {}
  }

  closeQuiet(ws, code, reason) {
    try {
      const att = ws.deserializeAttachment() || {};
      ws.serializeAttachment({ ...att, st: "x" });
      ws.close(code, reason);
    } catch {}
  }

  sendHost(obj) {
    const { host } = this.live();
    for (const ws of host) this.send(ws, obj);
    return host.length > 0;
  }

  // ----- entry: HTTP -----
  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/init" && request.method === "POST") return this.init(request);
    if (url.pathname.endsWith("/ws")) return this.upgrade(request, url);
    return new Response("not found", { status: 404 });
  }

  async init(request) {
    if (this.c.meta) return Response.json({ error: "exists" }, { status: 409 });
    const body = await request.json();
    const now = Date.now();
    this.c = {
      meta: { secretHash: body.secretHash, settings: body.settings, created: now, lastActivity: now, hostOffSince: now },
      play: emptyPlay(),
      queue: [],
      members: {},
      pending: {},
      votes: [],
    };
    await this.save("meta", "play", "queue", "members", "pending", "votes");
    await this.scheduleAlarm();
    return Response.json({ ok: true });
  }

  async upgrade(request, url) {
    if (request.headers.get("Upgrade") !== "websocket") return new Response("expected websocket", { status: 426 });
    const role = url.searchParams.get("role");
    if (role !== "host" && role !== "guest") return Response.json({ error: "bad role" }, { status: 400 });
    const ip = (request.headers.get("x-jam-ip") || "local").slice(0, 64);
    if (role === "host") {
      if (!this.c.meta) return Response.json({ error: "no such room" }, { status: 404 });
      const m = /^Bearer (.+)$/.exec(request.headers.get("Authorization") || "");
      const given = m ? await sha256hex(m[1]) : "";
      if (!safeEqual(given, this.c.meta.secretHash)) return Response.json({ error: "unauthorized" }, { status: 401 });
    }
    const pair = new WebSocketPair();
    const [client, server] = Object.values(pair);
    this.ctx.acceptWebSocket(server);
    if (role === "host") {
      const old = this.live().host;
      server.serializeAttachment({ r: "h" });
      for (const o of old) {
        try {
          o.serializeAttachment({ r: "h", old: 1 });
          o.close(4001, "replaced");
        } catch {}
      }
      const wasOffline = this.c.meta.hostOffSince != null;
      this.c.meta.hostOffSince = null;
      await this.save("meta");
      this.send(server, { t: "hello_ok", settings: this.c.meta.settings });
      this.sendRoster(server);
      if (wasOffline) this.broadcastFull();
    } else if (!this.c.meta) {
      server.serializeAttachment({ r: "g", ip, st: "x" });
      this.send(server, { t: "ended" });
      server.close(1000, "ended");
    } else {
      server.serializeAttachment({ r: "g", ip });
    }
    return new Response(null, { status: 101, webSocket: client });
  }

  // ----- state frames -----
  members() {
    // joined guests that currently have a live socket
    const { guests } = this.live();
    return guests;
  }

  sendRoster(ws) {
    const c = this.c;
    const g = this.members();
    const m = g.map(({ att }) => ({ id: att.id, name: c.members[att.id]?.name || "", mode: c.members[att.id]?.mode || "both" }));
    const p = Object.entries(c.pending).map(([id, v]) => ({ id, name: v.name, mode: v.mode }));
    const frame = {
      t: "roster",
      members: m,
      pending: p,
      settings: c.meta.settings,
      votes: { n: this.voteCount(g), needed: neededVotes(g.length, c.meta.settings.vote) },
    };
    if (ws) this.send(ws, frame);
    else this.sendHost(frame);
  }

  voteCount(g) {
    const ids = new Set(g.map((x) => x.att.id));
    return this.c.votes.filter((v) => ids.has(v)).length;
  }

  stateFrame(g, hostOnline, att) {
    const c = this.c;
    const s = c.meta.settings;
    const n = this.voteCount(g);
    return {
      t: "state",
      v: this.v,
      now: Date.now(),
      host_online: hostOnline,
      settings: {
        listen: s.listen, add: s.add, review: !!s.review, search: s.search !== false, ask: s.ask !== false, vote: s.vote, locked: s.locked,
        ...(s.radio ? { radio: true, station: s.station || "", auto: !!s.auto } : {}),
      },
      members: g.map((x) => ({ name: c.members[x.att.id]?.name || "", mode: c.members[x.att.id]?.mode || "both" })),
      play: c.play,
      queue: c.queue,
      votes: { n, needed: neededVotes(g.length, s.vote), mine: c.votes.includes(att.id) },
      you: { id: att.id, name: c.members[att.id]?.name || "" },
    };
  }

  broadcastFull() {
    this.v++;
    const { host, guests } = this.live();
    for (const x of guests) this.send(x.ws, this.stateFrame(guests, host.length > 0, x.att));
  }

  pushAll() {
    this.broadcastFull();
    this.sendRoster();
  }

  // Cheap heartbeat: one shared frame, no queue, no roster.
  broadcastLight() {
    const { host, guests } = this.live();
    if (!guests.length) return;
    const frame = JSON.stringify({ t: "state", light: true, v: this.v, now: Date.now(), host_online: host.length > 0, play: this.c.play });
    for (const x of guests) {
      try {
        x.ws.send(frame);
      } catch {}
    }
  }

  async touch() {
    this.c.meta.lastActivity = Date.now();
    await this.save("meta");
  }

  // ----- hibernation handlers -----
  async webSocketMessage(ws, message) {
    if (!this.c.meta) {
      this.send(ws, { t: "ended" });
      try {
        ws.close(1000, "ended");
      } catch {}
      return;
    }
    const att = ws.deserializeAttachment() || {};
    if (att.st === "x") return;
    if (typeof message !== "string") return;
    const max = att.r === "h" ? HOST_FRAME_MAX : GUEST_FRAME_MAX;
    if (message.length > max || (message.length * 3 > max && enc.encode(message).length > max)) {
      this.closeQuiet(ws, 1009, "message too big");
      return;
    }
    if (!this.win.hit("f:" + (att.id || att.ip || "h"), 400, 10000)) {
      this.closeQuiet(ws, 1008, "slow down");
      return;
    }
    let m;
    try {
      m = JSON.parse(message);
    } catch {
      return;
    }
    if (!m || typeof m !== "object" || Array.isArray(m) || typeof m.t !== "string") return;
    try {
      if (att.r === "h") await this.onHost(ws, m);
      else await this.onGuest(ws, att, m);
    } catch {
      // never log message contents; drop the frame
    }
  }

  async webSocketClose(ws) {
    await this.onGone(ws);
  }

  async webSocketError(ws) {
    await this.onGone(ws);
  }

  async onGone(ws) {
    try {
      ws.close(1000, "bye");
    } catch {}
    const c = this.c;
    if (!c.meta) return;
    const att = ws.deserializeAttachment() || {};
    if (att.r === "h") {
      if (att.old || att.st === "x") return;
      if (this.live(ws).host.length === 0) {
        c.meta.hostOffSince = Date.now();
        await this.save("meta");
        this.broadcastFull();
      }
      return;
    }
    if (att.st === "p" && c.pending[att.id]) {
      delete c.pending[att.id];
      await this.save("pending");
      this.sendRoster();
    } else if (att.st === "j" && c.members[att.id]) {
      c.members[att.id].off = Date.now();
      c.votes = c.votes.filter((x) => x !== att.id);
      await this.save("members", "votes");
      this.pushAll();
      await this.checkSkip();
      await this.scheduleAlarm();
    }
  }

  // ----- host messages -----
  async onHost(ws, m) {
    const c = this.c;
    const meta = c.meta;
    switch (m.t) {
      case "ping":
        return this.pong(ws, m);
      case "state":
        return this.hostState(m);
      case "accept":
        return this.hostAccept(m);
      case "decline": {
        const id = typeof m.id === "string" ? m.id : "";
        if (!c.pending[id]) return;
        delete c.pending[id];
        await this.save("pending");
        const g = this.findGuest(id);
        if (g) {
          this.send(g.ws, { t: "denied" });
          this.closeQuiet(g.ws, 1000, "denied");
        }
        this.sendRoster();
        return;
      }
      case "kick": {
        const id = typeof m.id === "string" ? m.id : "";
        if (c.pending[id]) return this.onHost(ws, { t: "decline", id });
        if (!c.members[id]) return;
        const g = this.findGuest(id);
        delete c.members[id];
        c.votes = c.votes.filter((x) => x !== id);
        this.win.drop("m:" + id);
        await this.save("members", "votes");
        if (g) {
          this.send(g.ws, { t: "kicked" });
          this.closeQuiet(g.ws, 1000, "kicked");
        }
        this.pushAll();
        await this.checkSkip();
        return;
      }
      case "lock": {
        if (typeof m.on !== "boolean") return;
        meta.settings.locked = m.on;
        await this.save("meta");
        this.pushAll();
        return;
      }
      case "settings": {
        const r = sanitizeSettings(m.settings, meta.settings);
        if (!r.ok) return this.send(ws, { t: "error", msg: "bad settings" });
        meta.settings = r.settings;
        await this.save("meta");
        this.pushAll();
        await this.checkSkip();
        return;
      }
      case "results": {
        const id = typeof m.to === "string" ? m.to : "";
        const rid = typeof m.rid === "string" ? m.rid.slice(0, 16) : "";
        const g = this.findGuest(id);
        if (!g || g.att.st !== "j") return;
        this.send(g.ws, { t: "results", rid, items: sanitizeItems(m.items), off: cleanStr(m.off, 80) });
        return;
      }
      case "notify": {
        const id = typeof m.to === "string" ? m.to : "";
        const g = this.findGuest(id);
        if (g && g.att.st === "j") {
          const extra = ["accepted", "declined"].includes(m.status) && typeof m.vid === "string" && VID.test(m.vid) ? { status: m.status, vid: m.vid } : {};
          this.send(g.ws, { t: "notify", msg: cleanStr(m.msg, 160), ...extra });
        }
        return;
      }
      case "remove_result": {
        const id = typeof m.to === "string" ? m.to : "";
        const g = this.findGuest(id);
        if (!g || g.att.st !== "j") return;
        const st = ["removed", "asked", "declined", "stale", "refused"].includes(m.status) ? m.status : "refused";
        this.send(g.ws, { t: "remove_result", vid: cleanStr(m.vid, 11), status: st, title: cleanStr(m.title, 200), msg: cleanStr(m.msg, 120) });
        return;
      }
      case "end":
        return this.endRoom();
    }
  }

  pong(ws, m) {
    const cc = typeof m.c === "number" && Number.isFinite(m.c) ? m.c : typeof m.c === "string" ? m.c.slice(0, 32) : null;
    this.send(ws, { t: "pong", c: cc, s: Date.now() });
  }

  async hostState(m) {
    const c = this.c;
    const now = Date.now();
    const q = m.queue !== undefined ? sanitizeQueue(m.queue) : null;
    const qNow = q || c.queue;
    const play = m.play !== undefined ? sanitizePlay(m.play, now, qNow.length) : null;
    const old = c.play;
    const dirty = new Set();
    let queueChanged = false;
    if (q && JSON.stringify(q) !== JSON.stringify(c.queue)) {
      c.queue = q;
      queueChanged = true;
      dirty.add("queue");
    }
    let settingsChanged = false;
    if (m.settings !== undefined) {
      const r = sanitizeSettings(m.settings, c.meta.settings);
      if (r.ok && JSON.stringify(r.settings) !== JSON.stringify(c.meta.settings)) {
        c.meta.settings = r.settings;
        settingsChanged = true;
        dirty.add("meta");
      }
    }
    let identChanged = false;
    let activity = queueChanged;
    if (play) {
      const vidChanged = play.vid !== old.vid;
      identChanged = vidChanged || play.state !== old.state || play.idx !== old.idx || play.qv !== old.qv;
      if (vidChanged || play.state !== old.state) activity = true;
      if (vidChanged && c.votes.length) {
        c.votes = [];
        dirty.add("votes");
      }
      c.play = play;
      if (identChanged) dirty.add("play");
    }
    if (activity) {
      c.meta.lastActivity = now;
      dirty.add("meta");
    }
    if (dirty.size) await this.save(...dirty);
    if (identChanged || queueChanged || settingsChanged) {
      this.pushAll();
      if (settingsChanged) await this.checkSkip();
    } else if (play) {
      this.broadcastLight();
    }
  }

  async hostAccept(m) {
    const c = this.c;
    const id = typeof m.id === "string" ? m.id : "";
    const p = c.pending[id];
    if (!p) return;
    const g = this.findGuest(id);
    delete c.pending[id];
    if (!g) {
      await this.save("pending");
      this.sendRoster();
      return;
    }
    if (Object.keys(c.members).length >= c.meta.settings.max) {
      await this.save("pending");
      this.send(g.ws, { t: "full" });
      this.closeQuiet(g.ws, 1000, "full");
      this.sendRoster();
      return;
    }
    await this.admit(g.ws, g.att, id, p.name, p.mode);
  }

  async admit(ws, att, id, name, mode) {
    const c = this.c;
    const token = randomId(16);
    c.members[id] = { name, mode, token, joinedAt: Date.now(), off: null };
    ws.serializeAttachment({ r: "g", ip: att.ip, id, st: "j" });
    await this.save("members", "pending");
    this.send(ws, { t: "joined", id, token, name });
    c.meta.lastActivity = Date.now();
    await this.save("meta");
    this.pushAll();
  }

  // ----- guest messages -----
  uniqueName(base) {
    const c = this.c;
    const taken = new Set([
      ...Object.values(c.members).map((x) => x.name.toLowerCase()),
      ...Object.values(c.pending).map((x) => x.name.toLowerCase()),
    ]);
    let name = base;
    for (let i = 2; taken.has(name.toLowerCase()); i++) {
      const suf = " " + i;
      name = Array.from(base).slice(0, 24 - suf.length).join("").trimEnd() + suf;
    }
    return name;
  }

  async onGuest(ws, att, m) {
    const c = this.c;
    const meta = c.meta;
    if (m.t === "ping") return this.pong(ws, m);
    if (m.t === "hello") {
      if (att.st) return;
      return this.guestHello(ws, att, m);
    }
    if (att.st !== "j") return this.send(ws, { t: "error", msg: "join first" });
    const id = att.id;
    const mem = c.members[id];
    if (!mem) {
      this.send(ws, { t: "kicked" });
      return this.closeQuiet(ws, 1000, "gone");
    }
    const now = Date.now();
    switch (m.t) {
      case "add": {
        if (!meta.settings.add) return this.send(ws, { t: "error", msg: "adding songs is turned off" });
        if (typeof m.vid !== "string" || !VID.test(m.vid)) return this.send(ws, { t: "error", msg: "bad song" });
        if (!this.win.hit("a:" + id, 10, 60000, now)) return this.send(ws, { t: "error", msg: "slow down, too many adds" });
        const frame = { t: "add", id, name: mem.name, vid: m.vid, title: cleanStr(m.title, 200), artist: cleanStr(m.artist, 200) };
        if (!this.sendHost(frame)) return this.send(ws, { t: "error", msg: "host is offline" });
        await this.touch();
        return this.send(ws, { t: "ack", what: "add" });
      }
      case "remove": {
        // a guest asks to remove the song at queue position idx (it must be video vid: a stale position never removes another);
        // the host's player decides (own song: at once; someone else's: a request) and answers with remove_result
        if (meta.settings.locked) return this.send(ws, { t: "error", msg: "the host locked the queue" });
        if (!meta.settings.add) return this.send(ws, { t: "error", msg: "only the host changes the queue here" });
        if (typeof m.vid !== "string" || !VID.test(m.vid) || !Number.isInteger(m.idx) || m.idx < 0) return this.send(ws, { t: "error", msg: "bad song" });
        const qi = c.queue[m.idx];
        if (!qi || qi.id !== m.vid) return this.send(ws, { t: "remove_result", vid: m.vid, status: "stale", msg: "the queue changed, look again and retry" });
        if (!this.win.hit("x:" + id, 10, 60000, now) || !this.win.hit("x:room", 40, 60000, now)) {
          return this.send(ws, { t: "error", msg: "slow down, too many remove requests" });
        }
        if (!this.sendHost({ t: "remove", id, name: mem.name, idx: m.idx, vid: m.vid, title: qi.title })) return this.send(ws, { t: "error", msg: "host is offline" });
        await this.touch();
        return this.send(ws, { t: "ack", what: "remove" });
      }
      case "vote": {
        const i = c.votes.indexOf(id);
        if (i >= 0) c.votes.splice(i, 1);
        else c.votes.push(id);
        await this.save("votes");
        await this.touch();
        this.pushAll();
        await this.checkSkip();
        return;
      }
      case "search": {
        const q = cleanStr(m.q, 100);
        const rid = typeof m.rid === "string" ? cleanStr(m.rid, 16) : "";
        if (c.meta.settings.search === false) return this.send(ws, { t: "error", msg: "the host turned search off" });
        if (!q || !rid) return this.send(ws, { t: "error", msg: "bad search" });
        if (!this.win.hit("s:" + id, 6, 60000, now) || !this.win.hit("s:room", 30, 60000, now)) {
          return this.send(ws, { t: "error", msg: "slow down, too many searches" });
        }
        if (!this.sendHost({ t: "search", rid, from: id, q })) return this.send(ws, { t: "error", msg: "host is offline" });
        await this.touch();
        return;
      }
      case "embed_failed": {
        // the guest's own player cannot embed this song: only the host needs to know (once per song and guest)
        const ev = typeof m.vid === "string" && VID.test(m.vid) ? m.vid : "";
        if (ev && this.win.hit("e:" + id + ev, 1, 3600000, now) && this.win.hit("e:room", 20, 60000, now)) {
          this.sendHost({ t: "embed_failed", vid: ev, from: id, code: Math.trunc(num(m.code, 0, 999, 0)), ua: cleanStr(m.ua, 24).replace(/[^A-Za-z0-9 .-]/g, "") });
        }
        return;
      }
      case "ask": {
        // a guest asks for songs by description; the host's own machine asks its AI and sends suggestions back for approval
        const q = cleanStr(m.text, 120);
        const rid = typeof m.rid === "string" ? cleanStr(m.rid, 16) : "";
        if (c.meta.settings.ask === false || !c.meta.settings.add) return this.send(ws, { t: "error", msg: "the host is not taking requests" });
        if (!q) return this.send(ws, { t: "error", msg: "say what you want to hear" });
        if (!this.win.hit("k:" + id, 3, 600000, now) || !this.win.hit("k:room", 20, 3600000, now)) {
          return this.send(ws, { t: "error", msg: "slow down, too many requests" });
        }
        if (!this.sendHost({ t: "askai", id, name: mem.name, text: q, rid })) return this.send(ws, { t: "error", msg: "host is offline" });
        await this.touch();
        return this.send(ws, { t: "ack", what: "ask" });
      }
      case "leave": {
        delete c.members[id];
        c.votes = c.votes.filter((x) => x !== id);
        this.win.drop("m:" + id);
        await this.save("members", "votes");
        this.closeQuiet(ws, 1000, "left");
        this.pushAll();
        await this.checkSkip();
        return;
      }
    }
  }

  async checkSkip() {
    const c = this.c;
    const g = this.members();
    if (!g.length) return;
    const needed = neededVotes(g.length, c.meta.settings.vote);
    if (this.voteCount(g) < needed) return;
    if (!this.sendHost({ t: "skip" })) return;
    c.votes = [];
    await this.save("votes");
    this.pushAll();
  }

  async guestHello(ws, att, m) {
    const c = this.c;
    const meta = c.meta;
    const mode = MODES.includes(m.mode) ? m.mode : "both";
    // Reconnect by token: never needs approval, ignores lock and max.
    if (typeof m.token === "string" && m.token.length === 16) {
      for (const [id, mem] of Object.entries(c.members)) {
        if (safeEqual(mem.token, m.token)) {
          const other = this.findGuest(id, ws);
          if (other) this.closeQuiet(other.ws, 4002, "replaced");
          mem.off = null;
          mem.mode = mode;
          await this.admitExisting(ws, att, id, mem);
          return;
        }
      }
    }
    if (meta.settings.locked) {
      this.send(ws, { t: "locked" });
      return this.closeQuiet(ws, 1000, "locked");
    }
    if (Object.keys(c.members).length >= meta.settings.max || Object.keys(c.pending).length >= 25) {
      this.send(ws, { t: "full" });
      return this.closeQuiet(ws, 1000, "full");
    }
    if (!this.win.hit("j:room", 60, 3600000)) {
      this.send(ws, { t: "error", msg: "too many join requests, try later" });
      return this.closeQuiet(ws, 1008, "rate limited");
    }
    const name = this.uniqueName(cleanStr(m.name, 24) || "guest");
    const id = randomId(8);
    if (!meta.settings.approval) {
      return this.admit(ws, att, id, name, mode);
    }
    c.pending[id] = { name, mode, at: Date.now() };
    ws.serializeAttachment({ r: "g", ip: att.ip, id, st: "p" });
    await this.save("pending");
    await this.touch();
    this.send(ws, { t: "pending", id, name });
    this.sendHost({ t: "request", id, name, mode });
    this.sendRoster();
    await this.scheduleAlarm();
  }

  async admitExisting(ws, att, id, mem) {
    ws.serializeAttachment({ r: "g", ip: att.ip, id, st: "j" });
    await this.save("members");
    this.send(ws, { t: "joined", id, token: mem.token, name: mem.name });
    this.pushAll();
  }

  // ----- lifecycle -----
  async endRoom() {
    for (const ws of this.ctx.getWebSockets()) {
      this.send(ws, { t: "ended" });
      try {
        ws.serializeAttachment({ ...(ws.deserializeAttachment() || {}), st: "x", old: 1 });
        ws.close(1000, "ended");
      } catch {}
    }
    this.c = { meta: null };
    await this.ctx.storage.deleteAlarm();
    await this.ctx.storage.deleteAll();
  }

  async scheduleAlarm() {
    const c = this.c;
    if (!c.meta) return;
    let next = Date.now() + this.alarmMs();
    for (const m of Object.values(c.members)) if (m.off) next = Math.min(next, m.off + this.memberGraceMs() + 50);
    for (const p of Object.values(c.pending)) next = Math.min(next, p.at + PENDING_TTL_MS + 50);
    await this.ctx.storage.setAlarm(Math.max(next, Date.now() + 50));
  }

  async alarm() {
    const c = this.c;
    if (!c.meta) return;
    const now = Date.now();
    const hostLive = this.live().host.length > 0;
    if (hostLive && c.meta.hostOffSince != null) c.meta.hostOffSince = null;
    if (!hostLive && c.meta.hostOffSince == null) c.meta.hostOffSince = now;
    if (!hostLive && now - c.meta.hostOffSince > this.hostGraceMs()) return this.endRoom();
    if (now - c.meta.lastActivity > this.idleMs()) return this.endRoom();
    let changed = false;
    for (const [id, m] of Object.entries(c.members)) {
      if (m.off && now - m.off > this.memberGraceMs()) {
        delete c.members[id];
        this.win.drop("m:" + id);
        changed = true;
      }
    }
    for (const [id, p] of Object.entries(c.pending)) {
      if (now - p.at > PENDING_TTL_MS) {
        delete c.pending[id];
        const g = this.findGuest(id);
        if (g) {
          this.send(g.ws, { t: "denied" });
          this.closeQuiet(g.ws, 1000, "denied");
        }
        changed = true;
      }
    }
    await this.save("meta", "members", "pending");
    if (changed) this.pushAll();
    await this.scheduleAlarm();
  }
}
