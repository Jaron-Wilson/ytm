// Worker entry: routing, room creation, per-IP limiter, guest page.
// No secrets live here. Searches are answered by the host's ytm, not by us.

import { Room, CODE_ALPHABET, DEFAULT_SETTINGS, sanitizeSettings, sha256hex } from "./room.js";
import { GUEST_PAGE } from "./page.js";

export { Room };

const CODE_RE = /^[23456789abcdefghjkmnpqrstuvwxyz]{8}$/;

function json(obj, status = 200, extra = {}) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json", "cache-control": "no-store", "x-content-type-options": "nosniff", ...extra },
  });
}

function makeCode() {
  let out = "";
  while (out.length < 8) {
    for (const b of crypto.getRandomValues(new Uint8Array(16))) {
      if (b < 248 && out.length < 8) out += CODE_ALPHABET[b % 31]; // 248 = 31 * 8, uniform
    }
  }
  return out;
}

function makeSecret() {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function limit(env, ip, kind, max, windowMs) {
  const stub = env.LIMITER.get(env.LIMITER.idFromName(ip));
  const r = await stub.fetch(`https://limiter/hit?k=${kind}&limit=${max}&w=${windowMs}`);
  const j = await r.json();
  return j.ok === true;
}

function clientIp(request) {
  return (request.headers.get("CF-Connecting-IP") || "local").slice(0, 64);
}

function originOk(request, url) {
  const o = request.headers.get("Origin");
  return o === null || o === url.origin;
}

async function createRoom(request, env, url) {
  if (!originOk(request, url)) return json({ error: "forbidden" }, 403);
  const ip = clientIp(request);
  if (!(await limit(env, ip, "room", 10, 3600000))) return json({ error: "rate limited" }, 429);
  let body = {};
  const text = await request.text();
  if (text.length > 4096) return json({ error: "too large" }, 413);
  if (text.trim()) {
    try {
      body = JSON.parse(text);
    } catch {
      return json({ error: "bad json" }, 400);
    }
    if (!body || typeof body !== "object" || Array.isArray(body)) return json({ error: "bad json" }, 400);
  }
  const r = sanitizeSettings(body.settings, DEFAULT_SETTINGS);
  if (!r.ok) return json({ error: "bad settings" }, 400);
  const secret = makeSecret();
  const secretHash = await sha256hex(secret);
  for (let i = 0; i < 4; i++) {
    const code = makeCode();
    const stub = env.ROOM.get(env.ROOM.idFromName(code));
    const res = await stub.fetch("https://room/init", { method: "POST", body: JSON.stringify({ secretHash, settings: r.settings }) });
    if (res.status === 409) continue;
    if (!res.ok) return json({ error: "internal" }, 500);
    return json({ code, secret, settings: r.settings });
  }
  return json({ error: "internal" }, 500);
}

function endedSocket() {
  const pair = new WebSocketPair();
  const [client, server] = Object.values(pair);
  server.accept();
  server.send(JSON.stringify({ t: "ended" }));
  server.close(1000, "ended");
  return new Response(null, { status: 101, webSocket: client });
}

async function roomSocket(request, env, url, code) {
  if (request.headers.get("Upgrade") !== "websocket") return new Response("expected websocket", { status: 426 });
  const role = url.searchParams.get("role");
  if (role !== "host" && role !== "guest") return json({ error: "bad role" }, 400);
  const ip = clientIp(request);
  if (role === "guest") {
    if (!originOk(request, url)) return json({ error: "forbidden" }, 403);
    if (!(await limit(env, ip, "guestws", 20, 600000))) return json({ error: "rate limited" }, 429);
  }
  if (!CODE_RE.test(code)) return role === "guest" ? endedSocket() : json({ error: "no such room" }, 404);
  const headers = new Headers(request.headers);
  headers.set("x-jam-ip", ip);
  const stub = env.ROOM.get(env.ROOM.idFromName(code));
  return stub.fetch(new Request(request, { headers }));
}

function pageResponse(url) {
  const host = url.host;
  const csp = [
    "default-src 'none'",
    "script-src 'self' 'unsafe-inline' https://www.youtube.com",
    "style-src 'self' 'unsafe-inline'",
    "media-src 'self'",
    "img-src 'self' https://i.ytimg.com data:",
    "frame-src https://www.youtube.com https://www.youtube-nocookie.com",
    `connect-src 'self' ws://${host} wss://${host}`,
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
  ].join("; ");
  return new Response(GUEST_PAGE, {
    headers: {
      "content-type": "text/html; charset=utf-8",
      "cache-control": "no-store",
      "content-security-policy": csp,
      "x-content-type-options": "nosniff",
      "referrer-policy": "strict-origin-when-cross-origin",
    },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const p = url.pathname;
    if (p === "/api/rooms" && request.method === "POST") return createRoom(request, env, url);
    let m = /^\/r\/([^/]*)\/?$/.exec(p);
    if (m && request.method === "GET") return pageResponse(url);
    m = /^\/api\/rooms\/([^/]+)\/ws$/.exec(p);
    if (m && request.method === "GET") return roomSocket(request, env, url, m[1]);
    return json({ error: "not found" }, 404);
  },
};

// Fixed window counters per key, one object per IP. Counters are removed by an
// alarm once their window is over, so nothing lingers.
export class Limiter {
  constructor(ctx) {
    this.ctx = ctx;
  }

  async fetch(request) {
    const u = new URL(request.url);
    const k = (u.searchParams.get("k") || "x").slice(0, 16);
    const max = Math.max(1, Math.min(10000, parseInt(u.searchParams.get("limit"), 10) || 1));
    const w = Math.max(1000, Math.min(86400000, parseInt(u.searchParams.get("w"), 10) || 1000));
    const now = Date.now();
    let rec = await this.ctx.storage.get(k);
    if (!rec || now >= rec.s + rec.w) rec = { s: now, w, n: 0 };
    const ok = rec.n < max;
    if (ok) rec.n++;
    await this.ctx.storage.put(k, rec);
    const cur = await this.ctx.storage.getAlarm();
    if (cur === null || cur < rec.s + rec.w) await this.ctx.storage.setAlarm(rec.s + rec.w + 50);
    return Response.json({ ok });
  }

  async alarm() {
    const now = Date.now();
    const all = await this.ctx.storage.list();
    let next = 0;
    for (const [k, rec] of all) {
      if (now >= rec.s + rec.w) await this.ctx.storage.delete(k);
      else next = Math.max(next, rec.s + rec.w);
    }
    if (next) await this.ctx.storage.setAlarm(next + 50);
  }
}
