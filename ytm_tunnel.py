#!/usr/bin/env python3
"""Public jams without a server: a small relay on the host's own machine, reached through a Cloudflare quick tunnel.

Stdlib only. LocalRelay speaks the same protocol as the Worker relay in jam-relay/ (WebSocket at /api/rooms/<code>/ws, the
guest page at /r/<code>), so ytm_relay.py's HostLink and the guest page work unchanged. It holds ONE room, made by the host
before it starts, and nothing else: no room creation over the network, no files except the guest page.

What it carries is jam state only: video ids, titles, positions, the queue, names, adds, searches and their results. The
host's sync token and AI token never reach it. It binds 127.0.0.1 only; the only way in from outside is the tunnel that
`cloudflared tunnel --url` opens, which dies with this process.

`python ytm.py _jamtunnel <status file>` runs `main()` here: the relay, cloudflared, and a watchdog that ends everything when
the jam ends, the host is gone for good, or nothing has happened for 30 minutes.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import queue
import select
import os
import platform
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CODE_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
CODE_LEN = 12
CODE_RE = re.compile(r"^[23456789abcdefghjkmnpqrstuvwxyz]{12}$")
VID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.\-]{1,100}(:[0-9]{1,5})?$")
TRY_RE = re.compile(r"https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com")
CTRL_RE = re.compile("[\x00-\x1f\x7f-\x9f‎‏‪-‮⁦-⁩]")
# approval: new guests wait for the host to let them in. review: songs guests add (search or AI) wait in the host's requests list.
XFER_TTL = 120.0
DEFAULT_SETTINGS = {"listen": True, "add": True, "vote": 50, "approval": True, "review": False, "search": True, "ask": True, "max": 10, "locked": False}
# radio mode (set by the host, shown to guests): a station name; guests only request songs; auto = requests go straight in
RADIO_KEYS = ("radio", "auto")
# background audio (public jams only): the relay encodes what the host plays into one MP3 stream for guests whose phones stop video
# in the background. audio = on/off, audio_max = how many guests may listen at once. AUDIO_KBPS is what each listener costs the host.
AUDIO_KBPS = 128
AUDIO_URL_RE = re.compile(r"^https://[a-z0-9.-]+\.(googlevideo\.com|youtube\.com)/[^\s]{1,3900}$")
MOVED_GRACE_S = 60.0          # after a host transfer the old room stays up this long, answering "moved" to late arrivals
AUDIO_RESYNC_S = 5.0          # the encoder is restarted when it is this far from where the host is


def find_ffmpeg() -> str | None:
    """ffmpeg for the audio stream: YTM_FFMPEG, the ytm folder, or PATH. None when there is none."""
    env = os.environ.get("YTM_FFMPEG")
    if env and Path(env).is_file():
        return env
    here = Path(__file__).resolve().parent / ("ffmpeg.exe" if platform.system().lower().startswith("win") else "ffmpeg")
    if here.is_file():
        return str(here)
    return shutil.which("ffmpeg")


class AudioFeed:
    """One ffmpeg process that turns the host's current song (a media URL, from where the host is) into MP3 chunks, and the set of
    listeners that get them. Live only: a listener hears from the moment it connects. Everything is stopped by stop()."""

    def __init__(self, ffmpeg: str | None, allow_any_url: bool = False) -> None:
        self.ffmpeg = ffmpeg
        self.allow_any_url = allow_any_url          # tests feed a local file; real rooms only take YouTube media URLs
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.vid = ""
        self.started_at = 0.0
        self.start_pos = 0.0
        self.listeners: set[queue.Queue] = set()
        self.finished: tuple[str, float] | None = None      # (video id, when): the encoder reached the end of that song by itself

    def url_ok(self, url) -> bool:
        return isinstance(url, str) and (self.allow_any_url or bool(AUDIO_URL_RE.match(url)))

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def expected(self, now: float) -> float:
        return self.start_pos + (now - self.started_at)

    def start(self, vid: str, url: str, pos: float) -> bool:
        if not self.ffmpeg or not self.url_ok(url):
            return False
        self.stop()
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-re", "-ss", f"{max(0.0, pos):.2f}"]
        if not self.allow_any_url:
            cmd += ["-protocol_whitelist", "https,tls,tcp,crypto"]
        cmd += ["-i", url, "-vn", "-c:a", "libmp3lame", "-b:a", f"{AUDIO_KBPS}k", "-ar", "44100", "-ac", "2", "-f", "mp3", "pipe:1"]
        kw = {"creationflags": 0x08000000} if platform.system().lower().startswith("win") else {}
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, **kw)
        except OSError:
            return False
        with self.lock:
            self.proc, self.vid, self.started_at, self.start_pos, self.finished = proc, vid, time.time(), max(0.0, pos), None
        threading.Thread(target=self._pump, args=(proc,), daemon=True, name="audio-pump").start()
        return True

    def _pump(self, proc: subprocess.Popen) -> None:
        try:
            while True:
                data = proc.stdout.read(4096)
                if not data:
                    break
                with self.lock:
                    if self.proc is not proc:
                        break
                    for q in list(self.listeners):
                        try:
                            q.put_nowait(data)
                        except queue.Full:            # a listener too slow to follow live audio is dropped by its own thread
                            q.put_nowait(None) if q.empty() else None
        except (OSError, ValueError):
            pass
        finally:
            with self.lock:
                if self.proc is proc:
                    self.finished = (self.vid, time.time())
            try:
                proc.stdout.close()
            except OSError:
                pass

    def stop(self) -> None:
        with self.lock:
            proc, self.proc, self.vid = self.proc, None, ""
        if proc is None:
            return
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except (OSError, subprocess.SubprocessError):
            pass

    def kick_all(self) -> None:
        """Tell every listener thread to end (their streams close)."""
        with self.lock:
            for q in list(self.listeners):
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass

    def add_listener(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self.lock:
            self.listeners.add(q)
        return q

    def drop_listener(self, q: queue.Queue) -> None:
        with self.lock:
            self.listeners.discard(q)

    def count(self) -> int:
        with self.lock:
            return len(self.listeners)
MODES = ("listen", "queue", "both")
GUEST_FRAME_MAX = 8192
HOST_FRAME_MAX = 65536
MAX_QUEUE = 300
MAX_CONNS = 60            # sockets open at once, guests and host together
MAX_PENDING = 25
MAX_BODY = 4096           # no request here has a body; anything announcing more than this is refused
PENDING_TTL = 600.0
PAGE_FILE = Path(__file__).resolve().parent / "ytm_jam_page.html"


def clean_str(v, mx: int) -> str:
    if not isinstance(v, str):
        return ""
    v = CTRL_RE.sub("", v[: mx * 4])
    return v[:mx].strip()


def sanitize_settings(inp, base: dict) -> dict | None:
    out = dict(base)
    if inp is None:
        return out
    if not isinstance(inp, dict):
        return None
    if "station" in inp:
        if not isinstance(inp["station"], str):
            return None
        out["station"] = clean_str(inp["station"], 40)
    for k in ("listen", "add", "approval", "review", "search", "ask", "locked", "audio") + RADIO_KEYS:
        if k in inp:
            if not isinstance(inp[k], bool):
                return None
            out[k] = inp[k]
    for k, (lo, hi) in {"vote": (1, 100), "max": (1, 25), "audio_max": (1, 50)}.items():
        if k in inp:
            n = inp[k]
            if isinstance(n, bool) or not isinstance(n, int) or n < lo or n > hi:
                return None
            out[k] = n
    return out


def _num(v, lo, hi, dflt):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        return dflt
    return min(hi, max(lo, v))


def sanitize_play(p, now_ms: int, qlen: int):
    if not isinstance(p, dict):
        return None
    vid = p.get("vid") if isinstance(p.get("vid"), str) and VID_RE.match(p.get("vid")) else ""
    state = p.get("state") if p.get("state") in ("playing", "paused", "stopped") else "stopped"
    if not vid:
        state = "stopped"
    t = p.get("t")
    t = t if isinstance(t, (int, float)) and not isinstance(t, bool) and abs(t - now_ms) <= 60000 else now_ms
    return {"vid": vid, "title": clean_str(p.get("title"), 200), "artist": clean_str(p.get("artist"), 200),
            "pos": _num(p.get("pos"), 0, 1e5, 0), "t": t, "state": state, "dur": _num(p.get("dur"), 0, 1e5, 0),
            "idx": int(_num(p.get("idx"), -1, max(qlen - 1, -1), -1)), "qv": int(_num(p.get("qv"), 0, 2 ** 31, 0)),
            "note": clean_str(p.get("note"), 120),
            "embed": p.get("embed") if isinstance(p.get("embed"), str) and (VID_RE.match(p.get("embed")) or p.get("embed") == "none") else ""}


def sanitize_queue(arr):
    if not isinstance(arr, list):
        return None
    out = []
    for e in arr[:MAX_QUEUE]:
        if isinstance(e, dict) and isinstance(e.get("id"), str) and VID_RE.match(e["id"]):
            out.append({"id": e["id"], "title": clean_str(e.get("title"), 200), "artist": clean_str(e.get("artist"), 200),
                        "by": clean_str(e.get("by"), 24)})
    return out


def sanitize_items(arr):
    out = []
    if not isinstance(arr, list):
        return out
    for e in arr:
        if len(out) >= 12:
            break
        if isinstance(e, dict) and isinstance(e.get("id"), str) and VID_RE.match(e["id"]):
            out.append({"id": e["id"], "title": clean_str(e.get("title"), 200), "artist": clean_str(e.get("artist"), 200),
                        "duration": int(_num(e.get("duration"), 0, 86400, 0))})
    return out


def needed_votes(members: int, pct: int) -> int:
    return 0 if members <= 0 else min(members, (members * pct) // 100 + 1)


def random_id(n: int) -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(n))


def new_code() -> str:
    return random_id(CODE_LEN)


def new_secret() -> str:
    return secrets.token_urlsafe(32)


class Windows:
    """Sliding window counters: hit(key, limit, seconds) is False once `limit` hits fall inside the window."""

    def __init__(self) -> None:
        self.m: dict = {}

    def hit(self, key, limit: int, secs: float, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        a = self.m.setdefault(key, [])
        while a and a[0] <= now - secs:
            a.pop(0)
        if len(a) >= limit:
            return False
        a.append(now)
        return True

    def drop(self, key) -> None:
        self.m.pop(key, None)

    def sweep(self, now: float | None = None, older: float = 3600.0) -> None:
        now = time.monotonic() if now is None else now
        for k in [k for k, a in self.m.items() if not a or a[-1] < now - older]:
            self.m.pop(k, None)


class Conn:
    """One WebSocket from a guest or the host (server side: frames out are unmasked, frames in must be masked)."""

    def __init__(self, sock: socket.socket, role: str, ip: str) -> None:
        self.sock, self.role, self.ip = sock, role, ip
        self.st: str | None = None      # None (no hello yet), "p" pending, "j" joined, "x" closing
        self.id = ""
        self.old = False
        self.alive = True
        self.born = time.time()
        self.wlock = threading.Lock()

    def _frame(self, op: int, payload: bytes) -> bytes:
        n = len(payload)
        head = bytearray([0x80 | op])
        if n < 126:
            head.append(n)
        elif n < 65536:
            head += bytes([126]) + struct.pack(">H", n)
        else:
            head += bytes([127]) + struct.pack(">Q", n)
        return bytes(head) + payload

    def _write(self, data: bytes) -> None:
        if not self.alive:
            return
        with self.wlock:
            try:
                self.sock.sendall(data)
            except OSError:
                self.alive = False

    def send(self, obj: dict) -> None:
        self._write(self._frame(0x1, json.dumps(obj, separators=(",", ":")).encode("utf-8")))

    def ping(self) -> None:
        self._write(self._frame(0x9, b""))

    def close(self, code: int = 1000, reason: str = "") -> None:
        if self.alive:
            self._write(self._frame(0x8, struct.pack(">H", code) + reason.encode("utf-8")[:100]))
        self.alive = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def read_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("closed")
            buf += chunk
        return buf


class LocalRelay:
    """The relay for one room. All room state is behind one lock; sockets are served by one thread each."""

    def __init__(self, code: str, secret: str, settings: dict | None = None, host: str = "127.0.0.1", port: int = 0,
                 idle_s: float = 1800.0, host_grace_s: float = 120.0, member_grace_s: float = 120.0,
                 page: Path | None = None, max_conns: int = MAX_CONNS, preapproved: dict | None = None,
                 ffmpeg: str | None = "auto", audio_any_url: bool = False) -> None:
        if not CODE_RE.match(code):
            raise ValueError("bad room code")
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("the local relay binds loopback only")
        s = sanitize_settings(settings, DEFAULT_SETTINGS)
        if s is None:
            raise ValueError("bad settings")
        self.audio = AudioFeed(find_ffmpeg() if ffmpeg == "auto" else ffmpeg, audio_any_url)
        self.moved: dict | None = None       # set by a host transfer: {url, tickets}
        self.audio_urls: dict[str, tuple[str, float]] = {}      # video id -> (media URL from the host, when)
        self.audio_asked: dict[str, float] = {}
        if not self.audio.ffmpeg:
            s["audio"] = False
        self.code = code
        self.secret_hash = hashlib.sha256(secret.encode()).hexdigest()
        self.settings = s
        # one-time tickets for the guests of a room this one replaces (host transfer): token -> (name, expires at). A guest who
        # shows one is let in without a request; each works once and only for XFER_TTL seconds.
        self.xfer = {str(k)[:32]: (str(v)[:24], time.time() + XFER_TTL) for k, v in (preapproved or {}).items()}
        self.lock = threading.RLock()
        self.win = Windows()
        self.conns: set[Conn] = set()
        self.members: dict[str, dict] = {}
        self.pending: dict[str, dict] = {}
        self.votes: list[str] = []
        self.queue: list[dict] = []
        self.play = self._empty_play()
        self.v = int(time.time())
        self.ended = threading.Event()
        self.idle_s, self.host_grace_s, self.member_grace_s = idle_s, host_grace_s, member_grace_s
        self.last_activity = time.time()
        self.host_off_since: float | None = time.time()
        self.max_conns = max_conns
        try:
            self.page = (page or PAGE_FILE).read_bytes()
        except OSError:
            self.page = b""
        relay = self

        class Handler(_Handler):
            pass
        Handler.relay = relay
        self.httpd = _Server((host, port), Handler)
        self.port = self.httpd.server_address[1]
        self._threads: list[threading.Thread] = []

    # ---- lifecycle
    def start(self) -> None:
        for fn, name in ((self.httpd.serve_forever, "relay-http"), (self._janitor, "relay-janitor")):
            t = threading.Thread(target=fn, daemon=True, name=name)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        """End the room (everyone gets "ended") and stop listening."""
        self.end_room()
        try:
            self.httpd.shutdown()
        except OSError:
            pass
        self.httpd.server_close()

    def _janitor(self) -> None:
        while not self.ended.wait(5.0):
            self.tick()
        # after the end nothing else to do

    def tick(self, now: float | None = None) -> None:
        """Expiry: members gone too long, stale pending requests, silent sockets, a host that never came back, an idle room."""
        now = time.time() if now is None else now
        with self.lock:
            if self.ended.is_set():
                return
            hosts = [c for c in self.conns if c.role == "host" and c.alive]
            if hosts:
                self.host_off_since = None
            elif self.host_off_since is None:
                self.host_off_since = now
            if not hosts and now - self.host_off_since > self.host_grace_s:
                return self.end_room()
            if now - self.last_activity > self.idle_s:
                return self.end_room()
            changed = False
            for i, m in list(self.members.items()):
                if m["off"] and now - m["off"] > self.member_grace_s:
                    del self.members[i]
                    self.win.drop("m:" + i)
                    changed = True
            for i, p in list(self.pending.items()):
                if now - p["at"] > PENDING_TTL:
                    del self.pending[i]
                    g = self.find_guest(i)
                    if g:
                        g.send({"t": "denied"})
                        self.close_quiet(g, 1000, "denied")
                    changed = True
            for c in list(self.conns):
                if c.role == "guest" and c.st is None and now - c.born > 30:
                    self.close_quiet(c, 1000, "no hello")
            self.win.sweep()
            self.audio_sync(now)
            if changed:
                self.push_all()

    def end_room(self) -> None:
        with self.lock:
            if self.ended.is_set():
                return
            self.ended.set()
            for c in list(self.conns):
                c.send({"t": "ended"})
                c.old = True
                c.st = "x"
                c.close(1000, "ended")
            self.members, self.pending, self.votes, self.queue = {}, {}, [], []
        self.audio.kick_all()
        self.audio.stop()

    def audio_on(self) -> bool:
        return bool(self.settings.get("audio")) and bool(self.audio.ffmpeg)

    def audio_info(self) -> dict:
        n = self.audio.count()
        return {"on": self.audio_on(), "listeners": n, "kbps": AUDIO_KBPS, "ffmpeg": bool(self.audio.ffmpeg)}

    def audio_sync(self, now: float | None = None) -> None:
        """Start, restart or stop the encoder to match the host's playback. It runs only while someone listens and the host plays."""
        now = time.time() if now is None else now
        with self.lock:
            p = self.play
            host_on = any(c.role == "host" and c.alive for c in self.conns)
            if self.ended.is_set() or not self.audio_on() or not host_on or self.audio.count() == 0 or p["state"] != "playing" or not p["vid"]:
                if not self.audio_on():
                    self.audio.kick_all()
                if self.audio.running() or self.audio.proc is not None:
                    self.audio.stop()
                return
            expected = p["pos"] + max(0.0, now * 1000 - p["t"]) / 1000.0
            vid = p["vid"]
            if self.audio.running() and self.audio.vid == vid and abs(self.audio.expected(now) - expected) <= AUDIO_RESYNC_S:
                return
            if self.audio.finished and self.audio.finished[0] == vid and now - self.audio.finished[1] < 15 and not self.audio.running():
                return                                      # it played to the end; the host moves on in a moment
            ent = self.audio_urls.get(vid)
            if ent and now - ent[1] < 1500:
                self.audio.start(vid, ent[0], expected)
            elif now - self.audio_asked.get(vid, 0) > 20:
                self.audio_asked[vid] = now
                if len(self.audio_asked) > 50:
                    self.audio_asked.pop(next(iter(self.audio_asked)))
                self.send_host({"t": "audio_need", "vid": vid})

    def audio_changed(self) -> None:
        """A listener came or went: the host's roster shows the count, and the encoder starts or stops."""
        with self.lock:
            if self.ended.is_set():
                return
            self.audio_sync()
            self.roster()

    def stats(self) -> dict:
        with self.lock:
            return {"guests": len([c for c in self.conns if c.role == "guest" and c.st == "j" and c.alive]),
                    "host": any(c.role == "host" and c.alive for c in self.conns), "ended": self.ended.is_set(),
                    "idle": time.time() - self.last_activity, "audio": self.audio.count()}

    # ---- helpers
    @staticmethod
    def _empty_play() -> dict:
        return {"vid": "", "title": "", "artist": "", "pos": 0, "t": int(time.time() * 1000), "state": "stopped", "dur": 0,
                "idx": -1, "qv": 0, "note": "", "embed": ""}

    def touch(self) -> None:
        self.last_activity = time.time()

    def live(self, exclude: Conn | None = None):
        host, guests = [], []
        for c in self.conns:
            if c is exclude or not c.alive:
                continue
            if c.role == "host":
                host.append(c)
            elif c.st == "j":
                guests.append(c)
        return host, guests

    def find_guest(self, gid: str, exclude: Conn | None = None) -> Conn | None:
        for c in self.conns:
            if c is not exclude and c.alive and c.role == "guest" and c.id == gid and c.st != "x":
                return c
        return None

    def close_quiet(self, c: Conn, code: int, reason: str) -> None:
        c.st = "x"
        c.close(code, reason)

    def send_host(self, obj: dict) -> bool:
        host, _ = self.live()
        for c in host:
            c.send(obj)
        return bool(host)

    def vote_count(self, guests) -> int:
        ids = {c.id for c in guests}
        return len([x for x in self.votes if x in ids])

    def roster(self, to: Conn | None = None) -> None:
        _, g = self.live()
        frame = {"t": "roster",
                 "members": [{"id": c.id, "name": self.members.get(c.id, {}).get("name", ""),
                              "mode": self.members.get(c.id, {}).get("mode", "both"),
                              "ytm": bool(self.members.get(c.id, {}).get("ytm"))} for c in g],
                 "pending": [{"id": i, "name": p["name"], "mode": p["mode"]} for i, p in self.pending.items()],
                 "settings": self.settings, "audio": self.audio_info(),
                 "votes": {"n": self.vote_count(g), "needed": needed_votes(len(g), self.settings["vote"])}}
        if to:
            to.send(frame)
        else:
            self.send_host(frame)

    def state_frame(self, g, host_online: bool, c: Conn) -> dict:
        s = self.settings
        return {"t": "state", "v": self.v, "now": int(time.time() * 1000), "host_online": host_online,
                "settings": dict({"listen": s["listen"], "add": s["add"], "review": s["review"], "search": s["search"], "ask": s["ask"], "vote": s["vote"], "locked": s["locked"]},
                                 **({"radio": True, "station": s.get("station", ""), "auto": bool(s.get("auto"))} if s.get("radio") else {}),
                                 **({"audio": True} if self.audio_on() else {})),
                "members": [{"name": self.members.get(x.id, {}).get("name", ""), "mode": self.members.get(x.id, {}).get("mode", "both")} for x in g],
                "play": self.play, "queue": self.queue,
                "votes": {"n": self.vote_count(g), "needed": needed_votes(len(g), s["vote"]), "mine": c.id in self.votes},
                "you": {"id": c.id, "name": self.members.get(c.id, {}).get("name", "")}}

    def broadcast_full(self) -> None:
        self.v += 1
        host, guests = self.live()
        for c in guests:
            c.send(self.state_frame(guests, bool(host), c))

    def push_all(self) -> None:
        self.broadcast_full()
        self.roster()

    def broadcast_light(self) -> None:
        host, guests = self.live()
        frame = {"t": "state", "light": True, "v": self.v, "now": int(time.time() * 1000), "host_online": bool(host), "play": self.play}
        for c in guests:
            c.send(frame)

    # ---- connections (called from the HTTP handler threads)
    def add_conn(self, c: Conn) -> bool:
        with self.lock:
            if self.ended.is_set() or len([x for x in self.conns if x.alive]) >= self.max_conns:
                return False
            self.conns.add(c)
            if c.role == "host":
                for o in [x for x in self.conns if x.role == "host" and x is not c and x.alive]:
                    o.old = True
                    o.close(4001, "replaced")
                self.host_off_since = None
                c.send({"t": "hello_ok", "settings": self.settings})
                self.roster(c)
                self.broadcast_full()
            else:
                self.touch()
            return True

    def drop_conn(self, c: Conn) -> None:
        with self.lock:
            self.conns.discard(c)
            c.alive = False
            try:
                c.sock.close()
            except OSError:
                pass
            if self.ended.is_set():
                return
            if c.role == "host":
                if c.old or c.st == "x":
                    return
                if not self.live(c)[0]:
                    self.host_off_since = time.time()
                    self.broadcast_full()
                return
            if c.st == "p" and c.id in self.pending:
                del self.pending[c.id]
                self.roster()
            elif c.st == "j" and c.id in self.members:
                self.members[c.id]["off"] = time.time()
                self.votes = [x for x in self.votes if x != c.id]
                self.push_all()
                self.check_skip()

    def on_text(self, c: Conn, message: str) -> None:
        with self.lock:
            if self.ended.is_set():
                c.send({"t": "ended"})
                c.close(1000, "ended")
                return
            if c.st == "x":
                return
            if not self.win.hit(("f", id(c)), 400, 10):
                self.close_quiet(c, 1008, "slow down")
                return
            try:
                m = json.loads(message)
            except ValueError:
                return
            if not isinstance(m, dict) or not isinstance(m.get("t"), str):
                return
            try:
                if c.role == "host":
                    self.on_host(c, m)
                else:
                    self.on_guest(c, m)
            except Exception:       # noqa: BLE001 - one bad frame must not stop the room; contents are never logged
                pass

    # ---- host frames
    def pong(self, c: Conn, m: dict) -> None:
        cc = m.get("c")
        cc = cc if isinstance(cc, (int, float)) and not isinstance(cc, bool) and cc == cc else (cc[:32] if isinstance(cc, str) else None)
        c.send({"t": "pong", "c": cc, "s": int(time.time() * 1000)})

    def on_host(self, c: Conn, m: dict) -> None:
        t = m["t"]
        if t == "ping":
            return self.pong(c, m)
        if t == "state":
            return self.host_state(m)
        if t == "accept":
            return self.host_accept(m)
        if t == "decline":
            gid = m.get("id") if isinstance(m.get("id"), str) else ""
            if gid not in self.pending:
                return
            del self.pending[gid]
            g = self.find_guest(gid)
            if g:
                g.send({"t": "denied"})
                self.close_quiet(g, 1000, "denied")
            return self.roster()
        if t == "kick":
            gid = m.get("id") if isinstance(m.get("id"), str) else ""
            if gid in self.pending:
                return self.on_host(c, {"t": "decline", "id": gid})
            if gid not in self.members:
                return
            g = self.find_guest(gid)
            del self.members[gid]
            self.votes = [x for x in self.votes if x != gid]
            self.win.drop("m:" + gid)
            if g:
                g.send({"t": "kicked"})
                self.close_quiet(g, 1000, "kicked")
            self.push_all()
            return self.check_skip()
        if t == "lock":
            if isinstance(m.get("on"), bool):
                self.settings["locked"] = m["on"]
                self.push_all()
            return
        if t == "settings":
            r = sanitize_settings(m.get("settings"), self.settings)
            if r is None:
                return c.send({"t": "error", "msg": "bad settings"})
            if r.get("audio") and not self.audio.ffmpeg:
                r["audio"] = False
                c.send({"t": "error", "msg": "background audio needs ffmpeg on the host"})
            self.settings = r
            self.audio_sync()
            self.push_all()
            return self.check_skip()
        if t == "results":
            gid = m.get("to") if isinstance(m.get("to"), str) else ""
            rid = m.get("rid")[:16] if isinstance(m.get("rid"), str) else ""
            g = self.find_guest(gid)
            if g and g.st == "j":
                g.send({"t": "results", "rid": rid, "items": sanitize_items(m.get("items")), "off": clean_str(m.get("off"), 80)})
            return
        if t == "audio_url":
            vid = m.get("vid") if isinstance(m.get("vid"), str) and VID_RE.match(m["vid"]) else ""
            if vid and self.audio.url_ok(m.get("url")):
                self.audio_urls[vid] = (m["url"], time.time())
                if len(self.audio_urls) > 20:
                    self.audio_urls.pop(next(iter(self.audio_urls)))
                self.audio_sync()
            return
        if t == "notify":
            gid = m.get("to") if isinstance(m.get("to"), str) else ""
            g = self.find_guest(gid)
            if g and g.st == "j":
                extra = {}
                if m.get("status") in ("accepted", "declined") and isinstance(m.get("vid"), str) and VID_RE.match(m["vid"]):
                    extra = {"status": m["status"], "vid": m["vid"]}
                g.send(dict({"t": "notify", "msg": clean_str(m.get("msg"), 160)}, **extra))
            return
        if t == "remove_result":
            gid = m.get("to") if isinstance(m.get("to"), str) else ""
            g = self.find_guest(gid)
            if g and g.st == "j":
                st = m.get("status") if m.get("status") in ("removed", "asked", "declined", "stale", "refused") else "refused"
                g.send({"t": "remove_result", "vid": clean_str(m.get("vid"), 11), "status": st, "title": clean_str(m.get("title"), 200),
                        "msg": clean_str(m.get("msg"), 120)})
            return
        if t == "relay":
            # the host passes a note to one ytm guest (a host-transfer offer); only ytm clients take part, never browser guests
            gid = m.get("to") if isinstance(m.get("to"), str) else ""
            msg = m.get("msg")
            g = self.find_guest(gid)
            if (g and g.st == "j" and self.members.get(gid, {}).get("ytm") and isinstance(msg, dict)
                    and msg.get("t") in ("offer", "cancel") and len(json.dumps(msg)) <= 65536):
                g.send({"t": "from_host", "msg": msg})
            else:
                c.send({"t": "relay_failed", "to": gid})
            return
        if t == "move":
            # the jam lives at a new link now: every member gets it with their own one-time ticket, then this room ends
            url = m.get("url") if isinstance(m.get("url"), str) else ""
            if not re.match(r"^https?://[A-Za-z0-9.:_/-]{4,200}$", url):
                return c.send({"t": "error", "msg": "bad link"})
            tickets = m.get("tokens") if isinstance(m.get("tokens"), dict) else {}
            self.moved = {"url": url, "tickets": {str(k)[:32]: str(v)[:32] for k, v in tickets.items()}}
            for gid in list(self.members):
                g = self.find_guest(gid)
                if g and g.st == "j":
                    g.send({"t": "moved", "url": url, "xt": str(tickets.get(gid) or "")[:32]})
            # a fresh tunnel address can take a while to resolve for a browser: the old room stays up for a minute and tells anyone who
            # (re)connects in that time where the jam went
            t = threading.Timer(MOVED_GRACE_S, self.end_room)
            t.daemon = True
            t.start()
            return
        if t == "end":
            return self.end_room()

    def host_state(self, m: dict) -> None:
        now = int(time.time() * 1000)
        q = sanitize_queue(m["queue"]) if "queue" in m else None
        qnow = q if q is not None else self.queue
        play = sanitize_play(m["play"], now, len(qnow)) if "play" in m else None
        old = self.play
        queue_changed = settings_changed = ident_changed = False
        activity = False
        if q is not None and q != self.queue:
            self.queue = q
            queue_changed = activity = True
        if "settings" in m:
            r = sanitize_settings(m["settings"], self.settings)
            if r is not None and r != self.settings:
                self.settings = r
                settings_changed = True
        if play:
            vid_changed = play["vid"] != old["vid"]
            ident_changed = vid_changed or play["state"] != old["state"] or play["idx"] != old["idx"] or play["qv"] != old["qv"]
            if vid_changed or play["state"] != old["state"]:
                activity = True
            if vid_changed:
                self.votes = []
            self.play = play
        if activity:
            self.touch()
        self.audio_sync()
        if ident_changed or queue_changed or settings_changed:
            self.push_all()
            if settings_changed:
                self.check_skip()
        elif play:
            self.broadcast_light()

    def host_accept(self, m: dict) -> None:
        gid = m.get("id") if isinstance(m.get("id"), str) else ""
        p = self.pending.get(gid)
        if not p:
            return
        g = self.find_guest(gid)
        del self.pending[gid]
        if not g:
            return self.roster()
        if len(self.members) >= self.settings["max"]:
            g.send({"t": "full"})
            self.close_quiet(g, 1000, "full")
            return self.roster()
        self.admit(g, gid, p["name"], p["mode"])

    def admit(self, c: Conn, gid: str, name: str, mode: str) -> None:
        token = random_id(16)
        self.members[gid] = {"name": name, "mode": mode, "token": token, "off": None, "ytm": getattr(c, "client", "") == "ytm"}
        c.id, c.st = gid, "j"
        c.send({"t": "joined", "id": gid, "token": token, "name": name})
        self.touch()
        self.push_all()

    # ---- guest frames
    def unique_name(self, base: str) -> str:
        taken = {x["name"].lower() for x in self.members.values()} | {x["name"].lower() for x in self.pending.values()}
        name, i = base, 2
        while name.lower() in taken:
            suf = f" {i}"
            name = base[: 24 - len(suf)].rstrip() + suf
            i += 1
        return name

    def on_guest(self, c: Conn, m: dict) -> None:
        t = m["t"]
        if t == "ping":
            return self.pong(c, m)
        if t == "hello":
            if c.st:
                return
            return self.guest_hello(c, m)
        if c.st != "j":
            return c.send({"t": "error", "msg": "join first"})
        gid = c.id
        mem = self.members.get(gid)
        if not mem:
            c.send({"t": "kicked"})
            return self.close_quiet(c, 1000, "gone")
        if t == "add":
            if not self.settings["add"]:
                return c.send({"t": "error", "msg": "adding songs is turned off"})
            if not isinstance(m.get("vid"), str) or not VID_RE.match(m["vid"]):
                return c.send({"t": "error", "msg": "bad song"})
            if not self.win.hit("a:" + gid, 10, 60):
                return c.send({"t": "error", "msg": "slow down, too many adds"})
            frame = {"t": "add", "id": gid, "name": mem["name"], "vid": m["vid"], "title": clean_str(m.get("title"), 200),
                     "artist": clean_str(m.get("artist"), 200)}
            if not self.send_host(frame):
                return c.send({"t": "error", "msg": "host is offline"})
            self.touch()
            return c.send({"t": "ack", "what": "add"})
        if t == "remove":
            # a guest asks to remove the song at queue position idx (it must be video vid: a stale position never removes another).
            # The host's player decides (own song: at once; someone else's: a request) and answers with remove_result.
            vid = m.get("vid")
            idx = m.get("idx")
            if self.settings["locked"]:
                return c.send({"t": "error", "msg": "the host locked the queue"})
            if not self.settings["add"]:
                return c.send({"t": "error", "msg": "only the host changes the queue here"})
            if not isinstance(vid, str) or not VID_RE.match(vid) or isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                return c.send({"t": "error", "msg": "bad song"})
            if not idx < len(self.queue) or self.queue[idx]["id"] != vid:
                return c.send({"t": "remove_result", "vid": vid, "status": "stale", "msg": "the queue changed, look again and retry"})
            if not self.win.hit("x:" + gid, 10, 60) or not self.win.hit("x:room", 40, 60):
                return c.send({"t": "error", "msg": "slow down, too many remove requests"})
            frame = {"t": "remove", "id": gid, "name": mem["name"], "idx": idx, "vid": vid, "title": self.queue[idx]["title"]}
            if not self.send_host(frame):
                return c.send({"t": "error", "msg": "host is offline"})
            self.touch()
            return c.send({"t": "ack", "what": "remove"})
        if t == "to_host":
            msg = m.get("msg")
            if (mem.get("ytm") and isinstance(msg, dict) and msg.get("t") in ("accept", "decline", "ready")
                    and len(json.dumps(msg)) <= 4096):
                self.send_host({"t": "from_guest", "id": gid, "msg": msg})
            return
        if t == "vote":
            if gid in self.votes:
                self.votes.remove(gid)
            else:
                self.votes.append(gid)
            self.touch()
            self.push_all()
            return self.check_skip()
        if t == "search":
            q = clean_str(m.get("q"), 100)
            rid = clean_str(m.get("rid"), 16) if isinstance(m.get("rid"), str) else ""
            if not self.settings["search"]:
                return c.send({"t": "error", "msg": "the host turned search off"})
            if not q or not rid:
                return c.send({"t": "error", "msg": "bad search"})
            if not self.win.hit("s:" + gid, 6, 60) or not self.win.hit("s:room", 30, 60):
                return c.send({"t": "error", "msg": "slow down, too many searches"})
            if not self.send_host({"t": "search", "rid": rid, "from": gid, "q": q}):
                return c.send({"t": "error", "msg": "host is offline"})
            return self.touch()
        if t == "embed_failed":          # the guest's own player cannot embed this song: only the host needs to know
            ev = m.get("vid") if isinstance(m.get("vid"), str) and VID_RE.match(m.get("vid")) else ""
            if ev and self.win.hit(("embed", gid, ev), 1, 3600) and self.win.hit(("embed", "room"), 20, 60):
                self.send_host({"t": "embed_failed", "vid": ev, "from": gid, "code": int(_num(m.get("code"), 0, 999, 0)),
                                "ua": re.sub(r"[^A-Za-z0-9 .-]", "", clean_str(m.get("ua"), 24))})
            return
        if t == "ask":
            q = clean_str(m.get("text"), 120)
            rid = clean_str(m.get("rid"), 16) if isinstance(m.get("rid"), str) else ""
            if not self.settings["add"] or not self.settings["ask"]:
                return c.send({"t": "error", "msg": "the host is not taking requests (or turned off asking the AI)"})
            if not q:
                return c.send({"t": "error", "msg": "say what you want to hear"})
            if not self.win.hit("k:" + gid, 3, 600) or not self.win.hit("k:room", 20, 3600):
                return c.send({"t": "error", "msg": "slow down, too many requests"})
            if not self.send_host({"t": "askai", "id": gid, "name": mem["name"], "text": q, "rid": rid}):
                return c.send({"t": "error", "msg": "host is offline"})
            self.touch()
            return c.send({"t": "ack", "what": "ask"})
        if t == "leave":
            self.members.pop(gid, None)
            self.votes = [x for x in self.votes if x != gid]
            self.win.drop("m:" + gid)
            self.close_quiet(c, 1000, "left")
            self.push_all()
            return self.check_skip()

    def check_skip(self) -> None:
        _, g = self.live()
        if not g:
            return
        if self.vote_count(g) < needed_votes(len(g), self.settings["vote"]):
            return
        if not self.send_host({"t": "skip"}):
            return
        self.votes = []
        self.push_all()

    def guest_hello(self, c: Conn, m: dict) -> None:
        if self.moved:
            ticket = ""
            tok = m.get("token")
            if isinstance(tok, str) and len(tok) == 16:
                for gid, mem in self.members.items():
                    if hmac.compare_digest(mem["token"], tok):
                        ticket = self.moved["tickets"].get(gid, "")
            c.send({"t": "moved", "url": self.moved["url"], "xt": ticket})
            return self.close_quiet(c, 1000, "moved")
        mode = m.get("mode") if m.get("mode") in MODES else "both"
        c.client = "ytm" if m.get("client") == "ytm" else ""
        xt = m.get("xt")
        if isinstance(xt, str) and xt:
            ticket = self.xfer.pop(xt[:32], None)           # single use
            if ticket and ticket[1] >= time.time():
                name = self.unique_name(clean_str(m.get("name"), 24) or ticket[0])
                return self.admit(c, random_id(8), name, mode)
        tok = m.get("token")
        if isinstance(tok, str) and len(tok) == 16:
            for gid, mem in self.members.items():
                if hmac.compare_digest(mem["token"], tok):
                    other = self.find_guest(gid, c)
                    if other:
                        self.close_quiet(other, 4002, "replaced")
                    mem["off"], mem["mode"] = None, mode
                    c.id, c.st = gid, "j"
                    c.send({"t": "joined", "id": gid, "token": mem["token"], "name": mem["name"]})
                    return self.push_all()
        if self.settings["locked"]:
            c.send({"t": "locked"})
            return self.close_quiet(c, 1000, "locked")
        if len(self.members) >= self.settings["max"] or len(self.pending) >= MAX_PENDING:
            c.send({"t": "full"})
            return self.close_quiet(c, 1000, "full")
        if not self.win.hit("j:room", 60, 3600) or not self.win.hit(("j:ip", c.ip), 10, 600):
            c.send({"t": "error", "msg": "too many join requests, try later"})
            return self.close_quiet(c, 1008, "rate limited")
        name = self.unique_name(clean_str(m.get("name"), 24) or "guest")
        gid = random_id(8)
        if not self.settings["approval"]:
            return self.admit(c, gid, name, mode)
        self.pending[gid] = {"name": name, "mode": mode, "at": time.time()}
        c.id, c.st = gid, "p"
        self.touch()
        c.send({"t": "pending", "id": gid, "name": name})
        self.send_host({"t": "request", "id": gid, "name": name, "mode": mode})
        self.roster()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    allow_reuse_address = True


