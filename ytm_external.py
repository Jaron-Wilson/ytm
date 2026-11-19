#!/usr/bin/env python3
"""ytm-external: tell the ytm sync service what plays OUTSIDE ytm on this machine.

Browser tabs (YouTube Music on the web, anything else) and apps (Spotify, VLC...) are read through flowlink's
mediactl helpers (MPRIS on Linux, SMTC on Windows; flowlink/plugins/mediactl.py, imported from the flowlink
install, no second reader here) and published to the sync service as extra sessions of this device. Stdlib only.

    python3 ytm_external.py            run the publisher (a systemd user unit on Linux, a logon task on Windows)
    python3 ytm_external.py --once     print what it would publish, once, and exit (nothing is sent)
    python3 ytm_external.py --watch [seconds] [--titles]
                                       Linux: print a compact line for every player state/position/title change
                                       seen (default 60 s, no titles unless --titles); for checking what a KDE
                                       Connect phone really reports

On Linux run it with the ytm venv python (it has dbus_next): ONE persistent D-Bus connection, signal driven, no
subprocesses. Without dbus_next it falls back to flowlink's mediactl (spawns dbus-send/gdbus per player per poll).

Cheap by design: one read every 5 s while something plays (20 s when idle on Linux), a publish only when something changed (state, track, a seek) and a heartbeat
every 15 s. Linux gives title, artist, state, position, duration and, when the player says so (Firefox, KDE
plasma-browser-integration; NOT Chrome's own MPRIS), the page URL; Windows gives the same minus the URL.
A video id and playlist id are taken from music.youtube.com / youtube.com URLs when there is one.

It also long-polls the queue "<device>.ext" for two commands: `pause` (via the local flowlink mediactl route,
fanout off, else the same helper directly) and `open` (open music.youtube.com/watch?v=<id>&t=<s> in the default
browser; run it in the desktop session, it is never started over ssh).
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlparse

def _auth_dir() -> Path:
    if os.environ.get("YTM_AUTH_DIR"):
        return Path(os.environ["YTM_AUTH_DIR"])
    if os.name == "nt":   # %APPDATA%\ytm, unless a sync.json already lives in the older %USERPROFILE%\.config\ytm
        new, old = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "ytm", Path.home() / ".config/ytm"
        return old if (old / "sync.json").is_file() and not (new / "sync.json").is_file() else new
    return Path.home() / ".config/ytm"


AUTH_DIR = _auth_dir()
SYNC_FILE = AUTH_DIR / "sync.json"
POLL = 5.0
HEARTBEAT = 15.0
WINDOWS = os.name == "nt"
PLATFORM = "windows" if WINDOWS else "linux"
BROWSERS = (("chrome", "Chrome"), ("chromium", "Chromium"), ("firefox", "Firefox"), ("msedge", "Edge"), ("edge", "Edge"),
            ("brave", "Brave"), ("opera", "Opera"), ("vivaldi", "Vivaldi"), ("zen", "Zen"))
FLOWLINK_PORT = 24811


def log(msg: str) -> None:
    line = "ytm-external: " + msg
    if WINDOWS:   # pythonw has no console: keep a small log file instead
        try:
            f = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ytm" / "external.log"
            if f.exists() and f.stat().st_size > 100_000:
                f.write_text("")
            with f.open("a") as fh:
                fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
        except OSError:
            pass
    else:
        print(line, flush=True)


def load_mediactl():
    """flowlink's mediactl module, from the flowlink install (it needs only the stdlib at import time)."""
    home = Path.home()
    cands = [os.environ.get("YTM_MEDIACTL", ""),
             home / ".local/share/flowlink/app/flowlink/plugins/mediactl.py",
             home / "flowlink-tab/app/flowlink/plugins/mediactl.py",
             Path(os.environ.get("LOCALAPPDATA", "")) / "flowlink/app/flowlink/plugins/mediactl.py"]
    for c in cands:
        if c and Path(c).is_file():
            spec = importlib.util.spec_from_file_location("ytm_flowlink_mediactl", c)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, "sessions_here"):
                return mod
    raise SystemExit("ytm-external: flowlink's mediactl (with sessions support) not found; set YTM_MEDIACTL=<path>")


