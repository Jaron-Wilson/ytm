#!/usr/bin/env python3
"""ytm-external: tell the ytm sync service what plays OUTSIDE ytm on this machine.

Browser tabs (YouTube Music on the web, anything else) and apps (Spotify, VLC...) are read through flowlink's
mediactl helpers (MPRIS on Linux, SMTC on Windows; flowlink/plugins/mediactl.py, imported from the flowlink
install, no second reader here) and published to the sync service as extra sessions of this device. Stdlib only.

    python3 ytm_external.py            run the publisher (a systemd user unit on Linux, a logon task on Windows)
    python3 ytm_external.py --once     print what it would publish, once, and exit (nothing is sent)

Cheap by design: one read every 5 s, a publish only when something changed (state, track, a seek) and a heartbeat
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


def normalize(raw: list[dict]) -> list[dict]:
    """Our sessions out of mediactl's: drop ytm itself, nameless ones; one entry per title+artist
    (Chrome and plasma-browser-integration both report the same tab; keep the one with a URL)."""
    out: dict[tuple, dict] = {}
    for r in raw:
        title = str(r.get("title") or "").strip()
        ident = (str(r.get("id") or "") + " " + str(r.get("app") or "")).lower()
        if not title or ident.startswith("ytm") or " ytm" in ident or str(r.get("id") or "") == "ytm" or str(r.get("id") or "").startswith("ytm."):
            continue
        if WINDOWS and "mpv" in ident:    # ytm's own player, seen through Windows media controls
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


class Publisher:
    def __init__(self, mc) -> None:
        self.mc = mc
        self.latest: list[dict] | None = None
        self.stamp = 0.0
        self.cond = threading.Condition()
        self.force = threading.Event()
        self.down = False
        self.last_pos: dict[str, tuple[float, float]] = {}

    # ---- reading
    def put(self, raw: list[dict]) -> None:
        with self.cond:
            self.latest, self.stamp = normalize(raw), time.time()
            self.cond.notify_all()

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
            if cfg is None or sessions is None or stamp <= done:
                continue
            done = stamp
            now = time.time()
            k = change_key(sessions)
            moved = self.seeked(sessions, now)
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
    mc = load_mediactl()
    if "--once" in argv:
        raw = mc.sessions_here(PLATFORM)
        print(json.dumps({"raw": raw, "published": normalize(raw)}, indent=1))
        return 0
    pub = Publisher(mc)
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