class _Handler(BaseHTTPRequestHandler):
    relay: LocalRelay
    server_version = "ytm-jam"
    sys_version = ""
    protocol_version = "HTTP/1.0"      # one request per connection; the WebSocket takes the socket over
    timeout = 15

    def log_message(self, *a) -> None:    # nothing is logged: names, songs and searches pass through here
        pass

    def log_error(self, *a) -> None:
        pass

    # the address of the visitor: behind the tunnel every socket comes from loopback and cloudflared names the real client
    def client_ip(self) -> str:
        peer = self.client_address[0]
        if peer in ("127.0.0.1", "::1"):          # only the local cloudflared is believed; anyone else's header is ignored
            for name in ("Cf-Connecting-Ip", "X-Forwarded-For"):
                fwd = (self.headers.get(name) or "").split(",")[0].strip()[:64]
                if fwd and re.match(r"^[0-9A-Fa-f:.]+$", fwd):
                    return fwd
        return peer

    def _reply(self, status: int, body: bytes, ctype: str = "application/json", extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _err(self, status: int, msg: str) -> None:
        self._reply(status, json.dumps({"error": msg}).encode(), "application/json", {"Retry-After": "60"} if status == 429 else None)

    def _bad_request_guard(self) -> bool:
        """Count requests for things that do not exist; a visitor probing for room codes gets cut off."""
        return self.relay.win.hit(("bad", self.client_ip()), 30, 600)

    def _any_method(self) -> None:
        cl = self.headers.get("Content-Length")
        if cl is not None:
            try:
                if int(cl) > MAX_BODY or int(cl) < 0:
                    return self._err(413, "too large")
            except ValueError:
                return self._err(400, "bad request")
        if self.headers.get("Transfer-Encoding"):
            return self._err(400, "bad request")
        if self.command not in ("GET", "HEAD"):
            return self._err(405, "method not allowed")      # nothing here takes a body; none is ever read
        host = self.headers.get("Host") or ""
        if not HOST_RE.match(host):
            return self._err(400, "bad host")
        path = self.path.split("?", 1)[0]
        m = re.match(r"^/r/([^/]*)/?$", path)
        if m:
            if m.group(1) != self.relay.code or self.relay.ended.is_set():
                return self._not_found()
            return self._page(host)
        m = re.match(r"^/api/rooms/([^/]+)/ws$", path)
        if m and self.command == "GET":
            return self._ws(m.group(1), host)
        m = re.match(r"^/api/rooms/([^/]+)/audio$", path)
        if m and self.command == "GET":
            return self._audio(m.group(1))
        return self._not_found()

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _any_method

    def _audio(self, code: str) -> None:
        """The background audio stream: MP3, live, only for a joined guest (their room token), at most audio_max listeners at once."""
        rl = self.relay
        ip = self.client_ip()
        if not rl.win.hit(("audio", ip), 30, 600):
            return self._err(429, "rate limited")
        tok = ""
        q = self.path.split("?", 1)[1] if "?" in self.path else ""
        for part in q.split("&"):
            if part.startswith("t="):
                tok = part[2:][:32]
        lst = None
        with rl.lock:
            joined = code == rl.code and not rl.ended.is_set() and any(hmac.compare_digest(mem["token"], tok) for mem in rl.members.values()) if len(tok) == 16 else False
            if not joined or not rl.audio_on():
                lst = "no"
            elif rl.audio.count() >= int(rl.settings.get("audio_max") or 10):
                lst = "full"
            else:
                lst = rl.audio.add_listener()
        if lst == "no":
            if not self._bad_request_guard():
                return self._err(429, "rate limited")
            return self._err(403, "forbidden")
        if lst == "full":
            return self._err(503, "the audio stream is full")
        sock = self.connection
        try:
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            rl.audio_changed()
            while not rl.ended.is_set():
                try:
                    data = lst.get(timeout=1.0)
                except queue.Empty:
                    try:
                        if select.select([sock], [], [], 0)[0] and not sock.recv(1, socket.MSG_PEEK):
                            break                       # the guest went away while nothing was playing
                    except (OSError, ValueError):
                        break
                    if not rl.audio_on():
                        break
                    continue
                if data is None:
                    break
                self.wfile.write(data)
                self.wfile.flush()
        except OSError:
            pass
        finally:
            rl.audio.drop_listener(lst)
            rl.audio_changed()
        self.close_connection = True

    def _not_found(self) -> None:
        if not self._bad_request_guard():
            return self._err(429, "rate limited")
        self._err(404, "not found")

    def _page(self, host: str) -> None:
        if not self.relay.page:
            return self._err(500, "no guest page installed")
        csp = "; ".join(["default-src 'none'", "script-src 'self' 'unsafe-inline' https://www.youtube.com",
                         "style-src 'self' 'unsafe-inline'", "media-src 'self'", "img-src 'self' https://i.ytimg.com data:",
                         "frame-src https://www.youtube.com https://www.youtube-nocookie.com", f"connect-src 'self' ws://{host} wss://{host} https://*.trycloudflare.com",
                         "base-uri 'none'", "form-action 'none'", "frame-ancestors 'none'"])
        self._reply(200, self.relay.page, "text/html; charset=utf-8",
                    {"Content-Security-Policy": csp, "Referrer-Policy": "strict-origin-when-cross-origin"})

    def _ws(self, code: str, host: str) -> None:
        rl = self.relay
        if "websocket" not in (self.headers.get("Upgrade") or "").lower():
            return self._err(426, "expected websocket")
        q = dict(p.split("=", 1) for p in (self.path.split("?", 1) + [""])[1].split("&") if "=" in p)
        role = q.get("role")
        if role not in ("host", "guest"):
            return self._err(400, "bad role")
        key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
        if not key or len(key) > 64 or self.headers.get("Sec-WebSocket-Version") != "13":
            return self._err(400, "bad handshake")
        ip = self.client_ip()
        if role == "guest":
            origin = self.headers.get("Origin")
            if origin is not None and re.sub(r"^https?://", "", origin) != host:
                return self._err(403, "forbidden")
            if not rl.win.hit(("guestws", ip), 20, 600):
                return self._err(429, "rate limited")
        else:
            if not rl.win.hit(("hostws", ip), 10, 600):
                return self._err(429, "rate limited")
            m = re.match(r"^Bearer (.+)$", self.headers.get("Authorization") or "")
            given = hashlib.sha256(m.group(1).encode()).hexdigest() if m else ""
            if code != rl.code or not hmac.compare_digest(given, rl.secret_hash):
                return self._err(401, "unauthorized")
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        conn = Conn(self.connection, role, ip)
        known = code == rl.code and not rl.ended.is_set()
        # a guest at a wrong or ended room gets the same "ended" a real ended room gives (and learns nothing else)
        self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        self.wfile.flush()
        if not known:
            conn.send({"t": "ended"})
            conn.close(1000, "ended")
            return
        if not rl.add_conn(conn):
            conn.send({"t": "full"})
            conn.close(1013, "busy")
            return
        self.connection.settimeout(45)
        try:
            self._pump(conn)
        finally:
            rl.drop_conn(conn)
        self.close_connection = True

    def _pump(self, conn: Conn) -> None:
        limit = HOST_FRAME_MAX if conn.role == "host" else GUEST_FRAME_MAX
        quiet = 0
        while conn.alive and not self.relay.ended.is_set():
            try:
                b1, b2 = conn.read_exact(2)
            except socket.timeout:
                quiet += 1
                if quiet > 2:
                    return conn.close(1001, "silent")
                conn.ping()
                continue
            except (OSError, ConnectionError):
                return
            quiet = 0
            op, masked, n = b1 & 0x0F, b2 & 0x80, b2 & 0x7F
            try:
                if n == 126:
                    n = struct.unpack(">H", conn.read_exact(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", conn.read_exact(8))[0]
                if not masked or not b1 & 0x80 or op == 0x0:     # clients must mask; fragments are not used
                    return conn.close(1002, "protocol error")
                if n > limit:
                    return conn.close(1009, "message too big")
                mask = conn.read_exact(4)
                data = conn.read_exact(n) if n else b""
            except (OSError, ConnectionError):
                return
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(data)) if n else b""
            if op == 0x8:
                return conn.close(1000, "bye")
            if op == 0x9:
                conn._write(conn._frame(0xA, payload[:125]))
            elif op == 0x1:
                try:
                    text = payload.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                self.relay.on_text(conn, text)


# ---------------------------------------------------------------- cloudflared and the process that runs it

def _exe_name(system: str | None = None) -> str:
    return "cloudflared.exe" if (system or platform.system()).lower().startswith("win") else "cloudflared"


def find_cloudflared(folder: Path | None = None) -> str | None:
    """The cloudflared that ytm uses: the copy in the ytm folder first (the one ytm installs and refreshes), then PATH.
    Nothing is downloaded here, and a system cloudflared (its service, its config) is never touched."""
    p = (folder or Path(__file__).resolve().parent) / _exe_name()
    if p.is_file():
        return str(p)
    return shutil.which("cloudflared")


def install_hint() -> str:
    return ("cloudflared not found: run  ytm update-cloudflared  to download it into the ytm folder (or install it yourself "
            "and put it on PATH), then try again")


CF_RELEASE_API = "https://api.github.com/repos/cloudflare/cloudflared/releases/latest"
CF_LATEST_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/"


def cloudflared_asset(system: str, machine: str) -> str | None:
    """The release file for a platform (platform.system(), platform.machine()), or None when there is no build.
    Windows on ARM runs the amd64 build under Windows' own emulation: Cloudflare publishes no windows-arm64 file."""
    s, m = system.lower(), machine.lower()
    x64, a64 = m in ("x86_64", "amd64", "x64"), m in ("aarch64", "arm64", "armv8l", "armv8b")
    x86, arm = m in ("i386", "i686", "x86"), m.startswith("armv") or m == "arm"
    if s.startswith("win"):
        return "cloudflared-windows-amd64.exe" if (x64 or a64) else "cloudflared-windows-386.exe" if x86 else None
    if s == "linux":
        return ("cloudflared-linux-amd64" if x64 else "cloudflared-linux-arm64" if a64
                else "cloudflared-linux-arm" if arm else "cloudflared-linux-386" if x86 else None)
    if s == "darwin":
        return "cloudflared-darwin-amd64.tgz" if x64 else "cloudflared-darwin-arm64.tgz" if a64 else None
    return None


def _looks_executable(head: bytes, system: str) -> bool:
    s = system.lower()
    if s.startswith("win"):
        return head[:2] == b"MZ"
    if s == "linux":
        return head[:4] == b"\x7fELF"
    return head[:4] in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce")


def cloudflared_version(path: str) -> str | None:
    """`cloudflared --version` first line (for example "cloudflared version 2026.9.0 (built ...)"), or None when it does not run."""
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    out = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
    return out[0].strip() if r.returncode == 0 and out and "cloudflared" in out[0].lower() else None


def _http_get(url: str, limit: int = 120 * 1024 * 1024) -> bytes:
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "ytm-install"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError("download is larger than expected")
    return data


def fetch_cloudflared(folder: Path | None = None, say=print, system: str | None = None, machine: str | None = None) -> str:
    """Download the official cloudflared release from Cloudflare's GitHub releases into the ytm folder (no admin, no package
    manager, PATH untouched). Checks the SHA-256 GitHub publishes for the file, that it is a real executable for this platform,
    and that it runs. Returns the path; raises RuntimeError with a plain message when anything is wrong. An existing copy in the
    ytm folder is replaced only after the new one passed every check."""
    system, machine = system or platform.system(), machine or platform.machine()
    asset = cloudflared_asset(system, machine)
    if not asset:
        raise RuntimeError(f"no cloudflared build for {system} {machine}")
    folder = folder or Path(__file__).resolve().parent
    dest = folder / _exe_name(system)
    digest, url = None, CF_LATEST_URL + asset
    try:
        rel = json.loads(_http_get(CF_RELEASE_API, 4 * 1024 * 1024))
        for a in rel.get("assets") or []:
            if a.get("name") == asset:
                digest, url = a.get("digest"), a.get("browser_download_url") or url
    except Exception as exc:                          # rate limit or offline API: the download below still works, just unchecked
        say(f"note: could not read the release checksum ({exc.__class__.__name__}); relying on the executable check")
    say(f"downloading {asset} from Cloudflare's GitHub releases ...")
    try:
        data = _http_get(url)
    except Exception as exc:
        raise RuntimeError(f"download failed: {exc}") from exc
    if digest:
        got = "sha256:" + hashlib.sha256(data).hexdigest()
        if got != digest:
            raise RuntimeError("download does not match the published SHA-256 digest; nothing was installed")
        say("sha256 matches the published digest")
    if asset.endswith(".tgz"):
        import io
        import tarfile
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
                m = next((x for x in tf.getmembers() if x.isfile() and x.name.split("/")[-1] == "cloudflared"), None)
                data = tf.extractfile(m).read() if m else b""
        except (tarfile.TarError, OSError) as exc:
            raise RuntimeError(f"could not unpack the download: {exc}") from exc
    if not _looks_executable(data[:4], system):
        raise RuntimeError("the download is not an executable for this platform; nothing was installed")
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / (_exe_name(system) + ".part")
    tmp.write_bytes(data)
    try:
        if not system.lower().startswith("win"):
            tmp.chmod(0o755)
        if system.lower() == platform.system().lower() and not cloudflared_version(str(tmp)):
            raise RuntimeError("the downloaded file does not run (--version failed); nothing was installed")
        os.replace(tmp, dest)
    except OSError as exc:
        raise RuntimeError(f"could not put cloudflared in {folder}: {exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)
    return str(dest)


def parse_tunnel_url(line: str) -> str | None:
    m = TRY_RE.search(line)
    return m.group(0) if m else None


def _write_status(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


def main(status_file: str, argv_extra: list[str] | None = None) -> int:
    """The jam tunnel process. Reads {"code","secret","settings"} from stdin, runs the relay and cloudflared, writes progress
    to the status file ({"state": "starting"|"up"|"failed"|"ended", "url", "port", "pid"}), and ends everything when the jam
    ends, the host has been gone for the grace period, or the room has been idle for 30 minutes."""
    status = Path(status_file)
    try:
        spec = json.loads(sys.stdin.read() or "{}")
        relay = LocalRelay(str(spec["code"]), str(spec["secret"]), spec.get("settings"), preapproved=spec.get("preapproved"))
    except (ValueError, KeyError, OSError) as exc:
        _write_status(status, {"state": "failed", "error": f"cannot start the relay ({exc.__class__.__name__})"})
        return 1
    relay.start()
    try:      # SIGTERM (ytm jam end, or the host stopping us) must still stop cloudflared, so turn it into a normal end
        import signal
        signal.signal(signal.SIGTERM, lambda *_: relay.ended.set())
    except (ValueError, OSError):
        pass
    base = {"port": relay.port, "pid": os.getpid()}
    _write_status(status, dict(base, state="starting"))
    exe = find_cloudflared()
    if not exe:
        _write_status(status, dict(base, state="failed", error=install_hint()))
        relay.stop()
        return 1
    # An empty config of our own: a quick tunnel is ignored (answers 404) when a config.yml with ingress rules sits in the user's
    # ~/.cloudflared, and this must never read or touch anybody's real tunnel configuration.
    empty_cfg = status.with_name(f"jam-tunnel-{os.getpid()}.yml")
    empty_cfg.write_text("# intentionally empty: quick tunnel only\n")
    proc = subprocess.Popen([exe, "--config", str(empty_cfg), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{relay.port}"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
                            **({"creationflags": 0x08000000} if os.name == "nt" else {}))
    found: list[str] = []

    def reader() -> None:
        for line in proc.stderr or []:
            url = parse_tunnel_url(line)
            if url and not found:
                found.append(url)
    threading.Thread(target=reader, daemon=True).start()
    started = time.time()
    announced = False
    code = 0
    try:
        while not relay.ended.is_set():
            if proc.poll() is not None:
                _write_status(status, dict(base, state="failed" if not announced else "ended", error="the tunnel stopped"))
                code = 1
                break
            if found and not announced:
                announced = True
                _write_status(status, dict(base, state="up", url=found[0]))
            if not announced and time.time() - started > 45:
                _write_status(status, dict(base, state="failed", error="the tunnel did not come up within 45 seconds"))
                code = 1
                break
            time.sleep(0.3)
    finally:
        relay.stop()
        empty_cfg.unlink(missing_ok=True)
        try:
            proc.terminate()
            proc.wait(5)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            cur = json.loads(status.read_text())
        except (OSError, ValueError):
            cur = {}
        if cur.get("state") != "failed":
            _write_status(status, dict(base, state="ended"))
    return code