def sync_cfg() -> dict | None:
    try:
        c = json.loads(SYNC_FILE.read_text())
    except (OSError, ValueError):
        return None
    if not (isinstance(c, dict) and c.get("url") and c.get("token")):
        return None
    c["device"] = str(c.get("device") or socket.gethostname().split(".")[0])
    return c


def req(cfg: dict, method: str, path: str, body: dict | None = None, timeout: float = 5) -> dict:
    r = urllib.request.Request(cfg["url"].rstrip("/") + path, method=method,
                               data=None if body is None else json.dumps(body).encode(),
                               headers={"Authorization": "Bearer " + cfg["token"], "Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


def yt_ids(url: str) -> tuple[str, str]:
    """(video id, playlist id) from a music.youtube.com / youtube.com / youtu.be link, else ("", "")."""
    try:
        u = urlparse(url)
    except ValueError:
        return "", ""
    host = (u.hostname or "").lower()
    q = parse_qs(u.query)
    vid = ""
    if host == "youtu.be":
        vid = u.path.strip("/")[:11]
    elif host in ("music.youtube.com", "youtube.com", "www.youtube.com", "m.youtube.com"):
        vid = (q.get("v") or [""])[0]
        if not vid and u.path.startswith(("/shorts/", "/embed/", "/live/")):
            vid = u.path.split("/")[2][:11] if u.path.count("/") >= 2 else ""
    else:
        return "", ""
    ok = lambda t, n: bool(t) and all(ch.isalnum() or ch in "-_" for ch in t) and n[0] <= len(t) <= n[1]  # noqa: E731
    pl = (q.get("list") or [""])[0]
    return (vid if ok(vid, (11, 11)) else ""), (pl if ok(pl, (2, 64)) else "")


def classify(s: dict) -> tuple[str, str]:
    """("browser", "Chrome") or ("app", "Spotify") from the MPRIS identity / SMTC app id."""
    app = str(s.get("app") or "")
    low = (app + " " + str(s.get("id") or "")).lower()
    for key, name in BROWSERS:
        if key in low:
            return "browser", name
    name = app.removesuffix(".exe") or str(s.get("player") or "?")
    return "app", name[:1].upper() + name[1:] if name.islower() else name


def remote_via(s: dict) -> str:
    """How a phone reaches this machine's media sessions, from the MPRIS bus name (never from a device name):
    KDE Connect ("kdeconnect.mpris_<id>") or a Bluetooth proxy (bluez / mpris-proxy), else ""."""
    low = (str(s.get("id") or "") + " " + str(s.get("player") or "")).lower()
    if "kdeconnect" in low:
        return "kdeconnect"
    if "bluez" in low or "mpris-proxy" in low or "mprisproxy" in low:
        return "bluetooth"
    return ""


def is_mpv(ident: str) -> bool:
    """True only for mpv's own session id ("mpv", "mpv.exe"), not for any app id that merely contains the letters."""
    return "mpv" in re.split(r"[^a-z0-9]+", ident.lower())


def normalize(raw: list[dict]) -> list[dict]:
    """Our sessions out of mediactl's: drop ytm itself, nameless ones; one entry per title+artist
    (Chrome and plasma-browser-integration both report the same tab; keep the one with a URL)."""
    out: dict[tuple, dict] = {}
    for r in raw:
        title = str(r.get("title") or "").strip()
        ident = (str(r.get("id") or "") + " " + str(r.get("app") or "")).lower()
        if not title or ident.startswith("ytm") or " ytm" in ident or str(r.get("id") or "") == "ytm" or str(r.get("id") or "").startswith("ytm."):
            continue
        if WINDOWS and is_mpv(ident):    # ytm's own player, seen through Windows media controls
            continue
        kind, app = classify(r)
        state = {"playing": "playing", "paused": "paused"}.get(str(r.get("status") or "").lower(), "stopped")
        if state == "stopped":
            continue
        url = str(r.get("url") or "")
        vid, pl = yt_ids(url)
        s = {"key": str(r.get("id") or r.get("app") or title)[:80], "kind": kind, "app": app, "title": title,
             "artist": str(r.get("artist") or "").strip(), "state": state, "position": r.get("position"),
             "duration": r.get("duration"), "url": url if vid else "", "vid": vid, "list": pl}
        via = remote_via(r) if not WINDOWS else ""
        if via:
            s.update(remote="phone", via=via, player=str(r.get("player") or r.get("id") or ""))
        k = (kind, title.lower(), s["artist"].lower())
        old = out.get(k)
        if old is None or (not old["vid"] and vid) or (old["state"] != "playing" and state == "playing"):
            out[k] = s
    return list(out.values())


def change_key(sessions: list[dict]) -> tuple:
    return tuple(sorted((s["key"], s["state"], s["title"], s["artist"], s["vid"], s["list"]) for s in sessions))


# ---------------------------------------------------------------------------------------------------------------
# Linux reader: ONE persistent D-Bus connection (pure-Python dbus_next, its asyncio loop in a thread).
#
# Why: flowlink's linux_sessions() starts dbus-send plus two gdbus processes per player every 5 s; with a few
# players that cost ~40 % of a core on the laptop. Here the state of each player is read once (GetAll + Identity)
# and kept current from PropertiesChanged / Seeked signals; only Position is polled, in-process, every PLAY_POLL s
# while something plays and every IDLE_POLL s when nothing does.
#
# KDE Connect phone players ("kdeconnect.mpris_<id>") are known to report a stale PlaybackStatus (Paused, position
# 0) while the phone plays. So for those the status is INFERRED (KdeTracker) from several hints, and KDE Connect's
# own interface org.kde.kdeconnect.device.mprisremote is read as well (isPlaying, position, title...) and asked
# for a fresh player list (requestPlayerList) at most every KDE_REFRESH s.
# VERIFIED: the idle-phone case (all sources agree: paused, position 0) and the plumbing (signals, polling) with a
# fake player on a private test bus. NOT VERIFIED: a phone that really plays; run `ytm_external.py --watch`
# while pressing play on the phone to see what KDE Connect actually reports.
# ---------------------------------------------------------------------------------------------------------------
MPRIS = "org.mpris.MediaPlayer2."
PLAY_POLL = 5.0       # position poll interval while something plays
IDLE_POLL = 20.0      # back-off interval when nothing plays (signals still arrive instantly)
KDE_REFRESH = 15.0    # at most one requestPlayerList per this many seconds while a phone is connected
KDE_TITLE_WINDOW = 30.0   # a title change this recent means "playing" even if the status flag says Paused
KDE_POS_HOLD = 12.0   # how long a seen position advance keeps the inferred "playing"


def poll_interval(any_playing: bool) -> float:
    """Short interval only while something plays, long back-off otherwise."""
    return PLAY_POLL if any_playing else IDLE_POLL


def refresh_due(last: float, now: float) -> bool:
    return now - last >= KDE_REFRESH


def short_name(name: str) -> str:
    return ("kdeconnect:" + name.split("_")[-1][:4]) if "kdeconnect" in name.lower() else name[:40]


class KdeTracker:
    """Infers the real state of a KDE Connect phone player. Pure logic (no D-Bus), so it is unit-tested.
    Playing when ANY of: PlaybackStatus is Playing; mprisremote isPlaying; the position advanced between two
    reads; the title changed within KDE_TITLE_WINDOW seconds. An idle phone (paused, position 0, nothing
    changing) stays paused."""

    def __init__(self) -> None:
        self.pos: float | None = None
        self.pos_t = 0.0
        self.adv_t = -1e9       # last time a position advance was seen
        self.title: str | None = None
        self.title_t = -1e9     # last time the title changed (not counting the first sighting)

    def update(self, status: str, remote_playing: bool, pos: float | None, title: str, now: float) -> str:
        if self.title is not None and title != self.title:
            self.title_t = now
        self.title = title
        if pos is not None:
            if self.pos is not None and now > self.pos_t and pos - self.pos > 0.5:
                self.adv_t = now
            self.pos, self.pos_t = pos, now
        playing = (status == "Playing" or remote_playing or now - self.adv_t <= KDE_POS_HOLD
                   or now - self.title_t <= KDE_TITLE_WINDOW)
        return "Playing" if playing else (status or "Stopped")


def _plain(v):
    """dbus_next Variants (nested) to plain Python."""
    v = getattr(v, "value", v)
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v


def session_from(name: str, st: dict, now: float) -> dict:
    """The dict shape normalize() consumes (same keys as flowlink's linux_sessions)."""
    md = st.get("md") or {}
    art = md.get("xesam:artist")
    artist = ", ".join(str(a) for a in art) if isinstance(art, list) else str(art or "")
    length = md.get("mpris:length")
    pos = st.get("pos")
    status = st.get("eff") or st.get("status") or ""
    if pos is not None and status == "Playing":
        pos += max(0.0, now - st.get("pos_at", now))
    dur = round(int(length) / 1e6, 2) if isinstance(length, (int, float)) and length else None
    if pos is not None and dur and pos > dur:
        pos = dur
    return {"id": name, "player": name, "app": st.get("ident") or "", "status": status, "title": str(md.get("xesam:title") or ""),
            "artist": artist, "album": str(md.get("xesam:album") or ""), "url": str(md.get("xesam:url") or ""),
            "position": round(pos, 2) if pos is not None and pos >= 0 else None, "duration": dur, "position_at": round(now, 3)}


class MprisReader:
    def __init__(self, on_event=None) -> None:
        self.lock = threading.Lock()
        self.players: dict[str, dict] = {}      # bus name (without the MPRIS prefix) -> state
        self.owners: dict[str, str] = {}        # unique bus name -> player name
        self.changed = threading.Event()
        self.on_event = on_event                # optional callable(str) for --watch, called from the loop thread
        self.ready = threading.Event()
        self.error = ""
        self.loop = None
        self.bus = None

    # ---- public (any thread)
    def start(self) -> bool:
        threading.Thread(target=self._run, daemon=True, name="mpris").start()
        self.ready.wait(10)
        return not self.error and self.ready.is_set()

    def snapshot(self) -> list[dict]:
        now = time.time()
        with self.lock:
            return [session_from(n, st, now) for n, st in self.players.items() if st.get("status") is not None]

    def any_playing(self) -> bool:
        with self.lock:
            return any((st.get("eff") or st.get("status")) == "Playing" for st in self.players.values())

    def debug_rows(self) -> list[dict]:
        with self.lock:
            return [{"name": n, "status": st.get("status"), "eff": st.get("eff"), "pos": st.get("pos"),
                     "remote": st.get("remote_playing"), "title": str((st.get("md") or {}).get("xesam:title", ""))}
                    for n, st in self.players.items()]

    # ---- loop thread
    def _run(self) -> None:
        import asyncio
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main())
        except Exception as exc:  # noqa: BLE001
            self.error = exc.__class__.__name__
            self.ready.set()
            log(f"dbus reader stopped: {exc.__class__.__name__}")

    async def _call(self, dest, path, iface, member, sig="", body=None, timeout=3.0):
        import asyncio
        from dbus_next import Message, MessageType
        msg = Message(destination=dest, path=path, interface=iface, member=member, signature=sig, body=body or [])
        reply = await asyncio.wait_for(self.bus.call(msg), timeout)
        return None if reply is None or reply.message_type == MessageType.ERROR else reply.body

    async def _main(self) -> None:
        import asyncio
        from dbus_next import BusType
        from dbus_next.aio import MessageBus
        if "DBUS_SESSION_BUS_ADDRESS" not in os.environ and os.path.exists(f"/run/user/{os.getuid()}/bus"):
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{os.getuid()}/bus"
        self.bus = await MessageBus(bus_type=BusType.SESSION).connect()
        self.bus.add_message_handler(self._on_message)
        dbus = ("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus")
        for rule in ("type='signal',sender='org.freedesktop.DBus',interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0namespace='org.mpris.MediaPlayer2'",
                     "type='signal',path='/org/mpris/MediaPlayer2',interface='org.freedesktop.DBus.Properties',member='PropertiesChanged'",
                     "type='signal',path='/org/mpris/MediaPlayer2',interface='org.mpris.MediaPlayer2.Player',member='Seeked'",
                     "type='signal',sender='org.kde.kdeconnect',interface='org.kde.kdeconnect.device.mprisremote'"):
            await self._call(*dbus, "AddMatch", "s", [rule])
        names = await self._call(*dbus, "ListNames") or [[]]
        for n in names[0]:
            if n.startswith(MPRIS):
                await self._add(n[len(MPRIS):])
        self.ready.set()
        last_full = time.time()
        while True:
            await asyncio.sleep(poll_interval(self.any_playing()))
            full = time.time() - last_full > 60
            for n in list(self.players):
                try:
                    await self._refresh(n, full or "kdeconnect" in n.lower())
                except Exception as exc:  # noqa: BLE001 - one broken player must not stop the others
                    self._emit(f"poll {short_name(n)} failed: {exc.__class__.__name__}")
            if full:
                last_full = time.time()
            self.changed.set()

    def _emit(self, text: str) -> None:
        if self.on_event:
            try:
                self.on_event(text)
            except Exception:  # noqa: BLE001
                pass

    async def _add(self, name: str) -> None:
        owner = await self._call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetNameOwner", "s", [MPRIS + name])
        if not owner:
            return
        ident = await self._call(MPRIS + name, "/org/mpris/MediaPlayer2", "org.freedesktop.DBus.Properties", "Get", "ss", [MPRIS[:-1], "Identity"])
        with self.lock:
            self.owners[owner[0]] = name
            self.players[name] = {"ident": str(_plain(ident[0])) if ident else "", "status": None, "md": {}, "pos": None, "pos_at": 0.0,
                                  "kde": KdeTracker() if "kdeconnect" in name.lower() else None, "remote_playing": False, "last_req": 0.0}
        await self._refresh(name, True)
        self._emit(f"player appeared: {short_name(name)}")
        self.changed.set()

    async def _refresh(self, name: str, full: bool) -> None:
        now = time.time()
        st = self.players.get(name)
        if st is None:
            return
        base = (MPRIS + name, "/org/mpris/MediaPlayer2", "org.freedesktop.DBus.Properties")
        props = None
        if full:
            body = await self._call(*base, "GetAll", "s", [MPRIS + "Player"])
            props = _plain(body[0]) if body else None
        pos = await self._call(*base, "Get", "ss", [MPRIS + "Player", "Position"])
        remote_pos, remote_playing, remote_title = None, False, None
        if st["kde"] is not None:
            remote = await self._kde_remote(name, st, now)
            if remote:
                remote_playing = bool(remote.get("isPlaying"))
                remote_title = remote.get("title")
                if remote.get("position"):
                    remote_pos = float(remote["position"]) / 1000.0     # mprisremote reports milliseconds
        with self.lock:
            if name not in self.players:
                return
            if props is not None:
                st["status"] = str(props.get("PlaybackStatus") or "")
                st["md"] = props.get("Metadata") or {}
            if pos:
                p = _plain(pos[0])
                if isinstance(p, (int, float)):
                    st["pos"], st["pos_at"] = p / 1e6, now
            if remote_pos is not None and (st["pos"] is None or remote_pos > st["pos"]):
                st["pos"], st["pos_at"] = remote_pos, now
            st["remote_playing"] = remote_playing
            self._effective(name, st, now, remote_title)

    def _effective(self, name: str, st: dict, now: float, remote_title=None) -> None:
        """Caller holds the lock. For KDE Connect players the status is inferred, see KdeTracker."""
        old = st.get("eff")
        if st["kde"] is not None:
            title = str((st.get("md") or {}).get("xesam:title") or remote_title or "")
            st["eff"] = st["kde"].update(st.get("status") or "", st["remote_playing"], st.get("pos"), title, now)
        else:
            st["eff"] = st.get("status")
        if st["eff"] != old:
            self._emit(f"{short_name(name)} state {old} -> {st['eff']} (raw {st.get('status')}, remote {st['remote_playing']})")

    async def _kde_remote(self, name: str, st: dict, now: float) -> dict | None:
        path = f"/modules/kdeconnect/devices/{name.split('_')[-1]}/mprisremote"
        iface = "org.kde.kdeconnect.device.mprisremote"
        if refresh_due(st["last_req"], now):
            st["last_req"] = now
            await self._call("org.kde.kdeconnect", path, iface, "requestPlayerList")
        body = await self._call("org.kde.kdeconnect", path, "org.freedesktop.DBus.Properties", "GetAll", "s", [iface])
        return _plain(body[0]) if body else None

    def _on_message(self, msg) -> None:
        import asyncio
        from dbus_next import MessageType
        if msg.message_type != MessageType.SIGNAL:
            return
        if msg.member == "NameOwnerChanged" and msg.body and str(msg.body[0]).startswith(MPRIS):
            name, old, new = str(msg.body[0])[len(MPRIS):], msg.body[1], msg.body[2]
            with self.lock:
                if old:
                    self.owners.pop(old, None)
                if not new:
                    self.players.pop(name, None)
            if new:
                asyncio.ensure_future(self._add(name))
            else:
                self._emit(f"player gone: {short_name(name)}")
                self.changed.set()
            return
        if msg.interface == "org.kde.kdeconnect.device.mprisremote":
            for n in list(self.players):
                if "kdeconnect" in n.lower():
                    asyncio.ensure_future(self._refresh(n, False))
            self._emit("kdeconnect mprisremote signal: " + str(msg.member))
            return
        name = self.owners.get(msg.sender or "")
        if name is None or name not in self.players:
            return
        now = time.time()
        with self.lock:
            st = self.players[name]
            if msg.member == "Seeked" and msg.body:
                st["pos"], st["pos_at"] = int(msg.body[0]) / 1e6, now
                self._emit(f"{short_name(name)} seeked to {st['pos']:.1f}s")
            elif msg.member == "PropertiesChanged" and msg.body and msg.body[0] == MPRIS + "Player":
                ch = _plain(msg.body[1])
                if "PlaybackStatus" in ch:
                    st["status"] = str(ch["PlaybackStatus"])
                if "Metadata" in ch:
                    st["md"] = ch["Metadata"] or {}
                self._emit(f"{short_name(name)} properties changed: {', '.join(sorted(ch))}")
            else:
                return
            self._effective(name, st, now)
        asyncio.ensure_future(self._refresh(name, False))   # a fresh Position after any change
        self.changed.set()


def watch(seconds: float, titles: bool) -> int:
    """--watch: print one compact line per observed change (state, position, title change) for `seconds`."""
    t0 = time.time()

    def out(text: str) -> None:
        print(f"[+{time.time() - t0:5.1f}s] {text}", flush=True)

    rd = MprisReader(on_event=out)
    if not rd.start():
        print("watch needs the pure-Python dbus_next library (use the ytm venv python): " + (rd.error or "no bus"))
        return 1
    out(f"watching {len(rd.debug_rows())} player(s); press play, pause or skip on the phone now")
    last: dict[str, tuple] = {}
    while time.time() - t0 < seconds:
        for r in rd.debug_rows():
            tid = r["title"] if titles else format(hash(r["title"]) % 10000, "04d")
            key = (r["status"], r["eff"], r["remote"], tid, None if r["pos"] is None else int(r["pos"] // 5))
            if last.get(r["name"]) != key:
                last[r["name"]] = key
                pos = "-" if r["pos"] is None else f"{r['pos']:.1f}"
                tx = f" title={tid!r}" if titles else f" title_id={tid}"
                out(f"{short_name(r['name'])} raw={r['status']} inferred={r['eff']} remote_isPlaying={r['remote']} pos={pos}{tx}")
        time.sleep(0.5)
    return 0


class Publisher:
    def __init__(self, mc) -> None:
        self.mc = mc
        self.latest: list[dict] | None = None
        self.stamp = 0.0
        self.cond = threading.Condition()
        self.force = threading.Event()
        self.down = False
        self.last_pos: dict[str, tuple[float, float]] = {}
        self.reader: MprisReader | None = None   # Linux: the persistent D-Bus reader, None = old flowlink path
        self.seen_counts: tuple | None = None

    # ---- reading
    def put(self, raw: list[dict]) -> None:
        with self.cond:
            self.latest, self.stamp = normalize(raw), time.time()
            self.cond.notify_all()
        counts = (len(raw), len(self.latest))   # one log line per change: makes "why is nothing published" answerable
        if counts != self.seen_counts:
            self.seen_counts = counts
            log(f"reader sees {counts[0]} media session(s), {counts[1]} published")

    def read_loop(self) -> None:
        while True:
            if WINDOWS:
                try:
                    for raw in self.mc.windows_session_stream(POLL):
                        self.put(raw)
                except Exception as exc:  # noqa: BLE001
                    log(f"windows reader: {exc.__class__.__name__}")
                time.sleep(10)
                continue
            if self.reader is not None:   # signals set `changed`; otherwise wake at the poll interval
                self.put(self.reader.snapshot())
                self.reader.changed.wait(poll_interval(self.reader.any_playing()))
                self.reader.changed.clear()
                self.force.clear()
                time.sleep(0.5)    # coalesce bursts of signals
                continue
            try:
                self.put(self.mc.linux_sessions())
            except Exception as exc:  # noqa: BLE001 - a dbus hiccup must not kill the service
                log(f"read failed: {exc.__class__.__name__}")
            self.force.wait(POLL)

    # ---- publishing
    def seeked(self, sessions: list[dict], now: float) -> bool:
        moved = False
        seen = {}
        for s in sessions:
            pos = s.get("position")
            if pos is None:
                continue
            seen[s["key"]] = (pos, now)
            prev = self.last_pos.get(s["key"])
            if prev:
                expect = prev[0] + ((now - prev[1]) if s["state"] == "playing" else 0)
                if abs(pos - expect) > 3:
                    moved = True
        self.last_pos = seen
        return moved

    def publish_loop(self, cfg_fn) -> None:
        key = None
        last_pub = 0.0
        done = 0.0
        beat = HEARTBEAT
        while True:
            with self.cond:
                self.cond.wait_for(lambda: self.stamp > done, 2)
                sessions, stamp = self.latest, self.stamp
            cfg = cfg_fn()
            now = time.time()
            if cfg is None or sessions is None:
                continue
            fresh = stamp > done
            if not fresh and (now - last_pub < beat or now - stamp > 60):   # idle back-off reads are slower than the heartbeat
                continue
            done = stamp
            k = change_key(sessions)
            moved = self.seeked(sessions, now) if fresh else False
            beat = POLL - 0.5 if any(s['state'] == 'playing' for s in sessions) else HEARTBEAT   # the yield rule wants a moving position
            if not (k != key or moved or now - last_pub >= beat):
                continue
            try:
                req(cfg, "PUT", "/v1/external/" + cfg["device"], {"sessions": sessions})
                key, last_pub = k, now
                self.down = False
            except (urllib.error.URLError, OSError, ValueError) as exc:
                if not self.down:
                    log(f"sync service unreachable ({exc.__class__.__name__}); will keep trying")
                self.down = True

    # ---- commands
    def command_loop(self, cfg_fn) -> None:
        while True:
            cfg = cfg_fn()
            if cfg is None:
                time.sleep(10)
                continue
            try:
                r = req(cfg, "GET", f"/v1/cmd/{cfg['device']}.ext?wait=20", None, 30)
            except (urllib.error.URLError, OSError, ValueError):
                time.sleep(5)
                continue
            for c in r.get("cmds") or []:
                try:
                    self.run(c)
                except Exception as exc:  # noqa: BLE001
                    log(f"command {c.get('action')} failed: {exc.__class__.__name__}")
            if r.get("cmds"):
                self.force.set()
                if self.reader is not None:
                    self.reader.changed.set()

    def run(self, c: dict) -> None:
        if c.get("action") == "pause":
            log("pause: " + ", ".join(self.pause() or ["nothing was playing"]))
        elif c.get("action") == "pause_player":
            log("pause_player: " + (self.pause_player(str(c.get("player") or "")) or "no such phone player"))
        elif c.get("action") == "open" and c.get("vid"):
            self.open_url(watch_url(c))

    def pause(self) -> list[str]:
        """Pause what plays here through flowlink's mediactl (loopback route, no fanout)."""
        if not WINDOWS:   # pause every playing MPRIS player except ytm itself (flowlink's route would pause ytm too)
            out = []
            for p in self.mc.linux_players():
                if p["status"] == "Playing" and not p["bus"].endswith(".ytm"):
                    self.mc._dbus(f"--dest={p['bus']}", "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player.Pause")
                    out.append(p["name"])
            return out
        tok = next((p for p in (Path.home() / ".config/flowlink/local-token", Path.home() / "flowlink-tab/config/local-token",
                                Path(os.environ.get("APPDATA", "")) / "flowlink/local-token") if p.is_file()), None)
        if tok:
            try:
                r = urllib.request.Request(f"http://127.0.0.1:{FLOWLINK_PORT}/v1/mediactl/pause", data=b'{"fanout": false}', method="POST",
                                           headers={"Authorization": "Bearer " + tok.read_text().strip(), "Content-Type": "application/json"})
                with urllib.request.urlopen(r, timeout=20) as resp:
                    return list(json.loads(resp.read().decode()).get("paused") or [])
            except (urllib.error.URLError, OSError, ValueError):
                log("flowlink is not answering; pausing through its helper directly")
        return self.mc.pause_here(PLATFORM)

    def pause_player(self, player: str) -> str:
        """MPRIS Pause on ONE proxied phone player (never the host's own players)."""
        if WINDOWS or not player or not remote_via({"player": player}):
            return ""
        bus = "org.mpris.MediaPlayer2." + player
        if bus not in self.mc.mpris_players():
            return ""
        self.mc._dbus(f"--dest={bus}", "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player.Pause")
        return player

    def open_url(self, url: str) -> None:
        if WINDOWS:
            os.startfile(url)  # type: ignore[attr-defined]  # noqa: S606
        else:
            subprocess.Popen(["xdg-open", url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log("opened a track in the default browser")


def watch_url(c: dict) -> str:
    url = f"https://music.youtube.com/watch?v={c['vid']}"
    if c.get("position"):
        url += f"&t={int(max(0, float(c['position'])))}s"
    if c.get("list"):
        url += "&list=" + c["list"]
    return url


def main(argv: list[str]) -> int:
    if WINDOWS:   # stay out of the way of games and renders: below-normal priority (the PowerShell child inherits it)
        try:
            import ctypes
            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
        except Exception:  # noqa: BLE001
            pass
    if "--watch" in argv:
        i = argv.index("--watch")
        try:
            secs = float(argv[i + 1])
        except (IndexError, ValueError):
            secs = 60.0
        if WINDOWS:
            print("--watch reads MPRIS (Linux/KDE Connect) only")
            return 1
        return watch(secs, "--titles" in argv)
    mc = load_mediactl()
    reader = None
    if not WINDOWS:
        try:
            import dbus_next  # noqa: F401
            reader = MprisReader()
            if not reader.start():
                log(f"dbus_next reader unavailable ({reader.error or 'no session bus'}); using flowlink's mediactl")
                reader = None
        except ImportError:
            log("dbus_next not importable (run with the ytm venv python); using flowlink's mediactl, which is much more CPU-hungry")
    if "--once" in argv:
        raw = reader.snapshot() if reader else mc.sessions_here(PLATFORM)
        print(json.dumps({"raw": raw, "published": normalize(raw)}, indent=1))
        return 0
    pub = Publisher(mc)
    pub.reader = reader
    warned = [False]

    def cfg_fn():
        c = sync_cfg()
        if c is None and not warned[0]:
            log(f"no sync config ({SYNC_FILE}); waiting for it")
            warned[0] = True
        return c

    for fn in (pub.read_loop, lambda: pub.command_loop(cfg_fn)):
        threading.Thread(target=fn, daemon=True).start()
    pub.publish_loop(cfg_fn)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
