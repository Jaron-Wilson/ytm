#!/usr/bin/env python3
"""ytm: a terminal YouTube Music player (ytmusicapi search + mpv/yt-dlp streaming + MPRIS).

    ytm play <query|url|videoId> [-n N]   search YouTube Music, stream the top hit (N hits as a queue)
    ytm queue <query|url|videoId>         append to the queue (starts playing if idle)
    ytm search <query> [-n N]             list results, no playback
    ytm pause | resume | toggle           transport
    ytm resume --all                      resume what pause --all paused, on every machine
    ytm pause --all                       pause whatever is playing on EVERY machine (via flowlink mediactl)
    ytm next | prev | stop                stop quits the player
    ytm login [--oauth] [--file headers.txt]   one-time setup for YOUR library (see README)
    ytm lib | playlists | liked [--shuffle] | play-playlist "<name or id>" [--shuffle]   (need ytm login)
        with the Google sign-in (ytm login --oauth) these use the official YouTube Data API v3;
        the full `ytm lib` view (songs, albums, artists) needs the browser-headers login (ytm login)
    ytm seek <+-seconds> | vol <0-150|+N|-N> | status [--json|--local] | list
        status also prints one `also playing:` line per other session that plays now (--local skips that lookup)
    ytm devices                           every machine that has played with ytm, what it plays, how long ago, plus
                                          music playing OUTSIDE ytm (browser tabs, apps) where ytm_external.py runs
    ytm take [device]                     resume that device's session here (default: the one playing most recently, ytm or
                                          browser/app; it pauses there). A browser session is matched by video id when its
                                          URL is known, else by a title + artist search
    ytm send <device> [--browser]         push what plays here to another machine, this one pauses; --browser opens the
                                          track at this time in that machine's default browser instead
        (take and send need the sync service, see README "Resume on another device")
    ytm autoplay [on|off]                 when the queue runs out, keep going with related tracks (YouTube Music radio, on by
                                          default); play / play-playlist / liked take --no-autoplay to stop at the end
    ytm skip | back | np | q              aliases: next, previous track (restarts the track after 3 s), status, list
    ytm yield [on|off]                    when another of your sessions starts playing (browser tab, other ytm device, your
                                          phone), pause this player; on by default (needs the sync service)
    ytm ask "<request>" [--n 25] [--queue] [--dry] [--json] [--like-me] [--save "Name" [--yes]]
                                          an AI-made playlist (needs an "ai" endpoint in config.json, off until set; see README)
    ytm mix [<query | number | current>] [--artist <name>]   start a mix from a seed track, refilled from its YouTube Music radio
    ytm history [--since 7d] [--json] | on | off | clear --yes | import <Takeout watch-history.json>
    ytm recap <aug-nov | 2026 | last 30d | this month> [--top 40] [--dry] [--save "Name"]   a recap of your own plays, or --youtube
    ytm scrobble [on|off]                 report terminal plays to your YouTube Music history (off by default; needs ytm login)
    ytm view [--mono]  (alias viz)        full-terminal live screen: ASCII album art, progress, queue, level bars; keys:
                                          space n p + - left right t q

The player is a small background process (`ytm _daemon`): it owns an mpv with an IPC socket
and exports org.mpris.MediaPlayer2.ytm on the session bus, so playerctl, KDE media keys and the
flowlink Alt+Q ring (MPRIS) control it too.  Search/play need no login; library commands need `ytm login`.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import platform
import re
import threading
import shutil
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import ytm_jam
import ytm_lyrics
import ytm_relay
import ytm_qr
import ytm_tunnel

VERSION = "0.2.0"
WIN = os.name == "nt"
if WIN:   # config in %APPDATA%\ytm, data and logs in %LOCALAPPDATA%\ytm
    _LOCAL = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    HOME = Path(os.environ.get("YTM_HOME", _LOCAL / "ytm"))
    RUN = HOME / "run"
    PIPE = r"\\.\pipe\ytm-mpv"
    SOCK = RUN / "mpv.pipe"      # never created; the mpv named pipe is PIPE (a marker path for the code shared with Linux)
else:
    HOME = Path(os.environ.get("YTM_HOME", Path.home() / ".local/share/ytm"))
    RUN = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/ytm-{os.getuid()}") / "ytm"
    SOCK = RUN / "mpv.sock"
PIDF = RUN / "daemon.pid"
STATE = RUN / "state.json"   # now-playing info the daemon keeps for `ytm status`
LOG = RUN / "daemon.log"
MPVLOG = RUN / "mpv.log"       # mpv's own messages (yt-dlp errors), emptied at each daemon start
META = RUN / "meta.json"     # titles + playlist id of what was loaded (for the sync snapshot)


# ---------------------------------------------------------------- tools

def mpv_cmd() -> list[str]:
    if WIN:
        local = HOME / "mpv" / "mpv.exe"
        return [str(local) if local.is_file() else (shutil.which("mpv") or "mpv")]
    exe = shutil.which("mpv") or str(HOME / "root/usr/bin/mpv")
    return [exe]


def mpv_has_option(name: str) -> bool:
    try:
        r = subprocess.run(mpv_cmd() + ["--list-options"], capture_output=True, text=True, timeout=10, env=tool_env(),
                           creationflags=0x08000000 if WIN else 0)
        return f"--{name}" in r.stdout
    except (OSError, subprocess.SubprocessError):
        return False


def tool_env() -> dict[str, str]:
    env = dict(os.environ)
    if WIN:
        env["PATH"] = os.pathsep.join([str(HOME / "venv/Scripts"), str(Path(sys.executable).parent), env.get("PATH", "")])
        return env
    lib = HOME / "root/usr/lib/x86_64-linux-gnu"
    if lib.is_dir():  # user-local mpv libs (no root install)
        env["LD_LIBRARY_PATH"] = f"{lib}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
    bindirs = [str(HOME / "venv/bin"), str(Path(sys.executable).parent)]
    env["PATH"] = ":".join(bindirs + [env.get("PATH", "")])
    if "DBUS_SESSION_BUS_ADDRESS" not in env:
        bus = Path(f"/run/user/{os.getuid()}/bus")
        if bus.exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    return env


def ytdlp_path() -> str:
    return shutil.which("yt-dlp", path=tool_env()["PATH"]) or "yt-dlp"


# ---------------------------------------------------------------- auth (your library)

def _merge_dicts(base: dict, over: dict) -> dict:
    """base with over laid on top (nested dicts merge, anything else in over wins)."""
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge_dicts(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def migrate_legacy(new: Path, old: Path) -> list[str]:
    """Windows used to keep settings in %USERPROFILE%\\.config\\ytm. Merge config.json into the one place (%APPDATA%\\ytm; the
    values already there win, the old file is kept as config.json.migrated) and copy every other file that is missing there.
    Idempotent. Returns what it did, one short phrase each, and prints one notice on stderr when it did anything."""
    done: list[str] = []
    try:
        if not old.is_dir() or new.resolve() == old.resolve():
            return done
        new.mkdir(parents=True, exist_ok=True)
        for f in sorted(old.iterdir()):
            if not f.is_file() or f.suffix in (".tmp", ".migrated") or f.name.endswith(".migrated"):
                continue
            dst = new / f.name
            if f.name == "config.json":
                try:
                    theirs = json.loads(f.read_text())
                    mine = json.loads(dst.read_text()) if dst.is_file() else {}
                except ValueError:
                    continue
                if isinstance(theirs, dict) and isinstance(mine, dict):
                    dst.write_text(json.dumps(_merge_dicts(theirs, mine), indent=2))
                    f.replace(f.with_name("config.json.migrated"))
                    done.append("merged config.json" if mine else "moved config.json")
            elif not dst.exists():
                shutil.copy2(f, dst)
                done.append("copied " + f.name)
    except OSError:
        return done
    if done:
        print(f"ytm: settings now live in {new} only ({', '.join(done)} from {old}; the old config.json is kept as config.json.migrated)", file=sys.stderr)
    return done


def _auth_dir() -> Path:
    if os.environ.get("YTM_AUTH_DIR"):
        return Path(os.environ["YTM_AUTH_DIR"])
    if WIN:   # one place: %APPDATA%\ytm; older installs used %USERPROFILE%\.config\ytm and are merged in once
        new, old = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "ytm", Path.home() / ".config/ytm"
        migrate_legacy(new, old)
        return new
    return Path.home() / ".config/ytm"


AUTH_DIR = _auth_dir()
CONFIG_FILE = Path(os.path.expanduser(os.environ["YTM_CONFIG"])) if os.environ.get("YTM_CONFIG") else AUTH_DIR / "config.json"
BROWSER_FILE = AUTH_DIR / "browser.json"       # from `ytm login` (request headers)
OAUTH_FILE = AUTH_DIR / "oauth.json"           # from `ytm login --oauth` (refreshing token)
OAUTH_CLIENT = AUTH_DIR / "oauth-client.json"  # his Google Cloud client id + secret
NEED_LOGIN = "ytm: this needs your YouTube Music account. Run: ytm login --oauth (Google sign-in) or ytm login (browser headers); see README"


def _private_dir() -> None:
    AUTH_DIR.mkdir(parents=True, exist_ok=True)
    if not WIN:   # chmod has no meaning on Windows: the profile folder is already private to the user
        os.chmod(AUTH_DIR, 0o700)


def _lock(path: Path) -> None:
    if path.exists() and not WIN:
        os.chmod(path, 0o600)


RELOGIN = "Run: ytm login --oauth again"


class YtmError(Exception):
    """An account/API problem with a message fit to show as one line (never contains secrets)."""


def browser_yt():
    """A YTMusic client on the browser-headers login, or None. Never prints secrets."""
    if not BROWSER_FILE.is_file():
        return None
    from ytmusicapi import YTMusic
    try:
        return YTMusic(str(BROWSER_FILE))
    except Exception as exc:  # noqa: BLE001
        raise YtmError(f"the saved browser login could not be loaded ({exc.__class__.__name__}). Run: ytm login") from None


def has_oauth() -> bool:
    return OAUTH_FILE.exists() or OAUTH_CLIENT.exists()


# YouTube Music's internal API answers "HTTP 400: Request contains an invalid argument" to every
# request made with a Google OAuth token (ytmusicapi 1.12.4, the newest, search included). The same
# token is fully valid for the official YouTube Data API v3, so the Google sign-in is served from there.

class DataApi:
    """Minimal YouTube Data API v3 client on the token saved by `ytm login --oauth` (stdlib only)."""

    BASE = "https://www.googleapis.com/youtube/v3/"
    TOKEN_URL = "https://oauth2.googleapis.com/token"

    def __init__(self) -> None:
        try:
            self.tok = json.loads(OAUTH_FILE.read_text())
            self.client = json.loads(OAUTH_CLIENT.read_text())
            if not (isinstance(self.tok, dict) and isinstance(self.client, dict)):
                raise ValueError("not a JSON object")
            self.tok["refresh_token"], self.client["client_id"], self.client["client_secret"]
        except Exception as exc:  # noqa: BLE001 - missing, unreadable or damaged file: same advice
            raise YtmError(f"could not read the saved Google sign-in in {AUTH_DIR} "
                           f"({exc.__class__.__name__}). {RELOGIN}") from None

    @staticmethod
    def _call(req) -> tuple[int, dict]:
        import urllib.error
        import urllib.request
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode() or "{}")
            except Exception:  # noqa: BLE001
                body = {}
            return e.code, body if isinstance(body, dict) else {}
        except (OSError, ValueError) as exc:  # URLError, timeouts, DNS, bad JSON
            why = getattr(exc, "reason", None) or exc
            raise YtmError(f"could not reach Google ({why}). Check the network and try again") from None

    def _refresh(self) -> None:
        import urllib.parse
        import urllib.request
        data = urllib.parse.urlencode({"client_id": self.client["client_id"], "client_secret": self.client["client_secret"],
                                       "refresh_token": self.tok["refresh_token"], "grant_type": "refresh_token"}).encode()
        code, j = self._call(urllib.request.Request(self.TOKEN_URL, data=data))
        if code != 200 or not j.get("access_token"):
            err = j.get("error") if isinstance(j.get("error"), str) else f"HTTP {code}"
            if err == "invalid_client":
                raise YtmError("Google rejected the saved client ID or secret. Run: ytm login --oauth --setup")
            raise YtmError(f"the saved Google sign-in was revoked or has expired ({err}). {RELOGIN}")
        self.tok.update({k: j[k] for k in ("access_token", "expires_in", "scope", "token_type") if k in j})
        self.tok["expires_at"] = int(time.time()) + int(j.get("expires_in") or 3600)
        try:  # keep the fresh access token for the next command (same format ytmusicapi wrote)
            tmp = OAUTH_FILE.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(self.tok, f)
            tmp.replace(OAUTH_FILE)
        except OSError:
            pass  # read-only config: refresh again next time

    def get(self, path: str, **q) -> dict:
        return self.call("GET", path, q)

    def post(self, path: str, body: dict, **q) -> dict:
        return self.call("POST", path, q, body)

    def call(self, method: str, path: str, q: dict, body: dict | None = None) -> dict:
        import urllib.parse
        import urllib.request
        for attempt in (0, 1):
            if attempt or not self.tok.get("access_token") or int(self.tok.get("expires_at") or 0) - 60 < time.time():
                self._refresh()
            hdr = {"Authorization": "Bearer " + self.tok["access_token"], "Accept": "application/json"}
            if body is not None:
                hdr["Content-Type"] = "application/json"
            code, j = self._call(urllib.request.Request(
                self.BASE + path + "?" + urllib.parse.urlencode(q), method=method, headers=hdr,
                data=None if body is None else json.dumps(body).encode()))
            if code == 200:
                return j
            if code != 401 or attempt:
                break
        err = j.get("error") if isinstance(j.get("error"), dict) else {}
        reason = next((e.get("reason") for e in err.get("errors") or [] if isinstance(e, dict) and e.get("reason")), "")
        msg = " ".join(str(err.get("message") or "").split())[:160]
        if code == 401:
            raise YtmError(f"Google did not accept the saved sign-in (HTTP 401). {RELOGIN}")
        if reason in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded"):
            raise YtmError("the YouTube Data API quota of your Google Cloud project is used up for now. Try again later (daily quota resets at midnight Pacific)")
        if reason in ("accessNotConfigured", "SERVICE_DISABLED") or "has not been used in project" in msg:
            raise YtmError("YouTube Data API v3 is not enabled in your Google Cloud project. Enable it at "
                           "https://console.cloud.google.com/apis/library/youtube.googleapis.com and retry")
        if reason in ("insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"):
            raise YtmError(f"the saved sign-in does not have the YouTube permission. {RELOGIN}")
        if code == 404:
            raise YtmError("YouTube could not find that playlist (deleted, or private to another account). List yours with: ytm playlists")
        raise YtmError(f"YouTube Data API {path} failed (HTTP {code} {reason}: {msg}). Try again; if it keeps failing: {RELOGIN.lower()}")

    def pages(self, path: str, limit: int | None = None, **q):
        """Yield items across all result pages (1 quota unit per page of 50)."""
        n = 0
        for _ in range(400):  # hard stop: 20000 items
            j = self.get(path, maxResults=50, **q)
            for it in j.get("items") or []:
                yield it
                n += 1
                if limit and n >= limit:
                    return
            if not j.get("nextPageToken"):
                return
            q["pageToken"] = j["nextPageToken"]

    def playlists(self) -> list[dict]:
        return [{"playlistId": p["id"], "title": (p.get("snippet") or {}).get("title") or "?",
                 "count": (p.get("contentDetails") or {}).get("itemCount")}
                for p in self.pages("playlists", part="snippet,contentDetails", mine="true")]

    def tracks(self, playlist_id: str, limit: int | None = None) -> list[dict]:
        out = []
        for it in self.pages("playlistItems", limit=limit, part="snippet", playlistId=playlist_id):
            sn = it.get("snippet") or {}
            vid = (sn.get("resourceId") or {}).get("videoId")
            owner = sn.get("videoOwnerChannelTitle")
            if not vid or not owner:  # deleted and private videos have no owner
                continue
            song, art = clean_track(sn.get("title") or "?", owner)
            out.append({"id": vid, "url": watch_url(vid), "title": song, "artist": art, "duration": "",
                        "orig_title": sn.get("title") or "", "orig_artist": owner})
        return out

    def create_playlist(self, title: str, video_ids: list[str]) -> tuple[str, int]:
        """A new PRIVATE playlist with these videos: playlists.insert (50 quota units) + playlistItems.insert per track (50 each)."""
        pl = self.post("playlists", {"snippet": {"title": title, "description": "Made with ytm"}, "status": {"privacyStatus": "private"}},
                       part="snippet,status")
        pid, added = pl.get("id") or "", 0
        if not pid:
            raise YtmError("YouTube did not return the new playlist id")
        for vid in video_ids:
            try:
                self.post("playlistItems", {"snippet": {"playlistId": pid, "resourceId": {"kind": "youtube#video", "videoId": vid}}}, part="snippet")
            except YtmError as exc:
                raise YtmError(f"the playlist {pid} was created but only {added} of {len(video_ids)} tracks were added: {exc}") from None
            added += 1
        return pid, added

    def count(self, playlist_id: str) -> int:
        j = self.get("playlistItems", part="id", playlistId=playlist_id, maxResults=1)
        return int((j.get("pageInfo") or {}).get("totalResults") or 0)

    def liked(self) -> list[dict]:
        """Liked music: YouTube Music's "Liked Music" list (LM); if that is empty, liked videos in the Music category."""
        try:
            items = self.tracks("LM", limit=5000)
        except YtmError as exc:
            if "could not find that playlist" not in str(exc):
                raise
            items = []
        if items:
            return items
        for n, v in enumerate(self.pages("videos", part="snippet", myRating="like")):
            sn = v.get("snippet") or {}
            if sn.get("categoryId") == "10" and v.get("id"):
                song, art = clean_track(sn.get("title") or "?", sn.get("channelTitle") or "")
                items.append({"id": v["id"], "url": watch_url(v["id"]), "title": song, "artist": art, "duration": "",
                              "orig_title": sn.get("title") or "", "orig_artist": sn.get("channelTitle") or ""})
            if len(items) >= 200 or n >= 999:
                break
        return items


def account():
    """("data", DataApi) for the Google sign-in, ("browser", YTMusic) for browser headers. OAuth first when both exist."""
    if has_oauth():
        if OAUTH_FILE.exists() and OAUTH_CLIENT.exists():
            return "data", DataApi()
        if not BROWSER_FILE.is_file():
            raise YtmError(f"the Google sign-in in {AUTH_DIR} is incomplete. {RELOGIN}")
    yt = browser_yt()
    if yt is None:
        raise SystemExit(NEED_LOGIN)
    return "browser", yt


def browser_call(fn, *a, **kw):
    """Run a ytmusicapi call on the browser login; failures become one clear line."""
    try:
        return fn(*a, **kw)
    except Exception as exc:  # noqa: BLE001
        first = (str(exc).splitlines() or [""])[0][:120]
        raise YtmError(f"YouTube Music rejected the browser login ({exc.__class__.__name__}: {first}). "
                       "Headers expire after a while; run: ytm login") from None


def cmd_login(rest: list[str]) -> int:
    _private_dir()
    if "--oauth" in rest:
        # A saved client means no questions: straight to the sign-in link.
        saved = {}
        if OAUTH_CLIENT.exists():
            try:
                saved = json.loads(OAUTH_CLIENT.read_text())
            except Exception:  # noqa: BLE001 - a broken file is the same as none
                saved = {}
        if "--client-file" in rest:
            # The JSON Google offers to download for the client: {"installed": {"client_id": ..., "client_secret": ...}}
            try:
                src = Path(rest[rest.index("--client-file") + 1]).expanduser()
                data = json.loads(src.read_text())
            except IndexError:
                raise SystemExit("ytm: give the path, e.g. ytm login --oauth --client-file ~/Downloads/client_secret_XXXX.json")
            except Exception as exc:  # noqa: BLE001 - say what was wrong with the file
                raise SystemExit(f"ytm: could not read that client file: {exc}")
            inner = next((data[k] for k in ("installed", "web") if isinstance(data.get(k), dict)), data)
            if not (inner.get("client_id") and inner.get("client_secret")):
                raise SystemExit("ytm: that file has no client_id and client_secret in it; download the OAuth client JSON from the Credentials page")
            saved = {"client_id": inner["client_id"], "client_secret": inner["client_secret"]}
            OAUTH_CLIENT.write_text(json.dumps(saved))
            _lock(OAUTH_CLIENT)
            print(f"Saved the sign-in client to {OAUTH_CLIENT} (private).")
        cid = os.environ.get("YTM_CLIENT_ID") or saved.get("client_id")
        sec = os.environ.get("YTM_CLIENT_SECRET") or saved.get("client_secret")
        if not (cid and sec):
            if "--setup" not in rest:
                raise SystemExit(
                    "ytm: no Google sign-in client is saved on this machine yet.\n"
                    "One-time setup (about 5 minutes, free):\n"
                    "  1. https://console.cloud.google.com/apis/library/youtube.googleapis.com  -> Enable\n"
                    "  2. https://console.cloud.google.com/apis/credentials  -> Create credentials -> OAuth client ID\n"
                    "     -> type: TVs and Limited Input devices\n"
                    "  3. ytm login --oauth --client-file <downloaded .json>\n"
                    "     (or: ytm login --oauth --setup, and paste the client ID and secret)\n"
                    "After that, ytm login --oauth only shows a link and a code."
                )
            import getpass
            cid = input("Google OAuth client ID (TVs and Limited Input devices): ").strip()
            sec = getpass.getpass("Client secret (hidden): ").strip()
            OAUTH_CLIENT.write_text(json.dumps({"client_id": cid, "client_secret": sec}))
            _lock(OAUTH_CLIENT)
        from ytmusicapi import setup_oauth
        try:
            setup_oauth(cid, sec, str(OAUTH_FILE), open_browser=False)  # prints the URL + code, waits for consent
        except Exception as exc:  # noqa: BLE001 - wrong client, consent not given, network
            first = (str(exc).splitlines() or [""])[0][:160]
            raise SystemExit(f"ytm: the Google sign-in did not complete ({exc.__class__.__name__}: {first}). Check the client ID and "
                             "secret (ytm login --oauth --setup), approve the code in the browser, then run ytm login --oauth again")
        OAUTH_CLIENT.write_text(json.dumps({"client_id": cid, "client_secret": sec}))
        _lock(OAUTH_CLIENT)
        _lock(OAUTH_FILE)
        print(f"Saved {OAUTH_FILE} (private).")
        try:
            n = len(DataApi().playlists())
            print(f"Signed in: {n} playlists found. Try: ytm playlists")
        except YtmError as exc:
            raise SystemExit(f"ytm: signed in, but the check failed: {exc}")
        return 0
    from ytmusicapi import setup
    if "--file" in rest:
        try:
            raw = Path(rest[rest.index("--file") + 1]).expanduser().read_text()
        except IndexError:
            raise SystemExit("ytm: give the path, e.g. ytm login --file headers.txt")
        except OSError as exc:
            raise SystemExit(f"ytm: could not read that headers file: {exc.strerror or exc}")
    else:
        print("Paste the request headers copied from a POST request to music.youtube.com (README, step 4).")
        print("When done press Enter, then Ctrl-D (Ctrl-Z then Enter on Windows):")
        raw = sys.stdin.read()
    try:
        setup(str(BROWSER_FILE), raw)
    except Exception as exc:  # noqa: BLE001 - ytmusicapi explains what is missing
        BROWSER_FILE.unlink(missing_ok=True)
        raise SystemExit(f"ytm: could not use those headers: {exc}")
    _lock(BROWSER_FILE)
    try:
        browser_yt().get_library_playlists(limit=1)
    except Exception as exc:  # noqa: BLE001 - tell him, keep the file out of the way
        BROWSER_FILE.unlink(missing_ok=True)
        raise SystemExit(f"ytm: those headers did not log in ({exc.__class__.__name__}); copy a fresh POST request and retry")
    print(f"Logged in. Saved {BROWSER_FILE} (private). Try: ytm playlists")
    return 0


def _dur(t: dict) -> str:
    return t.get("duration") or ""


_DECOR = re.compile(r"\s*[\(\[\{][^\)\]\}]*\b(official|lyrics?|audio|video|visuali[sz]er|animated|hd|4k|mv|m/v|music video)\b[^\)\]\}]*[\)\]\}]", re.I)
_TAIL = re.compile(r"\s*[|\-]?\s*\b(hd|4k|official (hd |music )?video|official audio|official lyric video|lyric video|lyrics?)\s*$", re.I)


def clean_artist(name: str) -> str:
    n = (name or "").strip()
    n = re.sub(r"\s*-\s*Topic$", "", n)
    if n.upper().endswith("VEVO") and len(n) > 4:
        n = n[:-4].strip()
    return n


def _norm_name(s: str) -> str:
    s = clean_artist(s).casefold()
    s = re.sub(r"\b(official|vevo|topic)\b", " ", s)
    return " ".join(re.sub(r"[^\w ]+", " ", s).split())


def _names_match(x: str, artists: str) -> bool:
    """X is one of the artists (comma or & separated), ignoring VEVO, Topic, Official, case and punctuation."""
    xn = _norm_name(x)
    if not xn:
        return False
    for part in re.split(r",|&| and | feat\.? ", artists or ""):
        pn = _norm_name(part)
        if pn and (xn == pn or (len(pn) >= 3 and len(xn) >= 3 and (xn in pn or pn in xn))):
            return True
    return False


def clean_track(title: str, channel: str) -> tuple[str, str]:
    """(song, artist) for a video title and its artist or channel: drops decorations such as "(Official Video)", and when the title is
    "X - Y": X naming the artist gives (Y, artist); Y naming the artist gives (X, artist); when neither matches the title is left
    alone rather than guessed at. VEVO and "- Topic" are dropped from the artist. Real parentheses like (feat. X) or (Live) are kept."""
    t = " ".join(str(title or "").split())
    for _ in range(3):
        nt = _DECOR.sub("", t)
        nt = _TAIL.sub("", nt).strip(" -|")
        if nt == t or not nt:
            break
        t = nt
    artist = clean_artist(channel)
    if " - " in t and artist:
        x, y = t.split(" - ", 1)
        x, y = x.strip(), y.strip()
        if x and y and _names_match(x, artist):
            t = y
        elif x and y and _names_match(y, artist):
            t = x
    return t or str(title), artist


def tidy(title: str, artist: str) -> tuple[str, str]:
    """The cleaner for every path that makes queue items (search, playlists, liked, radio, mix, ask, links, take)."""
    return clean_track(title or "?", artist or "")


def track_items(tracks: list[dict]) -> list[dict]:
    out = []
    for t in tracks:
        if t.get("videoId"):
            artists = ", ".join(a["name"] for a in t.get("artists") or [] if a.get("name"))
            ttl, artists = tidy(t.get("title", "?"), artists)
            out.append({"id": t["videoId"], "url": watch_url(t["videoId"]), "title": ttl,
                        "artist": artists, "duration": _dur(t)})
    return out


def find_playlist(pls: list[dict], name: str) -> dict:
    if "list=" in name:  # a playlist URL
        name = name.split("list=", 1)[1].split("&", 1)[0]
    for p in pls:
        if name == p["playlistId"]:
            return p
    low = name.lower()
    for p in pls:
        if p["title"].lower() == low:
            return p
    for p in pls:
        if low in p["title"].lower():
            return p
    if " " not in name and len(name) >= 13 and name.startswith(("PL", "OLAK5uy_", "RDCLAK", "UU", "FL", "VL")):
        return {"playlistId": name.removeprefix("VL"), "title": name}  # an id that is not one of his own playlists
    raise SystemExit(f"ytm: no playlist matching {name!r} (list them with: ytm playlists)")


def play_items(items: list[dict], shuffle: bool = False, plist: str = "", autoplay: bool = True, quiet: bool = False,
               src: str = "playlist") -> None:
    if not items:
        raise SystemExit("ytm: nothing to play")
    if shuffle:
        import random
        random.shuffle(items)
    ensure_daemon()
    load(items, "replace", plist, shuffle, autoplay=autoplay, src=src)
    ipc(["set_property", "pause", False])
    if not quiet:
        print(f"Playing {len(items)} tracks, first: {fmt(items[0])}")


def playlist_rows(pls: list[dict]) -> list[dict]:
    """Numbered playlist rows; names that repeat are marked (n of m) but never hidden."""
    from collections import Counter
    total = Counter(p["title"].lower() for p in pls)
    seen: Counter = Counter()
    rows = []
    for i, p in enumerate(pls):
        k = p["title"].lower()
        seen[k] += 1
        rows.append({"n": i + 1, "id": p["playlistId"], "title": p["title"], "count": p.get("count"), "nth": seen[k], "of": total[k]})
    return rows


def cached_playlists(max_age: float = 300.0) -> list[dict] | None:
    """His playlists as rows, from the cache when fresh (no API call per play); None when signed out or on failure."""
    d = load_json(LAST_PLAYLISTS)
    if isinstance(d, dict) and time.time() - float(d.get("t") or 0) < max_age and isinstance(d.get("rows"), list):
        return d["rows"]
    try:
        kind, acct = account()
        pls = acct.playlists() if kind == "data" else browser_call(acct.get_library_playlists, limit=None)
    except (YtmError, SystemExit):
        return None
    rows = playlist_rows(pls)
    save_json(LAST_PLAYLISTS, {"t": time.time(), "rows": rows})
    return rows


LIKED_WORDS = ("liked", "likes", "likedsongs", "liked songs", "favorites", "favourites")


def signed_in() -> bool:
    return BROWSER_FILE.is_file() or (OAUTH_FILE.exists() and OAUTH_CLIENT.exists())


def account_target(q: str, only: str | None) -> tuple[str, dict | None] | None:
    """("liked", None) or ("playlist", row) when what was typed means his liked music or one of his own playlists."""
    if not signed_in() or only == "song":
        return None
    low = q.strip().lower()
    if only != "playlist" and low in LIKED_WORDS:
        return "liked", None
    rows = cached_playlists()
    if rows:
        hit = [r for r in rows if r["title"].lower() == low]
        if hit:
            return "playlist", hit[0]
    if only == "playlist":
        raise SystemExit(f"ytm: no playlist of yours is called {q!r} (list them: ytm playlists)")
    return None


def cmd_library(argv: list[str]) -> int:
    cmd, rest = argv[0], argv[1:]
    shuffle = "--shuffle" in rest
    autoplay = False if "--no-autoplay" in rest else True
    rest = [a for a in rest if a not in ("--shuffle", "--no-autoplay")]
    o, rest = out_opts(rest)
    if cmd in ("play-playlist", "playlist") and rest == ["-"]:
        rest = [(sys.stdin.readline().split("\t")[0] or "").strip()]
    if cmd in ("play-playlist", "playlist") and not rest:
        raise SystemExit('usage: ytm play-playlist "<name or id>" [--shuffle]')
    kind, acct = account()
    if cmd in ("lib", "library"):
        yt = acct if kind == "browser" else browser_yt()  # the full view only exists on the browser login
        if yt is not None:
            try:
                songs = browser_call(yt.get_library_songs, limit=25)
                print(f"Songs (latest {len(songs)}):")
                for i, h in enumerate(track_items(songs)):
                    print("  " + fmt(h, i))
                for label, fn in (("Albums", yt.get_library_albums), ("Artists", yt.get_library_artists)):
                    rows = browser_call(fn, limit=10)
                    print(f"{label} (first {len(rows)}): " + "; ".join(r.get("title") or r.get("artist", "?") for r in rows))
                print(f"Playlists: {len(browser_call(yt.get_library_playlists, limit=None))} (ytm playlists)")
                return 0
            except YtmError as exc:
                if kind == "browser":
                    raise
                print(f"ytm: {exc}", file=sys.stderr)
                acct = DataApi() if not isinstance(acct, DataApi) else acct
        print(f"Playlists: {len(acct.playlists())}  (ytm playlists, ytm play-playlist \"<name>\")")
        print(f"Liked music: {acct.count('LM')}  (ytm liked)")
        print("Songs, albums and artists are not available with the Google sign-in: YouTube Music only gives the full\n"
              "library view to the browser-headers login. For that, run: ytm login   (README, Browser headers)")
    elif cmd == "playlists":
        pls = acct.playlists() if kind == "data" else browser_call(acct.get_library_playlists, limit=None)
        rows = playlist_rows(pls)
        save_json(LAST_PLAYLISTS, {"t": time.time(), "rows": rows})
        if "--dupes" in rest:
            rows = [r for r in rows if r["of"] > 1]
            if not rows:
                print("No playlist name appears more than once.", file=sys.stderr)
        if o["any"] or not sys.stdout.isatty():
            emit_rows(rows, o, ("id", "title", "count"), str)
            return 0
        for r in rows:
            n = r.get("count")
            mark = f" ({r['nth']} of {r['of']})" if r["of"] > 1 else ""
            print(f"{r['n']:>3}. {r['title']}{mark}  [{n} tracks]  ({r['id']})" if n not in (None, "") else f"{r['n']:>3}. {r['title']}{mark}  ({r['id']})")
        if not pls:
            print("No playlists on this account.")
    elif cmd in ("play-playlist", "playlist"):
        if kind == "data":
            pl = find_playlist(acct.playlists(), " ".join(rest))
            items = acct.tracks(pl["playlistId"])
        else:
            pl = find_playlist(browser_call(acct.get_library_playlists, limit=None), " ".join(rest))
            items = track_items(browser_call(acct.get_playlist, pl["playlistId"], limit=None).get("tracks", []))
        if o["any"]:
            emit_rows(items, o, ("id", "title", "artist", "duration"), str)
            return 0
        print(f"Playlist: {pl['title']}")
        play_items(items, shuffle, pl["playlistId"], autoplay)
    elif cmd == "liked":
        if kind == "data":
            items = acct.liked()
        else:
            items = track_items(browser_call(acct.get_liked_songs, limit=200).get("tracks", []))
        if o["any"]:
            emit_rows(items, o, ("id", "title", "artist", "duration"), str)
            return 0
        play_items(items, shuffle, "LM", autoplay)
    return 0


def account_cmd(fn, argv: list[str]) -> int:
    """Run an account command; any failure is one clear line on stderr and a non-zero exit, never a traceback."""
    try:
        return fn(argv)
    except YtmError as exc:
        print(f"ytm: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        print("ytm: cancelled", file=sys.stderr)
        return 130
    except BrokenPipeError:  # e.g. `ytm playlists | head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except Exception as exc:  # noqa: BLE001 - last resort, still one line
        first = (str(exc).splitlines() or [""])[0][:160]
        print(f"ytm: {argv[0] if argv else 'login'} failed ({exc.__class__.__name__}: {first}). "
              "Try again; if it keeps failing run ytm login again", file=sys.stderr)
    return 1


# ---------------------------------------------------------------- search

def watch_url(video_id: str) -> str:
    return f"https://music.youtube.com/watch?v={video_id}"


def looks_like_target(q: str) -> bool:
    return q.startswith(("http://", "https://")) or (
        len(q) == 11 and q.replace("-", "").replace("_", "").isalnum() and " " not in q)


def search(q: str, n: int = 5) -> list[dict]:
    from ytmusicapi import YTMusic
    yt = YTMusic()  # public, no login
    hits = yt.search(q, filter="songs", limit=max(n, 5))
    if not hits:
        hits = yt.search(q, filter="videos", limit=max(n, 5))
    out = []
    for h in hits:
        if not h.get("videoId"):
            continue
        artists = ", ".join(a["name"] for a in h.get("artists") or [] if a.get("name"))
        ttl, artists = tidy(h.get("title", "?"), artists)
        out.append({"id": h["videoId"], "title": ttl, "artist": artists,
                    "duration": h.get("duration") or "", "album": (h.get("album") or {}).get("name", "")})
        if len(out) >= n:
            break
    return out


YT_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be")
RADIO_LIST_PREFIXES = ("RDAMVM", "RDEM", "RDAO", "RDGMEM", "RDQM", "RDMM", "RDTMAK", "RDCMUC")


def parse_time(t: str) -> float:
    """`90`, `90s`, `1m30s`, `1h2m3s` as seconds; 0 when it is not a time."""
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?", (t or "").strip().lower())
    if not m or not any(m.groups()):
        return 0.0
    h, mi, se = (int(x or 0) for x in m.groups())
    return float(h * 3600 + mi * 60 + se)


def parse_yt_url(text: str) -> dict | None:
    """What a YouTube / YouTube Music link points at: {"kind": "video"|"playlist"|"browse", "vid", "list", "browse", "t"}, or None.
    Tracking parameters (si, feature, pp, playnext, drli, ...) are ignored."""
    from urllib.parse import parse_qs, urlparse
    t = (text or "").strip()
    if not t.startswith(("http://", "https://")):
        return None
    try:
        u = urlparse(t)
    except ValueError:
        return None
    host = (u.hostname or "").lower()
    if host not in YT_HOSTS:
        return None
    q = parse_qs(u.query)
    ok = lambda v, lo, hi: bool(v) and re.fullmatch(r"[A-Za-z0-9_-]+", v) is not None and lo <= len(v) <= hi  # noqa: E731
    vid = (q.get("v") or [""])[0]
    path = u.path.strip("/")
    if host.endswith("youtu.be"):
        vid = path.split("/")[0]
    elif path.split("/")[0] in ("shorts", "embed", "live", "v") and path.count("/") >= 1:
        vid = path.split("/")[1]
    pl = (q.get("list") or [""])[0]
    start = parse_time((q.get("t") or q.get("start") or [""])[0])
    if not start and u.fragment.startswith("t="):
        start = parse_time(u.fragment[2:])
    browse = path.split("/")[1] if path.startswith("browse/") and path.count("/") >= 1 else ""
    vid, pl = (vid if ok(vid, 11, 11) else ""), (pl if ok(pl, 2, 80) else "")
    if browse and ok(browse, 4, 80):
        return {"kind": "browse", "vid": "", "list": "", "browse": browse, "t": 0.0}
    if vid:
        return {"kind": "video", "vid": vid, "list": pl, "browse": "", "t": start}
    if pl:
        return {"kind": "playlist", "vid": "", "list": pl, "browse": "", "t": 0.0}
    return None


def cut_url_hint(arg: str) -> bool:
    """True when a link looks like it was cut by the shell at & or ? (a YouTube address with nothing to play in it)."""
    a = (arg or "").strip()
    if not a.startswith(("http://", "https://")):
        return False
    try:
        from urllib.parse import urlparse
        host = (urlparse(a).hostname or "").lower()
    except ValueError:
        return False
    return host in YT_HOSTS and (a.endswith(("?", "&", "=")) or parse_yt_url(a) is None)


TIP_CUT = "tip: in cmd, put links in quotes, or copy the link and run: ytm clip"


def video_info(vid: str) -> dict:
    """Real title and artist of one video id (one public call); the id itself when that fails."""
    try:
        from ytmusicapi import YTMusic
        d = YTMusic().get_song(vid).get("videoDetails") or {}
        song, art = clean_track(d.get("title") or "", d.get("author") or "")
        if song:
            dur = int(float(d.get("lengthSeconds") or 0))
            return {"id": vid, "url": watch_url(vid), "title": song, "artist": art, "duration": mmss(dur) if dur else ""}
    except Exception:  # noqa: BLE001 - offline, removed video: the caller still plays the id
        pass
    return {"id": vid, "url": watch_url(vid), "title": vid, "artist": "", "duration": ""}


def playlist_from_url(u: dict) -> tuple[str, list[dict], str]:
    """(title, tracks, playlist id) for a playlist, radio, album or video-in-playlist link; no login for public ones, the Data API
    for his own private ones when signed in."""
    from ytmusicapi import YTMusic
    yt = YTMusic()
    if u["kind"] == "browse":
        a = yt.get_album(u["browse"])
        items = track_items(a.get("tracks") or [])
        for it in items:
            if not it["artist"]:
                it["artist"] = ", ".join(x["name"] for x in a.get("artists") or [] if x.get("name"))
        return a.get("title") or "album", items, a.get("audioPlaylistId") or ""
    pl = u["list"]
    if u["kind"] == "video":      # a video inside a playlist: that video first, then the rest of the list
        tracks = yt.get_watch_playlist(videoId=u["vid"], playlistId=pl, limit=100).get("tracks") or []
        items = radio_pick(tracks, set(), 100)
        for it in items:
            it.pop("radio", None)
        return "", items, pl
    err = None
    if not pl.startswith(RADIO_LIST_PREFIXES):
        try:
            r = yt.get_playlist(pl, limit=None)
            items = track_items(r.get("tracks") or [])
            if items:
                return r.get("title") or pl, items, pl
        except Exception as exc:  # noqa: BLE001 - private playlist, radio id, API change: try the next way
            err = exc
        if signed_in():
            try:
                kind, acct = account()
                items = acct.tracks(pl) if kind == "data" else track_items(browser_call(acct.get_playlist, pl, limit=None).get("tracks", []))
                if items:
                    return pl, items, pl
            except (YtmError, SystemExit):
                pass
    try:
        items = radio_pick(yt.get_watch_playlist(playlistId=pl, limit=100).get("tracks") or [], set(), 100)
        for it in items:
            it.pop("radio", None)
        if items:
            return "YouTube Music mix", items, pl
    except Exception as exc:  # noqa: BLE001
        err = err or exc
    raise YtmError("could not read that playlist (private, removed, or YouTube Music changed)" + (f" [{err.__class__.__name__}]" if err else ""))


def play_url(cmd: str, u: dict, autoplay: bool | None, shuffle: bool) -> int:
    """play / queue for a YouTube or YouTube Music link: the real title and artist, a whole playlist when the link is one."""
    pl_title, plid = "", ""
    if u["kind"] == "video" and not u["list"]:
        items = [video_info(u["vid"])]
    else:
        pl_title, items, plid = playlist_from_url(u)
        if u["kind"] == "video" and not items:
            items = [video_info(u["vid"])]
    if not items:
        raise YtmError("that link has nothing to play")
    start = u.get("t") or 0.0
    if shuffle and len(items) > 1:
        import random
        random.shuffle(items)
        start = 0.0
    ensure_daemon()
    idle = bool(ipc(["get_property", "idle-active"]))
    replace = cmd == "play" or idle
    load(items, "replace" if replace else "append", plid if replace else "", shuffle, start=(0, start) if start and replace else None,
         autoplay=autoplay if autoplay is not None else (True if replace else None), src="playlist" if len(items) > 1 else "search")
    if replace:
        ipc(["set_property", "pause", False])
    verb = "Playing" if replace else "Queued"
    if len(items) > 1 and u["kind"] != "video":
        print(f'{verb} playlist "{pl_title}" ({len(items)} tracks), first: {fmt(items[0])}')
    elif len(items) > 1:
        print(f"{verb}: {fmt(items[0])}   (+{len(items) - 1} more from its playlist)")
    else:
        print(f"{verb}: {fmt(items[0])}" + (f"  (from {mmss(start)})" if start else ""))
    return 0


def read_clipboard() -> str:
    """The clipboard as text: PowerShell Get-Clipboard on Windows, pbpaste on macOS, wl-paste, xclip or xsel on Linux."""
    if WIN:
        cmds = [["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "Get-Clipboard -Raw"]]
    elif sys.platform == "darwin":
        cmds = [["pbpaste"]]
    else:
        cmds = [["wl-paste", "-n"], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "-b", "-o"]]
    for c in cmds:
        if shutil.which(c[0]) is None:
            continue
        try:
            r = subprocess.run(c, capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
                               creationflags=0x08000000 if WIN else 0)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0:
            return r.stdout
    raise YtmError("cannot read the clipboard (Linux needs wl-paste, xclip or xsel)")


def write_clipboard(text: str) -> bool:
    """Copy text to the clipboard: clip.exe on Windows, pbcopy on macOS, wl-copy, xclip or xsel on Linux. False when no tool works."""
    if WIN:
        cmds = [["clip.exe"]]
    elif sys.platform == "darwin":
        cmds = [["pbcopy"]]
    else:
        cmds = [["wl-copy"], ["xclip", "-selection", "clipboard", "-i"], ["xsel", "-b", "-i"]]
    for c in cmds:
        if shutil.which(c[0]) is None:
            continue
        try:
            pr = subprocess.Popen(c, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  creationflags=0x08000000 if WIN else 0)
            pr.stdin.write(text.encode("utf-8"))
            pr.stdin.close()
        except (OSError, ValueError):
            continue
        try:
            if pr.wait(timeout=3) != 0:
                continue
        except subprocess.TimeoutExpired:
            pass                 # xclip and wl-copy stay running to serve the selection: that is a success
        return True
    if not WIN:                  # no tool: ask the terminal itself (OSC 52; Konsole, kitty, WezTerm, iTerm2, tmux with set-clipboard)
        try:
            with open("/dev/tty", "w") as tty:
                tty.write("\x1b]52;c;" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "\x07")
            return "terminal"
        except OSError:
            pass
    return False


def cmd_clip(rest: list[str]) -> int:
    queue, rest = take_flag(rest, "--queue")
    text = next((ln.strip() for ln in read_clipboard().splitlines() if ln.strip()), "")[:2000]
    if not text:
        raise YtmError("the clipboard is empty")
    print("From the clipboard: " + (text if len(text) <= 80 else text[:77] + "..."))
    return cmd_play_queue("queue" if queue else "play", [text])


def resolve(q: str, n: int) -> list[dict]:
    if looks_like_target(q):
        vid = vid_of(q)
        if vid:
            return [video_info(vid)]
        url = q if q.startswith("http") else watch_url(q)
        return [{"url": url, "title": q, "artist": "", "id": ""}]
    hits = search(q, n)
    for h in hits:
        h["url"] = watch_url(h["id"])
    return hits


# ---------------------------------------------------------------- mpv ipc (client)

def _pipe_ipc(cmd: list, timeout: float):
    """One command over mpv's Windows named pipe (a file in binary mode). A reader thread gives it a timeout."""
    import threading
    out: list = []

    def work():
        try:
            with open(PIPE, "r+b", buffering=0) as f:
                f.write((json.dumps({"command": cmd}) + "\n").encode())
                buf = b""
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        out.append(OSError("mpv closed the pipe"))
                        return
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        try:
                            msg = json.loads(line)
                        except ValueError:
                            continue
                        if "error" in msg:
                            out.append(msg)
                            return
        except OSError as exc:
            out.append(exc)

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    if not out:
        raise OSError("mpv did not answer")
    if isinstance(out[0], OSError):
        raise out[0]
    if out[0]["error"] != "success":
        raise RuntimeError(out[0]["error"])
    return out[0].get("data")


def ipc(cmd: list, timeout: float = 3.0):
    """One command to mpv over its socket. Returns the 'data' field."""
    if WIN:
        return _pipe_ipc(cmd, timeout)
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    s.connect(str(SOCK))
    s.sendall((json.dumps({"command": cmd}) + "\n").encode())
    buf = b""
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        buf += chunk
        for line in buf.split(b"\n"):
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "error" in msg:
                s.close()
                if msg["error"] != "success":
                    raise RuntimeError(msg["error"])
                return msg.get("data")
    s.close()
    return None


def _pid_alive(pid: int) -> bool:
    if not WIN:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    import ctypes   # os.kill(pid, 0) would TERMINATE the process on Windows
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
    k32.CloseHandle(h)
    return bool(ok) and code.value == 259     # STILL_ACTIVE


def daemon_alive() -> bool:
    try:
        pid = int(PIDF.read_text())
    except (OSError, ValueError):
        return False
    if not _pid_alive(pid):
        return False
    return True if WIN else SOCK.exists()


def ensure_daemon() -> None:
    if daemon_alive():
        return
    RUN.mkdir(parents=True, exist_ok=True)
    SOCK.unlink(missing_ok=True)
    log = open(LOG, "ab")
    if WIN:   # detached, no console window, own process group: survives the shell that started it
        pyw = Path(sys.executable).with_name("pythonw.exe")
        exe = str(pyw) if pyw.is_file() else sys.executable
        subprocess.Popen([exe, os.path.abspath(__file__), "_daemon"], env=tool_env(), stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, close_fds=True,
                         creationflags=0x8 | 0x200 | 0x08000000)   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    else:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "_daemon"], env=tool_env(),
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    for _ in range(100):
        if daemon_alive():
            try:
                ipc(["get_property", "idle-active"])
                return
            except OSError:
                pass
        time.sleep(0.1)
    raise SystemExit(f"ytm: player did not start (see {LOG})")


def vid_of(url: str) -> str:
    """The video id inside a watch / youtu.be url, or the id itself."""
    import re
    m = re.search(r"(?:[?&]v=|youtu\.be/)([A-Za-z0-9_-]{11})", url or "")
    if m:
        return m.group(1)
    return url if re.fullmatch(r"[A-Za-z0-9_-]{11}", url or "") else ""


def why_kind(why: str) -> tuple[str, str]:
    """("taken", device) when another device took the session, ("yielded", who) when the yield rule paused it, else ("paused", "")."""
    if why.startswith("remote: take on "):
        return "taken", why[len("remote: take on "):].strip()
    if why.startswith("yield to "):
        return "yielded", why[len("yield to "):].strip()
    return "paused", ""


PAUSE_WHY = RUN / "pause-why.json"


def mark_pause(why: str) -> None:
    """Say why a pause is about to happen, so the daemon can show it in `ytm status` (the issuer writes, the daemon reads)."""
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        PAUSE_WHY.write_text(json.dumps({"why": why, "t": time.time()}))
    except OSError:
        pass


def pause_reason() -> str:
    d = load_json(PAUSE_WHY)
    if isinstance(d, dict) and time.time() - float(d.get("t") or 0) < 4:
        return str(d.get("why") or "")
    return "unknown: not ytm, MPRIS or the sync service (audio device change?)"


def write_meta(items: list[dict], mode: str, plist: str, shuffle: bool, autoplay: bool | None = None, src: str | None = None,
               mix_seed: str | None = None) -> None:
    """Remember titles and playlist id next to the player, so the sync snapshot can name the queue.
    Also where each track came from (src: search, playlist, radio, mix, ask, device) for the play history and the viewer."""
    try:
        m = json.loads(META.read_text())
    except (OSError, ValueError):
        m = {}
    t = m.get("titles") or {}
    for it in items:
        vid = it.get("id") or vid_of(it.get("url", ""))
        if vid and it.get("title"):
            t[vid] = f"{it['title']} - {it['artist']}" if it.get("artist") else it["title"]
    m["titles"] = dict(list(t.items())[-3000:])
    info = m.get("info") if isinstance(m.get("info"), dict) else {}
    srcs = m.get("src") if isinstance(m.get("src"), dict) else {}
    for it in items:
        vid = it.get("id") or vid_of(it.get("url", ""))
        if vid and it.get("title") and it["title"] != vid:
            info[vid] = [it["title"], it.get("artist") or ""]
        if vid and (it.get("src") or src):
            srcs[vid] = it.get("src") or src
    m["info"], m["src"] = dict(list(info.items())[-3000:]), dict(list(srcs.items())[-3000:])
    bys = {} if mode == "replace" else (m.get("by") if isinstance(m.get("by"), dict) else {})
    for it in items:                # who added each song (jams): a song loaded without a name loses an older one
        vid = it.get("id") or vid_of(it.get("url", ""))
        if vid and it.get("by"):
            bys[vid] = str(it["by"])[:24]
        elif vid:
            bys.pop(vid, None)
    m["by"] = dict(list(bys.items())[-3000:])
    durs = m.get("durs") if isinstance(m.get("durs"), dict) else {}
    for it in items:
        vid = it.get("id") or vid_of(it.get("url", ""))
        if vid and it.get("duration"):
            durs[vid] = it["duration"]
    m["durs"] = dict(list(durs.items())[-3000:])
    if mode == "replace":
        m["list"], m["shuffle"] = plist, shuffle
        m["seen"], m["radio"], m["mix"] = [], [], []          # a new session: radio may repeat nothing played from here on
        m["mix_seed"] = mix_seed or ""
    if autoplay is not None:
        m["autoplay"] = bool(autoplay)
    seen = [x for x in m.get("seen") or [] if isinstance(x, str)]
    radio = [x for x in m.get("radio") or [] if isinstance(x, str)]
    mix = [x for x in m.get("mix") or [] if isinstance(x, str)]
    for it in items:
        vid = it.get("id") or vid_of(it.get("url", ""))
        if vid and vid not in seen:
            seen.append(vid)
        if vid and it.get("radio") and vid not in radio:
            radio.append(vid)
        if vid and it.get("mix") and vid not in mix:
            mix.append(vid)
    m["seen"], m["radio"], m["mix"] = seen[-500:], radio[-500:], mix[-500:]
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        META.write_text(json.dumps(m))
    except OSError:
        pass


def load(items: list[dict], mode: str, plist: str = "", shuffle: bool = False, start: tuple[int, float] | None = None,
         autoplay: bool | None = None, src: str | None = None, mix_seed: str | None = None) -> None:
    write_meta(items, mode, plist, shuffle, autoplay, src, mix_seed)
    for i, it in enumerate(items):
        title = f"{it['title']} - {it['artist']}" if it.get("artist") else it["title"]
        m = mode if i == 0 else "append"
        if mode == "append-play" and i > 0:
            m = "append"
        opts = []
        if start and i == start[0] and start[1] > 0:
            opts.append(f"start={start[1]:.1f}")
        if it.get("title"):
            opts.append("force-media-title=" + title.replace(",", " "))
        opt = ",".join(opts)
        try:
            ipc(["loadfile", it["url"], m, -1, opt])      # mpv >= 0.38
        except RuntimeError:
            ipc(["loadfile", it["url"], m, opt])          # mpv 0.37


# ---------------------------------------------------------------- daemon log, failure guard, handoff lease

LOG_MAX = 1_000_000
_LOGN = [0]
HANDOFF = RUN / "handoff.json"   # {"until": t, "by": "...", "from_remote": bool}: a take is in progress here
NO_AUDIO = "this machine has no audio output, cannot play here; use ytm view <device> to watch another device"


def dlog(msg: str) -> None:
    """One line in the daemon log with a time stamp; the file is emptied when it passes 1 MB. Titles only with YTM_DEBUG."""
    _LOGN[0] += 1
    if _LOGN[0] % 100 == 1:
        try:
            if LOG.stat().st_size > LOG_MAX:
                os.truncate(LOG, 0)
        except OSError:
            pass
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def handoff_set(by: str, from_remote: bool, secs: float = 5.0) -> None:
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        HANDOFF.write_text(json.dumps({"until": time.time() + secs, "by": by, "from_remote": from_remote}))
    except OSError:
        pass


def handoff_active() -> dict | None:
    d = load_json(HANDOFF)
    return d if isinstance(d, dict) and float(d.get("until") or 0) > time.time() else None


def has_audio_output() -> bool:
    """False on a machine where mpv can only offer its automatic device (no sound card, no sound server). An explicit
    YTM_AO (tests use null) skips the check; Windows is assumed to have audio."""
    if os.environ.get("YTM_AO") or WIN:
        return True
    if "audio" in _AUDIO_CACHE:
        return _AUDIO_CACHE["audio"]
    _AUDIO_CACHE["audio"] = _has_audio()
    return _AUDIO_CACHE["audio"]


_AUDIO_CACHE: dict = {}


def _has_audio() -> bool:
    """Linux: a sound server socket (PipeWire or PulseAudio) in the user's runtime dir, or a sound card the kernel knows about."""
    for base in (os.environ.get("XDG_RUNTIME_DIR"), f"/run/user/{os.getuid()}"):
        if base and any(Path(base, n).exists() for n in ("pipewire-0", "pulse/native")):
            return True
    try:
        cards = Path("/proc/asound/cards").read_text()
        return bool(cards.strip()) and "no soundcards" not in cards
    except OSError:
        return False


class PlayGuard:
    """Stops the runaway, but not for one bad track: a file that fails to start (mpv error, or ends within 2 s without playing)
    counts as a failure; FAIL_LIMIT in a row stop playback (each failure before that is skipped, after a growing backoff);
    more than 6 track starts in 10 s stop it too. A skip (reason "stop") neither counts nor clears the count; a real play
    clears it. Pure logic, the clock is passed in."""

    FAIL_LIMIT, START_LIMIT, START_WINDOW, AO_LIMIT = 5, 6, 10.0, 2
    AO_RE = re.compile(r"audio output initiali[sz]ation failed|could not initiali[sz]e audio|failed to initiali[sz]e audio", re.I)

    def __init__(self) -> None:
        self.fails = 0
        self.ao_fails = 0
        self.starts: list[float] = []

    def start(self, now: float) -> str:
        self.starts = [t for t in self.starts if now - t < self.START_WINDOW] + [now]
        if len(self.starts) > self.START_LIMIT:
            return "tracks are starting too fast (more than 6 in 10 s)"
        return ""

    @staticmethod
    def failed(reason: str, played: float) -> bool:
        return reason == "error" or (reason == "eof" and played < 2.0)

    def backoff(self) -> float:
        """Seconds to wait before the next track after the failures so far: 1, 2, 4, 8 ..."""
        return min(8.0, 2.0 ** max(0, self.fails - 1)) if self.fails else 0.0

    def end(self, reason: str, played: float, err: str = "") -> str:
        """Called at each file end; returns a stop reason or ''. `err` is mpv's own error text for this file: no audio output is a
        problem of the machine, so it stops after AO_LIMIT tries instead of waiting for FAIL_LIMIT."""
        if self.failed(reason, played) and self.AO_RE.search(err or ""):
            self.ao_fails += 1
            AO_FAIL["at"] = time.time()
            if self.ao_fails >= self.AO_LIMIT:
                return "no audio output on this machine"
        elif reason in ("eof", "stop") and played >= 2.0:
            self.ao_fails = 0
        if self.failed(reason, played):
            self.fails += 1
        elif reason in ("eof", "stop") and played >= 2.0:
            self.fails = 0
        if self.fails >= self.FAIL_LIMIT:
            return f"{self.fails} tracks in a row failed to start (no audio output, or the tracks cannot be played)"
        return ""


# A video that cannot be played for its own reasons (not a problem with this machine): yt-dlp says so in mpv's log, per video id.
UNAVAIL_RE = re.compile(r"video (is )?(not available|unavailable)|this video is (not available|unavailable|private|no longer available|age-restricted)|"
                        r"private video|has been removed|no longer available|account associated with this video has been terminated|"
                        r"copyright|blocked it (in your country|on copyright)|not available in your country|confirm your age|age-restricted|"
                        r"members-only|available to this channel's members|join this channel|premieres in|live event will begin|uploader has not made", re.I)
# trouble that is about this machine or the network: never a reason to call the video unavailable
SYSTEMIC_RE = re.compile(r"not a bot|http error 429|too many requests|unable to download|timed out|timeout|temporary failure|name resolution|"
                         r"connection (refused|reset|error)|network is unreachable|ssl", re.I)
UNAVAIL_FILE = RUN / "unavailable.json"      # {video id: time}: ids found unavailable, skipped at once for a day
UNAVAIL_TTL = 86400.0


def video_error_reason(vid: str, lines: list[str]) -> str:
    """Why this video, and only this video, cannot be played, from yt-dlp's ERROR lines in mpv's log; '' when the log has no such
    reason for it (a systemic failure: audio output, mpv itself, the network, a bot check)."""
    if not vid:
        return ""
    for line in reversed(lines[-200:]):
        if "ERROR" not in line or vid not in line:
            continue
        if SYSTEMIC_RE.search(line):
            return ""
        m = UNAVAIL_RE.search(line)
        if m:
            return re.sub(r"\s+", " ", line.split(vid + ":", 1)[-1]).strip(" :")[:120] or m.group(0)
    return ""


def mpv_video_error(vid: str) -> str:
    try:
        lines = MPVLOG.read_text(errors="replace").splitlines()[-200:]
    except OSError:
        return ""
    return video_error_reason(vid, lines)


def unavailable_ids() -> dict:
    d = load_json(UNAVAIL_FILE)
    now = time.time()
    return {k: float(v) for k, v in d.items() if isinstance(d, dict) and isinstance(v, (int, float)) and now - v < UNAVAIL_TTL} if isinstance(d, dict) else {}


def is_unavailable(vid: str) -> bool:
    return bool(vid) and vid in unavailable_ids()


def mark_unavailable(vid: str) -> None:
    d = unavailable_ids()
    d[vid] = time.time()
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        save_json(UNAVAIL_FILE, dict(list(d.items())[-500:]))
    except OSError:
        pass


def unavailable_followup(vid: str, props: dict, reason: str = "") -> None:
    """A song that cannot play here is skipped without counting as a failure. In a jam it also leaves the queue and the guest who
    added it is told. Runs in a thread (it talks to mpv and the sync service)."""
    title = track_title(vid) or vid
    props["note"], props["note_at"] = f"skipped: {title} is not available", time.time()
    dlog(f"SKIP unavailable vid={vid} ({reason or 'cached'})")
    if not jam_active():
        return
    by = str((read_meta().get("by") or {}).get(vid) or "")
    try:
        for i, e in reversed(list(enumerate(ipc(["get_property", "playlist"]) or []))):
            if vid_of(e.get("filename") or "") == vid and not e.get("current"):
                ipc(["playlist-remove", i])
    except (OSError, RuntimeError):
        pass
    jam_tell_adder(by, f"{title} is not available, skipped")


def jam_tell_adder(by: str, msg: str, vid: str = "", status: str = "") -> None:
    """Tell the guest named `by` (not the host, not radio) something: through the room of a public jam, or the hub of a local one."""
    if not by or by in (jam_host_name(), "radio"):
        return
    try:
        if relay_host_cfg():
            for m in relay_members():
                if str(m.get("name") or "") == by and m.get("id"):
                    RELAY_OUT.append(dict({"t": "notify", "to": str(m["id"]), "msg": msg[:160]}, **({"vid": vid, "status": status} if vid and status else {})))
        else:
            jam_post("notify", {"member": by, "msg": msg[:160]})
    except (YtmError, OSError):
        pass


def vet_available(vid: str) -> bool | None:
    """A quick yt-dlp look before a guest's song reaches the queue: False when the video is unavailable (remembered), True when it
    resolves, None when that could not be told (then the song goes in anyway; playing it decides)."""
    if is_unavailable(vid):
        return False
    try:
        r = subprocess.run([ytdlp_path(), "--skip-download", "--no-warnings", "--print", "id", f"https://www.youtube.com/watch?v={vid}"],
                           capture_output=True, text=True, timeout=25, env=tool_env())
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode == 0:
        return True
    why = video_error_reason(vid, (r.stderr or "").splitlines())
    if why:
        mark_unavailable(vid)
        return False
    return None


def mpv_error_tail(limit: int = 3) -> str:
    """The last few error lines of mpv's own log (yt-dlp's complaint lives there), one line, for the daemon log."""
    try:
        lines = [x.strip() for x in MPVLOG.read_text(errors="replace").splitlines()[-200:]]
    except OSError:
        return ""
    hits = [x for x in lines if "ERROR" in x or "error" in x.lower() and "ytdl" in x.lower()]
    return " | ".join(re.sub(r"\s+", " ", x)[:200] for x in hits[-limit:])


# ---------------------------------------------------------------- daemon (mpv + MPRIS)

def run_daemon() -> None:
    RUN.mkdir(parents=True, exist_ok=True)
    PIDF.write_text(str(os.getpid()))
    asyncio.run(daemon_main())


async def daemon_main() -> None:
    ao = os.environ.get("YTM_AO")
    args = mpv_cmd() + ["--idle=yes", "--no-video", "--no-terminal", "--force-window=no",
                        f"--input-ipc-server={PIPE if WIN else SOCK}", f"--script-opts=ytdl_hook-ytdl_path={ytdlp_path()}",
                        "--ytdl-format=bestaudio/best", "--audio-display=no", "--volume=80",
                        "--keep-open=no", f"--log-file={MPVLOG}", "--msg-level=all=error,ytdl_hook=warn"]
    if ao:
        args.append(f"--ao={ao}")
    if WIN:
        args.append("--vo=null")   # audio only, never a video window
        if mpv_has_option("media-controls"):
            args.append("--media-controls=yes")   # Windows System Media Transport Controls: media keys, headphones
    kw = {"creationflags": 0x08000000} if WIN else {}   # CREATE_NO_WINDOW
    proc = await asyncio.create_subprocess_exec(*args, env=tool_env(), **kw)
    if WIN:
        reader, writer = await open_pipe_connection(proc)
    else:
        for _ in range(100):
            if SOCK.exists():
                break
            await asyncio.sleep(0.1)
        reader, writer = await asyncio.open_unix_connection(str(SOCK))
    props: dict = {"idle-active": True}
    mpris = None
    if not WIN:
        try:
            mpris = await start_mpris(writer, props)
            props["_mpris"] = True
        except Exception as exc:  # noqa: BLE001 - headless machine without a session bus is fine
            print("ytm: no MPRIS:", exc, flush=True)
    for i, p in enumerate(["pause", "media-title", "idle-active", "duration", "volume", "playlist-pos",
                           "playlist-count", "time-pos", "path"]):
        writer.write((json.dumps({"command": ["observe_property", i + 1, p]}) + "\n").encode())
    await writer.drain()

    guard = PlayGuard()

    async def pump():
        while True:
            line = await reader.readline()
            if not line:
                return
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            ev = msg.get("event")
            if ev == "start-file":
                now = time.time()
                if props.get("fail") and now - props.get("fail_at", 0) > 3:
                    props["fail"] = ""
                props["started_at"], props["pos_at_end"] = now, 0.0
                props["taken_at"] = 0.0           # a new track played here clears "taken"
                why = guard.start(now)
                dlog("start")
                writer.write((json.dumps({"command": ["get_property", "path"], "request_id": PATH_REQ}) + "\n").encode())
                if why and not props.get("fail"):
                    stop_playback(writer, props, why)
            elif ev == "end-file":
                played = float(props.get("time-pos") or 0) if props.get("started_at") else 0.0
                reason = str(msg.get("reason") or "")
                vid = str(props.get("cur_vid") or "")
                dlog(f"end reason={reason}" + (f" error={msg.get('file_error')}" if msg.get("file_error") else "") + f" played={played:.0f}s"
                     + (f" vid={vid}" if vid else ""))
                bad = PlayGuard.failed(reason, played)
                unav = mpv_video_error(vid) if bad else ""
                if unav:             # this one video is gone: skip it, never count it toward the stop, no backoff
                    mark_unavailable(vid)
                    guard.end("stop", 0.0)
                    threading.Thread(target=unavailable_followup, args=(vid, props, unav), daemon=True, name="unavail").start()
                    continue
                why = guard.end(reason, played, f"{msg.get('file_error') or ''} {mpv_error_tail()}")
                if bad:
                    dlog(f"FAIL vid={vid or '?'} error={msg.get('file_error') or reason} ytdl={mpv_error_tail() or '-'} ({guard.fails} in a row)")
                    props["note"], props["note_at"] = f"skipped: can't play {track_title(vid) or 'a track'}", time.time()
                if why and not props.get("fail"):
                    stop_playback(writer, props, why)
                elif bad and int(props.get("playlist-pos") or 0) + 1 < int(props.get("playlist-count") or 0):
                    asyncio.create_task(retry_pause(writer, props, guard.backoff()))
            elif msg.get("request_id") == PATH_REQ and msg.get("error") == "success":
                props["cur_vid"] = vid_of(str(msg.get("data") or ""))
                if props["cur_vid"] and is_unavailable(props["cur_vid"]):        # found unavailable before: skip it at once
                    writer.write((json.dumps({"command": ["playlist-remove", "current"]}) + "\n").encode())
                    threading.Thread(target=unavailable_followup, args=(props["cur_vid"], props), daemon=True, name="unavail").start()
            if ev == "property-change":
                if msg["name"] == "pause" and msg.get("data") is True and props.get("_backoff"):
                    props["why"] = "retrying after a track that would not play"
                elif msg["name"] == "pause" and msg.get("data") is True and not props.get("idle-active"):
                    props["why"] = pause_reason()
                    if why_kind(props["why"])[0] == "taken":
                        props["taken_at"] = time.time()
                    dlog(f"paused ({props['why']})")
                elif msg["name"] == "pause":
                    props["why"], props["taken_at"] = "", 0.0
                props[msg["name"]] = msg.get("data")
                now = time.monotonic()
                if msg["name"] == "time-pos" and now - props.get("_wrote", 0.0) < 0.5:
                    continue          # mpv reports the position many times a second; the state file needs it twice a second
                props["_wrote"] = now
                write_state(props)
                if mpris:
                    try:
                        mpris.changed()
                    except Exception:  # noqa: BLE001 - never let MPRIS kill the state pump
                        import traceback
                        traceback.print_exc()
    threading.Thread(target=relay_thread, args=(props,), daemon=True, name="relay").start()
    threading.Thread(target=relay_guest_thread, args=(props,), daemon=True, name="relay-guest").start()
    threading.Thread(target=embed_worker, daemon=True, name="embed").start()
    pt = asyncio.create_task(pump())
    logger = HistoryLogger()
    side = [asyncio.create_task(sync_publisher(props)), asyncio.create_task(sync_commands()),
            asyncio.create_task(yield_watcher(props)), asyncio.create_task(autoplay_loop(props)), asyncio.create_task(jam_loop(props)),
            asyncio.create_task(title_loop()), asyncio.create_task(levels_loop(props)),
            asyncio.create_task(history_loop(props, logger))]
    code = await proc.wait()
    dlog(f"mpv exited (code {code}); the daemon ends" + ("; the public jam loses its host and ends after the relay's grace period" if jam_active() else ""))
    pt.cancel()
    for t in side:
        t.cancel()
    await asyncio.to_thread(logger.close)
    await asyncio.to_thread(publish_final, props)
    for f in (SOCK, PIDF, STATE):
        f.unlink(missing_ok=True)


PATH_REQ = 4711


def track_title(vid: str) -> str:
    """The title of a track id from what this player has loaded (the daemon's meta file), or ''."""
    try:
        t = (read_meta().get("titles") or {}).get(vid)
    except Exception:  # noqa: BLE001 - a missing title only makes the note shorter
        return ""
    return (t[0] if isinstance(t, list) and t else str(t or ""))[:80]


async def retry_pause(writer, props: dict, secs: float) -> None:
    """After a failed track the next one waits a growing moment (the playlist already moved on), so a bad run is slow, not a burst."""
    if secs <= 0:
        return
    props["_backoff"] = True
    writer.write((json.dumps({"command": ["set_property", "pause", True]}) + "\n").encode())
    await asyncio.sleep(secs)
    props["_backoff"] = False
    writer.write((json.dumps({"command": ["set_property", "pause", False]}) + "\n").encode())


def stop_playback(writer, props: dict, why: str) -> None:
    """Halt a runaway and keep the reason where status, the viewer and devices can show it. In a jam the queue stays (the room
    is the host's, and a stop must not end it): only playback stops, and the guests are told."""
    props["fail"], props["fail_at"] = why, time.time()
    jam = jam_active()
    dlog("STOP " + why + (" (jam: queue kept, room stays up)" if jam else ""))
    if jam:
        props["note"], props["note_at"] = "host player stopped: " + why, time.time()
    cmds = [["stop", "keep-playlist"]] if jam else [["playlist-clear"], ["stop"]]
    for cmd in cmds:
        writer.write((json.dumps({"command": cmd}) + "\n").encode())


class _PipeReader:
    """asyncio-style readline() over a blocking Windows pipe handle (read in a worker thread)."""

    def __init__(self, f) -> None:
        self.f, self.buf = f, b""

    async def readline(self) -> bytes:
        while b"\n" not in self.buf:
            try:
                chunk = await asyncio.to_thread(self.f.read, 65536)
            except (OSError, ValueError):
                chunk = b""
            if not chunk:
                rest, self.buf = self.buf, b""
                return rest
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line + b"\n"


class _PipeWriter:
    def __init__(self, f) -> None:
        self.f = f

    def write(self, data: bytes) -> None:
        self.f.write(data)

    async def drain(self) -> None:
        pass


async def open_pipe_connection(proc):
    """Connect to mpv's named pipe (it appears a moment after mpv starts). The handle is only read after the
    observe commands are written: a synchronous Windows handle serialises reads and writes."""
    for _ in range(100):
        try:
            f = open(PIPE, "r+b", buffering=0)
            return _PipeReader(f), _PipeWriter(f)
        except OSError:
            if proc.returncode is not None:
                raise SystemExit("ytm: mpv exited at start (is mpv installed? see README)")
            await asyncio.sleep(0.1)
    raise SystemExit("ytm: mpv's pipe did not appear")


def write_state(props: dict) -> None:
    if props.get("idle-active"):
        status = "stopped"
    elif props.get("pause"):
        status = "paused"
    else:
        status = "playing"
    d = {"status": status, "title": props.get("media-title") or "", "volume": props.get("volume"),
         "position": props.get("time-pos"), "duration": props.get("duration"),
         "index": props.get("playlist-pos"), "count": props.get("playlist-count"),
         "radio": vid_of(str(props.get("path") or "")) in RADIO["ids"], "mix": vid_of(str(props.get("path") or "")) in RADIO["mix"],
         "source": RADIO["src"].get(vid_of(str(props.get("path") or "")), ""),
         "why": props.get("why") or "" if status == "paused" else "",
         "fail": props.get("fail") or "",
         "note": props.get("note") or "" if time.time() - props.get("note_at", 0) < 20 else "", "taken_at": props.get("taken_at") or 0, "mpris": bool(props.get("_mpris")),
         "shuffle": bool(RADIO.get("shuffle"))}
    kind, who = why_kind(d["why"]) if status == "paused" else ("", "")
    d["kind"], d["by"] = kind, who
    pair = (RADIO.get("info") or {}).get(vid_of(str(props.get("path") or "")))
    if isinstance(pair, list) and len(pair) == 2:
        d["song"], d["artist_name"] = str(pair[0]), str(pair[1])
        d["title"] = f"{pair[0]} - {pair[1]}" if pair[1] else str(pair[0])
    tmp = STATE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(d))
        tmp.replace(STATE)
    except OSError:   # Windows: a reader has the file open for a moment
        pass


async def start_mpris(writer, props: dict):
    from dbus_next.aio import MessageBus
    from dbus_next.service import ServiceInterface, dbus_property, method
    from dbus_next import Variant, PropertyAccess

    def send(cmd):
        writer.write((json.dumps({"command": cmd}) + "\n").encode())

    class Root(ServiceInterface):
        def __init__(self):
            super().__init__("org.mpris.MediaPlayer2")

        @method()
        def Raise(self): pass

        @method()
        def Quit(self):
            send(["quit"])

        @dbus_property(access=PropertyAccess.READ)
        def CanQuit(self) -> "b": return True

        @dbus_property(access=PropertyAccess.READ)
        def CanRaise(self) -> "b": return False

        @dbus_property(access=PropertyAccess.READ)
        def HasTrackList(self) -> "b": return False

        @dbus_property(access=PropertyAccess.READ)
        def Identity(self) -> "s": return "ytm (YouTube Music)"

        @dbus_property(access=PropertyAccess.READ)
        def DesktopEntry(self) -> "s": return "ytm"

        @dbus_property(access=PropertyAccess.READ)
        def SupportedUriSchemes(self) -> "as": return ["https"]

        @dbus_property(access=PropertyAccess.READ)
        def SupportedMimeTypes(self) -> "as": return ["audio/mpeg"]

    class Player(ServiceInterface):
        def __init__(self):
            super().__init__("org.mpris.MediaPlayer2.Player")

        def status(self) -> str:
            if props.get("idle-active", True):
                return "Stopped"
            return "Paused" if props.get("pause") else "Playing"

        @method()
        def Next(self): threading.Thread(target=jam_next_key, daemon=True).start()      # ytm's queue, with autoplay; a vote in a jam

        @method()
        def Previous(self): threading.Thread(target=go_previous, daemon=True).start()

        @method()
        def Pause(self):
            mark_pause("media key or desktop (MPRIS)")
            send(["set_property", "pause", True])

        @method()
        def PlayPause(self):
            if not props.get("pause"):
                mark_pause("media key or desktop (MPRIS)")
            send(["cycle", "pause"])

        @method()
        def Stop(self):
            mark_pause("media key or desktop (MPRIS)")
            send(["stop"])

        @method()
        def Play(self): send(["set_property", "pause", False])

        @method()
        def Seek(self, offset: "x"): send(["seek", offset / 1e6])

        @method()
        def SetPosition(self, track_id: "o", position: "x"): send(["seek", position / 1e6, "absolute"])

        @dbus_property(access=PropertyAccess.READ)
        def PlaybackStatus(self) -> "s": return self.status()

        @dbus_property(access=PropertyAccess.READ)
        def Metadata(self) -> "a{sv}":
            vid = vid_of(str(props.get("path") or ""))
            title, artist = split_title(str(props.get("media-title") or ""))
            md = {"mpris:trackid": Variant("o", "/org/ytm/track/" + (re.sub(r"[^A-Za-z0-9]", "_", vid) or "none")),
                  "xesam:title": Variant("s", title)}
            if artist:
                md["xesam:artist"] = Variant("as", [artist])
            if vid:
                md["mpris:artUrl"] = Variant("s", f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg")
            if props.get("duration"):
                md["mpris:length"] = Variant("x", int(props["duration"] * 1e6))
            return md

        @dbus_property()
        def Volume(self) -> "d": return float(props.get("volume") or 0) / 100.0

        @Volume.setter
        def Volume(self, v: "d"): send(["set_property", "volume", v * 100])

        @dbus_property(access=PropertyAccess.READ)
        def Position(self) -> "x": return int((props.get("time-pos") or 0) * 1e6)

        @dbus_property()
        def Shuffle(self) -> "b": return False

        @Shuffle.setter
        def Shuffle(self, v: "b"): pass

        @dbus_property()
        def LoopStatus(self) -> "s": return "None"

        @LoopStatus.setter
        def LoopStatus(self, v: "s"): pass

        @dbus_property(access=PropertyAccess.READ)
        def Rate(self) -> "d": return 1.0

        @dbus_property(access=PropertyAccess.READ)
        def MinimumRate(self) -> "d": return 1.0

        @dbus_property(access=PropertyAccess.READ)
        def MaximumRate(self) -> "d": return 1.0

        @dbus_property(access=PropertyAccess.READ)
        def CanGoNext(self) -> "b": return True

        @dbus_property(access=PropertyAccess.READ)
        def CanGoPrevious(self) -> "b": return True

        @dbus_property(access=PropertyAccess.READ)
        def CanPlay(self) -> "b": return True

        @dbus_property(access=PropertyAccess.READ)
        def CanPause(self) -> "b": return True

        @dbus_property(access=PropertyAccess.READ)
        def CanSeek(self) -> "b": return True

        @dbus_property(access=PropertyAccess.READ)
        def CanControl(self) -> "b": return True

    bus = await MessageBus().connect()
    root, player = Root(), Player()
    bus.export("/org/mpris/MediaPlayer2", root)
    bus.export("/org/mpris/MediaPlayer2", player)
    await bus.request_name("org.mpris.MediaPlayer2.ytm")

    class Handle:
        last = None

        def changed(self):
            cur = (player.status(), props.get("media-title"), props.get("path"))
            if cur == Handle.last:
                return
            Handle.last = cur
            player.emit_properties_changed({"PlaybackStatus": player.status(), "Metadata": player.Metadata})
    return Handle()


# ---------------------------------------------------------------- sync (resume on another device)

SYNC_FILE = AUTH_DIR / "sync.json"   # {"url": ..., "token": ..., "device": ...}, mode 600, a secret of its own
HEARTBEAT = 12
SYNC = {"last": None, "down": False, "force": None}


def sync_cfg() -> dict | None:
    try:
        c = json.loads(SYNC_FILE.read_text())
    except (OSError, ValueError):
        return None
    if not (isinstance(c, dict) and c.get("url") and c.get("token")):
        return None
    c["device"] = str(c.get("device") or socket.gethostname().split(".")[0])
    return c


def sync_req(method: str, path: str, body: dict | None = None, timeout: float = 4, cfg: dict | None = None) -> dict:
    """One call to the sync service. Failures become a YtmError that never contains the token."""
    import urllib.error
    import urllib.request
    cfg = cfg or sync_cfg()
    if not cfg:
        raise YtmError(f"no sync service configured ({SYNC_FILE} missing); see README, Resume on another device")
    req = urllib.request.Request(cfg["url"].rstrip("/") + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + cfg["token"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise YtmError("the sync service refused the request (wrong token?)") from None
        try:
            why = str(json.loads(e.read().decode() or "{}").get("error") or "")[:200]
        except (OSError, ValueError, AttributeError):
            why = ""
        raise YtmError(why or f"the sync service refused the request (HTTP {e.code})") from None
    except (OSError, ValueError) as exc:
        raise YtmError(f"the sync service is unreachable ({getattr(exc, 'reason', None) or exc.__class__.__name__})") from None


def build_snapshot(props: dict) -> dict | None:
    """This player's session as the sync service wants it: full queue (ids + titles), index, position, state."""
    try:
        pl = ipc(["get_property", "playlist"]) or []
    except (OSError, RuntimeError):
        return None
    try:
        meta = json.loads(META.read_text())
    except (OSError, ValueError):
        meta = {}
    titles = meta.get("titles") or {}
    queue, index = [], 0
    for e in pl:
        vid = vid_of(e.get("filename") or "")
        if not vid:
            continue
        if e.get("current"):
            index = len(queue)
        queue.append({"id": vid, "title": titles.get(vid) or e.get("title") or ""})
    if props.get("idle-active"):
        state = "stopped"
    else:
        state = "paused" if props.get("pause") else "playing"
    return {"state": state, "queue": queue, "index": index, "position": props.get("time-pos") or 0,
            "duration": props.get("duration") or 0, "shuffle": bool(meta.get("shuffle")), "list": meta.get("list") or "",
            "autoplay": bool(meta.get("autoplay", True)), "title": props.get("media-title") or "", "daemon": True,
            "taken_by": why_kind(str(props.get("why") or ""))[1] if state == "paused" and why_kind(str(props.get("why") or ""))[0] == "taken" else "",
            "fail": str(props.get("fail") or "")}


def start_session(queue: list[dict], index: int, position: float, plist: str = "", shuffle: bool = False, autoplay: bool = True,
                  paused: bool = False) -> None:
    """Load a whole queue here and start track `index` at `position` seconds. Paused while loading so
    the first entry never plays out loud when index > 0."""
    items = [{"id": q["id"], "url": watch_url(q["id"]), "title": q.get("title") or "", "artist": "", "by": q.get("by") or ""} for q in queue]
    index = max(0, min(index, len(items) - 1))
    mark_pause("loading a session")
    ipc(["set_property", "pause", True])
    load(items, "replace", plist, shuffle, start=(index, position), autoplay=autoplay, src="device")
    if index > 0:
        ipc(["playlist-play-index", index])
    if not paused:
        ipc(["set_property", "pause", False])


def log_sync(msg: str) -> None:
    print("ytm sync:", msg, flush=True)


async def sync_publisher(props: dict) -> None:
    """Publish the session on every change (track, pause, stop, queue, seek) and as a heartbeat."""
    key = exp = None
    last_pub = 0.0
    SYNC["force"] = asyncio.Event()
    while True:
        try:
            await asyncio.wait_for(SYNC["force"].wait(), 1)
        except asyncio.TimeoutError:
            pass
        forced = SYNC["force"].is_set()
        SYNC["force"].clear()
        cfg = sync_cfg()
        if not cfg:
            continue
        now = time.time()
        k = tuple(props.get(n) for n in ("pause", "idle-active", "playlist-pos", "playlist-count", "media-title", "duration"))
        pos = props.get("time-pos")
        seeked = False
        if pos is not None and exp:
            seeked = abs(pos - (exp[0] + (0 if props.get("pause") else now - exp[1]))) > 3
        exp = (pos, now) if pos is not None else None
        if not (forced or k != key or seeked or now - last_pub >= HEARTBEAT):
            continue
        key, last_pub = k, now
        snap = await asyncio.to_thread(build_snapshot, props)
        if snap is None:
            continue
        if snap["queue"]:
            SYNC["last"] = snap
        try:
            await asyncio.to_thread(sync_req, "PUT", "/v1/session/" + cfg["device"], snap, 5, cfg)
            SYNC["down"] = False
        except YtmError as exc:
            if not SYNC["down"]:
                log_sync(str(exc))
            SYNC["down"] = True


# ---------------------------------------------------------------- autoplay ("radio": keep going with related tracks)

RADIO_BATCH = 20
RADIO_LEAD = 30.0   # with nothing queued after the current track, radio is fetched when it is this close to ending (or on `next`)
RADIO = {"ids": set(), "mix": set(), "src": {}, "info": {}, "last_fail": 0.0}


def autoplay_enabled() -> bool:
    return cfg_get("autoplay", True) is not False


def read_meta() -> dict:
    try:
        m = json.loads(META.read_text())
        return m if isinstance(m, dict) else {}
    except (OSError, ValueError):
        return {}


RADIO_MODE_FILE = RUN / "radio-mode.json"        # present while this machine runs a jam as a radio station: {"station": name}
RADIO_PREV_FILE = RUN / "radio-prev.json"        # the public room's rules before the station started (restored when it ends)


def radio_mode_on() -> bool:
    return RADIO_MODE_FILE.exists()


def radio_station() -> str:
    d = load_json(RADIO_MODE_FILE)
    return str(d.get("station") or "") if isinstance(d, dict) else ""


def session_autoplay() -> bool:
    if radio_mode_on() and jam_active():                  # a station never runs dry: the related-tracks refill is on whatever the config says
        return True
    m = read_meta()
    return (autoplay_enabled() or bool(m.get("mix_seed"))) and m.get("autoplay", True) is not False


def radio_pick(tracks: list[dict], seen: set, n: int = RADIO_BATCH) -> list[dict]:
    """Up to n playable tracks from a watch-playlist answer, none already played in this session, no repeats inside the batch."""
    out, got = [], set(seen)
    for t in tracks:
        vid = t.get("videoId")
        if not vid or vid in got:
            continue
        got.add(vid)
        artists = ", ".join(a["name"] for a in t.get("artists") or [] if a.get("name"))
        ttl, artists = tidy(t.get("title", "?"), artists)
        out.append({"id": vid, "url": watch_url(vid), "title": ttl, "artist": artists, "duration": _dur(t), "radio": True})
        if len(out) >= n:
            break
    return out


def radio_fetch(last_id: str, seen: set) -> list[dict]:
    from ytmusicapi import YTMusic
    yt = YTMusic()
    for limit in (RADIO_BATCH + 10, 50):
        out = radio_pick(yt.get_watch_playlist(videoId=last_id, radio=True, limit=limit).get("tracks") or [], seen)
        if out:
            return out
    return []


def queue_vids() -> list[str]:
    """Video ids of the queue as it is right now (after any clear, remove, jump)."""
    try:
        pl = ipc(["get_property", "playlist"]) or []
    except (OSError, RuntimeError):
        return []
    return [v for v in (vid_of(e.get("filename") or "") for e in pl) if v]


def radio_seed(seen: list[str]) -> str:
    """The track radio continues from: the LAST item of the live queue (the current track when it is the last one),
    never something that was loaded earlier and has since been cleared or removed."""
    q = queue_vids()
    return q[-1] if q else (seen[-1] if seen else "")


def radio_refill() -> int:
    """Append a batch of related tracks after the last track of this session (starts playing when the player is idle).
    In a mix the batch comes from the radio of the mix's seed track first, and is marked [mix] instead of [radio]."""
    meta = read_meta()
    seen = [x for x in meta.get("seen") or [] if isinstance(x, str)]
    seed = radio_seed(seen)
    if not seed:
        return 0
    mixseed = meta.get("mix_seed") if isinstance(meta.get("mix_seed"), str) else ""
    try:
        items = radio_fetch(mixseed, set(seen)) if mixseed else []
        if not items:
            items = radio_fetch(seed, set(seen))
    except Exception as exc:  # noqa: BLE001 - network, API change: the caller prints one line
        raise YtmError(f"autoplay could not fetch related tracks ({exc.__class__.__name__})") from None
    if not items:
        raise YtmError("autoplay found no related tracks")
    for it in items:
        if mixseed:
            it.pop("radio", None)
            it["mix"], it["src"] = True, "mix"
        else:
            it["src"] = "radio"
    load(items, "append-play")
    return len(items)


TITLE_FAIL: dict[str, float] = {}


def fill_titles() -> int:
    """Give queue items that have no title yet (a bare video id from a pipe, a take, an old session) their real title and
    artist, one lookup per untitled track and at most 3 per call. Returns how many were filled."""
    meta = read_meta()
    titles = meta.get("titles") if isinstance(meta.get("titles"), dict) else {}
    now = time.time()
    todo = [v for v in queue_vids() if (not titles.get(v) or titles.get(v) == v or str(titles.get(v)).startswith("http"))
            and TITLE_FAIL.get(v, 0) < now][:3]
    if not todo:
        return 0
    from ytmusicapi import YTMusic
    yt, n = YTMusic(), 0
    for vid in todo:
        try:
            d = yt.get_song(vid).get("videoDetails") or {}
        except Exception:  # noqa: BLE001 - offline or removed: try again later (not for 5 minutes)
            TITLE_FAIL[vid] = now + 300
            continue
        song, art = clean_track(d.get("title") or "", d.get("author") or "")
        if song:
            titles[vid] = f"{song} - {art}" if art else song
            n += 1
    meta = read_meta()
    meta["titles"] = {**(meta.get("titles") or {}), **titles}
    try:
        META.write_text(json.dumps(meta))
    except OSError:
        pass
    return n


async def title_loop() -> None:
    last = 0.0
    while True:
        await asyncio.sleep(4)
        if time.time() - last < 4:
            continue
        try:
            if await asyncio.to_thread(fill_titles):
                last = 0.0
        except Exception:  # noqa: BLE001
            last = time.time() + 60


def mark_radio() -> None:
    m = read_meta()
    RADIO["ids"], RADIO["mix"] = set(m.get("radio") or []), set(m.get("mix") or [])
    RADIO["src"] = m.get("src") if isinstance(m.get("src"), dict) else {}
    RADIO["info"] = m.get("info") if isinstance(m.get("info"), dict) else {}
    RADIO["shuffle"] = bool(m.get("shuffle"))


async def autoplay_loop(props: dict) -> None:
    """Keep the queue topped up: when 2 or fewer tracks remain, or the queue just ran dry, fetch related tracks."""
    was_active = False
    while True:
        await asyncio.sleep(1.5)
        mark_radio()
        idle = props.get("idle-active", True)
        count, pos = props.get("playlist-count") or 0, props.get("playlist-pos")
        left_after = count - pos - 1 if pos is not None else 99
        tp, du = props.get("time-pos"), props.get("duration")
        near_end = bool(tp is not None and du and du - tp <= RADIO_LEAD)
        want = (not idle and pos is not None and ((0 < left_after <= 2) or (left_after == 0 and near_end))) or (idle and was_active)
        was_active = not idle
        if props.get("fail"):
            was_active = False
            continue            # playback was stopped on purpose (no audio, runaway): do not refill
        if not want or time.time() < RADIO["last_fail"] + 30 or not session_autoplay() or JAM["role"] == "member":
            continue
        try:
            n = await asyncio.to_thread(radio_refill)
            if n:
                log_sync(f"autoplay: added {n} related tracks")
        except YtmError as exc:
            RADIO["last_fail"] = time.time()
            print(f"ytm: {exc}; stopping at the end of the queue", flush=True)


def cmd_toggle_config(rest: list[str], key: str, blurb: str) -> int:
    if not rest:
        print(f"{key}: " + ("off" if cfg_get(key, True) is False else "on") + f" ({blurb}; ytm {key} on|off)")
        return 0
    if rest[0] not in ("on", "off"):
        raise YtmError(f"usage: ytm {key} [on|off]")
    cfg_set(key, rest[0] == "on")
    print(f"{key}: {rest[0]}")
    return 0


# ---------------------------------------------------------------- yield (stop when something else of yours starts playing)

YIELD_AFTER = 3.0    # seconds another session must have been playing before ytm yields to it
YIELD_MARGIN = 0.5   # it must have started this much after ytm did (a tie is a tie: nobody yields)


class YieldTracker:
    """Decides when this player should pause because another session of the same person started playing.

    update() is fed the other sessions every couple of seconds and returns the label of the session to yield
    to, or None. Pure logic (no I/O, the clock is passed in) so it can be tested with scripted timelines.
      - a session already playing when the tracker first looked counts as "before us" and never triggers
        (so `ytm take` from a browser that is still being paused does not make ytm pause itself);
      - a session must have been playing for YIELD_AFTER seconds, and (unless it is a ytm player, which
        publishes on every change, or has no position at all) its reported position must have advanced;
      - it must have started after ytm's own playback began (a session that pauses and starts again counts as new);
      - after yielding, ytm is paused, so nobody else can be yielded to until ytm plays again: two daemons
        cannot pause each other back and forth."""

    def __init__(self) -> None:
        self.seen: dict[str, dict] = {}
        self.first = True

    def update(self, now: float, local_since: float, local_playing: bool, sessions: list[dict]) -> str | None:
        """sessions: dicts with key, label, state, pos (reported seconds or None), updated (report stamp), trusted (bool)."""
        live = {}
        for s in sessions:
            if s.get("state") != "playing":
                continue
            e = self.seen.get(s["key"])
            if e is None:
                e = {"since": -1.0 if self.first else now, "pos0": s.get("pos"), "upd0": s.get("updated"), "adv": False}
            elif (s.get("pos") is not None and e["pos0"] is not None and s.get("updated") != e["upd0"]
                  and s["pos"] - e["pos0"] >= 1.5):
                e["adv"] = True
            live[s["key"]] = e
        self.seen = live            # anything not playing this round starts over when it plays again
        self.first = False
        if not local_playing:
            return None
        for s in sessions:
            e = live.get(s["key"])
            if e is None or e["since"] < local_since + YIELD_MARGIN or now - e["since"] < YIELD_AFTER:
                continue
            if s.get("trusted") or s.get("pos") is None or e["adv"]:
                return s["label"]
        return None


def yield_sessions(r: dict, me: str) -> list[dict]:
    """Other sessions out of a GET /v1/sessions answer, in the shape YieldTracker wants."""
    out = []
    for n, d in (r.get("devices") or {}).items():
        if n != me and d.get("daemon_up"):
            out.append({"key": "ytm:" + n, "label": n, "state": d.get("state"), "pos": None, "updated": d.get("updated"), "trusted": True})
    for x in r.get("external") or []:
        if isinstance(x, dict) and x.get("key"):
            out.append({"key": f"ext:{x.get('device')}:{x['key']}", "label": x.get("label") or str(x.get("device")),
                        "state": x.get("state"), "pos": x.get("position"), "updated": x.get("updated"), "trusted": False})
    return out


async def yield_watcher(props: dict) -> None:
    tr = YieldTracker()
    local_since, was = 0.0, False
    while True:
        await asyncio.sleep(2)
        cfg = sync_cfg()
        if not cfg or jam_active():           # a jam: the other devices are the jam, not a reason to yield
            continue
        playing = not props.get("idle-active", True) and not props.get("pause")
        if playing and not was:
            local_since = time.time()
        was = playing
        try:
            r = await asyncio.to_thread(sync_req, "GET", "/v1/sessions", None, 4, cfg)
        except YtmError:
            continue
        who = tr.update(time.time(), local_since, playing, yield_sessions(r, cfg["device"]))
        if who and handoff_active():
            dlog(f"yield to {who} skipped: handoff in progress")
            who = None
        if who and cfg.get("yield", True) is not False:
            try:
                mark_pause(f"yield to {who}")
                await asyncio.to_thread(ipc, ["set_property", "pause", True])
            except (OSError, RuntimeError):
                continue
            dlog(f"yield decision: paused for {who}")
            log_sync(f"yielded: {who} started playing, ytm paused")
            if SYNC["force"]:
                SYNC["force"].set()


def yield_line() -> str:
    cfg = sync_cfg()
    if not cfg:
        return "yield: off (no sync service configured)"
    return "yield: " + ("on" if cfg.get("yield", True) is not False else "off")


def cmd_yield(rest: list[str]) -> int:
    cfg = sync_cfg()
    if not rest:
        on = not cfg or cfg.get("yield", True) is not False
        print("yield: " + ("on" if on else "off") + " (pause ytm when another of your sessions starts playing; ytm yield on|off)")
        return 0
    if rest[0] not in ("on", "off"):
        raise YtmError("usage: ytm yield [on|off]")
    try:
        raw = json.loads(SYNC_FILE.read_text())
    except (OSError, ValueError):
        raise YtmError(f"no sync service configured ({SYNC_FILE} missing); yield needs it") from None
    raw["yield"] = rest[0] == "on"
    tmp = SYNC_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(raw, f)
    tmp.replace(SYNC_FILE)
    print(f"yield: {rest[0]}")
    return 0


# ---------------------------------------------------------------- jam: several machines listen to the same track (rules in ytm_jam.py)

JAM = {"role": "none", "rev": 0, "offset": 0.0, "seen": None, "view": {}, "tick": 0}   # role: none | pending | host | member
JAM_SAVED = RUN / "jam-saved.json"   # a member's own queue and position, restored when it leaves the jam
JAM_NOTICE = RUN / "jam-notice.json"  # the last message for the viewer's toast: {"at": t, "msg": "..."} (the answer to a remove request)
JAM_STATUS = RUN / "jam-status.json"  # the connection state and its history (written by the daemon; `ytm jam status` shows it)
JAM["link"] = ytm_jam.JamLink()
JAM_WAIT = 2.0


LYRICS = ytm_lyrics.Cache(HOME / "cache" / "lyrics",
                          lambda vid, title, artist, dur: ytm_lyrics.fetch(vid, title, artist, dur, yt_factory=lambda: __import__("ytmusicapi").YTMusic()))


def lyrics_enabled() -> bool:
    try:
        v = setting_value("view.lyrics")[0]
    except (KeyError, TypeError):
        return True
    return True if v is None else bool(v)


def lyrics_state(vid: str, title: str, artist: str, dur: float, cache=None) -> dict:
    """What the now-playing pane needs: {"res": lyrics or None while they are being fetched, "pos": None}. Never blocks."""
    return {"res": (cache or LYRICS).get(vid, title, artist, dur)}


def lyrics_toggle() -> bool:
    """The l key: lyrics <-> level bars, remembered in the config. Returns the new state."""
    new = not lyrics_enabled()
    config_set_value("view.lyrics", "true" if new else "false")
    return new


def jam_notice(msg: str) -> None:
    try:
        save_json(JAM_NOTICE, {"at": time.time(), "msg": msg[:200]})
    except OSError:
        pass


def jam_notice_poll(V, now_t: float) -> None:
    """Toast a new message from the jam (e.g. the host's answer to a remove request) once."""
    n = load_json(JAM_NOTICE)
    if isinstance(n, dict) and n.get("at") and float(n["at"]) > getattr(V, "notice_seen", now_t - 20) and now_t - float(n["at"]) < 120:
        V.notice_seen = float(n["at"])
        V.say(str(n.get("msg") or ""))
    elif not hasattr(V, "notice_seen"):
        V.notice_seen = now_t - 20 if not isinstance(n, dict) else float(n.get("at") or 0)


def remove_text(status: str, title: str, msg: str = "") -> str:
    t = title or "the song"
    return {"removed": f"removed: {t}", "asked": f"asked the host to remove: {t} (you are told when they answer)",
            "declined": f"the host declined to remove: {t}"}.get(status, f"could not remove {t}: {msg or status}")


def jam_save_status() -> None:
    try:
        save_json(JAM_STATUS, {"role": JAM["role"], "code": (JAM["view"] or {}).get("code") or "", "link": JAM["link"].snapshot(),
                               "updated": time.time()})
    except OSError:
        pass


def jam_active() -> bool:
    """True while this player is hosting or following a jam (yield and radio stay out of the way)."""
    if JAM["role"] in ("host", "member") or JAM.get("relay_guest"):
        return True
    try:                                   # a public jam lives in the relay bridge, not in JAM["role"]: hosting one counts too
        return relay_host_cfg() is not None
    except Exception:  # noqa: BLE001 - a broken sync.json must not stop the yield check from running
        return False


def jam_latency() -> float:
    try:
        return float(setting_value("jam.latency")[0] or 0.0) / 1000.0
    except (KeyError, TypeError, ValueError):
        return 0.0


def jam_host_name() -> str:
    """The name the host's own songs carry in a jam (this machine's sync device name)."""
    return str((sync_cfg() or {}).get("device") or socket.gethostname().split(".")[0] or "host")[:24]


def queue_with_by(queue: list[dict]) -> list[dict]:
    """The queue with who added each song: the name kept with the song (a guest or member), "radio" for autoplay songs, else this
    machine's own name (the host queued it)."""
    meta = read_meta()
    bys = meta.get("by") if isinstance(meta.get("by"), dict) else {}
    radio = set(meta.get("radio") or [])
    host = jam_host_name()
    return [dict(q, by=str(bys.get(q["id"]) or ("radio" if q["id"] in radio else host))[:24]) for q in queue]


def jam_local(props: dict) -> dict | None:
    """This player's queue, index and playback (the same numbers the sync snapshot uses), or None if mpv does not answer."""
    snap = build_snapshot(props)
    if snap is None:
        return None
    cur = snap["queue"][snap["index"]] if snap["queue"] and snap["state"] != "stopped" else None
    snap["queue"] = queue_with_by(snap["queue"])
    return {"queue": snap["queue"], "index": snap["index"], "state": snap["state"], "pos": float(snap["position"] or 0),
            "dur": float(snap["duration"] or 0), "title": snap["title"], "vid": cur["id"] if cur else ""}


def queue_remove_checked(idx: int, vid: str) -> bool:
    """Remove the song at queue position idx (as the jam numbers it: songs with a video id) when it is video vid. A stale position
    removes nothing. The host's own queue is the truth, so this is the only place a guest's removal takes effect."""
    pos = 0
    for mpv_i, e in enumerate(ipc(["get_property", "playlist"]) or []):
        v = vid_of(e.get("filename") or "")
        if not v:
            continue
        if pos == idx:
            if v != vid:
                return False
            ipc(["playlist-remove", mpv_i])
            return True
        pos += 1
    return False


def jam_apply_removals(removals: list) -> list[dict]:
    """The host's player carries out the removals the hub approved. Returns [{rid, ok}] for the hub."""
    out = []
    handled = JAM.setdefault("rm_done", [])
    for r in removals[:20]:
        if r.get("rid") in handled:          # already carried out; the hub has not cleared it yet
            continue
        handled.append(r.get("rid"))
        del handled[:-100]
        try:
            ok = queue_remove_checked(int(r.get("index")), str(r.get("vid") or ""))
        except (OSError, RuntimeError, TypeError, ValueError):
            ok = False
        out.append({"rid": str(r.get("rid") or ""), "ok": ok})
    return out


def jam_host_step(props: dict, cfg: dict, view: dict) -> dict:
    """Host: take members' adds into the local queue, post local queue changes, publish the playback. Returns the hub view."""
    loc = jam_local(props)
    if loc is None:
        return view
    local_ids = [q["id"] for q in loc["queue"]]
    seen = JAM["seen"]
    hub = list(view.get("queue") or [])
    if seen is None or local_ids != seen:
        r = sync_req("POST", "/v1/jam/queue", {"device": cfg["device"], "queue": loc["queue"], "base": len(seen or [])}, 5, cfg)
        seen, hub = local_ids, list(r.get("queue") or hub)
    hub_ids = [q["id"] for q in hub]
    if len(hub_ids) > len(seen) and hub_ids[:len(seen)] == seen:
        extra = hub[len(seen):]
        if loc["state"] == "stopped" or not loc["queue"]:
            start_session(hub, len(seen), 0.0, "", False, True)      # idle host: an add starts the jam
        else:
            load([{"id": q["id"], "url": watch_url(q["id"]), "title": q.get("title") or "", "by": q.get("by") or ""} for q in extra], "append", src="device")
        seen = hub_ids
    done = jam_apply_removals(view.get("removals") or [])
    if done:               # the queue changed here: tell the hub at once, with the answers
        loc = jam_local(props) or loc
        sync_req("POST", "/v1/jam/queue", {"device": cfg["device"], "queue": loc["queue"], "base": len(seen), "done": done}, 5, cfg)
        seen = [q["id"] for q in loc["queue"]]
    JAM["seen"] = seen
    pub = sync_req("POST", "/v1/jam/publish", {"device": cfg["device"], "vid": loc["vid"], "title": loc["title"], "index": loc["index"],
                                               "pos": loc["pos"], "state": loc["state"], "duration": loc["dur"]}, 5, cfg)
    return pub


def jam_join(hub: list[dict], view: dict, st: dict, host_playing: bool) -> None:
    """Join the host's playback without an audible catch-up: load the queue paused (silent), wait until the track is
    buffered, then ONE seek to where the host is by now (plus the time the start takes), and only then play. After that
    only speed nudges correct the position (jam_follow)."""
    t0 = time.time()
    start_session(hub, int(view.get("index") or 0), max(0.0, ytm_jam.expected_pos(st, t0 + JAM["offset"]) + jam_latency()), "", False, False, paused=True)
    if not host_playing:
        ipc(["set_property", "pause", True])
        return
    for _ in range(100):                         # up to 10 s for the track to load
        try:
            if ipc(["get_property", "time-pos"]) is not None and not ipc(["get_property", "paused-for-cache"]):
                break
        except (OSError, RuntimeError):
            pass
        time.sleep(0.1)
    lead = min(0.6, 0.15 + (time.time() - t0) / 20.0)
    target = ytm_jam.expected_pos(st, time.time() + JAM["offset"]) + jam_latency() + lead
    ipc(["seek", round(target, 2), "absolute"])
    ipc(["set_property", "speed", 1.0])
    ipc(["set_property", "pause", False])
    JAM["quiet_until"] = time.time() + 2.5
    dlog(f"jam: joined at {target:.1f} (loaded in {time.time() - t0:.1f} s, one seek)")


def jam_follow(view: dict, props: dict) -> None:
    """Member: play the host's queue and track, and keep the position within 1 s (small gaps are nudged by speed)."""
    st = view.get("state") or {}
    loc = jam_local(props)
    if loc is None:
        return
    hub = list(view.get("queue") or [])
    hub_ids = [q["id"] for q in hub]
    local_ids = [q["id"] for q in loc["queue"]]
    now_hub = time.time() + JAM["offset"]
    host_playing = st.get("state") == "playing"
    if hub_ids != local_ids:
        if not hub_ids:
            ipc(["stop"])
            ipc(["playlist-clear"])
            return
        if local_ids and len(hub_ids) > len(local_ids) and hub_ids[:len(local_ids)] == local_ids:
            load([{"id": q["id"], "url": watch_url(q["id"]), "title": q.get("title") or "", "by": q.get("by") or ""} for q in hub[len(local_ids):]], "append", src="device")
        elif hub_ids:
            jam_join(hub, view, st, host_playing)
            return
    if hub_ids and local_ids == hub_ids and loc["index"] != int(view.get("index") or 0) and st.get("state") != "stopped":
        ipc(["playlist-play-index", int(view.get("index") or 0)])
    local_paused = bool(ipc(["get_property", "pause"]))
    if host_playing and local_paused:
        ipc(["set_property", "pause", False])
    elif not host_playing and not local_paused and st.get("state") in ("paused", "stopped"):
        ipc(["set_property", "pause", True])
    if not host_playing or local_paused:
        ipc(["set_property", "speed", 1.0])
        return
    if time.time() < JAM.get("quiet_until", 0.0):
        return                  # just joined: let the player settle before any correction
    target = ytm_jam.expected_pos(st, now_hub) + jam_latency()
    local = float(ipc(["get_property", "time-pos"]) or 0.0)
    kind, val = ytm_jam.drift_action(local, target)
    if kind == "seek":
        # a seek is one step: back to normal speed afterwards (val is a position here, never a speed)
        ipc(["seek", round(val, 2), "absolute"])
        ipc(["set_property", "speed", 1.0])
        dlog(f"jam: seek to {val:.1f} (was {local:.1f})")
        return
    ipc(["set_property", "speed", val])          # "steady" 1.0 or a nudge of 3 percent


def jam_save_own(props: dict) -> None:
    """Keep the member's own queue before the jam replaces it, once per jam."""
    if JAM_SAVED.exists():
        return
    loc = jam_local(props)
    if loc and loc["queue"]:
        save_json(JAM_SAVED, {"queue": loc["queue"], "index": loc["index"], "pos": loc["pos"]})


def jam_restore_own() -> None:
    saved = load_json(JAM_SAVED)
    JAM_SAVED.unlink(missing_ok=True)
    if isinstance(saved, dict) and saved.get("queue"):
        start_session(saved["queue"], int(saved.get("index") or 0), float(saved.get("pos") or 0), "", False, True)
        ipc(["set_property", "pause", True])
        log_sync("jam: left, your own queue is back (paused)")


def jam_apply_role(view: dict, props: dict) -> None:
    role = view.get("role") or "none"
    prev = JAM["role"]
    if role != prev:
        if prev == "member" and role != "member":
            jam_restore_own()
        if role == "member" and prev != "member":
            jam_save_own(props)
        if role == "host" or prev == "host":
            JAM["seen"] = None
        JAM["role"] = role
        if role == "host":
            log_sync(f"jam {view.get('code')}: you are hosting; the queue and the playback are shared")
        elif role == "member":
            log_sync(f"jam {view.get('code')}: following {view.get('host')}")
        elif role == "pending":
            log_sync(f"jam {view.get('code')}: waiting for {view.get('host') or 'the host'} to accept")
        elif prev in ("host", "member"):
            log_sync("jam: over")
    if view.get("note"):
        log_sync("jam: " + str(view["note"]))
        if str(view["note"]).startswith("remove: "):
            jam_notice(str(view["note"])[8:])
        elif str(view["note"]).startswith("notice: "):
            jam_notice(str(view["note"])[8:])


def jam_host_skip(view: dict) -> None:
    """Host: when the votes (or a member's skip with no vote needed) fired the hub's skip counter, move on here."""
    if view.get("role") != "host":
        JAM["skip_at"] = None
        return
    key, seq = view.get("code"), int(view.get("skip_seq") or 0)
    at = JAM.get("skip_at")
    JAM["skip_at"] = (key, seq)
    if at and at[0] == key and seq > at[1]:
        threading.Thread(target=go_next, daemon=True, name="jam-skip").start()


async def jam_loop(props: dict) -> None:
    """Every 2 s (a long-poll, so changes arrive at once): a host publishes its playback and queue, a member follows
    the host. The hub answers with this device's role, so a player that is not in a jam costs one idle poll."""
    while True:
        if JAM.get("relay_guest"):          # following a public jam: its own bridge owns the player, the hub has nothing to say
            await asyncio.sleep(2)
            continue
        cfg = sync_cfg()
        if not cfg:
            JAM["role"] = "none"
            await asyncio.sleep(10)
            continue
        link = JAM["link"]
        try:
            view = JAM["view"] or {}
            if JAM["role"] == "host":
                try:
                    view = await asyncio.to_thread(jam_host_step, props, cfg, view)
                    JAM["rev"] = int(view.get("rev") or JAM["rev"])
                except YtmError as exc:       # e.g. the hub restarted and forgot the jam: the poll below says so
                    log_sync(f"jam: publish failed ({exc})")
            t0 = time.time()
            view = await asyncio.to_thread(sync_req, "GET", f"/v1/jam/poll?device={quote(cfg['device'], safe='')}&since={JAM['rev']}&wait={JAM_WAIT}",
                                           None, ytm_jam.JamLink.STALE, cfg)
            t1 = time.time()
        except YtmError as exc:
            was_ok = link.state == "ok"
            wait = link.fail(str(exc)[:80])
            if was_ok:
                log_sync(f"jam: connection to the hub dropped ({exc}); retrying")
            jam_save_status()
            await asyncio.sleep(wait)
            continue
        if link.ok() == "back":
            log_sync("jam: connection to the hub is back; the jam continues")
        jam_save_status()
        JAM["offset"] = ytm_jam.clock_offset(t0, t1, float(view.get("now") or t1))
        JAM["rev"], JAM["view"] = int(view.get("rev") or 0), view
        jam_host_skip(view)
        try:
            jam_apply_role(view, props)
            if view.get("role") == "member":
                await asyncio.to_thread(jam_follow, view, props)
        except YtmError as exc:
            log_sync(f"jam: {exc}")
            await asyncio.sleep(3)
        except (OSError, RuntimeError):
            pass          # mpv is busy or not up yet; the next round tries again
        except Exception as exc:  # noqa: BLE001 - a bug here must not end the jam loop silently: log it and go on
            dlog(f"jam: {exc.__class__.__name__}: {exc}")


def jam_lines(view: dict, me: str) -> list[str]:
    """The jam as plain lines (ytm jam status, and the J box in the viewer)."""
    role = view.get("role") or "none"
    if role == "none":
        out = ["not in a jam. Host one with: ytm jam start"]
    elif role == "pending":
        out = [f"asked to join jam {view.get('code')} on {view.get('host') or 'the host'}; waiting for the host to accept"]
    else:
        host, members = view.get("host") or "?", list(view.get("members") or [])
        out = [f"jam {view.get('code')}: {'you host it' if role == 'host' else 'hosted by ' + host}; "
               f"listening: {', '.join([host] + members)} ({len(members) + 1} devices)"]
        if (view.get("settings") or {}).get("radio"):
            out.append(f"RADIO: {view['settings'].get('station') or 'station'}" + (" (guests only request songs)" if role == "host" else " (you can request songs)"))
        st = view.get("state") or {}
        if st.get("vid") or st.get("title"):
            out.append(f"now: {st.get('title') or st.get('vid')} ({st.get('state')}, {mmss(st.get('pos') or 0)}/{mmss(st.get('duration') or 0)})")
        else:
            out.append("now: nothing playing yet (start something on the host with ytm play)")
        q = view.get("queue") or []
        need = ytm_jam.votes_needed(len(members), int(view.get("vote") or 0))
        out.append(f"queue: {len(q)} track(s), {'locked by the host' if view.get('locked') else 'anyone may add'}; "
                   + ("anyone may skip" if need == 0 else f"skip needs {need} vote(s)"))
        if role == "host" and view.get("pending"):
            out.append("waiting for you to accept: " + ", ".join(view["pending"]) + "  (ytm jam accept <name>)")
    if view.get("note"):
        out.append("note: " + str(view["note"]))
    return out


def jam_status_lines() -> list[str]:
    cfg = sync_cfg()
    if not cfg:
        return ["jam needs the sync service (ytm sync setup)"]
    return jam_lines(sync_req("GET", "/v1/jam/status?device=" + quote(cfg["device"], safe=""), None, 4, cfg), cfg["device"])


def jam_post(op: str, body: dict | None = None) -> dict:
    cfg = sync_cfg()
    if not cfg:
        raise YtmError("jam needs the sync service (ytm sync setup)")
    return sync_req("POST", f"/v1/jam/{op}", dict(body or {}, device=cfg["device"]), 6, cfg)


def jam_get_view() -> tuple[str, dict]:
    cfg = sync_cfg()
    if not cfg:
        raise YtmError("jam needs the sync service (ytm sync setup)")
    return cfg["device"], sync_req("GET", "/v1/jam/status?device=" + quote(cfg["device"], safe=""), None, 4, cfg)


def jam_open_list() -> list[dict]:
    cfg = sync_cfg()
    if not cfg:
        return []
    return sync_req("GET", "/v1/jam/list", None, 4, cfg).get("jams") or []


RELAY_GUEST_CMD = RUN / "relay-guest-cmd.json"     # the viewer or CLI asks the guest bridge to vote: {"op": "vote", "seq": n}


def jam_skip_msg(r: dict) -> str:
    if r.get("withdrawn"):
        return f"vote withdrawn: {r.get('votes')} of {r.get('needed')} needed"
    return "skipped" if r.get("skipped") else f"vote counted: {r.get('votes')} of {r.get('needed')} needed"


def relay_guest_joined() -> bool:
    return bool(relay_guest_cfg()) and (load_json(RELAY_GUEST_STATUS) or {}).get("state") == "joined"


def relay_guest_remove(idx: int, vid: str, title: str, wait: float = 7.0) -> str:
    """A public guest asks to remove a song: the guest bridge sends it, the room passes it to the host's player. Returns what to show."""
    seq = int(time.time() * 1000)
    save_json(RELAY_GUEST_CMD, {"op": "remove", "seq": seq, "idx": int(idx), "vid": vid})
    end = time.time() + wait
    while time.time() < end:
        res = (load_json(RELAY_GUEST_STATUS) or {}).get("remove_result")
        if isinstance(res, dict) and res.get("seq") == seq:
            return remove_text(str(res.get("status") or ""), str(res.get("title") or title), str(res.get("msg") or ""))
        time.sleep(0.15)
    RELAY_GUEST_CMD.unlink(missing_ok=True)
    raise YtmError("no answer from the public jam (is the player here running and connected?); try again")


def jam_role_now() -> str:
    """host | member | guest | none, asked fresh (the CLI has no viewer cache): a public room first, then the sync hub."""
    if relay_host_cfg():
        return "host"
    if relay_guest_joined():
        return "guest"
    try:
        role = jam_get_view()[1].get("role")
    except YtmError:
        return "none"
    return role if role in ("host", "member") else "none"


def jam_remove_request(idx: int, vid: str, title: str) -> str:
    """Ask to remove queue position idx (a video id guards against a stale position) in the jam this machine is in, as a guest of
    a public jam or a member of a local one. Your own song goes at once; someone else's waits for the host."""
    role = jam_role_now()
    if role == "guest":
        return relay_guest_remove(idx, vid, title)
    if role == "member":
        cfg = sync_cfg()
        r = sync_req("POST", "/v1/jam/remove", {"device": cfg["device"], "index": idx, "vid": vid}, 6, cfg)
        return remove_text("asked" if r.get("waiting") else "removed", title)
    raise YtmError("you are not a member of a jam (the host removes songs from the queue directly)")


def relay_guest_vote(wait: float = 6.0, withdraw: bool = False) -> dict:
    """A public guest's skip: the guest bridge (in the player) sends the vote and reports what the room answered."""
    seq = int(time.time() * 1000)
    save_json(RELAY_GUEST_CMD, {"op": "vote", "seq": seq, "withdraw": bool(withdraw)})
    end = time.time() + wait
    while time.time() < end:
        res = (load_json(RELAY_GUEST_STATUS) or {}).get("vote_result")
        if isinstance(res, dict) and res.get("seq") == seq:
            return {"skipped": bool(res.get("skipped")), "votes": res.get("n"), "needed": res.get("needed"), "withdrawn": bool(res.get("withdrawn"))}
        time.sleep(0.15)
    RELAY_GUEST_CMD.unlink(missing_ok=True)
    raise YtmError("no answer from the public jam (is the player here running and connected?); try again")


def jam_member_role() -> str:
    """The jam role of this machine as far as local state knows: a viewer's last read of the hub, or the player's own."""
    if relay_guest_joined():
        return "guest"
    role = JAM["role"] if JAM["role"] in ("host", "member") else (JAM_VIEW_CACHE.get("role") or "none")
    return role if role in ("host", "member") else "none"


def jam_skip_try() -> str | None:
    """The skip key, in a jam: a member or public guest casts a vote and gets the message to show; None when this is
    not a case for a vote (no jam, or the host, who skips at once), so the caller just moves to the next track."""
    role = jam_member_role()
    if role == "guest":
        return jam_skip_msg(relay_guest_vote())
    if role != "member":
        return None
    cfg = sync_cfg()
    if not cfg:
        return None
    return jam_skip_msg(sync_req("POST", "/v1/jam/skip", {"device": cfg["device"]}, 6, cfg))


def relay_push_settings(changes: dict, wait: float = 5.0) -> None:
    """Send settings to the running public jam through the bridge and wait until the room reports them back (its roster); an
    error when it does not, so nothing says "applied" that is not."""
    relay_want_set(changes)
    save_json(RELAY_CMD, {"op": "settings", "settings": changes})
    end = time.time() + wait
    while time.time() < end:
        st = (load_json(RELAY_STATUS) or {}).get("settings")
        st = st if isinstance(st, dict) else {}
        if all(st.get(k) == v for k, v in changes.items()):
            return
        time.sleep(0.2)
    RELAY_CMD.unlink(missing_ok=True)
    raise YtmError("the public jam did not confirm the change (is the player here running and connected?)")


def audio_line(au: dict) -> str:
    n, kb = int(au.get("listeners") or 0), int(au.get("kbps") or 128)
    return f"Background audio: {n} guest{'s' if n != 1 else ''} on the stream, about {n * kb} kbps upload ({n} x {kb})"


def radio_default_station() -> str:
    return f"{jam_host_name()} radio"[:40]


def radio_start(seed: list[str], quiet: bool = True) -> str:
    """Start a station on this machine: a mix from the seed song (or link), else from the playing song, else from the last song in the
    history; then radio mode on for the jam (guests only request, the refill never stops). Returns a line to show."""
    import contextlib
    import io
    seed = [x for x in seed if x]
    if not seed:
        vid, _ = current_track() if daemon_alive() else ("", 0.0)
        if vid:
            seed = ["current"]
        else:
            rows = hist_run("SELECT vid FROM plays ORDER BY started DESC LIMIT 1")
            if not rows:
                raise YtmError('a station needs a seed: play something first, or  ytm jam start --radio "song or link"')
            seed = [rows[0][0]]
    with contextlib.redirect_stdout(io.StringIO()) if quiet else contextlib.nullcontext():
        cmd_mix(seed)
    label = " ".join(seed)
    station = (f"{label[:30]} radio" if seed != ["current"] and not looks_like_target(label) else radio_default_station())[:40]
    jam_apply_settings({"radio": True, "station": station})
    return f"Radio mode on: {station}. Guests request songs, you accept them; the station keeps going by itself."


def radio_file_set(on: bool, station: str = "") -> None:
    """Radio mode on this machine: the marker file the player reads (the autoplay refill is forced on while it exists)."""
    if on:
        RUN.mkdir(parents=True, exist_ok=True)
        save_json(RADIO_MODE_FILE, {"station": (station or radio_default_station())[:40], "at": time.time()})
    else:
        RADIO_MODE_FILE.unlink(missing_ok=True)


def radio_public_settings(on: bool, station: str = "") -> dict:
    """The room settings for radio mode on or off in a public jam. On: guests' adds become requests (the add rule is forced to
    approval); the rules in effect before are kept and come back when it ends."""
    rs = (load_json(RELAY_STATUS) or {}).get("settings")
    rs = rs if isinstance(rs, dict) else {}
    if on:
        if not radio_mode_on():
            save_json(RADIO_PREV_FILE, {"add": rs.get("add", True), "review": bool(rs.get("review", False)), "auto": bool(rs.get("auto", False))})
        station = (station or radio_station() or radio_default_station())[:40]
        radio_file_set(True, station)
        return {"radio": True, "station": station, "add": True, "review": True}
    prev = load_json(RADIO_PREV_FILE)
    prev = prev if isinstance(prev, dict) else {"add": True, "review": False, "auto": False}
    RADIO_PREV_FILE.unlink(missing_ok=True)
    radio_file_set(False)
    return {"radio": False, "station": "", "add": bool(prev.get("add", True)), "review": bool(prev.get("review", False)), "auto": bool(prev.get("auto", False))}


def jam_apply_settings(body: dict) -> None:
    """Push settings (add, insert, ai, search, vote, locked) into the live jam: the hub of a local jam, or the room of a public
    one (which tells every guest at once). Returns only once the jam confirmed them; raises YtmError otherwise."""
    if relay_host_cfg():
        out: dict = {}
        for k, v in body.items():
            if k == "add":
                if radio_mode_on():            # a station: guests request, whatever the add rule says
                    continue
                out["add"], out["review"] = v != "host", v == "approval"
            elif k == "vote":
                out["vote"] = max(1, int(v))
            elif k == "locked":
                out["locked"] = bool(v)
            elif k == "audio":
                if v and relay_base():
                    raise YtmError("Background audio needs the built-in tunnel relay: a Worker relay cannot run ffmpeg")
                if v and not ffmpeg_path():
                    raise YtmError("Background audio needs ffmpeg on this machine (Linux: apt install ffmpeg; Windows: winget install ffmpeg)")
                out["audio"] = bool(v)
            elif k == "audio_max":
                out["audio_max"] = max(1, min(50, int(v)))
            elif k == "radio":
                out.update(radio_public_settings(bool(v), str(body.get("station") or "")))
            elif k == "auto":
                out["auto"] = bool(v)
            elif k == "station":
                if "radio" not in body:
                    out["station"] = str(v)[:40]
            elif k == "search":
                out["search"] = bool(v)
            elif k == "ai":
                out["ask"] = v == "host"
            elif k == "insert":
                config_set_value("jam.insert", str(v))        # the bridge reads it for every song a guest adds
                if cfg_insert_mode() != v:
                    raise YtmError("could not save where new songs go")
        if out:
            relay_push_settings(out)
        return
    if "audio" in body or "audio_max" in body:
        raise YtmError("Background audio is for public jams only (members of a local jam play the music themselves)")
    r = jam_post("settings", body)
    got = r.get("settings") if isinstance(r.get("settings"), dict) else {}
    if "radio" in body:
        radio_file_set(bool(body["radio"]), str(got.get("station") or body.get("station") or radio_default_station()))
    bad = [k for k, v in body.items() if got.get(k) != v and not (got.get("radio") and k in ("add", "insert"))]
    if bad:
        raise YtmError("the jam did not confirm: " + ", ".join(bad))


def jam_config_push(key: str, value) -> str | None:
    """After `ytm config set jam.vote|jam.insert`: when this machine hosts a live jam, apply the value to it. Returns a line to
    print, or None when no jam is running here."""
    field = {"jam.vote": "vote", "jam.insert": "insert"}.get(key)
    if not field:
        return None
    try:
        if not relay_host_cfg():
            try:
                if not sync_cfg() or jam_get_view()[1].get("role") != "host":
                    return None
            except YtmError:
                return None
        jam_apply_settings({field: value})
        return "applied to the running jam"
    except YtmError as exc:
        return f"saved, but the running jam did not take it: {exc}"


def jam_fetch(V) -> bool:
    """One read of this device's jam state, shared by the panel and the now-playing view. Keeps the connection line and the
    drop and return toasts in step, clears a join request that was accepted, and says when this device left the jam."""
    before = (V.jam_view or {}).get("role")
    V.jam_loaded_at = time.time()
    try:
        V.jam_me, view = jam_get_view()
    except YtmError as exc:
        if not V.jam_err:
            V.say("jam hub: connection dropped, reconnecting...")
        V.jam_err = str(exc)
        JAM_VIEW_CACHE.clear()
        return False
    if V.jam_err:
        V.say("connected to the jam hub again")
    V.jam_err = ""
    role = view.get("role")
    if role in ("host", "member") and V.jam_msg.startswith("Asked to join"):
        V.jam_msg = ""                 # accepted: the join request is over
    if before in ("host", "member") and role not in ("host", "member"):
        V.say("you are no longer in the jam" + (f": {view['note']}" if view.get("note") else ""))
    V.jam_view = view
    JAM_VIEW_CACHE.clear()
    JAM_VIEW_CACHE.update(view)
    return True


def jam_load(V) -> None:
    """Refresh what the Jam panel shows: this device's state and the open jams (a sync call, a few seconds at most)."""
    if jam_fetch(V):
        try:
            V.jam_jams = jam_open_list()
        except YtmError as exc:
            V.jam_err = str(exc)
    V.jam_sel = max(0, min(V.jam_sel, len(V.jam_jams) - 1))


JAM_DEFAULT_SETTINGS = {"add": "everyone", "insert": "end", "ai": "host", "search": True, "vote": 50, "locked": False, "radio": False, "station": "", "auto": False}
JAM_VOTE_STEPS = [0, 25, 50, 75, 100]


def jam_setting_values(V) -> dict:
    """The settings as shown: a jam's own values when in one, else what the next jam will start with."""
    v = V.jam_view or {}
    if relay_host_cfg():          # a public jam: the room's own settings, as the bridge last saw them
        rs = (load_json(RELAY_STATUS) or {}).get("settings")
        rs = rs if isinstance(rs, dict) else {}
        return dict(JAM_DEFAULT_SETTINGS, add="host" if not rs.get("add", True) else ("approval" if rs.get("review", True) else "everyone"),
                    insert=cfg_insert_mode(), vote=int(rs.get("vote", 50)), locked=bool(rs.get("locked", False)),
                    search=rs.get("search", True) is not False, ai="host" if rs.get("ask", True) is not False else "guest",
                    radio=bool(rs.get("radio")), station=str(rs.get("station") or ""), auto=bool(rs.get("auto")),
                    audio=bool(rs.get("audio")), audio_max=int(rs.get("audio_max") or 10))
    if v.get("role") in ("host", "member") and isinstance(v.get("settings"), dict):
        return dict(v["settings"])
    return dict(JAM_DEFAULT_SETTINGS, **V.jam_presettings)


def jam_public_check() -> None:
    """A public jam (anyone with the link) runs through a temporary Cloudflare quick tunnel by default (needs cloudflared), or
    through your own Worker relay when jam.relay is set."""
    if relay_base():
        return
    if not ytm_tunnel.find_cloudflared():
        raise YtmError("Public jam: " + ytm_tunnel.install_hint() + ". A local jam works now.")


def cmd_update_cloudflared(rest: list[str]) -> int:
    """ytm update-cloudflared [--if-missing]: download the official cloudflared into the ytm folder (what the installers run too).
    --if-missing does nothing when ytm already has one (its own copy, or one on PATH). Never touches a system cloudflared."""
    have = ytm_tunnel.find_cloudflared()
    if "--if-missing" in rest and have:
        print(f"cloudflared: {have} ({ytm_tunnel.cloudflared_version(have) or 'does not run'})")
        return 0
    try:
        path = ytm_tunnel.fetch_cloudflared(say=lambda m: print(m, flush=True))
    except RuntimeError as exc:
        print(f"cloudflared was not installed: {exc}. Public jams will say it is missing; local jams are not affected. "
              "Try again later with: ytm update-cloudflared", file=sys.stderr)
        return 1
    print(f"cloudflared: {path} ({ytm_tunnel.cloudflared_version(path)})")
    return 0


def offer_cloudflared_cli() -> None:
    """Before a public jam starts at the terminal: if cloudflared is missing, offer to download it now (y/N)."""
    if relay_base() or ytm_tunnel.find_cloudflared() or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return
    try:
        ans = input("cloudflared (needed for public jams) is not installed. Download it into the ytm folder now? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print()
        return
    if ans.strip().lower() in ("y", "yes"):
        cmd_update_cloudflared([])


def jam_quiet_refresh(V) -> None:
    """The jam state for the now-playing view while the panel is closed. Silent when there is no sync service."""
    if sync_cfg() is None:
        return
    jam_fetch(V)


def scrollback_note(V, text: str) -> None:
    """Print one line to the terminal's own scrollback from inside the viewer (which runs on the alternate screen): leave it,
    print, come back, and have the viewer redraw everything. Quietly nothing when stdout is not a terminal."""
    try:
        if not sys.stdout.isatty():
            return
        sys.stdout.write("\x1b[?1049l" + text + "\n\x1b[?1049h\x1b[?25l\x1b[2J")
        sys.stdout.flush()
        V.redraw = True
    except (OSError, ValueError):
        pass


def jam_do(V, op: str, body: dict | None = None) -> None:
    """One action from the Jam panel. The result (or the refusal) goes to the panel's message line."""
    role = (V.jam_view or {}).get("role")
    try:
        if op == "start":
            if (body or {}).get("kind") == "public":
                if not relay_base() and not ytm_tunnel.find_cloudflared() and ytm_tunnel.cloudflared_asset(platform.system(), platform.machine()):
                    V.jam_mode = "fetchcf"      # one-key prompt; y downloads it and then starts the jam
                    return
                jam_public_check()
                room = relay_start(int(jam_setting_values(V).get("vote", 50)))
                try:
                    ensure_daemon()           # the bridge runs inside the player
                except SystemExit:
                    pass
                V.jam_msg = "Public jam ready. The join link is below the box: C copies it, I shows the QR code."
                if (body or {}).get("radio"):
                    V.jam_msg += " " + radio_start([])
                scrollback_note(V, "ytm public jam join link: " + relay_join_link(room["code"]))
                jam_load(V)
                return
            vote = int(jam_setting_values(V).get("vote", 50))
            v = jam_post("start", {"vote": vote})
            code = v.get("code")
            for key, val in V.jam_presettings.items():
                if key == "vote":
                    continue
                jam_post("settings", {key: val})
            V.jam_presettings = {}
            V.jam_msg = f"Hosting a local jam now. Code {code}: others run ytm jam join {code}, or join from the Jam panel."
            if (body or {}).get("radio"):
                V.jam_msg += " " + radio_start([])
            elif not daemon_alive():
                V.jam_msg += " (ytm is not playing here yet: start something with ytm play)"
        elif op == "join":
            if not V.jam_jams:
                raise YtmError("no open jam to join (press S to host one here)")
            code = V.jam_jams[V.jam_sel]["code"]
            jam_post("join", {"code": code})
            V.jam_msg = f"Asked to join {code}. The host presses Y to accept."
        elif op == "leave":
            jam_post("leave")
            V.jam_msg = "Left the jam. If you were following, your own queue comes back paused."
        elif op == "end":
            if relay_host_cfg():
                relay_end()
                V.jam_msg = "Public jam ended. The link no longer works."
            elif role == "host":
                radio_file_set(False)
                jam_post("end")
                V.jam_msg = "Hosting stopped. The jam is over for everyone."
            else:
                raise YtmError("only the host can stop the jam (you are not hosting)")
        elif op in ("accept", "decline"):
            jam_post(op, body)
            V.jam_msg = f"{'Accepted' if op == 'accept' else 'Declined'} {body['member']}."
        elif op == "remove_decide":
            jam_post("remove_decide", body)
        elif op == "settings":
            if relay_host_cfg() or role in ("host", "member"):
                jam_apply_settings(body or {})      # raises unless the jam confirmed it
                V.jam_msg = "Applied: " + ", ".join(f"{k} {v}" for k, v in (body or {}).items())
            else:
                V.jam_presettings.update(body)
                V.jam_msg = "Saved. These apply when you host (S)."
        elif op == "rename":
            jam_post("rename", {"name": body["name"]})
            V.jam_msg = f"Renamed to {body['name'] or 'the default name'}."
    except YtmError as exc:
        V.jam_msg = str(exc)
    jam_load(V)


def jam_settings_step(V, key: str) -> dict | None:
    """The settings change one number key makes, or None for a key that changes nothing."""
    cur = jam_setting_values(V)
    if key == "1":
        return {"add": {"everyone": "host", "host": "approval"}.get(cur["add"], "everyone")}
    if key == "2":
        return {"insert": "next" if cur["insert"] == "end" else "end"}
    if key == "3":
        return {"ai": "guest" if cur["ai"] == "host" else "host"}
    if key == "4":
        return {"search": not cur["search"]}
    if key == "5":
        steps = JAM_VOTE_STEPS
        nxt = steps[(steps.index(cur["vote"]) + 1) % len(steps)] if cur["vote"] in steps else 50
        return {"vote": nxt}
    if key == "6":
        return {"locked": not cur["locked"]}
    if key == "7":
        return {"radio": not cur.get("radio")}
    if key == "8" and cur.get("radio"):
        return {"auto": not cur.get("auto")}
    if key == "9":
        return {"audio": not cur.get("audio")}
    return None


def queue_rows_safe() -> list[dict]:
    try:
        return queue_rows()
    except (OSError, RuntimeError):
        return []


def jam_up_next_lines(rows: list[dict], cur: int | None = None, limit: int = 5) -> list[str]:
    """The playing song and the next ones for the Jam panel, each with who added it: ["Up next:", "  Title (by name)", ...]."""
    if cur is None:
        cur = next((i for i, r in enumerate(rows) if r.get("current")), 0)
    nxt = rows[cur:cur + limit + 1]
    if not nxt:
        return []
    out = ["Playing and up next (who added it):"]
    for i, r in enumerate(nxt):
        by = str(r.get("by") or "")
        out.append(("  * " if i == 0 else "  - ") + str(r.get("title") or "?")[:60] + (f"  (by {by})" if by else ""))
    return out


def jam_panel_key(V, k: str, hooks: dict) -> bool:
    """Keys while the Jam panel is open (it takes the keys; q still quits outside a text entry)."""
    role = (V.jam_view or {}).get("role")
    if V.jam_mode == "rename":
        if k == "ENTER":
            V.jam_mode = "list"
            hooks["jam_do"]("rename", {"name": V.jam_name_input.strip()})
        elif k == "ESC":
            V.jam_mode = "list"
        elif k == "BACK":
            V.jam_name_input = V.jam_name_input[:-1]
        elif len(k) == 1 and k.isprintable() and len(V.jam_name_input) < 40:
            V.jam_name_input += k
        return False
    if V.jam_qr and k in ("i", "I", "ESC"):
        V.jam_qr = False
        return False
    if V.jam_qr and k in ("c", "C") and relay_host_cfg():
        write_clipboard(relay_join_link(relay_host_cfg()["code"]))
        return False
    if k == "CTRL_C" or (k in ("q", "Q") and V.jam_mode in ("list", "settings", "start")):
        V.jam_on = False
        return True
    if V.jam_mode == "fetchcf":
        V.jam_mode = "list"
        if k in ("y", "Y"):
            V.jam_msg = "Downloading cloudflared (about 40 MB) ..."
            def _go():
                try:
                    ytm_tunnel.fetch_cloudflared(say=lambda m: None)
                except RuntimeError as exc:
                    V.jam_msg = f"cloudflared was not installed: {exc}"
                    return
                hooks["jam_do"]("start", {"kind": "public"})
            threading.Thread(target=_go, daemon=True).start()
        else:
            V.jam_msg = "No public jam without cloudflared. A local jam works now."
        return False
    if V.jam_mode == "start":
        if k in ("1", "ENTER"):
            V.jam_mode = "list"
            hooks["jam_do"]("start", {"kind": "local", "radio": V.jam_radio})
        elif k == "2":
            V.jam_mode = "list"
            hooks["jam_do"]("start", {"kind": "public", "radio": V.jam_radio})
        elif k in ("r", "R"):
            V.jam_radio = not V.jam_radio
        elif k == "ESC":
            V.jam_mode = "list"
        return False
    if V.jam_mode == "settings":
        if k in ("ESC", "o", "O"):
            V.jam_mode = "list"
            return False
        body = jam_settings_step(V, k)
        if body is not None:
            hooks["jam_do"]("settings", body)
        return False
    # list mode
    if k in ("ESC", "J"):
        V.jam_on = False
        return False
    n = len(V.jam_jams)
    if k in ("UP", "k") and n:
        V.jam_sel = max(0, V.jam_sel - 1)
    elif k in ("DOWN", "j") and n:
        V.jam_sel = min(n - 1, V.jam_sel + 1)
    elif k == "ENTER":
        hooks["jam_do"]("join")
    elif k in ("s", "S"):
        V.jam_mode = "start"
    elif k in ("l", "L"):
        hooks["jam_do"]("leave")
    elif k in ("e", "E"):
        hooks["jam_do"]("end")
    elif k in ("o", "O"):
        V.jam_mode = "settings"
    elif k in ("i", "I") and relay_host_cfg():
        V.jam_qr = True
    elif k in ("c", "C") and relay_host_cfg():
        link = relay_join_link(relay_host_cfg()["code"])
        how = write_clipboard(link)
        V.jam_msg = ("Join link sent to the terminal's clipboard (if it does not paste, install wl-clipboard or xclip)."
                     if how == "terminal" else "Join link copied to the clipboard." if how
                     else "No clipboard tool found (Linux: wl-clipboard, xclip or xsel). Select the link below the box instead.")
    elif k in ("r", "R"):
        if role == "host":
            V.jam_mode = "rename"
            V.jam_name_input = str((V.jam_view or {}).get("name") or "")
        else:
            hooks["jam_load"]()
    elif k in ("y", "Y", "n", "N"):
        if relay_host_cfg():
            items = relay_waiting()
            V.jam_msg = relay_decide(items[0], k in ("y", "Y")) if items else "Nobody is waiting."
            return False
        waiting = (V.jam_view or {}).get("pending") or []
        if role == "host" and not waiting and (V.jam_view or {}).get("rasks"):
            hooks["jam_do"]("remove_decide", {"rid": V.jam_view["rasks"][0]["rid"], "on": k in ("y", "Y")})
            V.jam_msg = "Removing that song." if k in ("y", "Y") else "Kept the song."
        elif role != "host" or not waiting:
            V.jam_msg = "Nobody is waiting to join."
        else:
            hooks["jam_do"]("accept" if k in ("y", "Y") else "decline", {"member": waiting[0]})
    return False


# ---------------------------------------------------------------- the jam strip on the main viewer screen

STRIP_SIDE_MIN_COLS = 140     # from this width the strip is a column at the right; narrower, 1 to 3 lines above the footer
STRIP_SIDE_W = 50


def jam_strip_enabled() -> bool:
    try:
        v = setting_value("jam.strip")[0]
    except (KeyError, TypeError):
        return True
    return True if v is None else bool(v)


def jam_strip_data(V) -> dict | None:
    """What the strip shows, from the viewer's last reads (files of the public bridge, the hub view of a local jam), or None
    when this machine is not in a jam. {title, role, members, link, code, requests: [{kind, label, ...}], votes: (n, need) | None, settings: [str]}."""
    if V.target is not None or not jam_strip_enabled():
        return None
    pub = relay_host_cfg()
    if pub:
        st = load_json(RELAY_STATUS)
        st = st if isinstance(st, dict) else {}
        cfg = st.get("settings") if isinstance(st.get("settings"), dict) else {}
        vt = st.get("votes") if isinstance(st.get("votes"), dict) else {}
        add = "host only" if not cfg.get("add", True) else ("approval" if cfg.get("review", True) else "everyone")
        reqs = [dict(w, src="relay", label=relay_waiting_text(w)) for w in relay_waiting()]
        radio_s = ([f"RADIO: {cfg.get('station') or 'station'}" + (" (auto-accept)" if cfg.get("auto") else "")] if cfg.get("radio") else [])
        return {"title": "public jam", "role": "HOSTING (public)" + (" RADIO" if radio_s else ""), "members": len(relay_members()) + 1, "code": pub["code"], "link": relay_join_link(pub["code"]),
                "requests": reqs, "votes": (int(vt.get("n") or 0), int(vt.get("needed") or 0)) if vt.get("n") else None, "host": True,
                "settings": radio_s + [f"add: {add}", f"songs go: {'after the playing track' if cfg_insert_mode() == 'next' else 'end of the queue'}",
                                       f"skip votes: {cfg.get('vote', 50)}%", f"lock: {'on' if cfg.get('locked') else 'off'}", "AI requests: this computer"]}
    if relay_guest_joined():
        g = relay_guest_cfg() or {}
        gst = load_json(RELAY_GUEST_STATUS) or {}
        vt = gst.get("votes") or {}
        offer = gst.get("offer") if isinstance(gst.get("offer"), dict) and not gst["offer"].get("starting") else None
        reqs = [{"src": "offer", "kind": "offer", "label": f"{offer.get('from') or 'the host'} wants to hand you the jam"}] if offer else []
        return {"title": "public jam", "role": "LISTENING (public)", "members": 0, "code": g.get("code"), "link": "", "requests": reqs, "host": bool(offer), "offer": bool(offer),
                "votes": (int(vt.get("n") or 0), int(vt.get("needed") or 0)) if vt.get("n") else None, "settings": []}
    v = V.jam_view or {}
    role = v.get("role")
    if role not in ("host", "member"):
        return None
    sett = v.get("settings") if isinstance(v.get("settings"), dict) else {}
    members = list(v.get("members") or [])
    reqs = []
    if role == "host":
        reqs += [{"src": "hub", "kind": "join", "name": n, "label": f"{n} wants to join"} for n in v.get("pending") or []]
        reqs += [{"src": "hub", "kind": "add", "name": a.get("by") or "?", "label": f"{a.get('by') or '?'} asks to add: {a.get('title') or a.get('id')}"}
                 for a in v.get("asks") or []]
        reqs += [{"src": "hub", "kind": "remove", "rid": a.get("rid"), "name": a.get("by") or "?",
                  "label": f"{a.get('by') or '?'} asks to remove: {a.get('title') or a.get('vid')}"} for a in v.get("rasks") or []]
    n = int(v.get("skip_votes") or 0)
    radio_l = ([f"RADIO: {sett.get('station') or 'station'}" + (" (auto-accept)" if sett.get("auto") else "")] if sett.get("radio") else [])
    return {"title": str(v.get("name") or "a jam"), "role": ("HOSTING (local)" if role == "host" else "LISTENING (local)") + (" RADIO" if radio_l else ""), "members": len(members) + 1,
            "code": v.get("code"), "link": f"ytm jam join {v.get('code')}", "requests": reqs, "host": role == "host",
            "votes": (n, int(v.get("skip_needed") or 0)) if n else None, "voted": bool(v.get("skip_mine")),
            "settings": radio_l + [f"add: {sett.get('add', 'everyone')}", f"songs go: {'after the playing track' if sett.get('insert') == 'next' else 'end of the queue'}",
                         f"skip votes: {sett.get('vote', 50)}%", f"lock: {'on' if sett.get('locked') else 'off'}",
                         f"AI requests: {'this computer' if sett.get('ai', 'host') == 'host' else 'guests use their own'}"]}


def jam_strip_refresh(V, now_t: float) -> dict | None:
    """The strip data at most twice a second; a new request for the host flashes the strip and shows a toast."""
    if now_t - V.strip_cache[0] < 0.5:
        return V.strip_cache[1]
    data = jam_strip_data(V)
    V.strip_cache = (now_t, data)
    jam_notice_poll(V, now_t)
    if data is None:
        V.strip_seen = None
        return None
    reqs = data["requests"]
    keys = {(r["kind"], r.get("id") or r.get("name"), r.get("n"), r["label"]) for r in reqs}
    if V.strip_seen is not None and data["host"]:
        new = [r for r in reqs if (r["kind"], r.get("id") or r.get("name"), r.get("n"), r["label"]) not in V.strip_seen]
        if new:
            V.strip_flash = now_t + 4
            V.say(f"new request: {new[0]['label']}   (Y accept, X decline)")
    V.strip_seen = keys
    V.strip_sel = max(0, min(V.strip_sel, len(reqs) - 1))
    return data


def jam_strip_lines(s: dict, w: int, side: bool, color: bool, sel: int = 0, flash: bool = False, rows_max: int = 3) -> list[str]:
    """The strip as styled lines: a column `w` wide (side) or 1 to rows_max lines of width w."""
    B, R, DIM = ("\x1b[1m", "\x1b[0m", "\x1b[2m") if color else ("", "", "")
    REV = "\x1b[7m" if color else ""
    reqs = s.get("requests") or []
    head = f"JAM {s['role']}" + (f"  {s['members']} members" if s.get("members") else "")
    votes = (f"skip vote: {s['votes'][0]} of {s['votes'][1]}" + (" (yours; n again undoes it)" if s.get("voted") else "")) if s.get("votes") else ""
    if side:
        out = [(REV if flash else B) + fit(head, w) + R, fit(str(s.get("title") or ""), w)]
        if s.get("link"):
            out.append(fit(s["link"].replace("https://", "", 1) if s["link"].startswith("http") else s["link"], w))
            if s["link"].startswith("http"):
                out.append(DIM + "link above, C copies it" + R)
        out.append("")
        if s.get("host"):
            out.append(B + fit(f"Requests ({len(reqs)})" + ("   Y accept X decline Z next" if reqs else ""), w) + R)
            for i, r in enumerate(reqs[:5]):
                out.append(fit(("> " if i == sel else "  ") + r["label"], w))
            if len(reqs) > 5:
                out.append(DIM + f"  (+{len(reqs) - 5} more)" + R)
            if not reqs:
                out.append(DIM + "none waiting" + R)
            out.append("")
        if votes:
            out += [B + votes + R, ""]
        out += [fit(x, w) for x in s.get("settings") or []]
        return out
    line1 = head
    if s.get("link"):
        link = s["link"]
        room = w - swidth(line1) - 12
        short = link.replace("https://", "", 1)
        line1 += "   " + (("link " + short + ("  (C copies)" if link.startswith("http") else "")) if swidth(short) + 12 <= room else "link: C copies")
    out = [(REV if flash else B) + fit(line1, w) + R]
    if reqs and s.get("host"):
        r = reqs[min(sel, len(reqs) - 1)]
        out.append(fit(f"request {min(sel, len(reqs) - 1) + 1}/{len(reqs)}: {r['label']}   Y accept  X decline" + ("  Z next" if len(reqs) > 1 else ""), w))
    parts = ([votes] if votes else []) + list(s.get("settings") or [])
    if parts and len(out) < rows_max:
        out.append(DIM + fit(" | ".join(parts), w) + R)
    return out[:rows_max]


def vpad(s: str, w: int) -> str:
    """The styled text padded with spaces to w visible columns."""
    return s + " " * max(0, w - swidth(SGR_RE.sub("", s)))


def jam_strip_decide(V, yes: bool) -> None:
    """Y or X on the main screen: accept or decline the selected request (a thread: it may call the hub)."""
    data = V.strip_cache[1]
    reqs = (data or {}).get("requests") or []
    if not reqs or not data.get("host"):
        return
    r = reqs[min(V.strip_sel, len(reqs) - 1)]

    def work() -> None:
        try:
            if r["src"] == "offer":
                save_json(RELAY_GUEST_CMD, {"op": "offer", "yes": yes})
                V.say("accepted: starting your own public jam, the others follow you" if yes else "declined the hand-over")
            elif r["src"] == "relay":
                V.say(relay_decide(r, yes))
            elif r["kind"] == "remove":
                jam_post("remove_decide", {"rid": r.get("rid"), "on": yes})
                V.say(f"{'Removing' if yes else 'Kept'} the song {r['name']} asked to remove.")
            elif r["kind"] == "join":
                jam_post("accept" if yes else "decline", {"member": r["name"]})
                V.say(f"{'Accepted' if yes else 'Declined'} {r['name']}.")
            else:
                jam_post("approve", {"member": r["name"], "on": yes})
                V.say(f"{'Added' if yes else 'Dropped'} the song {r['name']} asked for.")
            V.strip_cache = (0.0, None)      # read it again at once
        except (YtmError, OSError) as exc:
            V.say(str(exc))
    threading.Thread(target=work, daemon=True).start()


def jam_wrap(lines: list[str], sel: int | None, width: int = 60) -> dict:
    """Wrap long panel lines to the narrow box (about 62 columns inside), so nothing is cut at the edge at any width.
    The highlighted row stays highlighted."""
    import textwrap
    out, new_sel = [], None
    for i, line in enumerate(lines):
        if sel == i:
            new_sel = len(out)
        parts = textwrap.wrap(line, width, subsequent_indent="  ", break_on_hyphens=False) if len(line) > width else [line]
        out.extend(parts or [""])
    return {"lines": out, "sel": new_sel}


def relay_waiting() -> list[dict]:
    """What a public jam waits on the host for, in one list: join requests first (from the room, through the bridge's status file),
    then song adds and AI suggestions (the bridge's asks file). Each: {kind: join|add, id, name, title, n}."""
    st = load_json(RELAY_STATUS)
    st = st if isinstance(st, dict) else {}
    out = [{"kind": "join", "id": str(p.get("id") or ""), "name": str(p.get("name") or "guest")}
           for p in st.get("pending") or [] if isinstance(p, dict) and p.get("id")]
    asks = load_json(RELAY_ASKS)
    for n, a in enumerate(asks if isinstance(asks, list) else []):
        if isinstance(a, dict):
            out.append({"kind": "remove" if a.get("kind") == "remove" else "add", "n": n, "name": str(a.get("by") or "guest"),
                        "title": str(a.get("title") or a.get("id") or "") + (f" - {a['artist']}" if a.get("artist") else "")})
    return out


def relay_members() -> list[dict]:
    st = load_json(RELAY_STATUS)
    return [m for m in (st or {}).get("members") or [] if isinstance(m, dict)] if isinstance(st, dict) else []


def relay_decide(item: dict, yes: bool) -> str:
    """Accept or decline one waiting item through the bridge. Returns what to tell the host."""
    if item["kind"] == "join":
        save_json(RELAY_CMD, {"op": "accept" if yes else "decline", "id": item["id"]})
        return f"{'Accepted' if yes else 'Declined'} {item['name']}."
    save_json(RELAY_CMD, {"op": "approve_add" if yes else "drop_add", "n": item["n"]})
    if item["kind"] == "remove":
        return f"{'Removing' if yes else 'Kept'}: {item['title']} ({item['name']} asked to remove it)."
    return f"{'Added' if yes else 'Dropped'}: {item['title']} (asked by {item['name']})."


def relay_pick(who: str, sub: str) -> dict:
    """A guest by name (or number in `ytm jam requests`, or the raw id) for accept, decline or kick. Returns {id, name}."""
    pool = ([{"id": w["id"], "name": w["name"]} for w in relay_waiting() if w["kind"] == "join"] if sub != "kick"
            else [{"id": str(m.get("id") or ""), "name": str(m.get("name") or "guest")} for m in relay_members()])
    for g in pool:
        if who.lower() in (g["name"].lower(), g["id"].lower()):
            return g
    if who.isdigit() and sub != "kick":
        items = relay_waiting()
        if 1 <= int(who) <= len(items) and items[int(who) - 1]["kind"] == "join":
            w = items[int(who) - 1]
            return {"id": w["id"], "name": w["name"]}
    raise YtmError(f"nobody called {who!r} here ({'waiting' if sub != 'kick' else 'in the jam'}: " + (", ".join(g["name"] for g in pool) or "nobody") + ")")


def relay_waiting_text(w: dict) -> str:
    if w["kind"] == "remove":
        return f"{w['name']} asks to remove: {w['title']}"
    return f"{w['name']} wants to join" if w["kind"] == "join" else f"{w['name']} asks to add: {w['title']}"


def jam_panel_lines(V, me: str) -> dict:
    """The Jam panel. Not in a jam: the host line first, then the open jams. Hosting: the name, the join code and the
    members first. Host settings (O) is its own screen. Returns {"lines": [...], "sel": highlighted line index or None}."""
    v = V.jam_view or {}
    role = v.get("role") or "none"
    lines = []
    if V.jam_err:
        lines.append("reconnecting... (" + V.jam_err + "; retrying)")
    members = list(v.get("members") or [])
    if V.jam_mode == "settings":
        vals = jam_setting_values(V)
        lines.append("Host settings (press the number to change it; Esc goes back)")
        lines.append("")
        lines.append(f"1  Who may add songs:  {vals['add']}   (everyone, host, approval)")
        lines.append(f"2  Where songs go:     {'after the playing track' if vals['insert'] == 'next' else 'end of the queue'}")
        lines.append(f"3  AI requests:        {'this computer' if vals['ai'] == 'host' else 'guests use their own'}")
        lines.append(f"4  Search for guests:  {'on' if vals['search'] else 'off'} (no login needed)")
        lines.append(f"5  Skip votes:         {vals['vote']}% of the others (0 = anyone skips at once)")
        lines.append(f"6  Lock the queue:     {'locked' if vals['locked'] else 'open'}")
        lines.append(f"7  Radio mode:         {'ON: ' + (vals.get('station') or 'station') if vals.get('radio') else 'off'}   (guests only request songs; you accept them)")
        if vals.get("radio"):
            lines.append(f"8  Auto-accept:        {'on (one queued request per guest)' if vals.get('auto') else 'off (you accept each request)'}")
        if relay_host_cfg():
            lines.append(f"9  Background audio:   {'on' if vals.get('audio') else 'off'}   (phones keep playing when locked; uses your upload, needs ffmpeg)")
        lines.append("")
        if role == "none" and not relay_host_cfg():
            lines.append("Not hosting yet: these are kept and used when you press S.")
        elif role != "host" and not relay_host_cfg():
            lines.append("Only the host can change these.")
        if V.jam_msg:
            lines.append(V.jam_msg)
        return jam_wrap(lines, None)
    if V.jam_mode == "start":
        lines.append("Start a jam. Which kind?")
        lines.append("1  Local jam: your own devices over your private network (Enter does this)")
        lines.append("2  Public jam: anyone with the link (temporary link, nothing to set up)")
        lines.append(f"R  Radio mode: {'ON (a station from the playing song; guests only request songs)' if V.jam_radio else 'off'}")
        lines.append("Esc goes back")
        if V.jam_msg:
            lines.append(V.jam_msg)
        return jam_wrap(lines, None)
    if V.jam_mode == "fetchcf":
        lines.append("A public jam needs cloudflared, which is not installed.")
        lines.append("Download it from Cloudflare into the ytm folder now? (about 40 MB, nothing else changes)")
        lines.append("y  download and start the public jam      any other key  cancel")
        return jam_wrap(lines, None)
    if V.jam_mode == "rename":
        lines.append("Rename the jam (Enter saves, Esc cancels):")
        lines.append(f"> {V.jam_name_input}_")
        return jam_wrap(lines, None)
    if relay_host_cfg() and V.jam_qr:
        lines.append("Public jam: scan this with a phone camera, or use the link below the box (C copies it). I goes back.")
        lines.append("")
        lines.extend(relay_qr_text(relay_host_cfg()["code"]).split("\n"))
        return dict(jam_wrap(lines, None), link=relay_join_link(relay_host_cfg()["code"]))
    if relay_host_cfg():
        lines.append("PUBLIC JAM: the join link is below the box   (C copies it, I shows the QR code)")
    pub = relay_host_cfg()
    if pub:
        role = "host"                 # the public jam lives in the relay and the bridge, not the hub: its state comes from the bridge's files
        mem = relay_members()
        wait = relay_waiting()
        stt = (load_json(RELAY_STATUS) or {}).get("settings") or {}
        lines.append(f"HOSTING (public): code {pub['code']}")
        if stt.get("radio"):
            lines.append(f"RADIO MODE: {stt.get('station') or 'station'}   (guests request songs; auto-accept {'on' if stt.get('auto') else 'off'}; O changes it)")
        lines.append("Members: " + (", ".join(str(m.get("name") or "guest") for m in mem) if mem else "none yet"))
        if wait:
            lines.append(f"Waiting for you ({len(wait)}):")
            for i, w in enumerate(wait[:6]):
                lines.append(("> " if i == 0 else "  ") + relay_waiting_text(w))
            if len(wait) > 6:
                lines.append(f"  (+{len(wait) - 6} more)")
            lines.append("Y accept the first   N decline it")
        else:
            lines.append("Nobody is waiting. Join requests and song requests show here.")
        lines.append("Who may add: " + ("everyone" if stt.get("add", True) and not stt.get("review", True) else "approval needed" if stt.get("add", True) else "host only"))
        lines.append("Lock: " + ("on" if stt.get("locked") else "off"))
        if stt.get("audio"):
            au = (load_json(RELAY_STATUS) or {}).get("audio") or {}
            lines.append(audio_line(au))
        lines += jam_up_next_lines(queue_rows_safe())
        pv = (load_json(RELAY_STATUS) or {}).get("votes") or {}
        if pv.get("n"):
            lines.append(f"Skip vote open: {pv.get('n')} of {pv.get('needed')} needed")
    elif role == "host":
        lines.append(f"HOSTING: {v.get('name') or 'your jam'}   code {v.get('code')}")
        if (v.get("settings") or {}).get("radio"):
            lines.append(f"RADIO MODE: {v['settings'].get('station') or 'station'}   (guests request songs; auto-accept {'on' if v['settings'].get('auto') else 'off'}; O changes it)")
        lines.append(f"Join: ytm jam join {v.get('code')}   (or pick it in the Jam list on another device)")
        lines.append("Members: " + (", ".join(members) if members else "none yet"))
        if v.get("pending"):
            lines.append(f'{v["pending"][0]} wants to join.   Y accept   N decline' + (f"   (+{len(v['pending']) - 1} more)" if len(v["pending"]) > 1 else ""))
        elif v.get("rasks"):
            ra = v["rasks"][0]
            lines.append(f'{ra.get("by")} asks to remove: {ra.get("title") or ra.get("vid")}.   Y accept   N decline'
                         + (f"   (+{len(v['rasks']) - 1} more)" if len(v["rasks"]) > 1 else ""))
    elif role == "member":
        lines.append(f"LISTENING: {v.get('name') or 'a jam'} hosted by {v.get('host')}   code {v.get('code')}")
        if (v.get("settings") or {}).get("radio"):
            lines.append(f"Radio: {v['settings'].get('station') or 'station'}   (you can request songs; the host accepts them)")
        lines.append("Members: " + ", ".join([v.get("host") or "?"] + members))
    elif role == "pending":
        lines.append(f'Waiting: asked to join {v.get("code")} on "{v.get("host")}"; the host accepts or declines.')
    elif relay_guest_joined():
        g = relay_guest_cfg() or {}
        lines.append(f"LISTENING (public jam as a guest): code {g.get('code')}")
        gv = (load_json(RELAY_GUEST_STATUS) or {}).get("votes") or {}
        if (load_json(RELAY_GUEST_STATUS) or {}).get("radio"):
            lines.append(f"Radio: {(load_json(RELAY_GUEST_STATUS) or {}).get('radio')}   (you can request songs; the host accepts them)")
        lines += jam_up_next_lines(queue_rows_safe())
        if gv.get("n"):
            lines.append(f"Skip vote open: {gv.get('n')} of {gv.get('needed')} needed" + ("  (you voted)" if gv.get("mine") else ""))
    else:
        # two lines, so the whole sentence also fits the narrow box (about 62 columns inside)
        lines.append("Not in a jam. Press S to start one (host),")
        lines.append("or pick a jam below and press Enter to join.")
    if role in ("host", "member") and not pub:
        st = v.get("state") or {}
        if st.get("title") or st.get("vid"):
            lines.append(f"Playing: {st.get('title') or st.get('vid')} ({st.get('state')}, {mmss(st.get('pos') or 0)}/{mmss(st.get('duration') or 0)})")
        else:
            lines.append("Playing: nothing yet")
        add_mode = {"everyone": "everyone", "host": "host only", "approval": "approval needed"}.get(
            (v.get("settings") or {}).get("add", "everyone"), "everyone")
        lines.append(f"Queue: {len(v.get('queue') or [])} track(s)")
        lines += jam_up_next_lines([dict(title=q.get("title") or q.get("id") or "", by=q.get("by") or "") for q in v.get("queue") or []], int(v.get("index") or 0))
        lines.append(f"Who may add: {add_mode}")
        lines.append("Lock: " + ("on (the host adds; members cannot)" if v.get("locked") else "off"))
        if v.get("skip_votes"):
            lines.append(f"Skip vote open: {v['skip_votes']} of {v.get('skip_needed')} needed")
    lines.append("")
    lines.append("[O] Host settings" + (f"   (add: {jam_setting_values(V)['add']}, skips: {jam_setting_values(V)['vote']}%)"))
    lines.append("")
    if role != "host" and role != "member":
        lines.append("Open jams on your devices:")
    sel_line = None
    if not V.jam_jams and role not in ("host", "member"):
        lines.append("   none right now")
    for i, j in enumerate(V.jam_jams):
        if role in ("host", "member") and j.get("code") == v.get("code"):
            continue
        mark = "(yours)" if j.get("host") == V.jam_me else ""
        what = f"{j.get('title')} ({j.get('state')})" if j.get("title") else "nothing playing"
        row = f"{'>' if i == V.jam_sel else ' '} {j['code']}  {j.get('name') or 'hosted by ' + j['host']}, {j['members'] + 1} device(s)  {what} {mark}".rstrip()
        if i == V.jam_sel:
            sel_line = len(lines)
        lines.append(row)
    lines.append("")
    if V.jam_msg:
        lines.append(V.jam_msg)
    if V.msg and time.time() < V.msg_until:       # toasts (connection, kicks) show here too: the panel covers the status line
        lines.append("> " + V.msg)
    if role == "host":
        lines.append("E stop hosting   R rename   O settings")
        lines.append("Y accept   N decline   Esc close")
    elif role == "member":
        lines.append("L leave   Enter join another   O settings   Esc close")
    else:
        lines.append("S host from this song   Enter join   O settings   Esc close")
    out = jam_wrap(lines, sel_line)
    if relay_host_cfg():
        out["link"] = relay_join_link(relay_host_cfg()["code"])
    return out


def cmd_jam(rest: list[str]) -> int:
    sub = rest[0] if rest else "status"
    args = rest[1:]
    if sub == "join" and args and (parse_public_link(args[0]) or "://" in args[0]):
        return cmd_jam_join_link(args[0])
    if sub == "join" and args and (relay_host_cfg() or {}).get("code") == args[0]:
        raise YtmError("this machine hosts that public jam; others join with the link " + relay_join_link(args[0]))
    if sub == "remove":
        if not args or not args[0].isdigit():
            raise YtmError("usage: ytm jam remove <queue number>   (your own song goes at once; someone else's is a request the host answers)")
        if relay_guest_cfg() and not relay_guest_joined():
            raise YtmError("you have not been let into the public jam yet")
        if jam_role_now() == "host":
            raise YtmError("you host this jam: remove songs yourself with  ytm remove <number>")
        n = int(args[0])
        q = jam_queue_now()
        if not 1 <= n <= len(q):
            raise YtmError(f"the queue has {len(q)} song(s); pick a number from ytm queue")
        print(jam_remove_request(n - 1, q[n - 1]["id"], q[n - 1]["title"]))
        return 0
    if sub in ("skip", "unskip") and relay_guest_cfg():
        if not relay_guest_joined():
            raise YtmError("you have not been let into the public jam yet")
        r = relay_guest_vote(withdraw=(sub == "unskip"))
        print("you had no vote to withdraw" if sub == "unskip" and not r.get("withdrawn") else jam_skip_msg(r))
        return 0
    if relay_guest_cfg() and sub in ("leave", "status", "show"):
        g = relay_guest_cfg()
        if sub == "leave":
            relay_guest_set(None)
            print("left the public jam (your own queue comes back, paused)")
        else:
            stt = load_json(RELAY_GUEST_STATUS) or {}
            print(f"public jam {g['code']} ({g['url']}): {stt.get('state', 'starting')}" + (f" ({stt['error']})" if stt.get("error") else ""))
            if stt.get("radio"):
                print(f"Radio: {stt['radio']} (you can request songs with ytm jam add; the host accepts them)")
        return 0
    cfg = sync_cfg()
    if not cfg and not (relay_host_cfg() and sub in ("requests", "accept", "decline", "kick", "approve-add", "end", "status", "show", "transfer", "audio")):
        raise YtmError(f"jam needs the sync service; set it up first (ytm sync setup). Settings file: {SYNC_FILE}")
    me = (cfg or {}).get("device", "")

    def post(op: str, body: dict | None = None) -> dict:
        return sync_req("POST", f"/v1/jam/{op}", dict(body or {}, device=me), 6, cfg)

    if sub == "audio":
        if not relay_host_cfg():
            raise YtmError("background audio is for public jams you host (ytm jam start --public)")
        if args and args[0] in ("on", "off"):
            jam_apply_settings({"audio": args[0] == "on"})
            print("background audio " + ("on: guests can switch to an MP3 stream that keeps playing when their phone is locked (uses your upload)" if args[0] == "on" else "off"))
        elif args and args[0] == "max" and len(args) > 1 and args[1].isdigit():
            jam_apply_settings({"audio_max": int(args[1])})
            print(f"at most {int(args[1])} guests on the audio stream")
        else:
            st = load_json(RELAY_STATUS) or {}
            print(("on: " + audio_line(st.get("audio") or {})) if (st.get("settings") or {}).get("audio") else "off (ytm jam audio on | off | max N)")
        return 0
    if sub in ("status", "show") and relay_host_cfg():
        print(f"hosting a public jam, code {relay_host_cfg()['code']}: {relay_join_link(relay_host_cfg()['code'])}")
        if radio_mode_on():
            print(f"RADIO: {radio_station()} (guests only request songs; turn it off in the Jam panel, host settings 7)")
        _rst = load_json(RELAY_STATUS) or {}
        if (_rst.get("settings") or {}).get("audio"):
            print(audio_line(_rst.get("audio") or {}))
        mem = relay_members()
        print("members: " + (", ".join(str(m.get("name") or "guest") for m in mem) or "none yet"))
        for w in relay_waiting():
            print("waiting: " + relay_waiting_text(w))
        return 0
    if sub in ("status", "show"):
        for line in jam_lines(sync_req("GET", "/v1/jam/status?device=" + quote(me, safe=""), None, 6, cfg), me):
            print(line)
        st = load_json(JAM_STATUS)
        if isinstance(st, dict) and isinstance(st.get("link"), dict):
            link = st["link"]
            print(f"connection: {link.get('state')}" + ("" if link.get("state") == "ok" else " (reconnecting)"))
            for ev in (link.get("events") or [])[-5:]:
                print(f"  {time.strftime('%H:%M:%S', time.localtime(ev.get('t') or 0))}  {ev.get('what')}")
        return 0
    if sub == "start":
        radio, seed = False, []
        if "--radio" in args:
            i = args.index("--radio")
            radio = True
            seed = [a for a in args[i + 1:] if not a.startswith("--")]
            args = args[:i] + [a for a in args[i + 1:] if a.startswith("--")]
        v = setting_value("jam.vote")[0]
        if "--public" in args:
            offer_cloudflared_cli()
            jam_public_check()
            room = relay_start(int(50 if v is None else v))
            ensure_daemon()               # the bridge runs inside the player
            print(f"public jam ready. Join link: {relay_join_link(room['code'])}")
            print(relay_qr_text(room["code"]))
            print("Scan the code with a phone camera to open the join page.")
            print("anyone with the link can listen and ask for songs; you approve adds (ytm jam approve-add) and joins (ytm jam accept)")
            if (relay_host_cfg() or {}).get("tunnel_pid"):
                print("the link is temporary: it stops when you run ytm jam end, when ytm quits here, or after 30 minutes with nothing happening")
            if radio:
                print(radio_start(seed, quiet=False))
            return 0
        vote = int(50 if v is None else v)
        view = post("start", {"vote": vote})
        print(f"jam {view.get('code')} started. Others ask to join with: ytm jam join {view.get('code')}")
        print(f"accept them here with: ytm jam accept <name>   (skips: " + ("anyone at once" if vote == 0 else f"{vote}% of the others must vote") + ")")
        if radio:
            print(radio_start(seed, quiet=False))
        elif not daemon_alive():
            print("note: ytm is not playing on this machine; start something with ytm play and the jam follows it")
        return 0
    if sub == "list" or (sub == "join" and not args):
        jams = sync_req("GET", "/v1/jam/list", None, 6, cfg).get("jams") or []
        if not jams:
            if sub == "join":
                raise YtmError("no open jam right now (the host starts one with: ytm jam start)")
            print("no open jam")
            return 0
        for i, j in enumerate(jams, 1):
            print(f"{i}. {j['code']}  hosted by {j['host']}  {j['members'] + 1} device(s)  " + (j["title"] + f" ({j['state']})" if j["title"] else "nothing playing"))
        if sub == "list":
            return 0
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise YtmError("usage: ytm jam join <code>   (or run this in a terminal to pick from the list above)")
        pick = input("join which number (Enter to cancel): ").strip()
        if not pick:
            return 0
        if not pick.isdigit() or not 1 <= int(pick) <= len(jams):
            raise YtmError("not a number from the list")
        args = [jams[int(pick) - 1]["code"]]
    if sub == "join":
        view = post("join", {"code": args[0]})
        print(f"asked to join jam {view.get('code')} on {view.get('host')}. On {view.get('host')}, accept with: ytm jam accept {me}")
        return 0
    if sub == "requests" and not relay_host_cfg():
        v = jam_get_view()[1]
        if v.get("role") != "host":
            raise YtmError("only the host of a jam has requests")
        k = 0
        for n in v.get("pending") or []:
            k += 1
            print(f"{k}. {n} wants to join   (ytm jam accept {n})")
        for a in v.get("asks") or []:
            k += 1
            print(f"{k}. {a.get('by')} asks to add: {a.get('title') or a.get('id')}   (approve in the Jam panel)")
        for i, a in enumerate(v.get("rasks") or [], 1):
            print(f"remove request {i}: {a.get('by')} asks to remove: {a.get('title') or a.get('vid')}   (ytm jam accept {i} | decline {i})")
        if not k and not v.get("rasks"):
            print("nobody is waiting")
        return 0
    if sub == "requests" and relay_host_cfg():
        items = relay_waiting()
        if not items:
            print("nobody is waiting (no join requests, no song requests)")
        for i, w in enumerate(items, 1):
            print(f"{i}. {relay_waiting_text(w)}" + ("   (ytm jam accept " + w["name"] + ")" if w["kind"] == "join" else f"   (ytm jam approve-add {w['n'] + 1})"))
        mem = relay_members()
        if mem:
            print("in the jam: " + ", ".join(str(m.get("name") or "guest") for m in mem))
        return 0
    if sub in ("accept", "decline", "kick", "approve-add") and relay_host_cfg() and not args and sub in ("accept", "decline"):
        waiting = relay_waiting()
        first = next((w for w in waiting if w["kind"] == "join"), waiting[0] if waiting else None)
        if first is None:
            raise YtmError("nothing is waiting (no join, add or remove request)")
        print(relay_decide(first, sub == "accept"))
        return 0
    if sub in ("accept", "decline", "kick", "approve-add"):
        if not args:
            raise YtmError(f"usage: ytm jam {sub} <device or number>" if sub != "approve-add" else "usage: ytm jam approve-add <number in the list>")
        if relay_host_cfg() and sub in ("accept", "decline") and args[0].isdigit():
            items = relay_waiting()
            if 1 <= int(args[0]) <= len(items) and items[int(args[0]) - 1]["kind"] != "join":
                print(relay_decide(items[int(args[0]) - 1], sub == "accept"))
                return 0
        if not relay_host_cfg() and sub in ("accept", "decline") and args[0].isdigit():
            rq = (jam_get_view()[1].get("rasks") or [])
            if 1 <= int(args[0]) <= len(rq):
                r0 = rq[int(args[0]) - 1]
                post("remove_decide", {"rid": r0["rid"], "on": sub == "accept"})
                print(f"{'removing' if sub == 'accept' else 'kept'}: {r0['title']} ({r0['by']} asked to remove it)")
                return 0
        if relay_host_cfg() and sub != "approve-add":
            who = relay_pick(args[0], sub)
            save_json(RELAY_CMD, {"op": sub, "id": who["id"]})      # a public room: the bridge tells the relay
            print(f"{sub} sent to the public room: {who['name']}")
            return 0
        if sub == "approve-add":
            save_json(RELAY_CMD, {"op": "approve_add", "n": int(args[0]) - 1})
            print(f"approved song {args[0]} (it joins the queue)")
            return 0
        post(sub, {"member": args[0]})
        print(f"{sub}ed {args[0]}" if sub != "decline" else f"declined {args[0]}")
        return 0
    if sub in ("lock", "unlock"):
        post("lock", {"on": sub == "lock"})
        print("queue locked: only the host adds songs" if sub == "lock" else "queue open: anyone in the jam may add songs")
        return 0
    if sub == "add":
        if not args:
            raise YtmError("usage: ytm jam add <search words, link or video id>")
        hits = resolve(" ".join(args), 1)
        if not hits:
            raise YtmError("nothing found for that")
        h = hits[0]
        vid = h.get("id") or vid_of(h.get("url") or "")
        if not vid:
            raise YtmError("that has no video id")
        title = f"{h.get('title') or vid}" + (f" - {h['artist']}" if h.get("artist") else "")
        view = post("add", {"vid": vid, "title": title})
        print(f"added to the jam queue: {title} ({len(view.get('queue') or [])} in the jam queue)")
        return 0
    if sub == "transfer":
        if not relay_host_cfg():
            raise YtmError("transfer is for public jams you host (a local jam keeps its host on the sync service)")
        if args and args[0] == "--cancel":
            save_json(RELAY_CMD, {"op": "cancel_offer"})
            print("hand-over cancelled")
            return 0
        if not args:
            raise YtmError("usage: ytm jam transfer <member name> | --cancel   (only ytm members can take over; they get 60 s to accept)")
        RELAY_XFER.unlink(missing_ok=True)
        save_json(RELAY_CMD, {"op": "offer", "name": " ".join(args)})
        shown, end = "", time.time() + 140
        while time.time() < end:
            st = load_json(RELAY_XFER) or {}
            state = st.get("state") or ""
            if state != shown:
                shown = state
                print({"offered": f"offered the jam to {st.get('to')}; waiting for them to accept (60 s)", "accepted": "accepted; they are starting their own public jam",
                       "moved": "everyone was sent to the new link; stepping down", "done": f"done: you are now a member of {st.get('to')}'s jam"}.get(state, state), flush=True)
            if state == "failed":
                raise YtmError(str(st.get("error") or "the hand-over failed"))
            if state in ("declined", "expired", "cancelled"):
                raise YtmError(f"the hand-over was {state}" + (f": {st['reason']}" if st.get("reason") else "") + "; you are still the host")
            if state == "done":
                return 0
            time.sleep(0.5)
        raise YtmError("no answer from the bridge (is the player running here?)")
    if sub in ("skip", "unskip"):
        r = post(sub)
        if r.get("withdrawn"):
            print("vote withdrawn" + f": {r.get('votes')} of {r.get('needed')} needed to skip")
        elif sub == "unskip":
            print("you had no vote to withdraw")
        else:
            print("skipped" if r.get("skipped") else f"vote counted: {r.get('votes')} of {r.get('needed')} needed to skip")
        return 0
    if sub == "leave":
        view = post("leave")
        print("left the jam (if you were following, your own queue comes back, paused)" if view.get("role") == "none" else "left")
        return 0
    if sub == "end":
        public = bool(relay_host_cfg())
        if public:
            relay_end()
            print("public jam ended (the link no longer works)")
            if not cfg:
                return 0
        radio_file_set(False)
        try:
            post("end")
            print("jam ended")
        except YtmError:
            if not public:
                raise
        return 0
    raise YtmError("usage: ytm jam [start [--public] [--radio [seed]] | join [code] | accept|decline|kick <device or request number> | lock | unlock | add <song> | remove <queue number> | audio [on|off|max N] | skip | unskip | leave | end | status | list]")


# ---------------------------------------------------------------- public jam: the host's bridge to the relay (ytm_relay.py)

RELAY_STATUS = RUN / "relay-status.json"   # pending guests and the room's members, for the viewer and `ytm jam status`
RELAY_ASKS = RUN / "relay-asks.json"       # songs guests asked to add, waiting for the host (approval mode)
RELAY_WANT = RUN / "relay-want.json"       # what the host chose for the room's rules ({"code", "settings"}): the bridge enforces it and re-sends it until the room confirms
RELAY_CMD = RUN / "relay-cmd.json"         # host decisions for the bridge: {"op": "accept"|"decline"|"kick"|"lock"|"unlock", "id": ...}


def relay_base() -> str:
    try:
        return str(setting_value("jam.relay")[0] or "")
    except (KeyError, TypeError):
        return ""


def relay_host_cfg() -> dict | None:
    """The room this machine hosts: {url, code, secret}. The secret is the host's bearer token for the relay; it lives in
    sync.json (mode 600) and is never printed."""
    v = read_sync_raw().get("relay_host")
    if not (isinstance(v, dict) and v.get("code") and v.get("secret") and v.get("url")):
        return None
    if v.get("tunnel_pid") and not _pid_alive(int(v["tunnel_pid"])):     # the temporary tunnel is gone, so is the jam
        raw = read_sync_raw()
        raw.pop("relay_host", None)
        write_sync_raw(raw)
        RELAY_STATUS.unlink(missing_ok=True)
        return None
    return v


def relay_start(vote: int = 50) -> dict:
    """Make a public room on the relay and remember it as this machine's room. Returns the room (code, settings)."""
    base = relay_base()
    if not base:
        return tunnel_start(vote)
    room = ytm_relay.create_room(base, {"approval": True, "review": False, "add": True, "listen": True, "vote": vote, "max": 10, "locked": False})
    raw = read_sync_raw()
    raw["relay_host"] = {"url": base, "code": room["code"], "secret": room["secret"]}
    write_sync_raw(raw)
    return room


TUNNEL_STATUS = RUN / "jam-tunnel.json"     # progress of the tunnel process: {state, url, port, pid, error}


def tunnel_start(vote: int = 50, settings: dict | None = None, preapproved: dict | None = None) -> dict:
    """The default public jam: a relay on this machine (127.0.0.1, random port) behind a Cloudflare quick tunnel. Both live in one
    detached process that ends with the jam. The room's secret goes to that process on stdin and into sync.json, never to a command line."""
    if relay_host_cfg():
        raise YtmError("a public jam is already running here (ytm jam end stops it)")
    if not ytm_tunnel.find_cloudflared():
        raise YtmError(ytm_tunnel.install_hint())
    RUN.mkdir(parents=True, exist_ok=True)
    TUNNEL_STATUS.unlink(missing_ok=True)
    code, secret = ytm_tunnel.new_code(), ytm_tunnel.new_secret()
    base_settings = {"approval": True, "review": False, "add": True, "listen": True, "vote": max(1, min(100, vote)), "max": 10, "locked": False}
    spec = json.dumps({"code": code, "secret": secret, "settings": dict(base_settings, **(settings or {})),
                       "preapproved": preapproved or {}})
    log = open(LOG, "ab")
    kw: dict = {"creationflags": 0x8 | 0x200 | 0x08000000} if WIN else {"start_new_session": True}
    exe = sys.executable
    if WIN and Path(exe).with_name("pythonw.exe").is_file():
        exe = str(Path(exe).with_name("pythonw.exe"))
    proc = subprocess.Popen([exe, os.path.abspath(__file__), "_jamtunnel", str(TUNNEL_STATUS)], env=tool_env(), stdin=subprocess.PIPE,
                            stdout=log, stderr=log, close_fds=True, **kw)
    try:
        proc.stdin.write(spec.encode())
        proc.stdin.close()
    except OSError:
        pass
    st: dict = {}
    for _ in range(160):
        time.sleep(0.25)
        st = load_json(TUNNEL_STATUS) or {}
        if st.get("state") in ("up", "failed", "ended") or proc.poll() is not None:
            break
    if st.get("state") != "up" or not st.get("url") or not st.get("port"):
        tunnel_kill(st.get("pid") or proc.pid)
        raise YtmError("Public jam: the tunnel did not start (" + str(st.get("error") or "no answer from cloudflared") + ")")
    raw = read_sync_raw()
    raw["relay_host"] = {"url": f"http://127.0.0.1:{st['port']}", "code": code, "secret": secret,
                         "public_url": st["url"], "tunnel_pid": int(st["pid"])}
    write_sync_raw(raw)
    return {"code": code}


def tunnel_kill(pid: int | None) -> None:
    if not pid or not _pid_alive(int(pid)):
        return
    try:
        if WIN:
            subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"], capture_output=True, timeout=10, creationflags=0x08000000)
        else:
            os.kill(int(pid), 15)
    except (OSError, subprocess.SubprocessError):
        pass


# ---------------------------------------------------------------- host transfer (public jams)
RELAY_XFER = RUN / "relay-xfer.json"    # host side: {state: offered|accepted|moved|declined|expired|cancelled|failed, to, until, error}
XFER = {"to": "", "name": "", "tokens": {}, "until": 0.0, "state": ""}
XFER_OFFER_S = 60.0


def xfer_status(**kw) -> None:
    kw["updated"] = time.time()
    try:
        save_json(RELAY_XFER, kw)
    except OSError:
        pass


def relay_xfer_offer(link, name: str) -> None:
    """Host bridge: offer the jam to the ytm member `name`. One ticket per member (and one for this machine) is made now; they
    travel only to the room, the new room and each member, never to a screen."""
    mem = next((m for m in relay_members() if str(m.get("name") or "").lower() == name.lower()), None)
    if not mem:
        return xfer_status(state="failed", error=f"{name} is not in the jam")
    if not mem.get("ytm"):
        return xfer_status(state="failed", error=f"{mem.get('name')} joined from a browser; only ytm members can take over a jam")
    if XFER["state"] in ("offered", "accepted"):
        return xfer_status(state="failed", error="a hand-over is already in progress (ytm jam transfer --cancel)")
    tokens = {str(m["id"]): secrets.token_urlsafe(12) for m in relay_members() if m.get("id")}
    tokens["__host__"] = secrets.token_urlsafe(12)
    rs = (load_json(RELAY_STATUS) or {}).get("settings")
    XFER.update(to=str(mem["id"]), name=str(mem.get("name")), tokens=tokens, until=time.time() + XFER_OFFER_S, state="offered")
    link.send({"t": "relay", "to": XFER["to"], "msg": {"t": "offer", "from": (sync_cfg() or {}).get("device") or socket.gethostname().split(".")[0],
                                                      "tokens": tokens, "settings": rs if isinstance(rs, dict) else {}, "ttl": XFER_OFFER_S}})
    xfer_status(state="offered", to=XFER["name"], until=XFER["until"])


def relay_xfer_tick(link) -> None:
    """Called from the bridge loop: the offer lapses after 60 s."""
    if XFER["state"] in ("offered", "accepted") and time.time() > XFER["until"] + (XFER_OFFER_S if XFER["state"] == "accepted" else 0):
        link.send({"t": "relay", "to": XFER["to"], "msg": {"t": "cancel"}})
        XFER["state"] = "expired"
        xfer_status(state="expired", to=XFER["name"])


def relay_xfer_from_guest(link, f: dict) -> None:
    msg = f.get("msg") if isinstance(f.get("msg"), dict) else {}
    if f.get("id") != XFER["to"] or XFER["state"] not in ("offered", "accepted"):
        return
    kind = msg.get("t")
    if kind == "decline":
        XFER["state"] = "declined"
        xfer_status(state="declined", to=XFER["name"], reason=str(msg.get("reason") or "")[:120])
    elif kind == "accept":
        XFER["state"] = "accepted"
        XFER["until"] = time.time()          # now they start their own room: allow up to another minute for it
        xfer_status(state="accepted", to=XFER["name"])
    elif kind == "ready":
        parsed = parse_public_link(str(msg.get("url") or ""))
        if not parsed:
            XFER["state"] = "failed"
            return xfer_status(state="failed", error="the new host sent a bad link")
        base, code = parsed
        XFER["state"] = "confirming"
        xfer_status(state="confirming", to=XFER["name"])
        threading.Thread(target=relay_xfer_move, args=(base, code, XFER["tokens"].get("__host__", "")), daemon=True, name="relay-xfer").start()


def relay_link_answers(url: str, secs: float = 45.0, get=None, sleep=time.sleep) -> bool:
    """Does the new link answer from here yet? A fresh trycloudflare address often needs 10 to 30 s before it resolves anywhere."""
    import urllib.request
    end = time.time() + secs
    while True:
        try:
            if get:
                if get(url):
                    return True
            else:
                req = urllib.request.Request(url, headers={"User-Agent": "ytm-player"})
                with urllib.request.urlopen(req, timeout=6) as r:
                    if r.status == 200:
                        return True
        except (OSError, ValueError):
            pass
        if time.time() >= end:
            return False
        sleep(2.0)


def relay_xfer_move(base: str, code: str, ticket: str) -> None:
    """Tell the room to move everyone, but only once the new link answers: otherwise browsers land on a DNS error page. A new host whose
    link never answers leaves this machine the host."""
    try:
        if not relay_link_answers(f"{base}/r/{code}"):
            XFER["state"] = "failed"
            xfer_status(state="failed", to=XFER["name"], error="the new host's link did not answer within 45 s; you are still the host")
            RELAY_OUT.append({"t": "relay", "to": XFER["to"], "msg": {"t": "cancel"}})
            return
        RELAY_OUT.append({"t": "move", "url": f"{base}/r/{code}", "tokens": XFER["tokens"]})
        XFER["state"] = "moved"
        xfer_status(state="moved", to=XFER["name"])
    except Exception as exc:  # noqa: BLE001 - always end in a clear state
        XFER["state"] = "failed"
        xfer_status(state="failed", to=XFER["name"], error=f"the hand-over stopped: {exc.__class__.__name__}")
        return
    relay_xfer_finish(base, code, ticket)


def relay_step_down() -> None:
    """This machine is no longer the host: forget the room (and its files), leave the tunnel to end with the room a minute from now."""
    cfg = relay_host_cfg() or {}
    raw = read_sync_raw()
    raw.pop("relay_host", None)
    write_sync_raw(raw)
    for f in (RELAY_STATUS, RELAY_ASKS, RELAY_WANT):
        f.unlink(missing_ok=True)
    radio_file_set(False)
    RADIO_PREV_FILE.unlink(missing_ok=True)
    pid = cfg.get("tunnel_pid")
    if pid:                                   # the tunnel ends with its room (60 s after the move); this is only the safety net
        t = threading.Timer(MOVED_GRACE_SAFETY_S, tunnel_kill, [pid])
        t.daemon = True
        t.start()


MOVED_GRACE_SAFETY_S = 75.0


def relay_xfer_finish(base: str, code: str, ticket: str) -> None:
    """The old host steps down: it follows the new link as a member (its own ticket lets it in). The old room stays up for a minute for
    browsers that are slow to find the new address. Always ends in "done" or "failed", whatever goes wrong on the way."""
    state, err = "failed", ""
    try:
        time.sleep(4.0)                       # the room has told everyone
        name = (sync_cfg() or {}).get("device") or socket.gethostname().split(".")[0] or "host"
        relay_step_down()
        relay_guest_set({"url": base, "code": code, "name": name[:24], "xt": ticket})
        state = "done"
    except Exception as exc:  # noqa: BLE001
        err = f"stepping down failed: {exc.__class__.__name__}"
        dlog(f"relay: {err}: {exc}")
    finally:
        xfer_status(state=state, to=XFER["name"], **({"error": err} if err else {}))
        XFER["state"] = ""


def relay_end() -> None:
    cfg = relay_host_cfg()
    if not cfg:
        return
    try:
        link = ytm_relay.HostLink(cfg["url"], cfg["code"], cfg["secret"], timeout=6)
        link.send({"t": "end"})
        link.close()
    except (ytm_relay.RelayError, OSError):    # the room may be gone already (after a hand-over it ends itself): nothing to tell it
        pass
    if cfg.get("tunnel_pid"):                  # the temporary tunnel and its relay stop with the jam
        for _ in range(20):
            if not _pid_alive(int(cfg["tunnel_pid"])):
                break
            time.sleep(0.25)
        tunnel_kill(cfg["tunnel_pid"])
        for _ in range(40):                    # let it stop cloudflared and tidy up before anything new starts
            if not _pid_alive(int(cfg["tunnel_pid"])):
                break
            time.sleep(0.25)
    raw = read_sync_raw()
    raw.pop("relay_host", None)
    write_sync_raw(raw)
    RELAY_STATUS.unlink(missing_ok=True)
    radio_file_set(False)
    RADIO_PREV_FILE.unlink(missing_ok=True)


def relay_join_link(code: str) -> str:
    cfg = relay_host_cfg()
    base = (cfg or {}).get("public_url") or relay_base()
    return f"{str(base).rstrip('/')}/r/{code}"


def relay_qr_text(code: str) -> str:
    """The join link as a QR code drawn with terminal characters (ytm_qr.py), for the CLI and the Jam panel."""
    return ytm_qr.render(ytm_qr.encode(relay_join_link(code)), border=2)


def relay_write_status(pending, members, settings, votes=None, audio=None) -> None:
    save_json(RELAY_STATUS, {"pending": pending, "members": members, "settings": settings, "votes": votes or {}, "audio": audio or {}, "updated": time.time()})


def ffmpeg_path() -> str | None:
    return ytm_tunnel.find_ffmpeg()


AUDIO_URLS: dict[str, tuple[str, float]] = {}


def relay_audio_url(vid: str) -> None:
    """The room asks for the media address of the playing song (for the background audio stream): yt-dlp resolves it here, on the
    host's own connection, and it goes back to the room, which hands it to ffmpeg on this machine. Runs in a thread."""
    if not VID_RE_PY.match(vid):
        return
    ent = AUDIO_URLS.get(vid)
    url = ent[0] if ent and time.time() - ent[1] < 1200 else ""
    if not url:
        try:
            r = subprocess.run([ytdlp_path(), "--no-warnings", "-f", "bestaudio[ext=m4a]/bestaudio", "-g", f"https://www.youtube.com/watch?v={vid}"],
                               capture_output=True, text=True, timeout=45, env=tool_env())
        except (OSError, subprocess.SubprocessError):
            return
        lines = [x for x in r.stdout.splitlines() if x.startswith("https://")]
        if r.returncode != 0 or not lines:
            dlog(f"relay: background audio could not resolve {vid}")
            return
        url = lines[0]
        AUDIO_URLS[vid] = (url, time.time())
        if len(AUDIO_URLS) > 30:
            AUDIO_URLS.pop(next(iter(AUDIO_URLS)))
    RELAY_OUT.append({"t": "audio_url", "vid": vid, "url": url})


def spawn(fn, *args) -> None:
    """Run fn(*args) in a background thread (tests replace this to run it inline)."""
    threading.Thread(target=fn, args=args, daemon=True, name=getattr(fn, "__name__", "bg")).start()


def relay_add_vetted(item: dict, name: str, gid: str, radio: bool = False) -> None:
    """A guest's song under the rule "everyone" (or a radio request with auto-accept): a quick availability check, then into the
    queue (or the guest is told it is gone). Radio: after the playing song, and only one queued request per guest."""
    if radio:
        q = jam_queue_now()
        cur = next((i for i, x in enumerate(q) if x.get("current")), -1)
        if any(x["by"] == name for x in q[max(cur, 0) + 1:]):
            if gid:
                RELAY_OUT.append({"t": "notify", "to": gid, "msg": "You already have a request waiting in the queue; request another once it has played"})
            return
    if vet_available(item["id"]) is False:
        dlog(f"relay: {name}'s song is not available; not queued")
        if gid:
            RELAY_OUT.append({"t": "notify", "to": gid, "msg": f"{item['title'] or item['id']} is not available, skipped"})
        return
    enqueue_item(item, "playnext" if radio or radio_mode_on() else ("add" if cfg_insert_mode() == "end" else "playnext"), name)
    if radio and gid:
        RELAY_OUT.append({"t": "notify", "to": gid, "msg": f"{item['title'] or 'Your song'} was accepted, it plays next", "status": "accepted", "vid": item["id"]})
    dlog(f"relay: {name} added a song (add rule: everyone)")


def relay_handle(link, f: dict) -> None:
    """One frame from the room. Only jam state and requests come in; each is checked before anything happens here."""
    t = f.get("t")
    if t == "roster":
        relay_write_status(f.get("pending") or [], f.get("members") or [], f.get("settings") or {}, f.get("votes") if isinstance(f.get("votes"), dict) else {},
                           f.get("audio") if isinstance(f.get("audio"), dict) else {})
    elif t == "audio_need":
        spawn(relay_audio_url, str(f.get("vid") or ""))
    elif t == "from_guest":
        relay_xfer_from_guest(link, f)
    elif t == "skip":
        # enough guests voted: the room asks this player to move on
        threading.Thread(target=go_next, daemon=True, name="relay-skip").start()
    elif t == "add":
        vid = str(f.get("vid") or "")
        if not VID_RE_PY.match(vid):
            return
        item = {"id": vid, "url": watch_url(vid), "title": str(f.get("title") or "")[:200], "artist": str(f.get("artist") or "")[:200]}
        rs = (load_json(RELAY_STATUS) or {}).get("settings")
        if isinstance(rs, dict) and rs.get("radio") and rs.get("auto") and relay_rule("radio", False):
            # a station with auto-accept: the request goes straight in after the playing song (one queued request per guest)
            spawn(relay_add_vetted, item, str(f.get("name") or "guest")[:24], str(f.get("id") or ""), True)
            return
        if isinstance(rs, dict) and rs.get("add", True) and rs.get("review", True) is False:
            # the host's rule is "everyone": a song from search or from the AI goes straight into the queue
            spawn(relay_add_vetted, item, str(f.get("name") or "guest")[:24], str(f.get("id") or ""))
            return
        asks = load_json(RELAY_ASKS)
        asks = asks if isinstance(asks, list) else []
        asks.append({"id": vid, "title": item["title"], "artist": item["artist"], "by": str(f.get("name") or "guest")[:24], "at": time.time()})
        save_json(RELAY_ASKS, asks[-50:])
        dlog("relay: a guest asked to add a song (waiting for the host)")
    elif t == "remove":
        relay_remove_request(link, f)
    elif t == "embed_failed":
        dlog(f"embed: a guest's player says {f.get('vid')} cannot play ({f.get('code') or '?'} on {str(f.get('ua') or '?')[:24]})")
        embed_failed(str(f.get("vid") or ""))
    elif t == "askai":
        if not relay_rule("ask") or not relay_rule("add"):
            dlog("relay: refused a guest's AI request (the host turned it off)")
            RELAY_OUT.append({"t": "results", "to": f.get("id"), "rid": str(f.get("rid") or "")[:16], "items": [], "off": "the host turned off asking the AI"})
            return
        # the host's own gateway makes the suggestions; the token never leaves this machine and nothing is queued until the host approves
        threading.Thread(target=relay_suggest, args=(str(f.get("name") or "guest")[:24], str(f.get("text") or "")[:120],
                                                     str(f.get("id") or ""), str(f.get("rid") or "")[:16]),
                         daemon=True, name="relay-ask").start()
    elif t == "search":
        if not relay_rule("search"):
            dlog("relay: refused a guest's search (the host turned it off)")
            link.send({"t": "results", "to": f.get("from"), "rid": f.get("rid"), "items": [], "off": "the host turned search off"})
            return
        try:
            hits = search(str(f.get("q") or "")[:100], 5)
        except (OSError, RuntimeError, YtmError):
            hits = []
        items = [{"id": h.get("id") or "", "title": h.get("title") or "", "artist": h.get("artist") or "",
                  "duration": int(parse_time(str(h.get("duration") or "")))} for h in hits if h.get("id")]
        link.send({"t": "results", "to": f.get("from"), "rid": f.get("rid"), "items": items})


# ---------------------------------------------------------------- embeddable twins for browser guests

EMBED_ALT: dict[str, str] = {}       # video id -> embeddable twin id ("" = looked, none needed or none found)
EMBED_OK: dict[str, bool] = {}       # video id -> may be embedded in a web page
EMBED_PENDING: set[str] = set()
EMBED_QUEUE: "list[tuple]" = []
EMBED_BAD_WORDS = ("live", "cover", "remix", "karaoke", "reaction", "instrumental", "slowed", "sped up", "nightcore", "8d", "tutorial", "lesson")


def embeddable(vid: str) -> bool | None:
    """A hint whether the owner allows embedding (yt-dlp's playable_in_embed); None when it could not be asked. Cached per id.
    The truth is the guest page's own player: it reports error 101/150 (see embed_failed), and that wins over this hint."""
    if vid in EMBED_OK:
        return EMBED_OK[vid]
    try:
        r = subprocess.run([ytdlp_path(), "--skip-download", "--no-warnings", "--print", "%(playable_in_embed)s", f"https://www.youtube.com/watch?v={vid}"],
                           capture_output=True, text=True, timeout=40, env=tool_env())
    except (OSError, subprocess.SubprocessError):
        return None
    out = r.stdout.strip().splitlines()[-1:] or [""]
    if out[0] not in ("True", "False"):
        return None
    EMBED_OK[vid] = out[0] == "True"
    return EMBED_OK[vid]


def embed_kind(title: str, channel: str) -> int:
    """0 official music video, 1 lyric video, 2 audio upload, 9 anything else (live, cover, remix ... are never used)."""
    t = f" {title.lower()} "
    if "lyric" in t:
        return 1
    if "official" in t and any(w in t for w in ("video", " mv ", "m/v", "music video")) and "audio" not in t:
        return 0
    if "audio" in t or channel.lower().endswith("- topic"):
        return 2
    return 9


def pick_alternative(cands: list[dict], vid: str, title: str, dur: float, ok, allow_unknown: bool = False) -> tuple[str, str] | None:
    """The twin of a track that cannot be embedded: official music video first, then lyric video, then audio upload; each must
    be embeddable (ok(id) is True) and last as long as the original (3 s, or 8 s for tracks over 6 minutes). (id, kind) or None."""
    if dur <= 0:
        return None
    win = 3.0 if dur <= 360 else 8.0
    names = {0: "official video", 1: "lyric video", 2: "audio upload"}
    orig = title.lower()
    ranked = []
    for c in cands:
        cid, d = str(c.get("id") or ""), float(c.get("duration") or 0)
        if cid == vid or not VID_RE_PY.match(cid) or d <= 0 or abs(d - dur) > win:
            continue
        ct = str(c.get("title") or "")
        if any(w in ct.lower() and w not in orig for w in EMBED_BAD_WORDS):
            continue
        k = embed_kind(ct, str(c.get("channel") or ""))
        if k != 9:
            ranked.append((k, abs(d - dur), cid))
    for k, _gap, cid in sorted(ranked):
        r = ok(cid)
        if r is True or (r is None and allow_unknown):       # unknown only when a guest's player will check it anyway (and report a failure)
            return cid, names[k]
    return None


def embed_search(q: str, n: int = 8) -> list[dict]:
    """YouTube (not Music) search with yt-dlp, flat: id, title, channel, duration."""
    try:
        r = subprocess.run([ytdlp_path(), "--flat-playlist", "--dump-json", "--no-warnings", f"ytsearch{n}:{q}"], capture_output=True,
                           text=True, timeout=30, env=tool_env())
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in r.stdout.splitlines():
        try:
            j = json.loads(line)
        except ValueError:
            continue
        out.append({"id": j.get("id") or "", "title": j.get("title") or "", "channel": j.get("channel") or j.get("uploader") or "",
                    "duration": j.get("duration") or 0})
    return out


def embed_duration(vid: str) -> float:
    try:
        r = subprocess.run([ytdlp_path(), "--skip-download", "--no-warnings", "--print", "duration", f"https://www.youtube.com/watch?v={vid}"],
                           capture_output=True, text=True, timeout=30, env=tool_env())
        return float(r.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return 0.0


def embed_resolve(vid: str, title: str, artist: str, dur: float = 0.0, search=None, ok=None, length=None, force: bool = False) -> str:
    """The id browser guests should play for this track: "" when the real one embeds (or could not be checked), else a twin.
    Every substitution and every miss is logged. The checks are injectable for tests."""
    ok = ok or embeddable
    if not force and ok(vid) is not False:        # forced: a guest's own player said it cannot embed this one
        return ""
    dur = dur or (length or embed_duration)(vid)
    query = f"{title} {artist}".strip()
    found = None
    for q in (query, query + " official video"):
        found = pick_alternative((search or embed_search)(q), vid, title, dur, ok, allow_unknown=force)
        if found:
            break
    if found:
        dlog(f"embed: {vid} cannot be embedded, browser guests get {found[0]} ({found[1]})")
        return found[0]
    dlog(f"embed: {vid} cannot be embedded and no embeddable twin was found; browser guests skip it")
    return ""


EMBED_CACHE_MAX = 500
EMBED_TRIES: dict[str, int] = {}
EMBED_CTX: dict = {"queue": [], "vid": "", "dur": 0.0}


def embed_cache_file() -> Path:
    return RUN / "embed-cache.json"


def embed_cache_load() -> None:
    """Songs a guest's player once refused (and their twin, or "none"), kept across jams so the twin is ready the next time."""
    j = load_json(embed_cache_file())
    if isinstance(j, dict):
        for k, v in j.items():
            if VID_RE_PY.match(k) and (v == "none" or VID_RE_PY.match(str(v))):
                EMBED_ALT.setdefault(k, v)


def embed_cache_save() -> None:
    bad = {k: v for k, v in EMBED_ALT.items() if v}
    save_json(embed_cache_file(), dict(list(bad.items())[-EMBED_CACHE_MAX:]))


def embed_failed(vid: str) -> None:
    """A guest's player raised 101/150 for vid: queue a forced lookup (the track it belongs to, or the twin that failed too)."""
    if not VID_RE_PY.match(vid or "") or vid in EMBED_PENDING:
        return
    orig = vid
    for k, v in EMBED_ALT.items():
        if v == vid:
            orig = k              # the twin failed as well: look for another one
            EMBED_OK[vid] = False
    if EMBED_TRIES.get(orig, 0) >= 3:
        return
    EMBED_TRIES[orig] = EMBED_TRIES.get(orig, 0) + 1
    EMBED_OK[orig] = False
    item = next((x for x in EMBED_CTX["queue"] if x.get("id") == orig), None) or {}
    dur = float(EMBED_CTX["dur"] or 0) if EMBED_CTX["vid"] == orig else 0.0
    EMBED_PENDING.add(orig)
    EMBED_ALT.pop(orig, None)
    EMBED_QUEUE.insert(0, (orig, item.get("title") or "", item.get("artist") or "", dur, True))


def embed_want(loc: dict) -> None:
    """Ask for the playing track and the next two to be checked (once each; the worker thread does it)."""
    q, i = loc.get("queue") or [], int(loc.get("index") or 0)
    EMBED_CTX.update(queue=q, vid=loc.get("vid") or "", dur=float(loc.get("dur") or 0))
    for pos, it in enumerate(q[max(i, 0):max(i, 0) + 3]):
        vid = it.get("id") or ""
        if vid and vid not in EMBED_ALT and vid not in EMBED_PENDING:
            EMBED_PENDING.add(vid)
            EMBED_QUEUE.append((vid, it.get("title") or "", it.get("artist") or "", float(loc.get("dur") or 0) if pos == 0 and it.get("id") == loc.get("vid") else 0.0, False))


def embed_worker() -> None:
    try:
        embed_cache_load()
    except Exception:  # noqa: BLE001 - a bad cache file only means a cold start
        pass
    while True:
        if not EMBED_QUEUE:
            time.sleep(1.0)
            continue
        vid, title, artist, dur, force = EMBED_QUEUE.pop(0)
        try:
            alt = embed_resolve(vid, title, artist, dur, force=force)
            EMBED_ALT[vid] = alt or ("none" if force else "")
            if force:
                embed_cache_save()
        except Exception as exc:  # noqa: BLE001 - a failed lookup must not stop the worker
            dlog(f"embed: lookup for {vid} failed ({exc.__class__.__name__})")
            EMBED_ALT[vid] = ""
        EMBED_PENDING.discard(vid)
        if len(EMBED_ALT) > 2000:
            for k in list(EMBED_ALT)[:500]:
                EMBED_ALT.pop(k, None)


def relay_want_set(changes: dict) -> None:
    """Remember the host's choice for this room, so it holds even when the room has not confirmed it yet."""
    cfg = relay_host_cfg()
    if not cfg:
        return
    w = load_json(RELAY_WANT)
    s = dict(w.get("settings") or {}) if isinstance(w, dict) and w.get("code") == cfg["code"] else {}
    s.update(changes)
    save_json(RELAY_WANT, {"code": cfg["code"], "settings": s})


def relay_rule(key: str, default=True):
    """The host's rule for this room: what the host chose (kept here), else what the room reports back, else the default."""
    cfg = relay_host_cfg()
    w = load_json(RELAY_WANT)
    if cfg and isinstance(w, dict) and w.get("code") == cfg["code"] and key in (w.get("settings") or {}):
        return w["settings"][key]
    rs = (load_json(RELAY_STATUS) or {}).get("settings")
    return rs.get(key, default) if isinstance(rs, dict) else default


def relay_resync(link, state: dict) -> None:
    """When the room reports different rules than the host chose, say them again (at most every 5 s) until it agrees."""
    w = load_json(RELAY_WANT)
    cfg = relay_host_cfg()
    rs = (load_json(RELAY_STATUS) or {}).get("settings")
    if not (cfg and isinstance(w, dict) and w.get("code") == cfg["code"] and isinstance(rs, dict) and rs):
        return
    diff = {k: v for k, v in (w.get("settings") or {}).items() if rs.get(k) != v}
    if diff and time.time() - state.get("at", 0) >= 5:
        state["at"] = time.time()
        dlog(f"relay: the room's rules differ from the host's choice ({', '.join(sorted(diff))}); sending them again")
        link.send({"t": "settings", "settings": diff})


RELAY_OUT: list[dict] = []        # frames for the room made by helper threads; the bridge's loop sends them


def relay_suggest(by: str, text: str, gid: str = "", rid: str = "") -> None:
    """Runs in its own thread: the AI suggests songs for a guest's request. With a request id they go back to that guest as a
    result list (the guest's Add buttons then follow the room's add rule, like search results); without one (an older page)
    they wait in RELAY_ASKS as one suggestion for the host."""
    try:
        cfg = ai_cfg()
        title, wanted = ai_playlist(cfg, text, 5)
        found, _missed = resolve_suggestions(wanted)
    except (YtmError, OSError, RuntimeError, ValueError) as exc:
        dlog(f"relay: a guest's request could not be answered here ({exc})")
        return
    tracks = [{"id": h.get("id") or "", "title": h.get("title") or "", "artist": h.get("artist") or ""} for h in found if h.get("id")]
    if not tracks:
        if gid and rid:
            RELAY_OUT.append({"t": "results", "to": gid, "rid": rid, "items": []})
        return
    if gid and rid:
        RELAY_OUT.append({"t": "results", "to": gid, "rid": rid, "items": [dict(t, duration=0) for t in tracks[:12]]})
        dlog(f"relay: suggestions sent to the guest who asked ({len(tracks)} song{'s' if len(tracks) != 1 else ''})")
        return
    asks = load_json(RELAY_ASKS)
    asks = asks if isinstance(asks, list) else []
    asks.append({"kind": "suggest", "id": tracks[0]["id"], "title": f"Suggested for \"{text}\": {title or 'a playlist'}",
                 "artist": f"{len(tracks)} songs", "tracks": tracks, "by": by, "request": text, "at": time.time()})
    save_json(RELAY_ASKS, asks[-50:])
    dlog(f"relay: suggestions ready for a guest's request ({len(tracks)} song{'s' if len(tracks) != 1 else ''}); approve them with ytm jam approve-add")


def jam_queue_now() -> list[dict]:
    """This player's queue the way the room numbers it (songs with a video id), with who added each: [{id, title, by}]."""
    titles = read_meta().get("titles") or {}
    q = []
    for e in ipc(["get_property", "playlist"]) or []:
        vid = vid_of(e.get("filename") or "")
        if vid:
            q.append({"id": vid, "title": titles.get(vid) or e.get("title") or "", "current": bool(e.get("current"))})
    return queue_with_by(q)


def relay_remove_result(link, gid: str, vid: str, status: str, msg: str = "", title: str = "") -> None:
    link.send({"t": "remove_result", "to": gid, "vid": vid, "status": status, "title": title[:200], "msg": msg[:120]})


def relay_remove_request(link, f: dict) -> None:
    """A guest asks to remove the song at position idx (it must be video vid). A song the guest added goes at once; the host's or
    someone else's waits in the host's list (RELAY_ASKS, kind "remove"). The host's own queue decides; a stale position removes nothing."""
    gid, name, vid = str(f.get("id") or ""), str(f.get("name") or "guest")[:24], str(f.get("vid") or "")
    try:
        idx = int(f.get("idx"))
    except (TypeError, ValueError):
        return
    if not VID_RE_PY.match(vid):
        return
    if relay_rule("locked", False):
        return relay_remove_result(link, gid, vid, "refused", "the host locked the queue")
    if not relay_rule("add", True):
        return relay_remove_result(link, gid, vid, "refused", "only the host changes the queue here")
    q = jam_queue_now()
    if not (0 <= idx < len(q)) or q[idx]["id"] != vid:
        return relay_remove_result(link, gid, vid, "stale", "the queue changed, look again and retry")
    item = q[idx]
    title = item["title"] or vid
    own = item["by"] == name and name not in (jam_host_name(), "radio")
    if relay_rule("radio", False) and not own:
        return relay_remove_result(link, gid, vid, "refused", "on the radio you can only take back your own requests", title)
    if own:                                                                  # a guest may take back their own song
        ok = queue_remove_checked(idx, vid)
        dlog(f"relay: {name} removed their own song" if ok else "relay: a guest's own-song removal was stale")
        return relay_remove_result(link, gid, vid, "removed" if ok else "stale", "" if ok else "the queue changed, look again and retry", title)
    asks = load_json(RELAY_ASKS)
    asks = asks if isinstance(asks, list) else []
    if any(a.get("kind") == "remove" and a.get("gid") == gid and a.get("id") == vid for a in asks if isinstance(a, dict)):
        return relay_remove_result(link, gid, vid, "refused", "you already asked to remove that song")
    asks.append({"kind": "remove", "id": vid, "title": title, "artist": "", "by": name, "gid": gid, "idx": idx, "owner": item["by"], "at": time.time()})
    save_json(RELAY_ASKS, asks[-50:])
    dlog("relay: a guest asked to remove a song (waiting for the host)")
    relay_remove_result(link, gid, vid, "asked", "asked the host to remove it", title)


def relay_apply_cmd(link) -> None:
    """The host's decisions (written by `ytm jam accept|decline|kick|lock|unlock` and the viewer) go to the room."""
    cmd = load_json(RELAY_CMD)
    if not isinstance(cmd, dict):
        return
    RELAY_CMD.unlink(missing_ok=True)
    op = cmd.get("op")
    if op in ("accept", "decline", "kick") and isinstance(cmd.get("id"), str):
        link.send({"t": op, "id": cmd["id"][:32]})
    elif op == "settings" and isinstance(cmd.get("settings"), dict):
        link.send({"t": "settings", "settings": cmd["settings"]})
    elif op == "offer":
        relay_xfer_offer(link, str(cmd.get("name") or ""))
    elif op == "cancel_offer":
        if XFER["state"] in ("offered", "accepted"):
            link.send({"t": "relay", "to": XFER["to"], "msg": {"t": "cancel"}})
            XFER["state"] = "cancelled"
            xfer_status(state="cancelled", to=XFER["name"])
    elif op == "lock":
        link.send({"t": "lock", "on": True})
    elif op == "unlock":
        link.send({"t": "lock", "on": False})
    elif op == "drop_add":
        asks = load_json(RELAY_ASKS)
        asks = asks if isinstance(asks, list) else []
        n = int(cmd.get("n") or 0)
        if 0 <= n < len(asks):
            gone = asks.pop(n)
            save_json(RELAY_ASKS, asks)
            if gone.get("kind") == "remove":
                relay_remove_result(link, str(gone.get("gid") or ""), str(gone.get("id") or ""), "declined", "the host declined", str(gone.get("title") or ""))
            else:
                jam_tell_adder(str(gone.get("by") or ""), f"{gone.get('title') or 'Your request'} was declined", str(gone.get("id") or ""), "declined")
    elif op == "approve_add":
        asks = load_json(RELAY_ASKS)
        asks = asks if isinstance(asks, list) else []
        n = int(cmd.get("n") or 0)
        if 0 <= n < len(asks):
            ask = asks.pop(n)
            save_json(RELAY_ASKS, asks)
            if ask.get("kind") == "remove":
                try:
                    ok = queue_remove_checked(int(ask.get("idx")), str(ask.get("id") or ""))
                except (OSError, RuntimeError, TypeError, ValueError):
                    ok = False
                relay_remove_result(link, str(ask.get("gid") or ""), str(ask.get("id") or ""), "removed" if ok else "stale",
                                    "" if ok else "the queue changed, look again and retry", str(ask.get("title") or ""))
                return
            how = "playnext" if radio_mode_on() else ("add" if cfg_insert_mode() == "end" else "playnext")
            jam_tell_adder(str(ask.get("by") or ""), f"{ask.get('title') or 'Your request'} was accepted" + (", it plays next" if how == "playnext" else ""),
                           str(ask.get("id") or ""), "accepted")
            for tr in ask.get("tracks") or [ask]:           # a suggestion adds all its songs, in order
                enqueue_item({"id": tr["id"], "url": watch_url(tr["id"]), "title": tr.get("title") or "", "artist": tr.get("artist") or ""}, how,
                             str(ask.get("by") or "guest")[:24])


def cfg_insert_mode() -> str:
    try:
        return str(setting_value("jam.insert")[0] or "end")
    except (KeyError, TypeError):
        return "end"


# ---------------------------------------------------------------- joining a public jam as a guest (ytm jam join <link>)

RELAY_GUEST_STATUS = RUN / "relay-guest.json"   # what the guest bridge is doing: {state, code, host, updated}; read by `ytm jam join` and `ytm jam status`
LINK_PATH_RE = re.compile(r"^/r/([A-Za-z0-9]{6,40})/?$")


def parse_public_link(text: str) -> tuple[str, str] | None:
    """A public jam link (https://<host>/r/<room>, the trycloudflare address or a Worker relay) as (base url, room code), or
    None when it is not one. Plain http is accepted for loopback only (tests, a relay on this machine)."""
    from urllib.parse import urlparse
    try:
        u = urlparse(text.strip())
    except ValueError:
        return None
    m = LINK_PATH_RE.match(u.path or "")
    if not m or not u.hostname or u.username or u.password or u.query or u.fragment:
        return None
    if u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")):
        return None
    return f"{u.scheme}://{u.netloc}", m.group(1)


def relay_guest_cfg() -> dict | None:
    v = read_sync_raw().get("relay_guest")
    return v if isinstance(v, dict) and v.get("url") and v.get("code") else None


def relay_guest_set(v: dict | None) -> None:
    raw = read_sync_raw()
    if v is None:
        raw.pop("relay_guest", None)
    else:
        raw["relay_guest"] = v
    write_sync_raw(raw)


def relay_guest_status(**kw) -> None:
    kw["updated"] = time.time()
    try:
        save_json(RELAY_GUEST_STATUS, kw)
    except OSError:
        pass


AO_FAIL = {"at": 0.0}        # when this player last failed to start audio output (mpv: "audio output initialization failed")


def xfer_target_check() -> tuple[bool, str]:
    """Can this machine take over a jam? It must be able to play sound: a machine with no audio output (a server) would fail every track."""
    name = str((sync_cfg() or {}).get("device") or socket.gethostname().split(".")[0] or "this machine")[:24]
    if not has_audio_output():
        return False, f"{name} cannot play sound here: no audio output"
    if AO_FAIL["at"] and time.time() - AO_FAIL["at"] < 3600:
        return False, f"{name} cannot play sound here: its player could not start audio output"
    return True, ""


GUEST_XFER: dict = {"offer": None, "until": 0.0, "heir": False}


def relay_become_host(link, offer: dict) -> None:
    """The member that accepted the hand-over: start this machine's own public room (its own secret, the old host's tickets let the
    members in without a request, the settings carry over), tell the old host where it is, then leave the old room as a guest."""
    try:
        settings = {k: v for k, v in (offer.get("settings") or {}).items() if k in ("listen", "add", "review", "search", "ask", "vote", "locked", "max", "approval")}
        tickets = {t: "member" for k, t in (offer.get("tokens") or {}).items() if isinstance(t, str)}
        tunnel_start(int(settings.get("vote") or 50), settings, tickets)
        room = relay_host_cfg() or {}
        url = relay_join_link(room["code"])
        link.ws.send_json({"t": "to_host", "msg": {"t": "ready", "url": url}})
        time.sleep(1.0)
        relay_guest_set(None)             # the guest loop ends; this player's bridge now hosts the new room
        ensure_daemon()
    except Exception as exc:  # noqa: BLE001 - say why, tell the old host to stay
        dlog(f"relay: hand-over failed here: {exc}")
        try:
            link.ws.send_json({"t": "to_host", "msg": {"t": "decline"}})
        except Exception:  # noqa: BLE001
            pass
    finally:
        GUEST_XFER.update(offer=None, heir=False)


def relay_guest_thread(props: dict) -> None:
    """The guest bridge (daemon thread): joins the public room named in sync.json ("relay_guest"), waits for the host to accept,
    then plays the host's queue and position here with the same follower the sync jam uses. Reconnects with the room token;
    ends (and gives back this player's own queue, paused) when the host ends the room, declines or kicks, or `ytm jam leave` runs."""
    import ytm_relay
    fails = 0
    gone_since = 0.0
    joined_code = ""
    while True:
        cfg = relay_guest_cfg()
        if not cfg:
            if joined_code and relay_host_cfg():
                joined_code = ""          # this machine took over as the host: its player keeps the queue and keeps playing
                JAM["relay_guest"] = False
                JAM["role"] = "none"
                JAM_SAVED.unlink(missing_ok=True)
            elif joined_code:
                joined_code = ""
                JAM["relay_guest"] = False
                try:
                    jam_apply_role({"role": "none"}, props)
                except (OSError, RuntimeError, YtmError):
                    pass
            time.sleep(1.5)
            continue
        code = cfg["code"]
        try:
            link = ytm_relay.GuestLink(cfg["url"], code, timeout=10)
            link.hello(str(cfg.get("name") or "guest"), "both", str(cfg.get("token") or ""), xt=str(cfg.get("xt") or ""), client="ytm")
        except ytm_relay.RelayError as exc:
            fails += 1
            relay_guest_status(state="connecting", code=code, error=str(exc)[:120])
            gone_since = gone_since or time.time()
            if time.time() - gone_since > 600 and fails >= 5:      # ten minutes of nothing: the room is gone; do not retry for ever
                dlog(f"relay guest: the room {code} has been unreachable for 10 minutes ({exc}); leaving it")
                relay_guest_set(None)
                relay_guest_status(state="ended", code=code)
                gone_since = 0.0
                fails = 0
                continue
            wait = min(30, 3 * 2 ** min(fails, 3))
            if isinstance(exc, ytm_relay.RelayBusy):
                wait = max(wait, exc.retry_after)
            dlog(f"relay guest: cannot reach the room ({exc}); retrying in {wait:.0f} s")
            time.sleep(wait)
            continue
        fails = 0
        gone_since = 0.0
        end_reason = ""
        try:
            relay_guest_status(state="pending", code=code)
            st: dict = {"play": {}, "queue": [], "offset": 0.0}
            last_ping = last_follow = 0.0
            joined = False
            extra: dict = {}          # votes and the answer to our last vote, shown through the status file
            waiting_vote: tuple[int, float, bool] | None = None     # (seq, when sent, is a withdrawal)
            waiting_rm: tuple[int, str, float] | None = None        # (seq, video id, when sent): our remove request
            asked_rm: set[str] = set()                              # remove requests the host has not answered yet
            while True:
                cur = relay_guest_cfg()
                if not cur or cur.get("code") != code:
                    break
                if time.time() - last_ping >= 15:
                    last_ping = time.time()
                    link.ws.send_json({"t": "ping", "c": int(time.time() * 1000)})
                gcmd = load_json(RELAY_GUEST_CMD)
                if isinstance(gcmd, dict) and gcmd.get("op") == "vote":
                    RELAY_GUEST_CMD.unlink(missing_ok=True)
                    if joined:
                        seq = int(gcmd.get("seq") or 0)
                        v0 = extra.get("votes") or {}
                        if gcmd.get("withdraw") and not v0.get("mine"):       # nothing to take back
                            extra["vote_result"] = {"seq": seq, "skipped": False, "withdrawn": False, "n": v0.get("n"), "needed": v0.get("needed")}
                            relay_guest_status(state="joined", code=code, **extra)
                        else:                    # the room toggles: a second vote takes the first back
                            waiting_vote = (seq, time.time(), bool(v0.get("mine")))
                            link.ws.send_json({"t": "vote"})
                if isinstance(gcmd, dict) and gcmd.get("op") == "remove":
                    RELAY_GUEST_CMD.unlink(missing_ok=True)
                    if joined:
                        waiting_rm = (int(gcmd.get("seq") or 0), str(gcmd.get("vid") or ""), time.time())
                        link.ws.send_json({"t": "remove", "idx": int(gcmd.get("idx") or 0), "vid": waiting_rm[1]})
                if waiting_rm and time.time() - waiting_rm[2] > 6:
                    waiting_rm = None
                if isinstance(gcmd, dict) and gcmd.get("op") == "offer" and GUEST_XFER["offer"]:
                    RELAY_GUEST_CMD.unlink(missing_ok=True)
                    offer = GUEST_XFER["offer"]
                    if time.time() > GUEST_XFER["until"] or not gcmd.get("yes"):
                        link.ws.send_json({"t": "to_host", "msg": {"t": "decline"}})
                        GUEST_XFER.update(offer=None)
                        extra.pop("offer", None)
                        relay_guest_status(state="joined", code=code, **extra)
                    else:
                        link.ws.send_json({"t": "to_host", "msg": {"t": "accept"}})
                        GUEST_XFER.update(heir=True)
                        extra["offer"] = {"from": str(offer.get("from") or "")[:24], "starting": True}
                        relay_guest_status(state="joined", code=code, **extra)
                        threading.Thread(target=relay_become_host, args=(link, offer), daemon=True, name="relay-heir").start()
                if time.time() > GUEST_XFER["until"] and GUEST_XFER["offer"] and not GUEST_XFER["heir"]:
                    GUEST_XFER.update(offer=None)
                    extra.pop("offer", None)
                if waiting_vote and time.time() - waiting_vote[1] > 1.5 and not (extra.get("votes") or {}).get("mine"):
                    extra["vote_result"] = {"seq": waiting_vote[0], "skipped": not waiting_vote[2], "withdrawn": waiting_vote[2], "n": (extra.get("votes") or {}).get("n", 0),
                                            "needed": (extra.get("votes") or {}).get("needed")}
                    waiting_vote = None
                    relay_guest_status(state="joined", code=code, **extra)
                f = link.next_frame(0.5)
                if f:
                    t = f.get("t")
                    if t == "joined":
                        joined = True
                        cfg = dict(cur, token=f.get("token") or "", xt="")      # a ticket works once
                        relay_guest_set(cfg)
                        JAM["relay_guest"] = True
                        joined_code = code
                        relay_guest_status(state="joined", code=code)
                        dlog(f"relay guest: joined public room {code}")
                    elif t == "state":
                        if f.get("play") is not None:
                            st["play"] = f["play"]
                        if "queue" in f:
                            st["queue"] = f["queue"]
                        if f.get("now"):
                            st["offset"] = float(f["now"]) / 1000.0 - time.time()
                        gs = f.get("settings") if isinstance(f.get("settings"), dict) else {}
                        if gs.get("radio"):
                            extra["radio"] = str(gs.get("station") or "station")[:40]
                        else:
                            extra.pop("radio", None)
                        if isinstance(f.get("votes"), dict):
                            vv = f["votes"]
                            extra["votes"] = {"n": int(vv.get("n") or 0), "needed": int(vv.get("needed") or 0), "mine": bool(vv.get("mine"))}
                            if waiting_vote and waiting_vote[2] and not extra["votes"]["mine"]:       # the vote was taken back
                                extra["vote_result"] = {"seq": waiting_vote[0], "skipped": False, "withdrawn": True,
                                                        "n": extra["votes"]["n"], "needed": extra["votes"]["needed"]}
                                waiting_vote = None
                            elif waiting_vote and not waiting_vote[2] and (extra["votes"]["mine"] or time.time() - waiting_vote[1] > 1.5):
                                n, need = extra["votes"]["n"], extra["votes"]["needed"]
                                extra["vote_result"] = {"seq": waiting_vote[0], "skipped": not extra["votes"]["mine"] or n >= need, "withdrawn": False, "n": n, "needed": need}
                                waiting_vote = None
                            if joined:
                                relay_guest_status(state="joined", code=code, **extra)
                    elif t == "moved":
                        # the host handed the jam to someone: follow it to the new link with the one-time ticket from the room
                        parsed = parse_public_link(str(f.get("url") or ""))
                        if parsed and not GUEST_XFER["heir"]:
                            relay_guest_set(dict(cur, url=parsed[0], code=parsed[1], token="", xt=str(f.get("xt") or "")[:32]))
                            relay_guest_status(state="connecting", code=parsed[1], moved=True)
                            dlog("relay guest: the jam moved to a new host; following it")
                        continue
                    elif t == "from_host":
                        msg = f.get("msg") if isinstance(f.get("msg"), dict) else {}
                        if msg.get("t") == "offer":
                            ok, why = xfer_target_check()
                            if not ok:                      # this machine cannot play sound: say so and let the old host stay
                                dlog(f"relay guest: declined the hand-over ({why})")
                                link.ws.send_json({"t": "to_host", "msg": {"t": "decline", "reason": why}})
                                continue
                            GUEST_XFER.update(offer=msg, until=time.time() + float(msg.get("ttl") or 60), heir=False)
                            extra["offer"] = {"from": str(msg.get("from") or "the host")[:24], "until": GUEST_XFER["until"]}
                            relay_guest_status(state="joined", code=code, **extra)
                        elif msg.get("t") == "cancel":
                            GUEST_XFER.update(offer=None)
                            extra.pop("offer", None)
                            relay_guest_status(state="joined", code=code, **extra)
                    elif t in ("denied", "kicked", "full", "locked", "ended"):
                        end_reason = t
                        break
                    elif t == "notify":
                        jam_notice(str(f.get("msg") or "")[:160])
                    elif t == "remove_result":
                        rvid, rst = str(f.get("vid") or ""), str(f.get("status") or "")
                        if waiting_rm and waiting_rm[1] == rvid:
                            extra["remove_result"] = {"seq": waiting_rm[0], "status": rst, "msg": str(f.get("msg") or ""), "title": str(f.get("title") or "")}
                            waiting_rm = None
                            if rst == "asked":
                                asked_rm.add(rvid)
                            relay_guest_status(state="joined", code=code, **extra)
                        elif rvid in asked_rm:          # the host's answer to a request made earlier
                            asked_rm.discard(rvid)
                            jam_notice(remove_text(rst, str(f.get("title") or ""), str(f.get("msg") or "")))
                    elif t == "error":
                        dlog(f"relay guest: {f.get('msg')}")
                        if waiting_rm:
                            extra["remove_result"] = {"seq": waiting_rm[0], "status": "error", "msg": str(f.get("msg") or "refused"), "title": ""}
                            waiting_rm = None
                            relay_guest_status(state="joined", code=code, **extra)
                if joined and time.time() - last_follow >= 1.0 and st["play"] and st["queue"]:
                    last_follow = time.time()
                    pl = st["play"]
                    queue = [{"id": q["id"], "title": q.get("title") or "", "by": q.get("by") or ""} for q in st["queue"] if q.get("id")]
                    view = {"role": "member", "code": code, "host": "the host",
                            "state": {"state": pl.get("state"), "pos": pl.get("pos"), "t": float(pl.get("t") or 0) / 1000.0},
                            "queue": queue, "index": max(0, int(pl.get("idx", 0) if pl.get("idx", -1) >= 0 else 0))}
                    JAM["offset"] = st["offset"]
                    try:
                        jam_apply_role(view, props)
                        jam_follow(view, props)
                    except (OSError, RuntimeError, YtmError):
                        pass
        except ytm_relay.RelayClosed as exc:
            dlog(f"relay guest: {exc}")
            fails += 1
        except ytm_relay.RelayError as exc:
            dlog(f"relay guest: {exc}")
            fails += 1
        except Exception as exc:  # noqa: BLE001 - the bridge must not die silently
            dlog(f"relay guest: {exc.__class__.__name__}: {exc}")
            fails += 1
        finally:
            link.close()
        if end_reason:
            relay_guest_set(None)
            relay_guest_status(state=end_reason, code=code)
            dlog(f"relay guest: the room says {end_reason}")
        elif relay_guest_cfg():
            time.sleep(min(30, 2 * 2 ** min(fails, 4)))


def cmd_jam_join_link(text: str) -> int:
    """ytm jam join <public link>: ask the host to let this machine in, then follow the host's playback here."""
    parsed = parse_public_link(text)
    if not parsed:
        raise YtmError("that is not a public jam link (it looks like https://<name>.trycloudflare.com/r/<room>)")
    base, code = parsed
    host = relay_host_cfg()
    if host and host.get("code") == code:
        raise YtmError("this machine hosts that jam; others join with the link " + relay_join_link(code))
    old = relay_guest_cfg()
    if old:
        stt = load_json(RELAY_GUEST_STATUS) or {}
        age = time.time() - float(stt.get("updated") or 0)
        live = daemon_alive() and ((stt.get("state") == "joined" and age < 60) or (stt.get("state") == "pending" and age < 300))
        if live:
            raise YtmError("this machine is already in a public jam (ytm jam leave first)")
        why = "its player is not running" if not daemon_alive() else "it is not connected to the room"
        print(f"you were in jam {old.get('code')}, but {why} (the jam ended or the link is dead); that is forgotten, joining the new one", flush=True)
        relay_guest_set(None)
        RELAY_GUEST_STATUS.unlink(missing_ok=True)
    cfg = sync_cfg()
    name = (cfg or {}).get("device") or socket.gethostname().split(".")[0] or "guest"
    RELAY_GUEST_STATUS.unlink(missing_ok=True)
    relay_guest_set({"url": base, "code": code, "name": name[:24]})
    try:
        ensure_daemon()
        t0 = time.time()
        while time.time() - t0 < 12 and not RELAY_GUEST_STATUS.exists():
            time.sleep(0.3)
        if not RELAY_GUEST_STATUS.exists():
            raise YtmError("the player here is running an older version and cannot join a public jam yet: run  ytm reload  (or ytm stop when it is not playing), then try again")
        print(f"asked to join public jam {code}. The host sees a request and accepts it (Y in the Jam panel, or ytm jam accept). Waiting ...", flush=True)
        shown = ""
        while time.time() - t0 < 135:
            stt = load_json(RELAY_GUEST_STATUS) or {}
            state = stt.get("state")
            if state == "joined":
                print("joined: playing the host's queue here, in sync. Leave with: ytm jam leave")
                return 0
            if state in ("denied", "kicked", "full", "locked", "ended"):
                raise YtmError({"denied": "the host declined the request", "full": "the jam is full", "locked": "the host is not letting anyone in right now",
                                "ended": "that jam has ended", "kicked": "the host removed this device"}[state])
            if state == "connecting" and stt.get("error") and stt["error"] != shown:
                shown = stt["error"]
                print("cannot reach the room yet: " + shown, flush=True)
            time.sleep(0.5)
        raise YtmError("no answer from the host yet; the request stays open for a while, check with ytm jam status")
    except (YtmError, KeyboardInterrupt):
        if (load_json(RELAY_GUEST_STATUS) or {}).get("state") != "joined":
            relay_guest_set(None)
        raise


def relay_thread(props: dict) -> None:
    """The host's bridge (its own thread: the relay socket blocks). Publishes what plays here every 2 s, answers searches and
    takes the host's decisions. Reconnects with a backoff; stops when the room is no longer this machine's."""
    import ytm_relay
    fails = 0
    while True:
        cfg = relay_host_cfg()
        if not cfg:
            fails = 0
            time.sleep(5)
            continue
        try:
            link = ytm_relay.HostLink(cfg["url"], cfg["code"], cfg["secret"], timeout=10)
        except ytm_relay.RelayError as exc:
            fails += 1
            dlog(f"relay: cannot reach the room ({exc}); retrying")
            time.sleep(min(60, 5 * 2 ** min(fails, 4)))
            continue
        fails = 0
        dlog(f"relay: hosting public room {cfg['code']}")
        last, resync = 0.0, {}
        try:
            while True:
                cur = relay_host_cfg()
                if not cur or cur.get("code") != cfg["code"]:
                    break
                if time.time() - last >= 2:
                    last = time.time()
                    loc = jam_local(props)
                    if loc:
                        embed_want(loc)
                        link.publish({"vid": loc["vid"], "title": loc["title"], "pos": loc["pos"], "dur": loc["dur"],
                                      "state": loc["state"], "idx": loc["index"], "t": int(time.time() * 1000),
                                      "note": props.get("note") or "" if time.time() - props.get("note_at", 0) < 8 else "",
                                      "embed": EMBED_ALT.get(loc["vid"], "")}, loc["queue"])
                relay_apply_cmd(link)
                while RELAY_OUT:
                    link.send(RELAY_OUT.pop(0))
                relay_xfer_tick(link)
                relay_resync(link, resync)
                f = link.next_frame(0.5)
                if f:
                    relay_handle(link, f)
        except ytm_relay.RelayClosed as exc:
            dlog(f"relay: {exc}")
        except ytm_relay.RelayError as exc:
            dlog(f"relay: {exc}")
        except Exception as exc:  # noqa: BLE001 - the bridge must not die silently
            dlog(f"relay: {exc.__class__.__name__}: {exc}")
        finally:
            link.close()
        time.sleep(3)


VID_RE_PY = re.compile(r"^[A-Za-z0-9_-]{11}$")


def run_remote(c: dict) -> None:
    dlog(f"remote command {c.get('action')} from {c.get('by') or c.get('from') or '?'}")
    if c.get("action") == "pause":
        by = str(c.get("by") or "another device or the phone page")
        if by.startswith("take on "):
            handoff_set(by, True)         # a take is in progress here: no yield, no counter-take for a few seconds
        mark_pause("remote: " + by)
        ipc(["set_property", "pause", True])
    elif c.get("action") == "play_ext":      # from the phone page: a browser/app session to play here
        queue, plist, _hit = resolve_track(c.get("vid") or "", c.get("list") or "", c.get("title") or "", c.get("artist") or "",
                                           float(c.get("duration") or 0))
        start_session(queue, 0, float(c.get("position") or 0), plist, False)
    elif c.get("action") == "ctl":
        run_ctl(c)
    elif c.get("action") == "play" and c.get("queue"):
        if not has_audio_output():
            dlog("refused play: no audio output")
            return
        handoff_set("play from " + str(c.get("from") or "?"), False)
        start_session(c["queue"], int(c.get("index") or 0), float(c.get("position") or 0), c.get("list") or "", bool(c.get("shuffle")),
                      c.get("autoplay", True) is not False)


WATCH = {"until": 0.0}


def run_ctl(c: dict, say=None) -> None:
    """A remote-control command from `ytm view <device>` on another machine (or from this machine's own viewer, with say = its toast)."""
    op, by = c.get("op"), ("ytm view" if c.get("local") else f"remote view on {c.get('by') or '?'}")
    n, to, val = int(c.get("n") or 0), int(c.get("to") or 0), float(c.get("value") or 0)
    if op in ("pause", "toggle"):
        if op == "pause" or not ipc(["get_property", "pause"]):
            mark_pause("remote: " + by)
        ipc(["set_property", "pause", True] if op == "pause" else ["cycle", "pause"])
    elif op == "resume":
        ipc(["set_property", "pause", False])
    elif op == "next":
        msg = jam_skip_try()          # in a jam as a member or public guest the skip key is a vote
        if msg is None:
            go_next()
        elif say:
            say(msg)
        else:
            dlog("jam skip: " + msg)
    elif op == "prev":
        go_previous()
    elif op == "seek":
        ipc(["seek", val])
    elif op == "vol":
        ipc(["add", "volume", val])
    elif op == "jump":
        ipc(["playlist-play-index", n])
        ipc(["set_property", "pause", False])
    elif op == "remove":
        ipc(["playlist-remove", n])
    elif op == "move":
        ipc(["playlist-move", n, to])
    elif op == "clear":
        ipc(["playlist-clear"])
    elif op in ("clear_after", "clear_before"):
        apply_clear(op[6:], n)
    elif op == "watch":
        WATCH["until"] = time.time() + 15
    elif op == "shuffle":
        do_shuffle("off" if read_meta().get("shuffle") else "on")
    elif op in ("add", "playnext", "playnow"):
        enqueue_item({"id": c["vid"], "url": watch_url(c["vid"]), "title": c.get("title") or "", "artist": c.get("artist") or ""}, op)


def enqueue_item(item: dict, how: str, by: str = "") -> None:
    """Put one track in this player's queue: at the end (add), right after the current one (playnext), or play it now."""
    idle = bool(ipc(["get_property", "idle-active"]))
    count = int(ipc(["get_property", "playlist-count"]) or 0)
    if by:
        item = dict(item, by=by)
    if idle or not count:
        load([item], "replace", src="search")
        ipc(["set_property", "pause", False])
        return
    cur = ipc(["get_property", "playlist-pos"])
    cur = cur if isinstance(cur, int) and cur >= 0 else 0
    load([item], "append", src="search")
    if how in ("playnext", "playnow"):
        ipc(["playlist-move", count, cur + 1])
    if how == "playnow":
        ipc(["playlist-play-index", cur + 1])
        ipc(["set_property", "pause", False])


async def levels_loop(props: dict) -> None:
    """While another machine's viewer is watching (it sends a `watch` command every few seconds), publish the measured levels
    4 times a second; otherwise do nothing at all (no polling, no network)."""
    filt = False
    while True:
        await asyncio.sleep(0.25 if time.time() < WATCH["until"] else 1.0)
        if time.time() >= WATCH["until"]:
            if filt:
                filt = False
                try:
                    await asyncio.to_thread(ipc, ["af", "remove", "@ytmviz"])
                except (OSError, RuntimeError):
                    pass
            continue
        cfg = sync_cfg()
        if not cfg or props.get("idle-active", True) or props.get("pause"):
            continue
        try:
            if not filt:
                await asyncio.to_thread(ipc, ["af", "add", VIZ_AF])
                filt = True
            lv = read_levels(await asyncio.to_thread(ipc, ["get_property", "af-metadata/ytmviz"]))
            await asyncio.to_thread(sync_req, "PUT", "/v1/levels/" + cfg["device"], {"v": [round(x, 3) for x in lv]}, 2, cfg)
        except (OSError, RuntimeError, YtmError):
            continue


async def sync_commands() -> None:
    """Long-poll the service for commands (`take` pauses us, `send` starts something): no ssh between machines."""
    while True:
        cfg = sync_cfg()
        if not cfg:
            await asyncio.sleep(10)
            continue
        try:
            r = await asyncio.to_thread(sync_req, "GET", f"/v1/cmd/{cfg['device']}?wait=20", None, 30, cfg)
        except YtmError:
            await asyncio.sleep(5)
            continue
        for c in r.get("cmds") or []:
            try:
                await asyncio.to_thread(run_remote, c)
            except Exception as exc:  # noqa: BLE001 - one bad command must not stop the loop
                log_sync(f"command {c.get('action')} failed: {exc.__class__.__name__}")
        if r.get("cmds") and SYNC["force"]:
            SYNC["force"].set()


def publish_final(props: dict) -> None:
    """The player is quitting: keep what was playing on the service, marked stopped and not receiving."""
    cfg, last = sync_cfg(), SYNC["last"]
    if not cfg:
        return
    snap = dict(last, state="stopped", daemon=False, position=props.get("time-pos") or last.get("position") or 0) if last else \
        {"state": "stopped", "queue": [], "daemon": False}
    try:
        sync_req("PUT", "/v1/session/" + cfg["device"], snap, 4, cfg)
    except YtmError:
        pass


EXT: dict = {"list": [], "devices": []}   # non-ytm sessions from the last fetch_sessions (see ytm_external.py)


def fetch_sessions(timeout: float = 4) -> tuple[dict, dict, str]:
    cfg = sync_cfg()
    r = sync_req("GET", "/v1/sessions", None, timeout, cfg)
    EXT["list"] = [x for x in (r.get("external") or []) if isinstance(x, dict)]
    EXT["devices"] = list(r.get("ext_devices") or [])
    return r.get("now") or time.time(), r.get("devices") or {}, cfg["device"]


def ext_pos(x: dict, now: float) -> float:
    pos = x.get("position") or 0
    if x.get("state") == "playing":
        pos += max(0, now - x.get("updated", now))
    return pos


def ext_rank(x: dict) -> tuple:
    return (x.get("state") == "playing", x.get("played_at") or 0, x.get("updated") or 0)


def ext_caps(x: dict, me: str) -> str:
    bits = ["take: exact" if x.get("vid") else "take: by name",
            "pause: phone app over " + x["via"] if x.get("remote") else "pause: flowlink" if x.get("pausable", True) else "pause: not possible"]
    if x.get("device") == me:
        bits.insert(0, "this machine")
    return "[" + ", ".join(bits) + "]"


def ext_title(x: dict) -> str:
    return x["title"] + (f" - {x['artist']}" if x.get("artist") else "")


def hit_seconds(text: str) -> float | None:
    try:
        parts = [int(p) for p in str(text).split(":")]
    except ValueError:
        return None
    sec = 0
    for p in parts[-3:]:
        sec = sec * 60 + p
    return float(sec) if parts else None


def resolve_track(vid: str, plist: str, title: str, artist: str, duration: float) -> tuple[list[dict], str, dict | None]:
    """(queue, playlist id, matched hit or None) for a track seen outside ytm. With a video id: that track, and
    the rest of its playlist when a playlist id is known (public watch playlist, no login). Without one:
    search YouTube Music for title + artist, preferring the hit whose length is within 5 s of the reported one."""
    if vid:
        queue = [{"id": vid, "title": title}]
        if plist:
            try:
                from ytmusicapi import YTMusic
                tr = YTMusic().get_watch_playlist(videoId=vid, playlistId=plist, limit=50).get("tracks") or []
                ids = [t for t in tr if t.get("videoId")]
                if ids and ids[0]["videoId"] == vid:
                    queue = [{"id": t["videoId"], "title": t.get("title") or ""} for t in ids]
            except Exception:  # noqa: BLE001 - the single track is still right
                pass
        return queue, plist, None
    hits = search(f"{title} {artist}".strip(), 5)
    if not hits:
        raise YtmError(f'no YouTube Music match for "{title}"' + (f" - {artist}" if artist else ""))
    best = hits[0]
    if duration:
        def off(h: dict) -> float:
            sec = hit_seconds(h.get("duration"))
            return abs(sec - duration) if sec is not None else 1e9
        close = [h for h in hits if off(h) <= 5]
        best = close[0] if close else best
    return [{"id": best["id"], "title": best["title"]}], "", best


def live_pos(d: dict, now: float) -> float:
    pos = d.get("position") or 0
    if d.get("state") == "playing" and d.get("daemon_up"):
        pos += max(0, now - d.get("updated", now))
    return pos


def mmss(sec: float) -> str:
    sec = int(max(0, sec))
    return f"{sec // 60}:{sec % 60:02d}"


def ago(sec: float) -> str:
    sec = int(max(0, sec))
    if sec < 20:
        return "just now"
    if sec < 3600:
        return f"{max(1, sec // 60)} min ago"
    if sec < 86400:
        return f"{sec // 3600} h ago"
    return f"{sec // 86400} d ago"


def last_played(d: dict, now: float) -> float:
    """Seconds since this device was last playing (0 while it plays)."""
    if d.get("state") == "playing":
        return 0.0
    return now - (d.get("played_at") or d.get("updated") or now)


def cur_title(d: dict) -> str:
    q = d.get("queue") or []
    if not q:
        return ""
    c = q[min(d.get("index") or 0, len(q) - 1)]
    return c.get("title") or d.get("title") or c["id"]


def current_vid_pos() -> tuple[str, float]:
    if not daemon_alive():
        return "", 0.0
    try:
        return vid_of(str(ipc(["get_property", "path"]) or "")), float(ipc(["get_property", "time-pos"]) or 0)
    except (OSError, RuntimeError):
        return "", 0.0


def local_loaded() -> bool:
    if not daemon_alive():
        return False
    try:
        return not ipc(["get_property", "idle-active"])
    except (OSError, RuntimeError):
        return False


def resume_hint() -> bool:
    """One line when nothing is loaded here but another device played recently. Never auto-takes; silent if the service is down.
    True when a hint was printed."""
    if local_loaded() or not sync_cfg():
        return False
    printed = False
    try:
        now, devs, me = fetch_sessions(2)
    except YtmError:
        return False
    best = None
    for n, d in devs.items():
        if n != me and d.get("queue") and last_played(d, now) < 6 * 3600:
            if best is None or (d.get("played_at") or 0) > (devs[best].get("played_at") or 0):
                best = n
    if best:
        d = devs[best]
        t = cur_title(d)
        verb = "is playing" if d.get("state") == "playing" else "was playing"
        when = "" if d.get("state") == "playing" else f", {ago(last_played(d, now))}"
        print(f'{best} {verb} "{t}" at {mmss(live_pos(d, now))}{when}. Run: ytm take {best}')
        printed = True
    live = [x for x in EXT["list"] if x.get("state") == "playing"]
    if live:
        x = max(live, key=ext_rank)
        where = f"On this machine, {x['app']} (browser)" if x["device"] == me and x["kind"] == "browser" else \
            "On this machine, " + x["app"] if x["device"] == me else x["label"]
        print(f'{where} is playing "{ext_title(x)}" at {mmss(ext_pos(x, now))}. Run: ytm take {x["device"]}')
        printed = True
    return printed


def cmd_devices(rest: list[str]) -> int:
    if "--forget" in rest:
        i = rest.index("--forget")
        if i + 1 >= len(rest):
            raise YtmError("usage: ytm devices --forget <name>")
        return cmd_forget(rest[i + 1])
    o, rest = out_opts(rest)
    now, devs, me = fetch_sessions()
    if o["any"] or not sys.stdout.isatty():
        rows = [{"kind": "ytm", "device": n, "state": d.get("state"), "title": cur_title(d), "position": int(live_pos(d, now)),
                 "duration": int(d.get("duration") or 0), "this": n == me, "player_running": bool(d.get("daemon_up"))} for n, d in devs.items()]
        rows += [{"kind": "external", "device": x["device"], "state": x["state"], "title": ext_title(x), "position": int(ext_pos(x, now)),
                  "duration": int(x.get("duration") or 0), "this": x["device"] == me, "label": x["label"]}
                 for x in EXT["list"] if x.get("state") != "stopped"]
        for r in rows:
            r["id"] = r["device"]
        emit_rows(rows, o, ("device", "state", "title", "position", "duration"), str)
        return 0
    ext = [x for x in EXT["list"] if x.get("state") != "stopped"]
    if not devs and not ext:
        print("No device has published a session yet (play something with ytm first).")
        return 0
    rows = [(devs[n].get("played_at") or devs[n].get("updated") or 0, "ytm", n) for n in devs]
    rows += [(x.get("played_at") or 0, "ext", x) for x in ext]
    rows.sort(key=lambda r: -r[0])
    for _t, kind, n in rows:
        if kind == "ext":
            x = n
            dur = f"/{mmss(x['duration'])}" if x.get("duration") else ""
            when = "now" if x["state"] == "playing" else (ago(now - x["played_at"]) if x.get("played_at") else "paused")
            print(f'{x["label"]:<26} {x["state"]:<8} "{ext_title(x)}"  {mmss(ext_pos(x, now))}{dur}  {when}  {ext_caps(x, me)}')
            continue
        d = devs[n]
        tag = f"{n} (this)" if n == me else n
        if not d.get("queue"):
            print(f"{tag:<14} idle, nothing played yet")
            continue
        q = d["queue"]
        when = "now" if d["state"] == "playing" else ago(last_played(d, now))
        note = "" if d.get("daemon_up") else "  [no player running, cannot receive send]"
        word = f"taken by {d['taken_by']}" if d.get("taken_by") and d["state"] != "playing" else d["state"]
        print(f'{tag:<14} {word:<8} "{cur_title(d)}"  {mmss(live_pos(d, now))}/{mmss(d.get("duration") or 0)}'
              f'  [{(d.get("index") or 0) + 1}/{len(q)}]  {when}{note}')
    if EXT["devices"]:
        print("(music outside ytm is watched on: " + ", ".join(sorted(EXT["devices"])) + ")")
    print(yield_line())
    return 0


def find_device(devs: dict, name: str, extra: list[str] | tuple = ()) -> str:
    low = name.lower()
    for n in list(devs) + [e for e in extra if e not in devs]:
        if n.lower() == low:
            return n
    raise YtmError(f"no device called {name!r}; known: " + (", ".join(list(devs) + [e for e in extra if e not in devs]) or "none"))


def cmd_take(rest: list[str], force: bool = False) -> int:
    force = force or "--force" in rest
    rest = [r for r in rest if r != "--force"]
    if not has_audio_output():
        raise YtmError(NO_AUDIO)
    h = handoff_active()
    if h and h.get("from_remote") and not force:
        raise YtmError(f"{str(h.get('by', '')).removeprefix('take on ') or 'another device'} just took this session from here; "
                       "wait a few seconds, or use: ytm take --force")
    now, devs, me = fetch_sessions()
    want = rest[0].split("(")[0].strip().lower() if rest else None
    cands = []     # (rank, "ytm" | "ext", device, session)
    for n, d in devs.items():
        if n != me and d.get("queue") and (want is None or n.lower() == want):
            cands.append(((d.get("state") == "playing", d.get("played_at") or 0, d.get("updated") or 0), "ytm", n, d))
    for x in EXT["list"]:
        if x.get("state") == "stopped" or (want is not None and x["device"].lower() != want):
            continue
        if want is None and x["state"] != "playing" and now - (x.get("played_at") or 0) > 6 * 3600:
            continue          # a tab paused long ago is not "what was playing"
        cands.append((ext_rank(x), "ext", x["device"], x))
    if not cands:
        if want is None:
            raise YtmError("no other device or browser has a session to take (play something there first)")
        name = find_device(devs, rest[0].split("(")[0].strip(), EXT["devices"] + [x["device"] for x in EXT["list"]])
        if name == me:
            raise YtmError("that is this machine" + (", and no browser or app here is playing outside ytm" if EXT["devices"] else ""))
        raise YtmError(f"{name} has not played anything yet")
    _rank, kind, src, d = max(cands, key=lambda c: c[0])
    if kind == "ext":
        return take_external(d, now, me)
    cur_vid, _p = current_vid_pos()
    q = d.get("queue") or []
    src_vid = q[min(d.get("index") or 0, len(q) - 1)]["id"] if q else ""
    if cur_vid and cur_vid == src_vid and local_loaded() and not (ipc(["get_property", "pause"])):
        print(f'Already playing "{cur_title(d)}" here; nothing to take.')
        return 0
    handoff_set("take from " + src, False)
    pos = max(0.0, live_pos(d, now) - 2)
    if d["state"] == "playing" and d.get("daemon_up"):
        sync_req("POST", f"/v1/cmd/{src}", {"action": "pause", "by": f"take on {me}"})     # pause the source first, so two machines never play at once
    ensure_daemon()
    start_session(d["queue"], d.get("index") or 0, pos, d.get("list") or "", bool(d.get("shuffle")), d.get("autoplay", True) is not False)
    print(f'Took "{cur_title(d)}" from {src} at {mmss(pos)}, track {(d.get("index") or 0) + 1} of {len(d["queue"])}.')
    if d["state"] == "playing" and d.get("daemon_up"):
        for _ in range(8):
            time.sleep(1)
            try:
                if fetch_sessions()[1].get(src, {}).get("state") != "playing":
                    print(f"{src} is paused.")
                    return 0
            except YtmError:
                break
        print(f"ytm: {src} did not confirm the pause yet; check: ytm devices")
    elif d["state"] == "playing":
        print(f"ytm: note: {src} has no player running any more, nothing to pause")
    return 0


def take_external(x: dict, now: float, me: str) -> int:
    """Take a browser/app session: resolve it (video id from its URL, else a title + artist search), pause the
    source through that machine's flowlink mediactl, then play it here from the paused position minus 2 s."""
    queue, plist, hit = resolve_track(x.get("vid") or "", x.get("list") or "", x["title"], x.get("artist") or "",
                                      float(x.get("duration") or 0))
    pos = ext_pos(x, now)
    if x["state"] == "playing" and not x.get("pausable", True):
        print(f"ytm: note: {x['label']} cannot be paused from here; pause it in its own app")
    elif x["state"] == "playing":
        if x.get("remote"):    # a phone seen through a machine's MPRIS proxy: pause just that player, never the host's own
            sync_req("POST", f"/v1/cmd/{x['host']}.ext", {"action": "pause_player", "player": x["player"]})
        else:
            sync_req("POST", f"/v1/cmd/{x['device']}.ext", {"action": "pause"})
        for _ in range(10):      # wait for the report; the paused position is exact, the estimate drifts by the delay
            time.sleep(1)
            try:
                n2 = fetch_sessions()[0]
            except YtmError:
                break
            cur = next((e for e in EXT["list"] if e["device"] == x["device"] and e["key"] == x["key"]), None)
            if cur is None or cur["state"] != "playing":
                if cur is not None and cur.get("position") is not None:
                    pos = ext_pos(cur, n2)
                print(f"{x['label']} is paused.")
                break
        else:
            print(f"ytm: {x['label']} did not confirm the pause; it may still be playing (check: ytm devices)")
    pos = max(0.0, pos - 2)
    ensure_daemon()
    start_session(queue, 0, pos, plist, False)
    how = f'matched by name, not by link: "{hit["title"]}"' + (f" - {hit['artist']}" if hit.get("artist") else "") if hit else \
        "by video id" + (", continuing its playlist" if len(queue) > 1 else "")
    print(f'Took "{ext_title(x)}" from {x["label"]} at {mmss(pos)} ({how}).')
    return 0


def cmd_send(rest: list[str]) -> int:
    browser = "--browser" in rest
    rest = [r for r in rest if r != "--browser"]
    if not rest:
        raise YtmError("usage: ytm send <device> [--browser]")
    now, devs, me = fetch_sessions()
    if browser:
        return send_browser(find_device({}, rest[0], EXT["devices"]), me)
    dst = find_device(devs, rest[0])
    if dst == me:
        raise YtmError("that is this machine")
    if not devs[dst].get("daemon_up"):
        raise YtmError(f"{dst} has no ytm player running, so it cannot receive. Start one there first (ytm play <something>), then retry")
    if not local_loaded():
        raise YtmError("nothing is playing here to send (start with: ytm play <query>)")
    props = {n: ipc(["get_property", n]) for n in ("pause", "idle-active", "time-pos", "duration", "media-title")}
    snap = build_snapshot(props)
    if not snap or not snap["queue"]:
        raise YtmError("nothing is playing here to send")
    pos = max(0.0, (props.get("time-pos") or 0) - 2)
    t0 = time.time()
    sync_req("POST", f"/v1/cmd/{dst}", {"action": "play", "queue": snap["queue"], "index": snap["index"], "position": pos,
                                        "list": snap["list"], "shuffle": snap["shuffle"], "autoplay": snap["autoplay"], "from": me})
    mark_pause(f"send to {dst}")
    ipc(["set_property", "pause", True])
    print(f'Sent "{snap["title"]}" at {mmss(pos)}, track {snap["index"] + 1} of {len(snap["queue"])} to {dst}. This machine is paused.')
    for _ in range(30):
        time.sleep(1)
        try:
            d = fetch_sessions()[1].get(dst, {})
        except YtmError:
            break
        if d.get("state") == "playing" and (d.get("seen") or 0) > t0:
            print(f"{dst} is playing.")
            return 0
    print(f"ytm: {dst} has not reported playing yet; check: ytm devices (this machine stays paused, resume with: ytm resume)")
    return 1


def send_browser(dst: str, me: str) -> int:
    """Open what plays here, at this time, in dst's default browser (its ytm_external publisher does the opening,
    inside that desktop session). This machine pauses."""
    if dst == me:
        raise YtmError("that is this machine")
    if not local_loaded():
        raise YtmError("nothing is playing here to send (start with: ytm play <query>)")
    props = {n: ipc(["get_property", n]) for n in ("pause", "idle-active", "time-pos", "duration", "media-title")}
    snap = build_snapshot(props)
    if not snap or not snap["queue"]:
        raise YtmError("nothing is playing here to send")
    pos = max(0.0, (props.get("time-pos") or 0) - 2)
    cur = snap["queue"][snap["index"]]
    sync_req("POST", f"/v1/cmd/{dst}.ext", {"action": "open", "vid": cur["id"], "list": snap["list"], "position": pos,
                                            "title": cur["title"], "from": me})
    ipc(["set_property", "pause", True])
    print(f'Sent "{snap["title"]}" at {mmss(pos)} to {dst}: it opens in that machine\'s default browser. This machine is paused.')
    return 0


def sync_cmd(fn, argv: list[str]) -> int:
    try:
        return fn(argv[1:])
    except YtmError as exc:
        print(f"ytm: {exc}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------- view (ASCII terminal viewer)

VIZ_AF = "@ytmviz:lavfi=[astats=metadata=1:reset=1]"
RAMP = " .:-=+*#%@"
FPS = 12


def term_color_mode(mono: bool) -> str:
    """"true" (24-bit RGB escapes, preferred), "256" or "mono". The same rule on every platform: COLORTERM, Windows Terminal
    (WT_SESSION), known truecolor terminal programs, and any Windows console with escape processing (Windows 10 1703 and later)."""
    if mono:
        return "mono"
    ct = os.environ.get("COLORTERM", "").lower()
    if ct in ("truecolor", "24bit") or os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM") in ("vscode", "iTerm.app", "WezTerm", "Hyper"):
        return "true"
    if WIN:
        return "true"
    if "256" in os.environ.get("TERM", ""):
        return "256"
    return "mono"


ART_ADJ = {"b": 1.0, "c": 1.0}     # art brightness and contrast, the same curve on every platform (config art_brightness / art_contrast)


def art_adjust(v: int) -> int:
    x = ((v / 255.0 - 0.5) * ART_ADJ["c"] + 0.5) * ART_ADJ["b"]
    return max(0, min(255, int(round(x * 255))))


def art_luminance(rows: list[str]) -> float:
    """Average luminance (0..255) of the 24-bit colours in rendered art rows; for comparing machines."""
    vals = [0.299 * int(m.group(1)) + 0.587 * int(m.group(2)) + 0.114 * int(m.group(3)) for r in rows for m in re.finditer(r"\x1b\[38;2;(\d+);(\d+);(\d+)m", "\x1b[0m" + r)]
    return sum(vals) / len(vals) if vals else 0.0


def load_art_adjust() -> None:
    for key, name in (("b", "art_brightness"), ("c", "art_contrast")):
        try:
            ART_ADJ[key] = max(0.3, min(2.5, float(cfg_get(name, 1.0))))
        except (TypeError, ValueError):
            ART_ADJ[key] = 1.0


VT_SAVED: dict = {}


def enable_vt() -> bool:
    """Windows: switch the console to ANSI escape handling (VT processing, and no automatic carriage return on newline), remembering the
    old modes so restore_vt() can put them back. Always True elsewhere."""
    if not WIN:
        return True
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        ok = True
        for std in (-11, -12):   # stdout, stderr
            h = k32.GetStdHandle(std)
            mode = ctypes.c_ulong()
            if not k32.GetConsoleMode(h, ctypes.byref(mode)):
                ok = False
                continue
            VT_SAVED.setdefault(std, mode.value)
            ok = bool(k32.SetConsoleMode(h, mode.value | 0x4 | 0x8)) and ok   # VIRTUAL_TERMINAL_PROCESSING | DISABLE_NEWLINE_AUTO_RETURN
        return ok
    except Exception:  # noqa: BLE001
        return False


def restore_vt() -> None:
    if not WIN:
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        for std, mode in VT_SAVED.items():
            k32.SetConsoleMode(k32.GetStdHandle(std), mode)
        VT_SAVED.clear()
    except Exception:  # noqa: BLE001
        pass


ART = {"cache": {}, "pending": set(), "failed": {}}


def fetch_thumb(vid: str) -> bytes | None:
    """The track's thumbnail (cached on disk per video id)."""
    d = HOME / "art"
    f = d / f"{vid}.jpg"
    try:
        if f.is_file():
            return f.read_bytes()
    except OSError:
        pass
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
                                                           headers={"User-Agent": "ytm"}), timeout=6) as r:
            data = r.read(2_000_000)
    except OSError:
        return None
    try:
        d.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        for old in sorted(d.glob("*.jpg"), key=lambda p: p.stat().st_mtime)[:-200]:
            old.unlink(missing_ok=True)
    except OSError:
        pass
    return data


def image_to_art(data: bytes, w: int, h: int, mode: str) -> list[str]:
    """Rows of exactly w visible characters: a luminance ramp, coloured with ANSI unless mode is mono. Needs Pillow."""
    import io
    from PIL import Image
    im = Image.open(io.BytesIO(data)).convert("RGB")
    sq = min(im.size)   # centre square: the thumbnail's side bars are not part of the art
    l, t = (im.width - sq) // 2, (im.height - sq) // 2
    im = im.crop((l, t, l + sq, t + sq)).resize((w, h), Image.LANCZOS)
    px = im.load()
    rows = []
    for y in range(h):
        out, last = [], None
        for x in range(w):
            r, g, b = (art_adjust(v) for v in px[x, y])
            ch = RAMP[min(len(RAMP) - 1, int((0.299 * r + 0.587 * g + 0.114 * b) / 256 * len(RAMP)))]
            if mode != "mono":
                col = f"\x1b[38;2;{r};{g};{b}m" if mode == "true" else \
                    f"\x1b[38;5;{16 + 36 * (r * 6 // 256) + 6 * (g * 6 // 256) + b * 6 // 256}m"
                if col != last:
                    out.append(col)
                    last = col
            out.append(ch)
        rows.append("".join(out) + ("\x1b[0m" if mode != "mono" else ""))
    return rows


def logo_art(w: int, h: int) -> list[str]:
    """A framed text logo, for when there is no Pillow or no thumbnail."""
    inner = max(1, w - 2)
    lines = [" ", " ytm ", " YouTube ", " Music ", " ", " (no art) "]
    rows = ["+" + "-" * inner + "+"]
    body = max(0, h - 2)
    pad = max(0, (body - len(lines)) // 2)
    for i in range(body):
        k = i - pad
        txt = lines[k] if 0 <= k < len(lines) else ""
        rows.append("|" + txt.strip().center(inner)[:inner].ljust(inner) + "|")
    rows.append("+" + "-" * inner + "+")
    return rows[:h] if h >= 2 else ["+" + "-" * inner + "+"]


def start_art(vid: str, w: int, h: int, mode: str) -> list[str]:
    """Art rows now (cached, or the logo while a background thread fetches and converts)."""
    key = (vid, w, h, mode, round(ART_ADJ["b"], 2), round(ART_ADJ["c"], 2))
    if key in ART["cache"]:
        return ART["cache"][key]
    if not vid or time.time() < ART["failed"].get(key, 0):
        return logo_art(w, h)
    if key not in ART["pending"]:
        ART["pending"].add(key)

        def work() -> None:
            try:
                data = fetch_thumb(vid)
                if data is None:
                    raise OSError("no thumbnail")
                ART["cache"][key] = image_to_art(data, w, h, mode)
                if len(ART["cache"]) > 40:
                    ART["cache"].pop(next(iter(ART["cache"])))
            except Exception:  # noqa: BLE001 - no Pillow, no network, bad image: keep the logo, retry in a minute
                ART["failed"][key] = time.time() + 60
            finally:
                ART["pending"].discard(key)
        import threading
        threading.Thread(target=work, daemon=True).start()
    return logo_art(w, h)


def db_level(v) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, (f + 60.0) / 60.0))   # -60 dB .. 0 dB -> 0..1


class Bars:
    """Bar heights 0..1, driven by the measured level (RMS and left/right peak from mpv's astats filter).
    The bands are NOT a spectrum: each is the level shaped by a fixed bass-heavy curve, a slow wobble and smoothing."""

    def __init__(self) -> None:
        self.h: list[float] = []

    def step(self, n: int, rms: float, pl: float, pr: float, t: float) -> list[float]:
        if len(self.h) != n:
            self.h = [0.0] * n
        for i in range(n):
            x = i / max(1, n - 1)
            peak = pl + (pr - pl) * x
            shape = 1.0 - 0.5 * x
            wob = 0.78 + 0.22 * math.sin(t * 3.1 + i * 1.7) * math.sin(t * 1.3 + i * 0.6)
            target = min(1.0, (0.6 * rms + 0.4 * peak) * 1.35 * shape * wob)
            cur = self.h[i]
            self.h[i] = cur + (target - cur) * 0.65 if target > cur else max(target, cur - 0.09)
        return self.h


def read_levels(meta) -> tuple[float, float, float]:
    """(rms, peak left, peak right) as 0..1 from the af-metadata map; zeros when there is none."""
    if not isinstance(meta, dict):
        return 0.0, 0.0, 0.0
    g = lambda k: meta.get("lavfi.astats." + k)  # noqa: E731
    rms = db_level(g("Overall.RMS_level"))
    pl = db_level(g("1.Peak_level") or g("Overall.Peak_level"))
    pr = db_level(g("2.Peak_level") or g("1.Peak_level") or g("Overall.Peak_level"))
    return rms, pl, pr


def split_title(t: str) -> tuple[str, str]:
    if " - " in t:
        a, b = t.rsplit(" - ", 1)
        return a, b
    return t, ""


def cw(ch: str) -> int:
    """Terminal columns one character takes: 2 for CJK and emoji, 0 for combining marks and zero-width joiners."""
    import unicodedata
    o = ord(ch)
    if o < 0x300:
        return 1
    if unicodedata.combining(ch) or o in (0x200B, 0x200C, 0x200D, 0xFE0F, 0xFE0E):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F") or 0x1F300 <= o <= 0x1FAFF or 0x2600 <= o <= 0x27BF and unicodedata.east_asian_width(ch) == "W":
        return 2
    return 1


def swidth(s: str) -> int:
    return sum(cw(c) for c in str(s))


def fit(s: str, w: int) -> str:
    """The text cut to at most w terminal columns (wide characters count 2), with ~ when something was cut."""
    s = str(s)
    if w <= 0:
        return ""
    if swidth(s) <= w:
        return s
    out, used = [], 0
    for ch in s:
        c = cw(ch)
        if used + c > w - 1:
            break
        out.append(ch)
        used += c
    return "".join(out) + "~"


HINT_PAIRS = {
    "now": [("Space", "pause"), ("n/p", "skip"), ("</>", "seek"), ("s", "shuffle"), ("l", "lyrics"), ("m", "mix"), ("/", "search"), ("?", "help")],
    "queue": [("Enter", "jump"), ("d", "remove"), ("m", "mix"), ("s", "shuffle"), ("/", "search"), ("?", "help")],
    "search": [("Enter", "play"), ("a", "add"), ("n", "next"), ("m", "mix"), ("Esc", "close"), ("?", "help")],
    "devices": [("Enter", "view"), ("Esc", "back"), ("?", "help")],
    "input": [("Enter", "search"), ("Esc", "cancel"), ("Ctrl+U", "clear")],
}
HINT_OFF_KEYS = ("n/p", "</>", "Enter", "d", "K/J", "c", "m", "s")     # not possible for a session outside ytm


def hint_line(panel: str, cols: int, disabled=(), color: bool = True) -> str:
    """The bottom row: the 4 or 5 most useful keys of the panel as keycaps, always ending in "? help", never wider than the screen."""
    pairs = [(k, a) for k, a in HINT_PAIRS.get(panel, HINT_PAIRS["now"]) if not (disabled and k in HINT_OFF_KEYS and panel != "devices")]
    cap = (lambda k: f"\x1b[1m{k}\x1b[0m\x1b[2m") if color else (lambda k: k)

    def build(ps: list) -> str:
        return "  ".join(f"{cap(k)} {a}" for k, a in ps)
    ps = list(pairs)
    while len(ps) > 2 and swidth(SGR_RE.sub("", build(ps))) > cols - 1:
        drop = len(ps) - 2 if ps[-1][0] == "?" else len(ps) - 1       # keep "? help" last
        ps.pop(drop)
    return ("\x1b[2m" if color else "") + build(ps) + ("\x1b[0m" if color else "")


HELP_SECTIONS = [
    ("Everywhere", [("Space", "Play or pause"), ("+ -", "Volume up / down"), ("s", "Shuffle the upcoming tracks on / off"), ("Tab", "Next panel"), ("/", "Search"),
                    ("D F2", "Devices"), ("a", "Ask the AI for songs (Now playing and Queue panels)"), ("r Ctrl+L", "Redraw the screen"), ("[ ]", "Art darker / brighter (saved)"), ("0", "Art brightness back to the default"), ("?", "This help"), ("q", "Quit")]),
    ("Now playing", [("n p", "Next / previous track"), ("< >", "Seek 10 s back / forward"), ("Left Right", "Seek (this panel)"), ("m M", "Mix from this track (M: add it to the end)"), ("t", "Take from another device"), ("J", "Jam: who listens with you (not in the queue, where J moves down)"), ("l", "Lyrics of the playing song / level bars (saved)")]),
    ("Queue", [("Up Down", "Select (or j k)"), ("Enter", "Jump to it"), ("d Del", "Remove"), (". Home", "Jump back to the current track (the list follows it by itself)"), ("K", "Move up (Shift+Up / Shift+Down move up and down)"), ("c", "Clear after / before / all upcoming"), ("m M", "Mix from the highlighted track (M: add to the end)")]),
    ("Search", [("/", "New search (Enter runs it, Esc cancels)"), ("Enter", "Play now"), ("a", "Add to the queue"), ("n", "Play next"), ("m", "Start a mix"), ("P A", "Ask answers: play all / add all to the queue"), ("Esc", "Close")]),
    ("Devices", [("Enter", "View that device (its keys then control it)"), ("Esc", "Back")]),
    ("Taken", [("v", "View the device that took it"), ("t", "Take it back")]),
]
HELP_LINES = ["ytm view: keys (see the box)"]


def help_sections() -> list:
    """HELP_SECTIONS with the current art brightness shown on its row (read when the help box is drawn)."""
    out = []
    for title, rows in HELP_SECTIONS:
        if title == "Everywhere":
            rows = [(k, f"Art darker / brighter (now {ART_ADJ['b']:.2f}, saved)" if k == "[ ]" else a) for k, a in rows]
        out.append((title, rows))
    return out


def help_content(width: int, color: bool) -> list[str]:
    """The help text as styled lines for a box `width` columns wide inside: sections of key | action tables, two columns when wide."""
    sections = help_sections()
    H, R, K = ("\x1b[1m\x1b[36m", "\x1b[0m", "\x1b[1m") if color else ("", "", "")

    def block(title: str, rows: list, w: int) -> list[str]:
        out = [H + title + R]
        kw = 12
        for keys, act in rows:
            caps = " ".join((f"{K}[{k}]{R}" if color else f"[{k}]") for k in keys.split(" "))
            vis = len(SGR_RE.sub("", caps))
            out.append(caps + " " * max(1, kw + 2 - vis) + fit(act, max(4, w - kw - 2)))
        return out
    if width >= 104:
        cw_ = (width - 3) // 2
        left = block(*sections[0], cw_) + [""] + block(*sections[2], cw_) + [""] + block(*sections[4], cw_)
        right = block(*sections[1], cw_) + [""] + block(*sections[3], cw_) + [""] + block(*sections[5], cw_)
        n = max(len(left), len(right))
        left += [""] * (n - len(left))
        right += [""] * (n - len(right))
        lines = []
        for a, b in zip(left, right):
            vis = len(SGR_RE.sub("", a))
            lines.append(a + " " * max(1, cw_ + 3 - vis) + b)
        return lines
    lines: list[str] = []
    for sec in sections:
        lines += block(*sec, width) + [""]
    return lines[:-1]


def parse_keys(data: bytes, dec=None) -> list[str]:
    """Key names out of raw terminal bytes: UP DOWN LEFT RIGHT SUP SDOWN DEL ENTER BACK TAB STAB ESC F2 CTRL_U CTRL_C, or one character each.
    A paste arrives as many characters and stays text. `dec` is an incremental UTF-8 decoder (a character may be split across reads)."""
    import codecs
    dec = dec or codecs.getincrementaldecoder("utf-8")("ignore")
    keys: list[str] = []
    i, n = 0, len(data)
    while i < n:
        b = data[i:i + 1]
        if b == b"\x1b":
            if i + 1 >= n:
                keys.append("ESC")
                break
            if data[i + 1:i + 2] in (b"[", b"O"):
                j = i + 2
                while j < n and not (0x40 <= data[j] <= 0x7e):
                    j += 1
                if j >= n:
                    break
                params, final = data[i + 2:j].decode("ascii", "ignore"), chr(data[j])
                shift = params.endswith(";2") or params == "2"
                name = {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT", "Z": "STAB", "H": "HOME"}.get(final, "")
                if final == "~":
                    name = {"3": "DEL", "12": "F2", "1": "HOME", "7": "HOME"}.get(params.split(";")[0], "")
                elif data[i + 1:i + 2] == b"O" and final == "Q":
                    name = "F2"
                if shift and name in ("UP", "DOWN"):
                    name = "S" + name
                if name:
                    keys.append(name)
                i = j + 1
                continue
            keys.append("ESC")
            i += 1
            continue
        txt = dec.decode(data[i:i + 1])
        i += 1
        for ch in txt:
            if ch in "\r\n":
                keys.append("ENTER")
            elif ch in "\x7f\x08":
                keys.append("BACK")
            elif ch == "\t":
                keys.append("TAB")
            elif ch == "\x15":
                keys.append("CTRL_U")
            elif ch == "\x0c":
                keys.append("CTRL_L")
            elif ch == "\x03":
                keys.append("CTRL_C")
            elif ch >= " ":
                keys.append(ch)
    return keys


class KeyReader:
    def __init__(self) -> None:
        import codecs
        self.dec = codecs.getincrementaldecoder("utf-8")("ignore")

    def read(self, timeout: float) -> list[str]:
        if WIN:
            import msvcrt
            end, keys = time.time() + timeout, []
            while time.time() < end or msvcrt.kbhit():
                if not msvcrt.kbhit():
                    time.sleep(0.01)
                    continue
                c = msvcrt.getwch()
                if c in ("\x00", "\xe0"):
                    code = msvcrt.getwch()
                    name = {"K": "LEFT", "M": "RIGHT", "H": "UP", "P": "DOWN", "S": "DEL", "<": "F2"}.get(code, "")
                    if name:
                        keys.append(name)
                else:
                    keys += parse_keys(c.encode("utf-8"), self.dec)
                if not msvcrt.kbhit():
                    break
            return keys
        import select
        if not select.select([sys.stdin], [], [], timeout)[0]:
            return []
        return parse_keys(os.read(sys.stdin.fileno(), 4096), self.dec)


def q_total(rows: list[dict], cur_left: float = 0.0) -> tuple[int, str]:
    """(tracks after the current one, 'about m:ss left' or '') from the durations that are known."""
    cur = next((i for i, r in enumerate(rows) if r.get("current")), 0)
    after = rows[cur + 1:]
    sec, unknown = cur_left, 0
    for r in after:
        v = hit_seconds(r.get("duration") or "")
        if v is None:
            unknown += 1
        else:
            sec += v
    txt = (f"about {mmss(sec)}" + ("+" if unknown else "") + " left") if (sec or after) else ""
    return len(after), txt


def list_window(n: int, sel: int, start: int, visible: int) -> int:
    """First visible index so that `sel` stays on screen."""
    visible = max(1, visible)
    if sel < start:
        start = sel
    elif sel == start + visible:
        start = sel - visible + 1
    elif sel > start + visible:
        start = sel - visible // 3          # a jump far away: the selection lands in the top third
    return max(0, min(start, max(0, n - visible)))


def row_line(text: str, tail: str, rw: int, selected: bool, color: bool) -> str:
    tail_w = swidth(tail)
    main = fit(text, max(1, rw - tail_w - (1 if tail else 0)))
    pad = max(0, rw - swidth(main) - tail_w)
    line = main + " " * pad + tail
    if selected:
        return ("\x1b[7m" + line + "\x1b[0m") if color else ">" + line[1:]
    return line


def panel_lines(d: dict, rw: int, room: int, color: bool) -> list[str]:
    """The queue, search or device list, exactly `room` lines (or fewer when there is nothing more)."""
    B, R, DIM = ("\x1b[1m", "\x1b[0m", "\x1b[2m") if color else ("", "", "")
    out: list[str] = []
    panel = d.get("panel")
    if room <= 0:
        return out
    if panel == "search":
        head = ("Ask: " if d.get("ask") else "Search: ") + (d.get("input") if d.get("input") is not None else d.get("query") or "")
        if d.get("searching"):
            head += "   (thinking...)" if d.get("ask") else "   (searching...)"
        out.append(B + fit(head, rw) + R)
        res = d.get("results") or []
        if d.get("ask") and res and not d.get("searching"):
            out.append(DIM + fit(f'"{d.get("ask_title") or "answer"}": {len(res)} tracks   [P] play all  [A] queue all  Enter play  a add  n next', rw) + R)
        if d.get("perr"):
            out.append(fit(str(d["perr"]), rw))
        elif not res and not d.get("searching"):
            out.append(DIM + fit("press / and type something to search" if not d.get("query") else "(no results)", rw) + R)
        vis = room - len(out)
        st = list_window(len(res), d.get("rsel", 0), d.get("rstart", 0), vis)
        d["rstart"] = st
        for i in range(st, min(len(res), st + vis)):
            r = res[i]
            out.append(row_line(f"  {i + 1:>2}. {r['title']}" + (f" - {r['artist']}" if r.get("artist") else ""), r.get("duration") or "", rw,
                                i == d.get("rsel", 0), color))
        return out[:room]
    if panel == "devices":
        out.append(B + fit("Devices (Enter views one)", rw) + R)
        devs = d.get("devices") or []
        st = list_window(len(devs), d.get("dsel", 0), 0, room - 1)
        for i in range(st, min(len(devs), st + room - 1)):
            out.append(row_line("  " + devs[i]["line"], "", rw, i == d.get("dsel", 0), color))
        return out[:room]
    rows = d.get("queue") or []
    after, left = q_total(rows, d.get("cur_left") or 0.0)
    n = len(rows)
    cur = next((i for i, r in enumerate(rows) if r.get("current")), 0)
    head = f"Queue: {n} tracks" + (f", {cur} played above" if cur and n else "") + f", {after} after the current one" + (f", {left}" if left else "")
    out.append(B + fit(head, rw) + R)
    if d.get("confirm") in ("clear", "mix"):
        cc = d.get("clear_counts") or (0, 0, 0)
        q_txt = (f"Clear: [a] after this song ({cc[0]})  [b] before this song ({cc[1]})  [u] all upcoming ({cc[2]})  Esc cancel"
                 if d["confirm"] == "clear" else f"Replace {d.get('mix_n', 0)} upcoming tracks with this mix? y / n  (M adds it instead)")
        out.append(("\x1b[33m" + fit(q_txt, rw) + R) if color else fit(q_txt, rw))
    if d.get("noqueue"):
        out.append(DIM + fit(d["noqueue"], rw) + R)
        return out[:room]
    if not rows:
        out.append(DIM + fit("(the queue is empty)", rw) + R)
        return out[:room]
    r0 = rows[cur]
    now_txt = f" > now playing: {r0['title'] or '(loading title)'}" + (f" - {r0['artist']}" if r0.get("artist") else "")
    hint = "   ('.' or Home: jump to current)" if d.get("qhint") else ""
    out.append(B + fit(now_txt, max(10, rw - swidth(hint))) + R + (DIM + hint + R if hint else ""))
    vis = room - len(out)
    if vis <= 0:
        return out[:room]
    sel = d.get("qsel")
    auto = d.get("qauto", True)
    focus = (min(cur + 1, n - 1) if sel is None else sel)
    st = min(cur + 1, max(0, n - 1)) if auto else (d.get("qstart") or 0)
    eff = vis
    for _ in range(3):                              # leave room for the "more above/below" lines, keep the focus on screen
        eff = vis - (1 if (st > 0 and not auto) else 0) - (1 if st + vis - (1 if (st > 0 and not auto) else 0) < n else 0)
        if not auto:
            st = list_window(n, focus, st, max(1, eff))
    d["qstart"] = st
    end = min(n, st + max(1, eff))
    width = len(str(n))
    if st > 0 and not auto:
        out.append(DIM + fit(f"   ... {st} more above" + (f" ({min(st, cur)} played)" if st <= cur + 1 else ""), rw) + R)
    for i in range(st, end):
        r = rows[i]
        flags = (" [mix]" if r.get("mix") else "") + (" [radio]" if r.get("radio") else "") + (" [ask]" if r.get("source") == "ask" else "")
        mark = "*" if r.get("current") else " "
        out.append(row_line(f" {mark}{r['n']:>{width}} {r['title'] or '(loading title)'}" + (f" - {r['artist']}" if r.get("artist") else ""),
                            (r.get("duration") or "") + flags + (f"  by {r['by'][:16]}" if r.get("by") else ""), rw, sel is not None and i == sel, color))
    if end < n:
        out.append(DIM + fit(f"   ... {n - end} more below", rw) + R)
    return out[:room]


def art_dims(cols: int, rows: int, panel: str) -> tuple[int, int]:
    """(width, height) of the art block for this screen and panel, (0, 0) when there is no room or the panel needs the space."""
    wide = cols >= 90 and rows >= 24
    if not (cols >= 64 and rows >= 16 and (wide or panel == "now")):
        return 0, 0
    ah = min(rows - 4, 20)
    aw = ah * 2
    if aw > cols // 2:
        aw, ah = (cols // 2) // 2 * 2, (cols // 2) // 4 * 2
    return aw, ah


def build_frame(cols: int, rows: int, d: dict, art: list[str] | None, bars: list[float] | None, color: bool = True) -> list[str]:
    """The whole screen as `rows` strings (each may carry ANSI codes). d holds the player state:
    local, status, title, pos, dur, vol, index, count, next, others (list of strings), msg, vid, and for the panels
    panel (now|queue|search|devices), queue, qsel, results, rsel, input, header, disabled."""
    B, R, DIM = ("\x1b[1m", "\x1b[0m", "\x1b[2m") if color else ("", "", "")
    cols = max(20, cols)
    panel = d.get("panel") or "now"
    wide = cols >= 90 and rows >= 24
    show_now = wide or panel == "now"
    show_list = wide or panel != "now"
    out: list[str] = []
    aw, ah = art_dims(cols, rows, panel) if show_now else (0, 0)
    strip = d.get("jam_strip") if not d.get("help") else None
    side = bool(strip) and cols >= STRIP_SIDE_MIN_COLS and rows >= 18
    rw = max(1, cols - (aw + 3 if aw else 0) - 1 - (STRIP_SIDE_W + 2 if side else 0))     # never the last column: some terminals wrap there
    strip_lines: list[str] = []
    if strip:
        strip_lines = jam_strip_lines(strip, STRIP_SIDE_W if side else cols - 1, side, color, int(d.get("strip_sel") or 0), bool(d.get("strip_flash")),
                                      3 if rows >= 20 else 1)
        if not side and rows < 16:
            strip_lines = []
    right: list[str] = []
    if d.get("header"):
        right.append(("\x1b[36m" if color else "") + fit(d["header"], rw) + R)
    if show_now and (d.get("local") or d.get("remote")):
        t, a = (d["song"], d.get("artist_name") or "") if "song" in d else split_title(d.get("title") or "")
        right.append(B + fit(t or "(loading)", rw) + R)
        right.append(fit(a, rw))
        right.append("")
        pos, dur = d.get("pos") or 0, d.get("dur") or 0
        tm, td = mmss(pos), mmss(dur)
        bw = rw - len(tm) - len(td) - 4
        if bw >= 4:
            fill = int(bw * min(1.0, pos / dur)) if dur else 0
            right.append(f"{tm} [" + "=" * max(0, fill - 1) + (">" if fill else "") + "-" * (bw - fill) + f"] {td}")
        else:
            right.append(fit(f"{tm} / {td}", rw))
        state = (d.get("status") or "stopped").upper()
        if d.get("kind") == "taken":
            state = ("\x1b[33m" if color else "") + f"TAKEN by {d.get('by')}  (t to take it back, v to view it)" + R
        elif d.get("kind") == "yielded":
            state = ("\x1b[36m" if color else "") + f"YIELDED to {d.get('by')}" + R
        elif d.get("fail"):
            state = ("\x1b[31m" if color else "") + "STOPPED: " + fit(str(d["fail"]), max(10, rw - 12)) + R
        src = d.get("source") or ("radio" if d.get("radio") else "")
        tag = f"   [{src}]" if src in ("radio", "mix", "ask", "device", "playlist") else ""
        right.append(fit(f"{state}   vol {'-' if d.get('vol') is None and d.get('remote') else int(d.get('vol') or 0)}" + ("  SHUFFLE" if d.get("shuffle") else "") + f"   track {(d.get('index') or 0) + 1}/{d.get('count') or 0}{tag}", rw))
        right.append(DIM + fit("next: " + (d.get("next") or "(end of queue)"), rw) + R)
        if d.get("note"):
            right.append(DIM + fit(d["note"], rw) + R)
        right.append("")
        lyr = d.get("lyrics")
        if (bars is not None or lyr is not None) and d.get("kind") != "taken":
            reserve = (8 if show_list and wide else 0)
            room = max(0, min((12 if lyr is not None else 10) if not show_list else 4, rows - 3 - len(right) - 1 - reserve))
            if lyr is not None and room:
                res = lyr.get("res")
                if res is None:
                    right.append(DIM + fit("lyrics: looking ...", rw) + R)
                    room = 0
                elif res.get("kind") == "none":
                    right.append(DIM + fit("(no lyrics found; l shows the level bars)", rw) + R)
                    room -= 1
                else:
                    for txt, cur_line in ytm_lyrics.window(res, float(d.get("pos") or 0), float(d.get("dur") or 0), room):
                        right.append((B + fit("> " + txt, rw) + R) if cur_line else (DIM + fit("  " + txt, rw) + R))
                    room = 0
            if bars is None:
                room = 0
            for lv in range(room, 0, -1):
                right.append("".join("#" if b * room >= lv - 0.5 else " " for b in bars)[:rw])
            if d.get("synthetic") and room:
                right.append(DIM + fit("(simulated levels)", rw) + R)
    elif show_now:
        right.append(B + fit("Nothing is playing on this machine", rw) + R)
        if d.get("fail"):
            right.append(("\x1b[31m" if color else "") + fit("stopped: " + str(d["fail"]), rw) + R)
        right.append("")
        if d.get("others"):
            right.append("Other devices:")
            right += [fit("  " + o, rw) for o in d["others"]]
            if d.get("hint"):
                right += ["", fit(d["hint"], rw)]
        else:
            right.append(fit("Start something with: ytm play <query>   (or press / to search)", rw))
    elif d.get("title"):       # a list panel on a small screen: keep one line of what plays
        t, a = split_title(d.get("title") or "")
        right.append(B + fit(t + (f" - {a}" if a else "") + f"  {mmss(d.get('pos') or 0)}/{mmss(d.get('dur') or 0)}", rw) + R)
    body_h = rows - 2 - (0 if side else len(strip_lines))
    if d.get("msg"):
        right.append(fit(d["msg"], rw))
    if show_list:
        room = body_h - len(right) - (1 if right and right[-1] != "" else 0)
        lines = panel_lines(d if d.get("panel") not in ("now", "devices") else dict(d, panel="queue"), rw, room, color)
        if right and right[-1] != "":
            right.append("")
        right += lines
    elif d.get("help"):
        pass
    for i in range(body_h):
        r = right[i] if i < len(right) else ""
        if side and i < len(strip_lines):
            r = vpad(r, rw) + "  " + strip_lines[i]
        if aw:
            left = art[i] if art and i < len(art) else " " * aw
            if d.get("kind") == "taken" and color and art:
                left = DIM + left
            out.append(left + R + "\x00" + r)   # left | right: painted separately, so bars never repaint the art
        else:
            out.append(r)
    if not side:
        out.extend(strip_lines)
    out.append("")
    out.append(d["footer_note"] if d.get("footer_note") else hint_line("input" if d.get("input") is not None else panel, cols, d.get("disabled"), color))
    return out


SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")


def sgr_string(st: tuple) -> str:
    bold, dim, rev, fg, bg = st
    if not (bold or dim or rev or fg or bg):
        return ""
    return "\x1b[0m" + ("\x1b[1m" if bold else "") + ("\x1b[2m" if dim else "") + ("\x1b[7m" if rev else "") + fg + bg


def sgr_apply(st: tuple, code: str) -> tuple:
    bold, dim, rev, fg, bg = st
    nums = [int(x) if x else 0 for x in code.split(";")] if code else [0]
    i = 0
    while i < len(nums):
        n = nums[i]
        if n == 0:
            bold = dim = rev = False
            fg = bg = ""
        elif n == 1:
            bold = True
        elif n == 2:
            dim = True
        elif n == 22:
            bold = dim = False
        elif n == 7:
            rev = True
        elif n == 27:
            rev = False
        elif n in (38, 48) and i + 1 < len(nums):
            take = 4 if nums[i + 1] == 2 else 2
            seq = "\x1b[" + ";".join(str(x) for x in nums[i:i + 1 + take]) + "m"
            if n == 38:
                fg = seq
            else:
                bg = seq
            i += take
        elif 30 <= n <= 37 or 90 <= n <= 97:
            fg = f"\x1b[{n}m"
        elif n == 39:
            fg = ""
        elif 40 <= n <= 47 or 100 <= n <= 107:
            bg = f"\x1b[{n}m"
        elif n == 49:
            bg = ""
        i += 1
    return (bold, dim, rev, fg, bg)


def to_cells(line: str, width: int) -> list[tuple[str, str]]:
    """A line (with SGR colour codes) as exactly-positioned cells (style, character); a wide character takes two cells, the second
    one empty. Anything past `width` columns is dropped. Other escape sequences are ignored."""
    cells: list[tuple[str, str]] = []
    st = (False, False, False, "", "")
    i, n = 0, len(line)
    while i < n and len(cells) < width:
        ch = line[i]
        if ch == "\x1b":
            m = SGR_RE.match(line, i)
            if m:
                st = sgr_apply(st, m.group(1))
                i = m.end()
            else:
                i += 1
            continue
        w = cw(ch)
        i += 1
        if ch < " " or ch == "\x7f":
            continue
        if w == 0:
            if cells and cells[-1][1]:
                cells[-1] = (cells[-1][0], cells[-1][1] + ch)
            continue
        if len(cells) + w > width:
            break
        style = sgr_string(st)
        cells.append((style, ch))
        if w == 2:
            cells.append((style, ""))
    return cells


def pad_cells(cells: list, width: int) -> list:
    return (cells + [("", " ")] * max(0, width - len(cells)))[:width]


def compose(cols: int, rows: int, lines: list[str]) -> tuple[list[list[tuple[str, str]]], int]:
    """The frame lines as a grid of exactly rows x cols cells. A line "left\x00right" is an art column plus a right panel: the left part
    is padded to the art width, three blank columns follow, and the right part is cut to the room that is left, so nothing from
    one side can land on the other."""
    aw = 0
    for ln in lines:
        if "\x00" in ln:
            aw = max(aw, len(to_cells(ln.split("\x00", 1)[0], cols)))
    grid = []
    for r in range(rows):
        ln = lines[r] if r < len(lines) else ""
        if "\x00" in ln:
            left, right = ln.split("\x00", 1)
            rest = max(0, cols - aw - 3)
            row = pad_cells(to_cells(left, aw), aw) + pad_cells([], 3) + pad_cells(to_cells(right, rest), rest)
        else:
            row = pad_cells(to_cells(ln, cols), cols)
        grid.append(row[:cols])
    return grid, aw


def render_cells(cells: list) -> str:
    out, cur = ["\x1b[0m"], ""
    for style, ch in cells:
        if not ch:
            continue
        if style != cur:
            out.append("\x1b[0m" + style if style else "\x1b[0m")
            cur = style
        out.append(ch)
    out.append("\x1b[0m")
    return "".join(out)


def paint_grid(prev: list | None, grid: list, cols: int) -> str:
    """Escape codes that bring the screen from `prev` to `grid`, only for the cells that changed (each run is addressed by row and
    column). The last column is never written: some terminals wrap or scroll there."""
    out = []
    emit = cols - 1
    for r, row in enumerate(grid):
        old = prev[r] if prev is not None and r < len(prev) else None
        c = 0
        while c < emit:
            if old is not None and old[c] == row[c]:
                c += 1
                continue
            start = c - 1 if (row[c][1] == "" and c > 0) else c
            end = c
            while end < emit and (old is None or old[end] != row[end]):
                end += 1
            while end < emit and row[end][1] == "":
                end += 1
            out.append(f"\x1b[{r + 1};{start + 1}H" + render_cells(row[start:end]))
            c = end
    return "".join(out)


def draw_box(grid: list, top: int, left: int, w: int, title: str, lines: list[str], selected: int | None = None, color: bool = True,
             rounded: bool = False) -> None:
    """A bordered box drawn inside the cell grid (an overlay): +-- title --+ and | content |, `selected` shown in reverse."""
    rows, cols = len(grid), len(grid[0]) if grid else 0
    w = max(6, min(w, cols - left))
    h = len(lines) + 2
    ttl = f"- {title} " if title else ""
    tl, tr, bl, br, hz, vt = ("\u256d", "\u256e", "\u2570", "\u256f", "\u2500", "\u2502") if rounded else ("+", "+", "+", "+", "-", "|")
    box = [tl + ttl.replace("-", hz) + hz * max(0, w - 2 - len(ttl)) + tr]
    for i, ln in enumerate(lines):
        inner = to_cells(ln, w - 4)
        if selected is not None and i == selected and color:
            inner = [(("\x1b[0m\x1b[7m"), ch) for _s, ch in pad_cells(inner, w - 4)]
        box.append([("", vt), ("", " ")] + pad_cells(inner, w - 4) + [("", " "), ("", vt)])
    box.append(bl + hz * (w - 2) + br)
    for k, row in enumerate(box):
        r = top + k
        if not 0 <= r < rows:
            continue
        cells = pad_cells(to_cells(row, w), w) if isinstance(row, str) else row
        grid[r][left:left + w] = cells[:w]
        del grid[r][cols:]


def overlays(grid: list, d: dict, color: bool) -> None:
    """Help, the device switcher and the search prompt as boxes over the composed frame."""
    rows, cols = len(grid), len(grid[0]) if grid else 0
    if d.get("help"):
        for row in grid:        # the viewer stays visible behind the box, dimmed
            for i, (st, ch) in enumerate(row):
                row[i] = ((st or "\x1b[0m") + ("" if "\x1b[2m" in st else "\x1b[2m"), ch)
        w = min(cols - 2, 112)
        content = help_content(w - 4, color)
        room = max(1, rows - 5)
        scroll = max(0, min(int(d.get("hscroll") or 0), max(0, len(content) - room)))
        d["hscroll"] = scroll
        view = content[scroll:scroll + room]
        more = len(content) > room
        foot = ("\x1b[2m" if color else "") + ("Up/Down scroll   " if more else "") + "Esc or ? to close" + ("\x1b[0m" if color else "")
        lines = view + [""] * (room - len(view)) + [foot]
        draw_box(grid, max(0, (rows - len(lines) - 2) // 2), max(0, (cols - w) // 2), w, "ytm keys", lines, None, color,
                 rounded=not d.get("mono_box"))
        return
    if d.get("jam") is not None:
        w = min(cols - 4, 92)
        lines, sel = d["jam"]["lines"], d["jam"]["sel"]
        lines = [fit(x, w - 4) for x in lines]
        link = d["jam"].get("link")
        top = max(0, (rows - len(lines) - 2 - (1 if link else 0)) // 2)
        draw_box(grid, top, max(0, (cols - w) // 2), w, "jam", lines, sel, color, rounded=not d.get("mono_box"))
        if link and rows:
            r = min(rows - 1, top + len(lines) + 2)       # the link sits below the border, whole on one row, so it can be selected and copied
            cells = to_cells(link, len(link))
            c0 = max(0, (cols - len(link)) // 2) if len(link) < cols else 0
            grid[r][c0:c0 + len(cells)] = cells[:cols - c0]
            del grid[r][cols:]
        return
    if d.get("panel") == "devices":
        rowsd = d.get("devices") or []
        w = min(cols - 2, 100)
        if rowsd and "state" in rowsd[0]:
            plain = [x["line"] for x in rowsd][:max(1, rows - 4)]
            w = max(30, min(w, max(swidth(p) for p in plain) + 12))
            lines = [device_line(x, w - 4, color, bool(d.get("mono_box"))) for x in rowsd][:max(1, rows - 4)]
        else:
            lines = [fit(x["line"], cols - 6) for x in rowsd][:max(1, rows - 4)] or ["(no devices)"]
            w = max(30, min(cols - 2, max(swidth(x) for x in lines) + 4, 100))
        draw_box(grid, max(0, (rows - len(lines) - 2) // 2), max(0, (cols - w) // 2), w, "devices", lines, min(d.get("dsel", 0), len(lines) - 1), color)
    if d.get("input") is not None:
        w = min(cols - 4, 70)
        pre = "ask: " if d.get("input_kind") == "ask" else "/ "
        txt = fit(pre + d["input"] + "_", w - 4) if swidth(pre + d["input"] + "_") <= w - 4 else "..." + "".join(list(pre + d["input"] + "_")[-(w - 8):])
        draw_box(grid, max(0, rows - 5), max(0, (cols - w) // 2), w, "ask the AI" if d.get("input_kind") == "ask" else "search", [txt], None, color)


def local_state() -> dict:
    d = load_json(STATE)
    return d if isinstance(d, dict) else {"status": "stopped"}


EXT_KEYS_OFF = ("n/p next prev  ", "+/- vol  ", "</> or arrows seek  ", "Enter jump  ", "d remove  ", "K/J move  ", "c clear  ", "m mix  ")


class ViewState:
    """What the viewer remembers between frames. Plain data, so a test can drive it without a terminal."""

    def __init__(self, target: str | None = None) -> None:
        self.target = target          # None = this machine
        self.panel = "now"
        self.prev_panel = "now"
        self.qsel = 0
        self.qstart = 0
        self.qauto = True              # the list follows the track: the next song at the top
        self.qmanual_until = 0.0       # no auto-follow until this time after a manual move
        self.q_last = None             # (video id, index) of the current track at the last frame
        self.rsel = 0
        self.rstart = 0
        self.dsel = 0
        self.dsel_auto = False         # the selection follows the first playing device until a key moves it
        self.input: str | None = None
        self.query = ""
        self.results: list[dict] = []
        self.input_kind = "search"      # what the input line at the bottom is for: search or ask
        self.is_ask = False             # the search panel currently shows the answer to an ask
        self.ask_id = 0                 # bumped to discard an answer that is no longer wanted
        self.ask_title = ""
        self.searching = False
        self.perr = ""
        self.confirm = ""
        self.pending: dict | None = None
        self.mix_n = 0
        self.help = False
        self.jam_on = False             # the Jam panel (J opens it from any panel)
        self.jam_sel = 0                # highlighted jam in the list
        self.jam_view: dict = {}        # this device's jam state (hub view)
        self.jam_jams: list[dict] = []  # open jams on the sync service
        self.jam_msg = ""               # result of the last key in the panel
        self.jam_err = ""               # the sync service could not be reached
        self.jam_me = ""                # this device's name on the sync service
        self.jam_mode = "list"          # list | settings | rename
        self.jam_name_input = ""
        self.jam_qr = False             # the Jam panel shows the public join link as a QR code (key I)
        self.jam_presettings: dict = {} # settings chosen before hosting; sent with the start
        self.jam_radio = False             # the start screen's radio toggle
        self.strip_sel = 0              # the request the jam strip's Y/X act on (Z moves to the next)
        self.strip_cache: tuple = (0.0, None)
        self.strip_seen: set | None = None   # request keys already toasted
        self.strip_flash = 0.0          # the strip's title blinks until then (a new request came in)
        self.jam_loaded_at = 0.0        # when the panel last asked the hub (it asks again every few seconds while open)
        self.hscroll = 0
        self.redraw = False
        self.note_until = 0.0
        self.msg, self.msg_until = "", 0.0
        self.busy = False
        self.all: tuple | None = None       # (now, devs, me, ext list, fetched local time)
        self.neterr = ""
        self.levels: tuple[list[float], float] = ([], 0.0)
        self.ov: dict = {}                  # optimistic overrides for a remote session
        self.vid_times: list[float] = []

    def say(self, msg: str) -> None:
        self.msg, self.msg_until = msg, time.time() + 6


def remote_display(V: ViewState, now_t: float) -> dict:
    """The display dict for a remote device or external session out of the last sync fetch (position interpolated)."""
    d: dict = {"local": False, "remote": True, "panel": V.panel, "header": f"viewing: {V.target} (remote)"}
    if V.all is None:
        d.update(title="", status="stopped", note=V.neterr or "connecting ...")
        return d
    svc_now, devs, me, ext, fetched = V.all
    est = svc_now + (now_t - fetched)         # the service's clock right now
    name = next((n for n in devs if n.lower() == (V.target or "").lower()), None)
    if name is not None:
        ds = dict(devs[name])
        ov = V.ov if V.ov and fetched < V.ov.get("t", 0) + 1.0 else {}
        q = list(ds.get("queue") or [])
        idx = min(ds.get("index") or 0, max(0, len(q) - 1))
        if ov.get("remove") is not None and 0 <= ov["remove"] < len(q) and ov.get("t", 0) > fetched - 1:
            q.pop(ov["remove"])
        idx = min(ov.get("index", idx), max(0, len(q) - 1))
        state = ov.get("state") or ds.get("state") or "stopped"
        pos = ov["pos"] if "pos" in ov else (ds.get("position") or 0) + (max(0, est - ds.get("updated", est)) if ds.get("state") == "playing" and ds.get("daemon_up") else 0)
        if "pos" in ov and state == "playing":
            pos += max(0, now_t - ov["t"])
        elif "pos" not in ov and ov.get("state") == "playing" and ds.get("state") != "playing":
            pos = ds.get("position") or 0
        rows = []
        for i, it in enumerate(q):
            t, a = show_title(it.get("title") or "") if it.get("title") else ("", "")
            rows.append({"n": i + 1, "id": it["id"], "title": t or it.get("title") or "", "artist": a, "duration": "", "current": i == idx,
                         "mix": False, "radio": False, "source": ""})
        cur = q[idx] if q else None
        nxt = q[idx + 1] if cur and idx + 1 < len(q) else None
        t, a = split_title((cur or {}).get("title") or ds.get("title") or "")
        d.update(shuffle=bool(ds.get("shuffle")), title=(f"{t} - {a}" if a else t) if cur else "", status=state, pos=pos, dur=ds.get("duration") or 0, vol=None, index=idx,
                 count=len(q), next=split_title(nxt["title"])[0] + (f" - {split_title(nxt['title'])[1]}" if split_title(nxt["title"])[1] else "")
                 if nxt and nxt.get("title") else ("(loading title)" if nxt else ""), queue=rows, vid=cur["id"] if cur else "",
                 cur_left=max(0.0, (ds.get("duration") or 0) - pos))
        if ds.get("taken_by") and state == "paused":
            d.update(kind="taken", by=ds["taken_by"])
        if ds.get("fail"):
            d["fail"] = ds["fail"]
        if not ds.get("daemon_up"):
            d["note"] = "no player is running there (cannot be controlled)"
            d["disabled"] = EXT_KEYS_OFF
        return d
    x = next((e for e in ext if e["device"].lower() == (V.target or "").lower() and e.get("state") != "stopped"), None)
    if x is not None:
        pos = (x.get("position") or 0) + (max(0, est - x.get("updated", est)) if x.get("state") == "playing" else 0)
        d.update(title=ext_title(x), status=x["state"], pos=pos, dur=x.get("duration") or 0, vol=None, index=0, count=1, next="", vid=x.get("vid") or "",
                 queue=[], noqueue="queue data is not available for sessions outside ytm", note="outside ytm: only pause is possible"
                 + ("" if x.get("pausable", True) else " (and not even that for this one)"), disabled=EXT_KEYS_OFF)
        return d
    d.update(title="", status="stopped", note=f"{V.target}: no session right now", queue=[], disabled=EXT_KEYS_OFF)
    return d


DEV_RANK = {"playing": 0, "paused": 1, "taken": 2, "stopped": 3, "offline": 4}


def device_rows(V: ViewState) -> list[dict]:
    """The device switcher rows: playing first (most recently active first), then paused, taken, stopped, offline.
    Each row: line (plain text), target (None = this machine), state, name, title, artist, pos, me, since."""
    rows = []
    loc = local_state() if daemon_alive() else {"status": "stopped"}
    lt, la = split_title(str(loc.get("title") or ""))
    lst = loc.get("status") or "stopped"
    if lst == "paused" and loc.get("kind") == "taken":
        lst = "taken"
    rows.append({"target": None, "name": "this machine", "state": lst if lst in DEV_RANK else "stopped", "title": lt, "artist": la,
                 "pos": loc.get("position") or 0, "me": True, "since": time.time() if lst == "playing" else 0.0})
    if V.all:
        svc_now, devs, me, ext, fetched = V.all
        est = svc_now + (time.time() - fetched)
        for n, ds in devs.items():
            if n == me:
                continue
            q = ds.get("queue") or []
            full = q[min(ds.get("index") or 0, len(q) - 1)]["title"] if q else ""
            t, a = split_title(full)
            st = ds.get("state") or "stopped"
            if not ds.get("daemon_up"):
                st = "offline"
            elif st == "paused" and ds.get("taken_by"):
                st = "taken"
            rows.append({"target": n, "name": n, "state": st if st in DEV_RANK else "stopped", "title": t, "artist": a, "pos": live_pos(ds, est) if q else 0,
                         "me": False, "since": ds.get("played_at") or ds.get("updated") or 0})
        for x in ext:
            if x.get("state") != "stopped":
                st = x["state"] if x["state"] in DEV_RANK else "stopped"
                rows.append({"target": x["device"], "name": x["label"], "state": st, "title": x.get("title") or "", "artist": x.get("artist") or "",
                             "pos": ext_pos(x, est), "me": False, "since": x.get("played_at") or x.get("updated") or 0})
    rows.sort(key=lambda r: (DEV_RANK[r["state"]], -(r["since"] or 0), r["me"]))
    for r in rows:
        r["line"] = f"{r['name']}" + (" (this machine)" if r["me"] else "") + f": {r['state']}" + (f"  {r['title']}" if r["title"] else "")
    return rows


def default_dev_sel(rows: list[dict]) -> int:
    """The first playing device that is not this machine; else the first other device; else 0."""
    for pred in (lambda r: r["state"] == "playing" and not r["me"], lambda r: not r["me"]):
        for i, r in enumerate(rows):
            if pred(r):
                return i
    return 0


def device_line(r: dict, w: int, color: bool, mono: bool = False) -> str:
    """One row of the switcher box, `w` columns: symbol, name, tag, title - artist, position at the right."""
    st = r.get("state") or "stopped"
    sym = {"playing": ">" if mono else "\u25b6", "paused": "|" if mono else "\u2016", "taken": "|" if mono else "\u2016"}.get(st, "." if mono else "\u00b7")
    B, DIM, G, R = ("\x1b[1m", "\x1b[2m", "\x1b[32m", "\x1b[0m") if color else ("", "", "", "")
    tag = " (this machine)" if r.get("me") else ""
    pos = mmss(r.get("pos") or 0) if st in ("playing", "paused", "taken") and r.get("title") else ""
    what = r.get("title") or ""
    if what and r.get("artist"):
        what += " - " + r["artist"]
    if st == "taken":
        what = (what + "  " if what else "") + "(taken)"
    elif st in ("stopped", "offline") and not what:
        what = st
    elif st == "offline":
        what += "  (offline)"
    tail = " " + pos if pos else ""
    head_w = min(swidth(r["name"]) + swidth(tag), max(8, w // 3))
    name = fit(r["name"], max(4, head_w - swidth(tag)))
    fixed = 2 + swidth(name) + swidth(tag) + 2 + swidth(tail)
    body = fit(what, max(0, w - fixed))
    gap = " " * max(0, w - fixed - swidth(body))
    if st == "playing":
        return G + sym + R + " " + B + name + R + DIM + tag + R + "  " + B + body + R + gap + B + tail + R
    if st in ("paused", "taken"):
        return DIM + sym + " " + name + tag + "  " + body + gap + tail + R
    return DIM + sym + " " + name + tag + "  " + body + gap + R


QUEUE_HOLD = 6.0    # seconds after a manual move or scroll during which the queue view is not pulled back to the current track


def q_recenter(V: ViewState, rows: list[dict]) -> None:
    """Auto-follow again: the next song at the top of the list and selected."""
    cur = next((i for i, r in enumerate(rows) if r.get("current")), 0)
    V.qauto, V.qmanual_until, V.qsel = True, 0.0, max(0, min(cur + 1, len(rows) - 1))


def q_follow(V: ViewState, rows: list[dict], now_t: float) -> None:
    """Per frame: when the current track changed and the viewer is not being used to scroll, follow it."""
    n = len(rows)
    cur = next((i for i, r in enumerate(rows) if r.get("current")), 0)
    key = (rows[cur].get("id"), cur) if n else None
    if key != V.q_last:
        first = V.q_last is None
        V.q_last = key
        if key and (first or now_t >= V.qmanual_until):
            q_recenter(V, rows)
    V.qsel = max(0, min(V.qsel, n - 1)) if n else 0


def view_key(V: ViewState, k: str, act, hooks: dict) -> bool:
    """Handle one key. Returns True to quit. `act(op, **kw)` controls the viewed session; hooks: search(q), take(), view(target),
    mix(item), play_account(q), queue(), results(), dev_rows()."""
    remote = V.target is not None
    if k == "CTRL_L":
        hooks["redraw"]()
        return False
    if V.input is not None:
        if k == "ENTER":
            q, V.input = V.input.strip(), None
            if q:
                V.query, V.panel, V.rsel, V.rstart, V.perr = q, "search", 0, 0, ""
                hooks["ask" if V.input_kind == "ask" else "search"](q)
            elif not V.results:
                V.panel = V.prev_panel
        elif k in ("ESC", "CTRL_C"):
            V.input = None
        elif k == "BACK":
            V.input = V.input[:-1]
        elif k == "CTRL_U":
            V.input = ""
        elif len(k) == 1:
            V.input += k
        return False
    if V.help:
        if k in ("ESC", "?", "q", "CTRL_C"):
            V.help, V.hscroll = False, 0
        elif k in ("UP", "k"):
            V.hscroll = max(0, V.hscroll - 1)
        elif k in ("DOWN", "j"):
            V.hscroll += 1
        elif k in ("TAB", "ENTER"):
            pass
        return False
    if V.jam_on:
        return jam_panel_key(V, k, hooks)
    if k == "J":
        V.jam_on, V.jam_sel = True, 0
        hooks["jam_load"]()
        return False
    if V.confirm:
        what, V.confirm = V.confirm, ""
        if what == "clear" and k in ("a", "A"):
            act("clear_after", n=V.qsel)
            V.say("cleared after this song")
        elif what == "clear" and k in ("b", "B"):
            act("clear_before", n=V.qsel)
            V.say("cleared before this song")
        elif what == "clear" and k in ("u", "U", "y", "Y"):
            act("clear")
            V.say("cleared the upcoming queue")
        elif k in ("y", "Y") and what == "mix" and V.pending:
            hooks["mix"](V.pending, False)
        elif k == "M" and what == "mix" and V.pending:
            hooks["mix"](V.pending, True)
        return False
    if k in ("q", "Q", "CTRL_C"):
        return True
    if k == "?":
        V.help, V.hscroll = True, 0
        return False
    sd = V.strip_cache[1]
    if sd and V.target is None and k in ("y", "Y", "x", "X", "z", "Z", "C"):
        # the jam strip's keys (N is "next track" here and Tab changes panels, so: Y accept, X decline, Z next request, C copy the link)
        if k == "C":
            if str(sd.get("link") or "").startswith("http"):
                V.say("join link copied" if write_clipboard(sd["link"]) else "no clipboard tool found (Linux: wl-clipboard, xclip or xsel)")
            return False
        if k in ("z", "Z"):
            V.strip_sel = (V.strip_sel + 1) % max(1, len(sd.get("requests") or []))
        elif sd.get("host"):
            jam_strip_decide(V, k in ("y", "Y"))
        return False
    if k in ("l", "L") and V.input is None and "lyrics" in hooks:
        try:
            V.say("lyrics on (l for level bars)" if hooks["lyrics"]() else "level bars (l for lyrics)")
        except YtmError as exc:
            V.say(str(exc))
        return False
    if k == "r":
        hooks["redraw"]()
        return False
    if k == "/":
        V.prev_panel = V.panel if V.panel != "search" else V.prev_panel
        V.input, V.input_kind = "", "search"
        return False
    if k == "a" and V.panel in ("now", "queue"):
        V.prev_panel = V.panel
        V.input, V.input_kind = "", "ask"
        return False
    if k == "TAB":
        order = ["now", "queue", "search"]
        V.panel = order[(order.index(V.panel) + 1) % 3] if V.panel in order else "now"
        rows = hooks["queue"]()
        V.qsel = max(0, min(V.qsel, len(rows) - 1)) if V.panel == "queue" and rows else V.qsel
        if V.panel == "queue" and V.qauto:
            q_recenter(V, rows)
        return False
    if k in ("[", "]") and V.input is None:
        hooks["art"](-0.1 if k == "[" else 0.1)
        return False
    if k == "0" and V.input is None:
        hooks["art_reset"]()
        return False
    if k in ("D", "F2"):
        V.panel, V.dsel, V.dsel_auto = "devices", default_dev_sel(hooks["dev_rows"]()), True
        hooks["refresh"]()
        return False
    if V.panel == "devices":
        rows = hooks["dev_rows"]()
        if k in ("UP", "k"):
            V.dsel, V.dsel_auto = max(0, V.dsel - 1), False
        elif k in ("DOWN", "j"):
            V.dsel, V.dsel_auto = min(len(rows) - 1, V.dsel + 1), False
        elif k == "ENTER" and rows:
            hooks["view"](rows[V.dsel]["target"])
            V.panel = "now"
        elif k == "ESC":
            V.panel = "now"
        elif k in ("s", "S"):
            act("shuffle")
        return False
    if V.panel == "search":
        res = V.results
        if k in ("UP", "k"):
            V.rsel = max(0, V.rsel - 1)
        elif k in ("DOWN", "j"):
            V.rsel = min(len(res) - 1, V.rsel + 1)
        elif k == "ESC":
            V.panel = "now"
            if V.is_ask:
                V.ask_id += 1
                V.searching = False
        elif k in ("P", "A") and V.is_ask and any(r.get("id") for r in res):
            hooks["playall"]([r for r in res if r.get("id")], k == "P")
            V.say(("playing all " if k == "P" else "queued all ") + f"{len([r for r in res if r.get('id')])} tracks")
        elif k in ("s", "S"):
            act("shuffle")
        elif res and k in ("ENTER", "a", "n", "m"):
            r = res[min(V.rsel, len(res) - 1)]
            if r.get("action") == "account":
                if k == "ENTER" and not remote:
                    hooks["play_account"](r["q"])
                else:
                    V.say("a playlist of yours can only be played from the Enter key, on this machine")
            elif k == "m":
                if remote:
                    V.say("mix starts on this machine only; view this machine to use it")
                else:
                    hooks["mix"](r, False)
            else:
                op = {"ENTER": "playnow", "a": "add", "n": "playnext"}[k]
                act(op, vid=r["id"], title=r["title"], artist=r.get("artist") or "")
                V.say({"playnow": "playing: ", "add": "added: ", "playnext": "plays next: "}[op] + r["title"])
        return False
    if V.panel == "queue":
        rows = hooks["queue"]()
        n = len(rows)
        if k in ("UP", "k", "DOWN", "j", "K", "SUP", "SDOWN", "d", "DEL", "c") and n:
            V.qauto, V.qmanual_until = False, time.time() + QUEUE_HOLD
        if k in ("UP", "k"):
            V.qsel = max(0, V.qsel - 1)
        elif k in ("DOWN", "j"):
            V.qsel = min(n - 1, V.qsel + 1)
        elif k in (".", "HOME") and n:
            q_recenter(V, rows)
            return False
        elif k == "ENTER" and n:
            V.qmanual_until = 0.0                    # the view follows the track you just chose
            act("jump", n=V.qsel)
        elif k in ("d", "DEL") and n:
            if V.target is None and jam_member_role() in ("guest", "member"):
                r = rows[min(V.qsel, n - 1)]            # a guest or member: your own song goes at once, others' are a request
                if not r.get("id"):
                    V.say("that entry has no video id to remove")
                else:
                    def _ask(idx=r["n"] - 1, vid=r["id"], title=r["title"]) -> None:
                        try:
                            V.say(jam_remove_request(idx, vid, title))
                        except YtmError as exc:
                            V.say(str(exc))
                    threading.Thread(target=_ask, daemon=True).start()
            else:
                act("remove", n=V.qsel)
                V.qsel = max(0, min(V.qsel, n - 2))
        elif k in ("K", "SUP") and n and V.qsel > 0:
            act("move", n=V.qsel, to=V.qsel - 1)
            V.qsel -= 1
        elif k == "SDOWN" and n and V.qsel < n - 1:
            act("move", n=V.qsel, to=V.qsel + 2)
            V.qsel += 1
        elif k == "c" and n > 1:
            V.confirm = "clear"
            return False
        elif k in ("m", "M") and n:
            r = rows[min(V.qsel, n - 1)]
            if remote:
                V.say("mix starts on this machine only; view this machine to use it")
            elif k == "M":
                hooks["mix"](r, True)
            else:
                cur = next((i for i, x in enumerate(rows) if x.get("current")), 0)
                manual = [x for x in rows[cur + 1:] if not (x.get("radio") or x.get("mix"))]
                if len(manual) > 10:
                    V.confirm, V.pending = "mix", r
                    V.mix_n = len(rows) - cur - 1
                else:
                    hooks["mix"](r, False)
            return False
        elif k == "ESC":
            V.panel = "now"
        if k in ("UP", "DOWN", "j", "k", "ENTER", "d", "DEL", "K", "SUP", "SDOWN", "c", "ESC"):
            return False
    # now-playing panel (and the global keys that queue shares)
    if k == " ":
        act("toggle")
    elif k == "n":
        V.qmanual_until = 0.0
        act("next")
    elif k == "p":
        V.qmanual_until = 0.0
        act("prev")
    elif k in (".", "HOME"):
        q_recenter(V, hooks["queue"]())
    elif k in ("+", "="):
        act("vol", value=5)
    elif k in ("-", "_"):
        act("vol", value=-5)
    elif k in ("RIGHT", ">") and (V.panel == "now" or k == ">"):
        act("seek", value=10)
    elif k in ("LEFT", "<") and (V.panel == "now" or k == "<"):
        act("seek", value=-10)
    elif k in ("s", "S"):
        act("shuffle")
    elif k in ("m", "M"):
        if remote:
            V.say("mix starts on this machine only; view this machine to use it")
        else:
            hooks["mix_current"](k == "M")
    elif k in ("t", "T"):
        hooks["take"]()
    elif k in ("v", "V"):
        hooks["taken_view"]()
    return False


def cmd_view(rest: list[str]) -> int:
    mono = "--mono" in rest
    rest = [a for a in rest if a != "--mono"]
    load_art_adjust()
    for opt, key, name in (("--art-brightness", "b", "art_brightness"), ("--art-contrast", "c", "art_contrast")):
        if opt in rest:
            i = rest.index(opt)
            try:
                ART_ADJ[key] = max(0.3, min(2.5, float(rest[i + 1])))
            except (IndexError, ValueError):
                raise SystemExit(f"usage: ytm view {opt} <0.3 to 2.5>   (1.0 is the default)") from None
            cfg_set(name, ART_ADJ[key])
            rest = rest[:i] + rest[i + 2:]
    target = rest[0] if rest else None
    if not (sys.stdout.isatty() and sys.stdin.isatty()) or os.environ.get("TERM", "") == "dumb":
        if target:
            V0 = ViewState(target)
            try:
                now, devs, me = fetch_sessions(3)
            except YtmError as exc:
                raise YtmError(str(exc)) from None
            V0.all = (now, devs, me, list(EXT["list"]), time.time())
            d0 = remote_display(V0, time.time())
            print(f"{target}: {d0.get('status')}: {d0.get('title') or d0.get('note') or ''}")
            return 0
        print(status_text())
        return 0
    vt = enable_vt()
    mode = term_color_mode(mono) if vt else "mono"
    color = vt
    import threading
    V = ViewState(target)
    bars_state = Bars()
    lyr_on = [lyrics_enabled()]
    out = sys.stdout
    old_term = None
    if not WIN:
        import signal
        import termios
        import tty
        fd = sys.stdin.fileno()
        old_term = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit(0)))
    out.write("\x1b[?1049h\x1b[?25l\x1b[2J")
    out.flush()
    keys = KeyReader()
    filt = False
    prev: list | None = None
    layout_key_prev: list = [None]
    size = (0, 0)
    q_info = {"t": 0.0, "rows": [], "vid": "", "next": "", "stable": "", "stable_since": 0.0}
    levels = (0.0, 0.0, 0.0)
    fetch = {"busy": False, "t": 0.0, "lv": 0.0, "watch": 0.0}
    me_name = (sync_cfg() or {}).get("device", "?")

    def refresh_all() -> None:
        if fetch["busy"]:
            return
        fetch["busy"] = True

        def work() -> None:
            try:
                now, devs, me = fetch_sessions(3)
                V.all, V.neterr = (now, devs, me, list(EXT["list"]), time.time()), ""
            except YtmError as exc:
                V.neterr = str(exc)
            finally:
                fetch["busy"] = False
        threading.Thread(target=work, daemon=True).start()

    def bg(fn, *a) -> None:
        def work() -> None:
            try:
                fn(*a)
            except (YtmError, SystemExit, OSError, RuntimeError) as exc:
                V.say(str(exc) if isinstance(exc, YtmError) else f"failed ({exc.__class__.__name__})")
            except Exception as exc:  # noqa: BLE001 - the viewer never dies on a command
                V.say(f"failed ({exc.__class__.__name__})")
        threading.Thread(target=work, daemon=True).start()

    def act(op: str, **kw) -> None:
        if V.target is None:
            bg(run_ctl, dict(kw, op=op, local=True), V.say)
            return
        d = remote_display(V, time.time())
        if d.get("disabled") and op not in ("toggle", "pause", "resume", "add", "playnext", "playnow"):
            V.say("that key is not available for this session")
            return
        name = next((n for n in (V.all[1] if V.all else {}) if n.lower() == V.target.lower()), None)
        if name is None:     # external: only pause
            x = next((e for e in (V.all[3] if V.all else []) if e["device"].lower() == V.target.lower() and e.get("state") == "playing"), None)
            if op in ("toggle", "pause") and x is not None:
                qn, cmd = (f"{x['host']}.ext", {"action": "pause_player", "player": x["player"]}) if x.get("remote") else (f"{x['device']}.ext", {"action": "pause"})
                bg(sync_req, "POST", "/v1/cmd/" + qn, cmd)
                V.say("pause sent")
            else:
                V.say("outside ytm only pause is possible")
            return
        bg(sync_req, "POST", "/v1/cmd/" + name, dict(kw, action="ctl", op=op, by=me_name))
        t = time.time()
        if op in ("toggle", "pause", "resume"):
            V.ov = {"t": t, "state": "paused" if (op == "pause" or (op == "toggle" and d.get("status") == "playing")) else "playing", "pos": d.get("pos") or 0}
        elif op == "next":
            V.ov = {"t": t, "index": min(d.get("index", 0) + 1, max(0, d.get("count", 1) - 1)), "pos": 0, "state": "playing"}
        elif op == "prev":
            V.ov = {"t": t, "index": max(0, d.get("index", 0) - 1), "pos": 0, "state": "playing"}
        elif op == "jump":
            V.ov = {"t": t, "index": kw.get("n", 0), "pos": 0, "state": "playing"}
        elif op == "remove":
            V.ov = {"t": t, "remove": kw.get("n", 0)}
        elif op == "seek":
            V.ov = {"t": t, "pos": max(0, (d.get("pos") or 0) + kw.get("value", 0)), "state": d.get("status")}

    def start_ask(q: str) -> None:
        V.ask_id += 1
        mine = V.ask_id
        V.is_ask, V.searching, V.results, V.perr, V.ask_title = True, True, [], "", ""

        def work() -> None:
            try:
                title, found, _missed = ask_tracks(ai_cfg(), q, 20)
                if V.ask_id == mine:
                    V.results, V.ask_title = [dict(h, url=watch_url(h["id"])) for h in found], title
                    remember_search("ask: " + q, [dict(h) for h in found])
            except Exception as exc:  # noqa: BLE001
                if V.ask_id == mine:
                    V.perr = str(exc) if isinstance(exc, YtmError) else "ask failed: " + exc.__class__.__name__
            finally:
                if V.ask_id == mine:
                    V.searching = False
        threading.Thread(target=work, daemon=True).start()

    def hook_playall(rows_: list[dict], replace: bool) -> None:
        def work() -> None:
            if V.target is None:
                ensure_daemon()
                idle = bool(ipc(["get_property", "idle-active"]))
                rep = replace or idle
                load([dict(r, src="ask") for r in rows_], "replace" if rep else "append", autoplay=True if rep else None, src="ask")
                if rep:
                    ipc(["set_property", "pause", False])
                return
            name = next((n for n in (V.all[1] if V.all else {}) if n.lower() == V.target.lower()), None)
            if name is None:
                V.say("that session cannot take a list")
                return
            for i, r in enumerate(rows_):
                sync_req("POST", "/v1/cmd/" + name, {"action": "ctl", "op": "playnow" if (replace and i == 0) else "add", "vid": r["id"],
                                                     "title": r["title"], "artist": r.get("artist") or "", "by": me_name})
        bg(work)

    def start_search(q: str) -> None:
        V.ask_id += 1
        V.is_ask = False
        V.searching, V.results, V.perr = True, [], ""

        def work() -> None:
            try:
                rows: list[dict] = []
                try:
                    tgt = account_target(q, None) if V.target is None else None
                except (YtmError, SystemExit):
                    tgt = None
                if tgt:
                    rows.append({"id": "", "title": "your liked songs" if tgt[0] == "liked" else f"your playlist: {tgt[1]['title']}", "artist": "press Enter to play it",
                                 "duration": "", "action": "account", "q": q})
                rows += [dict(h, url=watch_url(h["id"])) for h in search(q, 10)]
                if V.query == q:
                    V.results = rows
                    remember_search(q, [r for r in rows if r.get("id")])
            except Exception as exc:  # noqa: BLE001
                V.perr = "search failed: " + (str(exc) if isinstance(exc, YtmError) else exc.__class__.__name__ + " (network?)")
            finally:
                if V.query == q:
                    V.searching = False
        threading.Thread(target=work, daemon=True).start()

    def do_take() -> None:
        import contextlib
        import io
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                cmd_take([V.target] if V.target else [])
            V.say((buf.getvalue().strip().splitlines() or ["took"])[0])
            V.target = None
        except YtmError as exc:
            V.say(str(exc))
        except Exception as exc:  # noqa: BLE001
            V.say(f"take failed ({exc.__class__.__name__})")
        finally:
            V.busy = False

    def hook_take() -> None:
        if not has_audio_output():
            V.say("no audio output here: t is off (use D to view another device)")
        elif not V.busy:
            V.busy = True
            V.say("taking ...")
            threading.Thread(target=do_take, daemon=True).start()

    def hook_taken_view() -> None:
        d = local_state() if V.target is None else {}
        if d.get("kind") == "taken" and d.get("by"):
            V.target, V.all = d["by"], None
            refresh_all()
        else:
            V.say("nothing to follow: this session was not taken by another device")

    def hook_view(t) -> None:
        V.target, V.ov, V.qsel, V.panel = t, {}, 0, "now"
        V.say("viewing this machine" if t is None else f"viewing {t}")
        refresh_all()

    def hook_mix(r: dict, append: bool = False) -> None:
        import contextlib
        import io

        def work() -> None:
            with contextlib.redirect_stdout(io.StringIO()):
                cmd_mix([r["id"]] + (["--append"] if append else []))
            V.say(("mix added after the queue, from: " if append else "mix started from: ") + r["title"])
        V.say("starting the mix ...")
        bg(work)

    def hook_mix_current(append: bool = False) -> None:
        import contextlib
        import io

        def work() -> None:
            with contextlib.redirect_stdout(io.StringIO()):
                cmd_mix(["--append"] if append else [])
            V.say("mix added after the queue" if append else "mix started from the current track")
        V.say("starting the mix ...")
        bg(work)

    def hook_account(q: str) -> None:
        import contextlib
        import io

        def work() -> None:
            with contextlib.redirect_stdout(io.StringIO()):
                cmd_play_queue("play", [q])
            V.say("playing: " + q)
        bg(work)

    def hook_art(delta: float) -> None:
        ART_ADJ["b"] = round(max(0.3, min(2.5, ART_ADJ["b"] + delta)), 2)
        try:
            cfg_set("art_brightness", ART_ADJ["b"])
        except OSError:
            pass
        V.say(f"art brightness {ART_ADJ['b']:.1f} (saved)")

    def hook_art_reset() -> None:
        ART_ADJ["b"] = 1.0
        try:
            cfg_set("art_brightness", 1.0)
        except OSError:
            pass
        V.say("art brightness reset to 1.00 (saved)")

    cur_rows: list[dict] = []
    hooks = {"art_reset": hook_art_reset, "search": start_search, "ask": start_ask, "playall": hook_playall, "take": hook_take, "taken_view": hook_taken_view, "view": hook_view, "mix": hook_mix, "mix_current": hook_mix_current, "play_account": hook_account,
             "queue": lambda: cur_rows, "dev_rows": lambda: device_rows(V), "refresh": refresh_all, "redraw": lambda: setattr(V, "redraw", True), "art": hook_art,
             "jam_load": lambda: jam_load(V), "jam_do": lambda op, body=None: jam_do(V, op, body),
             "lyrics": lambda: (lyr_on.__setitem__(0, lyrics_toggle()), lyr_on[0])[1]}
    try:
        while True:
            t0 = time.time()
            cols, rws = shutil.get_terminal_size((80, 24))
            if (cols, rws) != size:
                size, prev = (cols, rws), None
                out.write("\x1b[2J")
            if V.redraw:        # Ctrl+L or r: forget everything drawn, re-detect the terminal, drop this track's art, re-read the state
                V.redraw = False
                prev, layout_key_prev[0], size = None, None, (0, 0)
                mode = term_color_mode(mono) if enable_vt() else "mono"
                for key in [k for k in ART["cache"] if k[0] == q_info["vid"]]:
                    ART["cache"].pop(key, None)
                for key in [k for k in ART["failed"] if k[0] == q_info["vid"]]:
                    ART["failed"].pop(key, None)
                try:
                    (HOME / "art" / f"{q_info['vid']}.jpg").unlink(missing_ok=True)
                except OSError:
                    pass
                q_info["t"] = 0.0
                fetch["t"] = 0.0
                V.note_until = time.time() + 2.0
                out.write("\x1b[2J")
            remote = V.target is not None
            if remote and t0 - fetch["t"] > 1.2:
                fetch["t"] = t0
                refresh_all()
            elif not remote and V.panel == "devices" and t0 - fetch["t"] > 3:
                fetch["t"] = t0
                refresh_all()
            d: dict = {"local": False}
            synthetic = False
            if not remote:
                local = daemon_alive()
                if local:
                    d = dict(local_state(), local=True)
                    d["pos"], d["dur"], d["vol"] = d.get("position"), d.get("duration"), d.get("volume")
                    d["local"] = d.get("status") != "stopped"
                d = jam_now_overlay(dict(d, local=d.get("local", False)))
                if d["local"]:
                    try:
                        if not filt:
                            ipc(["af", "add", VIZ_AF])
                            filt = True
                        if t0 - q_info["t"] > (0.5 if V.panel == "queue" else 1.5):
                            q_info["t"] = t0
                            cur_rows = queue_rows()
                            cur = next((i for i, r in enumerate(cur_rows) if r.get("current")), 0)
                            vid = cur_rows[cur]["id"] if cur_rows else ""
                            if vid != q_info["vid"]:
                                V.vid_times = [x for x in V.vid_times if t0 - x < 1.0] + [t0]
                                q_info["stable_since"] = t0
                            q_info["vid"] = vid
                            nxt = cur_rows[cur + 1] if cur + 1 < len(cur_rows) else None
                            q_info["next"] = ((nxt["title"] + (f" - {nxt['artist']}" if nxt["artist"] else "")) if nxt["title"] else "(loading title)") if nxt else ""
                        levels = read_levels(ipc(["get_property", "af-metadata/ytmviz"])) if d.get("status") == "playing" else (0.0, 0.0, 0.0)
                    except (OSError, RuntimeError):
                        levels = (0.0, 0.0, 0.0)
                    d["next"] = q_info["next"]
                    d["queue"], d["cur_left"] = cur_rows, max(0.0, (d.get("dur") or 0) - (d.get("pos") or 0))
                    vid_now = q_info["vid"]
                else:
                    filt = False
                    cur_rows, vid_now = [], ""
                    if t0 - fetch["t"] > 5:
                        fetch["t"] = t0
                        refresh_all()
                    others = []
                    if V.all:
                        svc_now, devs, me, ext, _f = V.all
                        for n, dd in devs.items():
                            if n != me and dd.get("queue"):
                                others.append(f'{n}: {dd["state"]} "{cur_title(dd)}" {mmss(live_pos(dd, svc_now))}')
                        others += [f'{x["label"]}: {x["state"]} "{ext_title(x)}"' for x in ext if x.get("state") != "stopped"]
                    d["others"] = others[:8]
                    d["hint"] = "press D to view another device, / to search"
                    d["queue"] = []
            else:
                d = remote_display(V, t0)
                cur_rows = d.get("queue") or []
                vid_now = d.get("vid") or ""
                if d.get("status") == "playing" and V.all and V.all[1].get(next((n for n in V.all[1] if n.lower() == V.target.lower()), ""), {}).get("daemon_up"):
                    if t0 - fetch["watch"] > 8:
                        fetch["watch"] = t0
                        nm = next((n for n in V.all[1] if n.lower() == V.target.lower()), V.target)
                        bg(sync_req, "POST", "/v1/cmd/" + nm, {"action": "ctl", "op": "watch", "by": me_name})
                    if t0 - fetch["lv"] > 0.3:
                        fetch["lv"] = t0

                        def get_levels(nm=next((n for n in V.all[1] if n.lower() == V.target.lower()), V.target)) -> None:
                            r = sync_req("GET", "/v1/levels/" + nm, None, 2)
                            if r.get("v"):
                                V.levels = (list(r["v"]), time.time())
                        bg(get_levels)
                if d.get("status") == "playing":
                    if t0 - V.levels[1] < 2.0 and len(V.levels[0]) >= 3:
                        levels = tuple(V.levels[0][:3])
                    else:
                        synthetic = True
                        levels = (0.45 + 0.2 * math.sin(t0 * 1.7), 0.5 + 0.25 * math.sin(t0 * 3.1), 0.5 + 0.25 * math.sin(t0 * 2.3 + 1))
                else:
                    levels = (0.0, 0.0, 0.0)
                d["synthetic"] = synthetic
                if V.neterr:
                    d["msg"] = "sync service: " + V.neterr + " (retrying)"
            d["panel"] = V.panel
            q_follow(V, cur_rows, t0)
            d["qsel"] = V.qsel if V.panel == "queue" else None
            d["qauto"], d["qhint"] = V.qauto, not V.qauto
            d["qstart"], d["rstart"], d["rsel"], d["dsel"] = V.qstart, V.rstart, V.rsel, V.dsel
            d["results"], d["query"], d["searching"], d["perr"] = V.results, V.query, V.searching, V.perr
            d["ask"], d["ask_title"], d["input_kind"] = V.is_ask, V.ask_title, V.input_kind
            d["input"], d["help"], d["confirm"], d["mix_n"] = V.input, V.help, V.confirm, V.mix_n
            d["jam"] = jam_panel_lines(V, V.jam_me) if V.jam_on else None
            d["jam_strip"] = None if V.jam_on else jam_strip_refresh(V, t0)
            d["strip_sel"], d["strip_flash"] = V.strip_sel, t0 < V.strip_flash
            if V.confirm == "clear" and cur_rows:
                cu = next((i for i, r in enumerate(cur_rows) if r.get("current")), 0)
                n_ = len(cur_rows)
                hh = max(0, min(V.qsel, n_ - 1))
                d["clear_counts"] = (len(clear_plan("after", hh, cu, n_)), len(clear_plan("before", hh, cu, n_)), n_ - 1)
            d["hscroll"], d["mono_box"] = V.hscroll, mono
            if t0 < V.note_until:
                d["footer_note"] = "\x1b[2mredrawn\x1b[0m"
            if V.panel == "devices":
                d["devices"] = device_rows(V)
                if V.dsel_auto:
                    V.dsel = d["dsel"] = default_dev_sel(d["devices"])
            if remote and V.neterr and not d.get("msg"):
                d["msg"] = "sync service: " + V.neterr
            if t0 < V.msg_until and not d.get("msg"):
                d["msg"] = V.msg
            if len([x for x in V.vid_times if t0 - x < 1.0]) > 3:
                d["msg"] = "skipping ..."
            if remote and not d.get("disabled") and d.get("header") and False:
                pass
            # art: only for a track that has stayed put for a moment (never a fetch per rapid change)
            aw, ah = art_dims(cols, rws, V.panel)
            stable = vid_now if (t0 - q_info["stable_since"] > 0.4 or remote) else q_info.get("stable", "")
            q_info["stable"] = stable
            art = start_art(stable, aw, ah, mode) if (aw and (d.get("local") or d.get("remote")) and stable) else None
            nb = max(4, min(60, cols - (aw + 3 if aw else 0) - 1))
            bars = bars_state.step(nb, *levels, t0) if (d.get("local") or d.get("remote")) and d.get("status") == "playing" else (bars_state.step(nb, 0, 0, 0, t0) if d.get("local") else None)
            d["lyrics"] = None
            if lyr_on[0] and (d.get("local") or d.get("remote")) and vid_now and d.get("status") in ("playing", "paused"):
                lt, la = (d["song"], d.get("artist_name") or "") if "song" in d else split_title(d.get("title") or "")
                d["lyrics"] = lyrics_state(vid_now, lt, la, float(d.get("dur") or 0))
            frame = build_frame(cols, rws, d, art, bars, color)
            grid, _aw = compose(cols, rws, frame)
            overlays(grid, d, color)
            V.hscroll = d.get("hscroll", V.hscroll)
            V.qstart = d.get("qstart", V.qstart)
            lkey = (cols, rws, V.panel, bool(d.get("help")), d.get("input") is not None, _aw, V.target is None)
            if lkey != layout_key_prev[0]:
                layout_key_prev[0], prev = lkey, None
                out.write("\x1b[2J")
            buf = paint_grid(prev, grid, cols)
            if buf:
                out.write(buf)
                out.flush()
            prev = grid
            if V.jam_on and time.time() - V.jam_loaded_at > 3:
                hooks["jam_load"]()          # the open Jam panel keeps its state and its connection line current
            elif not V.jam_on and daemon_alive() and time.time() - V.jam_loaded_at > 3:
                jam_quiet_refresh(V)         # the now-playing panel shows the jam's track while in a jam
            for key in keys.read(max(0.0, 1.0 / FPS - (time.time() - t0))):
                try:
                    if view_key(V, key, act, hooks):
                        raise StopIteration
                except (OSError, RuntimeError):
                    pass
    except (KeyboardInterrupt, StopIteration):
        pass
    finally:
        if filt and daemon_alive():
            try:
                ipc(["af", "remove", "@ytmviz"])
            except (OSError, RuntimeError):
                pass
        out.write("\x1b[0m\x1b[?25h\x1b[?1049l")
        out.flush()
        restore_vt()
        if old_term is not None:
            import termios
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_term)
    return 0


# ---------------------------------------------------------------- cli

def fmt(h: dict, i: int | None = None) -> str:
    pre = f"{i + 1:>2}. " if i is not None else ""
    d = f" [{h['duration']}]" if h.get("duration") else ""
    a = f" - {h['artist']}" if h.get("artist") else ""
    return f"{pre}{h['title']}{a}{d}"


def need_daemon() -> None:
    if not daemon_alive():
        raise SystemExit("ytm: nothing is playing (start with: ytm play <query>)")


def parse_n(argv: list[str], default: int) -> tuple[list[str], int]:
    n = default
    if "-n" in argv:
        i = argv.index("-n")
        n = int(argv[i + 1])
        argv = argv[:i] + argv[i + 2:]
    return argv, n


def status_text() -> str:
    try:
        d = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return "stopped" if daemon_alive() else "not running"
    if d["status"] == "stopped":
        return "stopped" + (f": {d['fail']}" if d.get("fail") else "")
    pos, dur = d.get("position") or 0, d.get("duration") or 0
    word = {"taken": f"taken by {d.get('by')}", "yielded": f"yielded to {d.get('by')}"}.get(d.get("kind") or "", d["status"])
    return (f"{word}: {d['title']}  {int(pos) // 60}:{int(pos) % 60:02d}/{int(dur) // 60}:{int(dur) % 60:02d}"
            f"  vol {int(d.get('volume') or 0)}  [{(d.get('index') or 0) + 1}/{d.get('count') or 0}]" + ("  [radio]" if d.get("radio") else "") + ("  [mix]" if d.get("mix") else "")
            + ("  [shuffle]" if d.get("shuffle") else "")
            + (f"  [{d['source']}]" if d.get("source") == "ask" else "")
            + (f"  (paused by {d['why']})" if d["status"] == "paused" and d.get("why") else ""))


def also_lines(now: float, devs: dict, ext: list[dict], me: str) -> list[str]:
    """One line per OTHER session that is playing right now (other ytm devices, browsers, apps, a phone)."""
    out = []
    for n, d in devs.items():
        if n != me and d.get("state") == "playing" and d.get("daemon_up") and d.get("queue"):
            out.append(f'also playing: {n}  "{cur_title(d)}"  {mmss(live_pos(d, now))}/{mmss(d.get("duration") or 0)}   (ytm take {n})')
    for x in sorted((x for x in ext if x.get("state") == "playing"), key=lambda x: -(x.get("played_at") or 0)):
        art = f" - {x['artist']}" if x.get("artist") else ""
        dur = f"/{mmss(x['duration'])}" if x.get("duration") else ""
        out.append(f'also playing: {x["label"]}  "{x["title"]}"{art}  {mmss(ext_pos(x, now))}{dur}   (ytm take {x["device"]})')
    return out


def also_playing() -> list[str]:
    """The lines above from one quick sync request; empty and silent when there is no service or it is slow."""
    if not sync_cfg():
        return []
    try:
        now, devs, me = fetch_sessions(1)
    except YtmError:
        return []
    return also_lines(now, devs, EXT["list"], me)


def pause_all(resume: bool = False) -> int:
    """Pause our player here, then ask the local flowlink (mediactl plugin) to pause everything
    playing on this machine and on every other machine on the tailnet."""
    import urllib.request
    if daemon_alive() and not resume:
        try:
            mark_pause("ytm pause --all")
            ipc(["set_property", "pause", True])
        except (OSError, RuntimeError):
            pass
    tok = next((p for p in (Path.home() / ".config/flowlink/local-token", Path.home() / "flowlink-tab/config/local-token",
                            Path(os.environ.get("APPDATA", "")) / "flowlink/local-token") if p.is_file()), None)
    if tok is None:
        print("ytm: no flowlink here; only the local player was paused")
        return 1
    req = urllib.request.Request("http://127.0.0.1:24811/v1/mediactl/" + ("resume" if resume else "pause"), data=b'{"fanout": true}', method="POST",
                                 headers={"Authorization": "Bearer " + tok.read_text().strip(),
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            res = json.loads(r.read().decode()).get("results", {})
    except Exception as exc:  # noqa: BLE001
        print(f"ytm: flowlink pause failed: {exc}")
        return 1
    for m, r in res.items():
        print(f"{m}: " + (f"error {r['error']}" if isinstance(r, dict) else (", ".join(r) or "nothing playing")))
    return 0


# ---------------------------------------------------------------- cli: output, numbers, stdin, seek

LAST_SEARCH = HOME / "last-search.json"
LAST_PLAYLISTS = HOME / "last-playlists.json"


def tsv_clean(x) -> str:
    return str("" if x is None else x).replace("\t", " ").replace("\n", " ").replace("\r", " ")


def out_opts(rest: list[str]) -> tuple[dict, list[str]]:
    """Pull --ids / --json / --jsonl / --format <template> out of the arguments."""
    o = {"ids": False, "json": False, "jsonl": False, "fmt": None, "any": False}
    keep, i = [], 0
    while i < len(rest):
        a = rest[i]
        if a in ("--ids", "--json", "--jsonl"):
            o[a[2:]] = True
        elif a == "--format":
            if i + 1 >= len(rest):
                raise SystemExit("ytm: --format needs a template, e.g. --format '{title} - {artist}'")
            o["fmt"] = rest[i + 1]
            i += 1
        else:
            keep.append(a)
        i += 1
    o["any"] = bool(o["ids"] or o["json"] or o["jsonl"] or o["fmt"])
    return o, keep


class _Safe(dict):
    def __missing__(self, key):
        raise KeyError(key)


def fmt_template(t: str, row: dict) -> str:
    try:
        return t.replace(r"\t", "\t").replace(r"\n", "\n").format_map(_Safe({k: ("" if v is None else v) for k, v in row.items()}))
    except (KeyError, IndexError, ValueError) as exc:
        raise SystemExit(f"ytm: bad --format template ({exc.__class__.__name__}: {exc}); fields: " + ", ".join(sorted(row))) from None


def emit_rows(rows: list[dict], o: dict, cols: tuple, human) -> None:
    """One result per line. A terminal gets the human view; a pipe gets tab-separated `cols`; --json, --jsonl, --ids
    and --format override both."""
    if o["json"]:
        print(json.dumps(rows, ensure_ascii=False))
    elif o["jsonl"]:
        for r in rows:
            print(json.dumps(r, ensure_ascii=False))
    elif o["ids"]:
        for r in rows:
            print(r.get("id", ""))
    elif o["fmt"]:
        for r in rows:
            print(fmt_template(o["fmt"], r))
    elif sys.stdout.isatty():
        for i, r in enumerate(rows):
            print(human(r, i))
    else:
        for r in rows:
            print("\t".join(tsv_clean(r.get(c)) for c in cols))


def save_json(path: Path, obj) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, ensure_ascii=False))
    except OSError:
        pass


def load_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def piped_stdin() -> bool:
    import stat
    try:
        m = os.fstat(sys.stdin.fileno()).st_mode
    except (OSError, ValueError):
        return False
    return stat.S_ISFIFO(m) or stat.S_ISREG(m)


def parse_refs(tokens: list[str]) -> list[int] | None:
    """`3`, `1 4 6`, `2-5` -> [3] / [1, 4, 6] / [2, 3, 4, 5]; None when the tokens are not all numbers."""
    import re
    out: list[int] = []
    for t in tokens:
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", t)
        if not m:
            return None
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a
        if b < a or b - a > 200:
            raise SystemExit(f"ytm: bad range {t!r}")
        out += list(range(a, b + 1))
    return out or None


def stdin_items() -> list[dict]:
    """Tracks from piped lines: video ids, YouTube / YouTube Music URLs, ytm's own tab-separated lines, or free text queries."""
    items = []
    for raw in sys.stdin.read().splitlines():
        ln = raw.strip()
        if not ln:
            continue
        parts = ln.split("\t")
        first = parts[0].strip()
        if looks_like_target(first):
            vid = vid_of(first)
            it = {"id": vid, "url": watch_url(vid) if vid else first, "title": (parts[1] if len(parts) > 1 else first),
                  "artist": parts[2] if len(parts) > 2 else ""}
            items.append(it)
        else:
            hits = resolve(first, 1)
            if hits:
                items.append(hits[0])
            else:
                print(f"ytm: no result for {first!r}", file=sys.stderr)
    return items


def remember_search(q: str, hits: list[dict]) -> None:
    save_json(LAST_SEARCH, {"t": time.time(), "query": q, "results": hits})


def last_search() -> list[dict]:
    d = load_json(LAST_SEARCH)
    return [h for h in (d or {}).get("results") or [] if isinstance(h, dict) and h.get("id")] if isinstance(d, dict) else []


def with_url(h: dict) -> dict:
    return dict(h, url=watch_url(h["id"]))


def pick_items(rest: list[str], n: int, interactive: bool, force_search: bool) -> tuple[list[dict], list[str]]:
    """The tracks `ytm play` / `ytm queue` should use, and a label for each ("#3" when taken from the last search)."""
    if rest == ["-"] or (not rest and piped_stdin()):
        items = stdin_items()
        return items, [""] * len(items)
    q = " ".join(rest)
    if interactive:
        hits = [with_url(h) for h in search(q, 8)]
        if not hits:
            return [], []
        remember_search(q, hits)
        for i, h in enumerate(hits):
            print(fmt(h, i))
        if not sys.stdin.isatty():
            raise SystemExit("ytm: -i needs a terminal")
        try:
            ans = input("Pick a number (Enter cancels): ").strip()
        except EOFError:
            ans = ""
        refs = parse_refs(ans.split()) if ans else None
        if not refs or any(r < 1 or r > len(hits) for r in refs):
            raise SystemExit("ytm: cancelled" if not ans else f"ytm: pick 1-{len(hits)}")
        return [hits[r - 1] for r in refs], [f"#{r}" for r in refs]
    if force_search:
        items = resolve(q, n)
        return items, [""] * len(items)
    refs = parse_refs(rest)
    if refs is not None:
        last = last_search()
        if not last:
            raise SystemExit(f"ytm: no search to take #{refs[0]} from; run ytm search <query> first (or ytm queue --search {q} to search for that text)")
        bad = [r for r in refs if r < 1 or r > len(last)]
        if bad:
            raise SystemExit(f"ytm: the last search has {len(last)} results, there is no #{bad[0]} (search for the text with: ytm queue --search {q})")
        return [with_url(last[r - 1]) for r in refs], [f"#{r}" for r in refs]
    if looks_like_target(q):
        items = resolve(q, 1)
        return items, [""] * len(items)
    last = last_search()
    low = q.lower()
    same = [i for i, h in enumerate(last) if low in (h.get("title") or "").lower()]
    if len(same) == 1:
        return [with_url(last[same[0]])], [f"#{same[0] + 1}"]
    items = resolve(q, n)
    return items, [""] * len(items)


def tm(sec: float) -> str:
    return mmss(sec)


def parse_seek(arg: str) -> tuple[str, float]:
    """("rel", +-seconds) | ("abs", seconds) | ("pct", 0..100). Raises ValueError for anything else.
    10, +10, -12, 5s, -30s, 1m, +1m30s are relative (a bare positive number too); 1:30, 1:02:03, @90 are absolute; 50% is a percentage."""
    import re
    a = arg.strip()
    if not a:
        raise ValueError(a)
    if a.endswith("%"):
        v = float(a[:-1])
        if not 0 <= v <= 100:
            raise ValueError(a)
        return "pct", v
    if a.startswith("@"):
        v = float(a[1:])
        if v < 0:
            raise ValueError(a)
        return "abs", v
    if ":" in a:
        parts = [float(p) for p in a.split(":")]
        if len(parts) > 3 or any(p < 0 for p in parts):
            raise ValueError(a)
        sec = 0.0
        for p in parts:
            sec = sec * 60 + p
        return "abs", sec
    m = re.fullmatch(r"([+-]?)((?:\d+(?:\.\d+)?[hms]?)+)", a)
    if not m or not any(ch.isdigit() for ch in a):
        raise ValueError(a)
    total = 0.0
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)([hms]?)", m.group(2)):
        total += float(num) * {"h": 3600, "m": 60, "s": 1, "": 1}[unit]
    return "rel", -total if m.group(1) == "-" else total


SEEK_USAGE = """usage: ytm seek <where>
  relative   +10   -12   10   5s   -30s   1m   +1m30s
  absolute   1:30  0:45  1:02:03  @90
  percent    50%
also: ytm ff [seconds]   ytm rw [seconds]   ytm restart   (seeking past the end goes to the next track)"""


def do_seek(arg: str) -> int:
    try:
        kind, v = parse_seek(arg)
    except ValueError:
        raise SystemExit(f"ytm: cannot read {arg!r} as a time\n{SEEK_USAGE}") from None
    pos = float(ipc(["get_property", "time-pos"]) or 0)
    dur = float(ipc(["get_property", "duration"]) or 0)
    target = pos + v if kind == "rel" else v if kind == "abs" else dur * v / 100
    label = f"{v:+.0f}s" if kind == "rel" else f"@{tm(v)}" if kind == "abs" else f"{v:g}%"
    target = max(0.0, target)
    if dur and target >= dur - 0.2:
        go_next()
        time.sleep(0.15)
        print(f"seek {label} -> past the end, next track")
        return 0
    ipc(["seek", target, "absolute"])
    time.sleep(0.15)
    print(f"seek {label} -> {tm(float(ipc(['get_property', 'time-pos']) or target))}/{tm(dur)}")
    return 0


def show_title(full: str) -> tuple[str, str]:
    """(song, artist) of a "title - artist" string with music-video decoration cleaned off."""
    t, a = split_title(full)
    return clean_track(t, a) if a else (clean_track(t, "")[0], "")


JAM_VIEW_CACHE: dict = {}    # the viewer's last jam state from the hub (role, name, state, queue); empty when not in a jam


def jam_in_view() -> bool:
    return JAM_VIEW_CACHE.get("role") in ("host", "member")


def jam_now_overlay(d: dict) -> dict:
    """While in a jam and nothing plays on this machine (the jam's track is elsewhere, or this player is between tracks),
    show the jam's own track and position from the hub, marked 'in jam: <name>'. Local playback still wins when it plays."""
    v = JAM_VIEW_CACHE
    st = v.get("state") or {}
    if not jam_in_view() or not (st.get("vid") or st.get("title")):
        return d
    if d.get("local") and d.get("status") in ("playing", "paused"):
        return dict(d, note=f"in jam: {v.get('name') or 'a jam'}")
    pos = ytm_jam.expected_pos(st, time.time() + JAM["offset"]) if st.get("state") == "playing" else float(st.get("pos") or 0)
    return dict(d, local=True, status=st.get("state") if st.get("state") in ("playing", "paused") else "paused",
                title=st.get("title") or st.get("vid") or "", position=pos, duration=st.get("duration") or 0,
                pos=pos, dur=st.get("duration") or 0, note=f"in jam: {v.get('name') or 'a jam'}" + ("" if d.get("status") == "stopped" else ""))


def jam_queue_rows() -> list[dict]:
    """The jam's queue as queue rows (used when nothing is loaded here, so the queue panel still shows the jam)."""
    v = JAM_VIEW_CACHE
    st = v.get("state") or {}
    idx = int(v.get("index") or 0)
    rows = []
    for i, q in enumerate(v.get("queue") or []):
        rows.append({"n": i + 1, "id": q.get("id") or "", "title": q.get("title") or q.get("id") or "", "artist": "", "duration": "",
                     "current": i == idx and bool(st.get("vid")), "radio": False, "mix": False, "source": "jam:" + str(q.get("by") or ""),
                     "by": "" if q.get("by") == "radio" else str(q.get("by") or "")})
    return rows


def jam_view_host() -> str:
    """Who queued the songs nobody else added: the host of the jam this machine follows (this machine when it hosts)."""
    v = JAM_VIEW_CACHE
    return str(v.get("host") or "") if v.get("role") == "member" else ""


def queue_rows() -> list[dict]:
    if not daemon_alive() and jam_in_view():
        return jam_queue_rows()
    meta = read_meta()
    radio, titles = set(meta.get("radio") or []), meta.get("titles") or {}
    mixset, srcs = set(meta.get("mix") or []), meta.get("src") if isinstance(meta.get("src"), dict) else {}
    durs = meta.get("durs") if isinstance(meta.get("durs"), dict) else {}
    infomap = meta.get("info") if isinstance(meta.get("info"), dict) else {}
    rows = []
    in_jam = jam_in_view() or relay_guest_joined() or relay_host_cfg() is not None
    bys = meta.get("by") if isinstance(meta.get("by"), dict) else {}
    host_name = jam_host_name() if in_jam else ""
    for i, e in enumerate(ipc(["get_property", "playlist"]) or []):
        vid = vid_of(e.get("filename") or "")
        pair = infomap.get(vid)
        full = titles.get(vid) or e.get("title") or ("" if vid else e.get("filename") or "")
        t, a = (str(pair[0]), str(pair[1])) if isinstance(pair, list) and len(pair) == 2 else (show_title(full) if vid else (full, ""))
        rows.append({"n": i + 1, "id": vid, "title": t, "artist": a, "duration": durs.get(vid, ""), "current": bool(e.get("current")), "radio": vid in radio,
                     "mix": vid in mixset, "source": srcs.get(vid, ""),
                     "by": (str(bys.get(vid) or ("" if vid in radio else (jam_view_host() or host_name))) if in_jam else "")})
    if not rows and jam_in_view():
        return jam_queue_rows()        # nothing loaded here: the queue panel shows the jam's queue
    return rows


def cmd_queue_list(rest: list[str]) -> int:
    o, rest = out_opts(rest)
    rows = queue_rows()
    emit_rows(rows, o, ("id", "title", "artist", "duration"),
              lambda r, i: ("> " if r["current"] else "  ") + f"{r['n']}. {r['title']}" + (f" - {r['artist']}" if r["artist"] else "")
              + ("  [radio]" if r["radio"] else "") + ("  [mix]" if r["mix"] else "")
              + (f"  [{r['source']}]" if r["source"] == "ask" else ""))
    if sys.stdout.isatty() and not o["any"]:
        pos = next((i for i, r in enumerate(rows) if r["current"]), 0)
        left = (ipc(["get_property", "playtime-remaining"]) or 0) if rows else 0
        print(f"{len(rows)} tracks, {len(rows) - pos - 1} after the current one" + (f", about {tm(left)} left in this track" if left else ""))
    return 0


def queue_index(arg: str, count: int) -> int:
    try:
        n = int(arg)
    except ValueError:
        raise SystemExit(f"ytm: {arg!r} is not a queue position (see: ytm queue)") from None
    if not 1 <= n <= count:
        raise SystemExit(f"ytm: the queue has {count} tracks, there is no #{n}")
    return n - 1


def go_previous() -> None:
    """Restart the current track when it is more than 3 s in, else the previous queue item (the first track restarts)."""
    pos = ipc(["get_property", "time-pos"]) or 0
    idx = ipc(["get_property", "playlist-pos"]) or 0
    if pos > 3 or idx <= 0:
        ipc(["seek", 0, "absolute"])
    else:
        ipc(["playlist-prev", "force"])


def jam_next_key() -> None:
    """The next-track key from outside ytm (media keys, MPRIS): a vote in a jam, else go_next."""
    try:
        msg = jam_skip_try()
    except (YtmError, OSError, RuntimeError) as exc:
        dlog(f"jam skip: {exc}")
        return
    if msg is None:
        go_next()
    else:
        dlog("jam skip: " + msg)


def go_next() -> None:
    """Next track; on the last one, autoplay first fetches related tracks so the queue does not just stop."""
    pos, count = ipc(["get_property", "playlist-pos"]), ipc(["get_property", "playlist-count"]) or 0
    if pos is not None and pos >= count - 1 and session_autoplay():
        try:
            radio_refill()
        except YtmError as exc:
            print(f"ytm: {exc}; stopping at the end of the queue", file=sys.stderr)
    ipc(["playlist-next", "force"])


def status_fields() -> dict:
    d = load_json(STATE) if daemon_alive() else None
    if not isinstance(d, dict):
        return {"state": "stopped" if daemon_alive() else "not running", "taken_by": "", "taken_at": 0, "fail": "", "title": "", "artist": "", "pos": "0:00", "dur": "0:00",
                "vol": 0, "index": 0, "count": 0, "radio": False, "mix": False, "shuffle": False, "source": "", "why": ""}
    t, a = (d["song"], d.get("artist_name") or "") if "song" in d else split_title(d.get("title") or "")
    st = d.get("status") or "stopped"
    kind = d.get("kind") or ""
    return {"state": kind if kind in ("taken", "yielded") else st, "taken_by": d.get("by") if kind == "taken" else "",
            "taken_at": d.get("taken_at") or 0 if kind == "taken" else 0, "fail": d.get("fail") or "", "title": t, "artist": a, "pos": tm(d.get("position") or 0), "dur": tm(d.get("duration") or 0),
            "vol": int(d.get("volume") or 0), "index": (d.get("index") or 0) + 1, "count": d.get("count") or 0,
            "radio": bool(d.get("radio")), "mix": bool(d.get("mix")), "shuffle": bool(d.get("shuffle")), "source": d.get("source") or "", "why": d.get("why") or ""}


def cmd_status(rest: list[str]) -> int:
    quiet = "-q" in rest or "--quiet" in rest
    fmt_t = None
    if "--format" in rest:
        i = rest.index("--format")
        if i + 1 >= len(rest):
            raise SystemExit("ytm: --format needs a template, e.g. --format '{state} {title} {pos}/{dur}'")
        fmt_t = rest[i + 1]
    time.sleep(0.15)
    f = status_fields()
    f["yield"] = yield_line().split()[1]
    playing = f["state"] == "playing"
    if quiet:
        return 0 if playing else 1
    if "--json" in rest:
        print(json.dumps(f, ensure_ascii=False))
    elif fmt_t:
        print(fmt_template(fmt_t, f))
    else:
        print(status_text())
        if "--local" not in rest:
            for ln in also_playing():
                print(ln)
        print(yield_line())
    return 0 if playing else 1


def cmd_forget(name: str) -> int:
    import urllib.error
    import urllib.request
    cfg = sync_cfg()
    if not cfg:
        raise YtmError(f"no sync service configured ({SYNC_FILE} missing)")
    req = urllib.request.Request(cfg["url"].rstrip("/") + "/v1/device/" + name, method="DELETE", headers={"Authorization": "Bearer " + cfg["token"]})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            res = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise YtmError(f"the sync service refused the request (HTTP {e.code})") from None
    except (OSError, ValueError) as exc:
        raise YtmError(f"the sync service is unreachable ({getattr(exc, 'reason', None) or exc.__class__.__name__})") from None
    print(f"forgot {name}" if res.get("forgot") else f"no device called {name!r}")
    return 0


def cmd_doctor(rest: list[str]) -> int:
    """A self-check of this machine: one line per thing, so problems show without reading logs."""
    bad = [0]

    def line(level: str, what: str, detail: str = "") -> None:
        if level == "FAIL":
            bad[0] += 1
        print(f"{level:<4}  {what}" + (f": {detail}" if detail else ""))
    line("ok", "ytm", f"{VERSION}, python {sys.version.split()[0]}, {'windows' if WIN else 'linux'}")
    try:
        r = subprocess.run(mpv_cmd() + ["--version"], capture_output=True, text=True, timeout=10, env=tool_env())
        line("ok", "mpv", (r.stdout.splitlines() or ["?"])[0].split(" Copyright")[0])
    except (OSError, subprocess.SubprocessError):
        line("FAIL", "mpv", "not found (install mpv)")
    try:
        r = subprocess.run([ytdlp_path(), "--version"], capture_output=True, text=True, timeout=10, env=tool_env())
        line("ok", "yt-dlp", r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        line("FAIL", "yt-dlp", "not found")
    try:
        import ytmusicapi
        line("ok", "ytmusicapi", getattr(ytmusicapi, "__version__", "?"))
    except ImportError:
        line("FAIL", "ytmusicapi", "not installed")
    line("ok" if has_audio_output() else "WARN", "audio output", "found" if has_audio_output() else "none: this machine cannot play (use ytm view <device>)")
    st = load_json(STATE) if daemon_alive() else None
    if daemon_alive():
        line("ok", "player", "running" + (f", {st.get('status')}" if isinstance(st, dict) else ""))
        if WIN:
            line("ok", "media controls", "Windows SMTC through mpv --media-controls")
        else:
            line("ok" if isinstance(st, dict) and st.get("mpris") else "WARN", "MPRIS", "exported" if isinstance(st, dict) and st.get("mpris")
                 else "not exported (no session bus, or the player predates this check; media keys will not work)")
    else:
        line("ok", "player", "not running (it starts with the first play)")
    cfg = sync_cfg()
    if not cfg:
        line("ok", "sync service", "not configured (single machine mode)")
    else:
        t0 = time.time()
        try:
            r = sync_req("GET", "/v1/sessions", None, 4, cfg)
            line("ok", "sync service", f"reachable ({int((time.time() - t0) * 1000)} ms), this device is {cfg['device']!r}")
            devs = r.get("devices") or {}
            line("ok", "devices", ", ".join(f"{n} ({d.get('state')}{'' if d.get('daemon_up') else ', no player'})" for n, d in devs.items()) or "none yet")
            exts = [x for x in r.get("external") or [] if isinstance(x, dict)]
            seen = cfg["device"] in (r.get("ext_devices") or [])
            mine = [x for x in exts if x.get("device") == cfg["device"]]
            line("ok" if seen else "WARN", "outside-ytm publisher", ("running here, " + f"{len(mine)} session(s) seen ("
                 + ", ".join(sorted({str(x.get('state')) for x in mine}) or ["none"]) + ")") if seen else
                 "not seen on this device (ytm_external.py is not running or cannot reach the service)")
            line("ok", "watched elsewhere", ", ".join(sorted(r.get("ext_devices") or [])) or "nowhere")
        except YtmError as exc:
            line("FAIL", "sync service", str(exc))
    cf = ytm_tunnel.find_cloudflared()
    if relay_base():
        line("ok", "public jam", f"through your relay {relay_base()}")
    elif cf:
        line("ok", "cloudflared", f"{cf}, {ytm_tunnel.cloudflared_version(cf) or 'does not run'} (public jams use a temporary quick tunnel)")
    else:
        line("WARN", "cloudflared", ytm_tunnel.install_hint() + " (needed for public jams only)")
    line("ok", "yield", yield_line().split(": ", 1)[1])
    line("ok", "autoplay", "on" if autoplay_enabled() else "off")
    line("ok", "config file", str(CONFIG_FILE) + ("" if CONFIG_FILE.is_file() else " (not created yet)"))
    line("ok", "login", ", ".join(x for x, ok in (("browser headers", BROWSER_FILE.is_file()), ("google sign-in", OAUTH_FILE.exists() and OAUTH_CLIENT.exists())) if ok) or "none (search and play need none)")
    return 1 if bad[0] else 0


# ---------------------------------------------------------------- history (local play log), recap, scrobble

HIST_DB = HOME / "history.db"
COUNT_AFTER = 30.0        # a play counts after this many seconds heard, or half the track when that is shorter
UNKNOWN_SECONDS = 180.0   # imported plays have no listening time; recaps rank them as one typical track each


# ---------------------------------------------------------------- settings: one config file, `ytm config`, `ytm ai`, `ytm sync`

def config_paths() -> list[Path]:
    """The config files in the order they are read (earlier wins): YTM_CONFIG if set, else the platform default
    (~/.config/ytm/config.json, %APPDATA%\\ytm\\config.json), then on Windows the legacy %USERPROFILE%\\.config\\ytm\\config.json.
    Writes always go to the first."""
    out = [CONFIG_FILE]
    if WIN:
        legacy = Path.home() / ".config/ytm/config.json"
        if legacy not in out and legacy != AUTH_DIR / "config.json":
            out.append(legacy)
        if AUTH_DIR / "config.json" not in out:
            out.insert(1, AUTH_DIR / "config.json")
    return out


def load_config() -> dict:
    cfg: dict = {}
    for p in reversed(config_paths()):
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            cfg = _merge_dicts(cfg, d)
    return cfg


def write_private(path: Path, text: str) -> None:
    """Write a file only its owner can read: mode 600 on Linux, an ACL limited to the user on Windows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    tmp.replace(path)
    if WIN:
        user = os.environ.get("USERNAME") or ""
        try:
            r = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"], capture_output=True, timeout=20,
                               creationflags=0x08000000)
            if r.returncode != 0 or not user:
                print(f"ytm: warning: could not restrict {path} to your user (icacls failed)", file=sys.stderr)
        except (OSError, subprocess.SubprocessError):
            print(f"ytm: warning: could not restrict {path} to your user (icacls missing)", file=sys.stderr)
    else:
        os.chmod(path, 0o600)


def save_config(cfg: dict) -> None:
    write_private(CONFIG_FILE, json.dumps(cfg, indent=2) + "\n")


def cfg_get(key: str, default=None):
    v = load_config().get(key, default)
    return v


def cfg_set(key: str, value) -> None:
    try:
        cur = json.loads(CONFIG_FILE.read_text())
        cur = cur if isinstance(cur, dict) else {}
    except (OSError, ValueError):
        cur = {}
    cur[key] = value
    save_config(cur)


NAME_OK = re.compile(r"^[A-Za-z0-9._-]{1,32}$")


def _p_bool(v: str):
    t = str(v).strip().lower()
    if t in ("on", "true", "yes", "1"):
        return True
    if t in ("off", "false", "no", "0"):
        return False
    raise ValueError("use on or off")


def _p_float(lo: float, hi: float):
    def f(v: str):
        try:
            x = float(v)
        except ValueError:
            raise ValueError("not a number") from None
        if not lo <= x <= hi:
            raise ValueError(f"must be between {lo:g} and {hi:g}")
        return x
    return f


def _p_int(lo: int, hi: int):
    def f(v: str):
        try:
            x = int(v)
        except ValueError:
            raise ValueError("not a whole number") from None
        if not lo <= x <= hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return x
    return f


def _p_choice(*opts: str):
    def parse(v: str):
        t = str(v).strip().lower()
        if t not in opts:
            raise ValueError("one of: " + ", ".join(opts))
        return t
    return parse


def _p_url(v: str):
    v = str(v).strip().rstrip("/")
    if not v.startswith(("http://", "https://")) or " " in v or len(v) < 10:
        raise ValueError("must be an http:// or https:// address")
    return v


def _p_str(v: str):
    v = str(v).strip()
    if not v or len(v) > 300:
        raise ValueError("must not be empty or longer than 300 characters")
    return v


def _p_name(v: str):
    v = str(v).strip()
    if not NAME_OK.match(v):
        raise ValueError("letters, digits . _ - only, 1 to 32 characters")
    return v


# key -> (store, field in that store, parser, default, help, secret). store "config" = config.json (dotted keys nest), "sync" = sync.json
CONFIG_KEYS: dict[str, tuple] = {
    "autoplay": ("config", "autoplay", _p_bool, True, "keep playing related tracks when the queue runs out", False),
    "history": ("config", "history", _p_bool, True, "log each played track locally (ytm history)", False),
    "scrobble": ("config", "scrobble", _p_bool, False, "report plays to your YouTube Music history (needs ytm login)", False),
    "art_brightness": ("config", "art_brightness", _p_float(0.3, 2.5), 1.0, "viewer album art brightness", False),
    "art_contrast": ("config", "art_contrast", _p_float(0.3, 2.5), 1.0, "viewer album art contrast", False),
    "ai.url": ("config", "ai.url", _p_url, None, "AI gateway address for ytm ask (see ytm ai setup)", False),
    "ai.url_env": ("config", "ai.url_env", _p_str, None, "environment variable that holds the AI gateway address", False),
    "ai.model": ("config", "ai.model", _p_str, None, "AI model name (auto lets the gateway choose)", False),
    "ai.token_file": ("config", "ai.token_file", _p_str, None, "file that holds the AI token (ytm ai setup writes it)", False),
    "ai.token_env": ("config", "ai.token_env", _p_str, None, "environment variable that holds the AI token", False),
    "ai.reasoning_effort": ("config", "ai.reasoning_effort", _p_str, None, "reasoning effort sent to the AI (none, low, medium, high)", False),
    "ai.timeout": ("config", "ai.timeout", _p_float(5, 120), 60.0, "seconds to wait for the AI", False),
    "device.name": ("sync", "device", _p_name, None, "this machine's name in ytm devices (default: the host name)", False),
    "sync.url": ("sync", "url", _p_url, None, "address of the sync service (ytm sync setup)", False),
    "sync.token": ("sync", "token", _p_str, None, "secret shared with the sync service (ytm sync setup)", True),
    "yield": ("sync", "yield", _p_bool, True, "pause when another of your sessions starts playing", False),
    "jam.relay": ("config", "jam.relay", _p_url, None, "own Cloudflare Worker relay for public jams (optional; without it public jams use a temporary quick tunnel)", False),
    "view.lyrics": ("config", "view.lyrics", _p_bool, True, "ytm view: show the lyrics of the playing song in the now-playing pane (off: level bars); the l key toggles it", False),
    "jam.strip": ("config", "jam.strip", _p_bool, True, "show the jam strip (members, requests, skip vote, settings) on the main viewer screen while in a jam", False),
    "jam.insert": ("config", "jam.insert", _p_choice("end", "next"), "end", "where songs added to a jam go: end (end of the queue) or next (right after the playing track)", False),
    "jam.vote": ("config", "jam.vote", _p_int(0, 100), 50, "jam skips: percent of the other members that must vote (0 = anyone skips at once)", False),
    "jam.latency": ("config", "jam.latency", _p_float(-2000, 2000), 0.0, "jam: this machine's audio delay in ms (e.g. 150 for Bluetooth); the player runs that much ahead", False),
}


def read_sync_raw() -> dict:
    try:
        d = json.loads(SYNC_FILE.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_sync_raw(raw: dict) -> None:
    write_private(SYNC_FILE, json.dumps(raw, indent=2) + "\n")


def _dig(d: dict, dotted: str):
    for part in dotted.split("."):
        if not isinstance(d, dict) or part not in d:
            return None, False
        d = d[part]
    return d, True


def _put(d: dict, dotted: str, value) -> None:
    parts = dotted.split(".")
    for part in parts[:-1]:
        if not isinstance(d.get(part), dict):
            d[part] = {}
        d = d[part]
    d[parts[-1]] = value


def _drop(d: dict, dotted: str) -> bool:
    parts = dotted.split(".")
    chain = [d]
    for part in parts[:-1]:
        if not isinstance(chain[-1].get(part), dict):
            return False
        chain.append(chain[-1][part])
    if parts[-1] not in chain[-1]:
        return False
    del chain[-1][parts[-1]]
    for part, parent in zip(reversed(parts[:-1]), reversed(chain[:-1])):
        if not parent[part]:
            del parent[part]
    return True


def setting_value(key: str) -> tuple:
    """(value, source) of one setting: source is the file name, "default" or "unset"."""
    store, field, _p, default, _h, _s = CONFIG_KEYS[key]
    if store == "sync":
        raw = read_sync_raw()
        if field in raw:
            return raw[field], SYNC_FILE.name
        if key == "device.name":
            return socket.gethostname().split(".")[0], "default (host name)"
    else:
        v, ok = _dig(load_config(), field)
        if ok:
            src = next((p.name if p == CONFIG_FILE else str(p) for p in config_paths() if _dig(_safe_load(p), field)[1]), CONFIG_FILE.name)
            return v, src
    return default, ("default" if default is not None else "unset")


def _safe_load(p: Path) -> dict:
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def mask(v) -> str:
    return "(set, " + str(len(str(v))) + " characters)" if v else "(not set)"


def resolve_key(key: str) -> str:
    k = key.strip().lower().replace("-", "_") if key.lower().replace("-", "_") in CONFIG_KEYS else key.strip()
    if k in CONFIG_KEYS:
        return k
    import difflib
    near = difflib.get_close_matches(k, list(CONFIG_KEYS), n=3, cutoff=0.5) or [x for x in CONFIG_KEYS if k and k in x][:3]
    raise YtmError(f"unknown setting {key!r}" + (f" (did you mean: {', '.join(near)}?)" if near else "") + "; list them with: ytm config")


def fmt_value(v) -> str:
    return "on" if v is True else "off" if v is False else ("" if v is None else str(v))


def config_rows() -> list[dict]:
    rows = []
    for key, (store, _f, _p, default, helptext, secret) in CONFIG_KEYS.items():
        v, src = setting_value(key)
        rows.append({"key": key, "value": (mask(v) if secret else fmt_value(v)) if v is not None else "", "source": src, "help": helptext})
    return rows


def config_set_value(key: str, text: str):
    key = resolve_key(key)
    store, field, parse, _d, _h, secret = CONFIG_KEYS[key]
    try:
        value = parse(text)
    except ValueError as exc:
        raise YtmError(f"{key}: {exc}") from None
    if store == "sync":
        raw = read_sync_raw()
        raw[field] = value
        write_sync_raw(raw)
    else:
        try:
            cur = json.loads(CONFIG_FILE.read_text())
            cur = cur if isinstance(cur, dict) else {}
        except (OSError, ValueError):
            cur = {}
        if field.startswith("ai.") and field in ("ai.url", "ai.url_env"):
            _drop(cur, "ai.url_env" if field == "ai.url" else "ai.url")      # one source of the address at a time
        if field in ("ai.token_file", "ai.token_env"):
            _drop(cur, "ai.token_env" if field == "ai.token_file" else "ai.token_file")
        _put(cur, field, value)
        save_config(cur)
    return key, value, secret


def cmd_config(rest: list[str]) -> int:
    o, rest = out_opts(rest)
    sub = rest[0] if rest else ""
    if sub == "path":
        ps = config_paths()
        if "--all" in rest:
            for i, p in enumerate(ps):
                print(f"{p}\t{'used for writing' if i == 0 else 'also read (older location)'}\t{'exists' if p.is_file() else 'missing'}")
            print(f"{SYNC_FILE}\tdevice and sync service settings\t{'exists' if SYNC_FILE.is_file() else 'missing'}")
        else:
            print(ps[0])
        return 0
    if sub in ("", "list", "show"):
        emit_rows(config_rows(), o, ("key", "value", "source"),
                  lambda r, i: f"{r['key']:<20} {r['value'] or '-':<28} {r['source']:<14} {r['help']}")
        return 0
    if sub == "get":
        if len(rest) < 2:
            raise YtmError("usage: ytm config get <key>")
        key = resolve_key(rest[1]) if rest[1] in CONFIG_KEYS or not any(k.startswith(rest[1] + ".") for k in CONFIG_KEYS) else rest[1]
        if key in CONFIG_KEYS:
            v, _src = setting_value(key)
            if CONFIG_KEYS[key][5] and v and not (sys.stdout.isatty() is False and "--reveal" in rest):
                print(mask(v))
            else:
                print(fmt_value(v))
            return 0 if v is not None else 1
        for r in config_rows():
            if r["key"].startswith(key + "."):
                print(f"{r['key']}\t{r['value']}")
        return 0
    if sub == "set":
        if len(rest) < 3:
            raise YtmError("usage: ytm config set <key> <value>   (list the keys with: ytm config)")
        key, value, secret = config_set_value(rest[1], " ".join(rest[2:]))
        print(f"{key}: " + (mask(value) if secret else fmt_value(value)))
        note = jam_config_push(key, value)
        if note:
            print(note)
        return 0
    if sub == "unset":
        if len(rest) < 2:
            raise YtmError("usage: ytm config unset <key>")
        key = resolve_key(rest[1])
        store, field = CONFIG_KEYS[key][:2]
        if store == "sync":
            raw = read_sync_raw()
            gone = raw.pop(field, None) is not None
            if gone:
                write_sync_raw(raw)
        else:
            try:
                cur = json.loads(CONFIG_FILE.read_text())
            except (OSError, ValueError):
                cur = {}
            gone = isinstance(cur, dict) and _drop(cur, field)
            if gone:
                save_config(cur)
        v, src = setting_value(key)
        print(f"{key}: " + (f"back to {src}" + (f" ({fmt_value(v)})" if v is not None and not CONFIG_KEYS[key][5] else "") if gone else "was not set"))
        return 0
    if sub == "edit":
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise YtmError("config edit opens an editor, so it needs a terminal; use: ytm config set <key> <value>")
        import shlex
        ed = os.environ.get("VISUAL") or os.environ.get("EDITOR") or ("notepad" if WIN else shutil.which("nano") or "vi")
        before = CONFIG_FILE.read_text() if CONFIG_FILE.is_file() else "{}\n"
        if not CONFIG_FILE.is_file():
            save_config({})
        subprocess.call(shlex.split(ed, posix=not WIN) + [str(CONFIG_FILE)])
        try:
            d = json.loads(CONFIG_FILE.read_text())
            if not isinstance(d, dict):
                raise ValueError
        except (OSError, ValueError):
            write_private(CONFIG_FILE, before)
            raise YtmError("the file is not valid JSON after editing; your old version was restored") from None
        print(f"saved {CONFIG_FILE}")
        return 0
    raise YtmError("usage: ytm config [path [--all] | get <key> | set <key> <value> | unset <key> | edit]   (no argument: show every setting)")


# ---- ytm ai

AI_ENV_FILE = Path.home() / ".config/opencode/odysseus-token.env"


def ai_token_path() -> Path:
    return AUTH_DIR / "ai-token"


def ai_token_value(raw: dict) -> str:
    """The token the ai section points at, "" when none."""
    try:
        return ai_cfg().get("token") or ""
    except YtmError:
        return ""


def ai_ask(label: str, default: str, interactive: bool) -> str:
    if not interactive:
        return default
    got = input(f"{label}" + (f" [{default}]" if default else "") + ": ").strip()
    return got or default


def ai_test() -> str:
    cfg = ai_cfg()
    cfg["timeout"] = min(cfg["timeout"], 25.0)
    t0 = time.time()
    text = ai_complete(cfg, [{"role": "user", "content": "Reply with the single word: ok"}])
    return f"ok ({int((time.time() - t0) * 1000)} ms, model {cfg['model']}, answer: {(text.strip() or '(empty)')[:40]})"


def cmd_ai(rest: list[str]) -> int:
    sub = rest[0] if rest else "status"
    if sub == "status":
        raw = cfg_get("ai")
        if not isinstance(raw, dict) or not (raw.get("url") or raw.get("url_env")):
            print("ai: off (set it up with: ytm ai setup)")
            return 1
        try:
            c = ai_cfg()
            print(f"ai: on\nurl: {raw.get('url') or '$' + str(raw.get('url_env'))}\nmodel: {c['model']}\ntoken: {mask(c['token'])}")
        except YtmError as exc:
            print(f"ai: configured but broken: {exc}")
            return 1
        return 0
    if sub == "off":
        try:
            cur = json.loads(CONFIG_FILE.read_text())
        except (OSError, ValueError):
            cur = {}
        had = isinstance(cur, dict) and _drop(cur, "ai")
        if had:
            save_config(cur)
        tp = ai_token_path()
        if tp.is_file():
            tp.unlink()
        print("ai: off" + (" (the ai section and the saved token were removed)" if had else " (it was not set up)"))
        return 0
    if sub == "test":
        print("ai: " + ai_test())
        return 0
    if sub != "setup":
        raise YtmError("usage: ytm ai [status | setup [--from-env] [--url U] [--model M] [--token-file F | --token-env NAME] | test | off]")
    args = rest[1:]
    from_env, args = take_flag(args, "--from-env")
    url, args = take_value(args, "--url")
    model, args = take_value(args, "--model")
    tfile, args = take_value(args, "--token-file")
    tenv, args = take_value(args, "--token-env")
    envfile, args = take_value(args, "--env-file")
    if args:
        raise YtmError("usage: ytm ai setup [--from-env] [--env-file F] [--url U] [--model M] [--token-file F | --token-env NAME]")
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    fenv = read_env_file(Path(os.path.expanduser(envfile)) if envfile else AI_ENV_FILE)
    envget = lambda k: os.environ.get(k) or fenv.get(k, "")   # noqa: E731
    token, ref = "", {}
    if from_env:
        url = url or envget("ODYSSEUS_URL")
        token = envget("ODYSSEUS_TOKEN") or envget("ODYSSEUS_API_TOKEN")
        if not url or not token:
            raise YtmError(f"--from-env found no ODYSSEUS_URL and ODYSSEUS_TOKEN in the environment or {envfile or AI_ENV_FILE}; run ytm ai setup without it")
    else:
        url = url or ai_ask("Gateway URL", envget("ODYSSEUS_URL"), interactive)
        if not url:
            raise YtmError("no gateway URL: pass --url <address>" + ("" if interactive else " (or run this in a terminal to be asked)"))
    try:
        url = _p_url(url)
    except ValueError as exc:
        raise YtmError(f"the gateway URL {exc}") from None
    model = model or ("auto" if from_env or not interactive else ai_ask("Model", "auto", True))
    if tenv:
        if not os.environ.get(tenv):
            raise YtmError(f"the environment variable {tenv} is not set in this shell")
        ref = {"token_env": tenv}
    elif tfile:
        p = Path(os.path.expanduser(tfile))
        try:
            lines = [ln.strip() for ln in p.read_text().splitlines() if ln.strip() and not ln.strip().startswith("#")]
        except OSError:
            raise YtmError(f"cannot read the token file {p}") from None
        if len(lines) != 1 or "=" in lines[0]:
            raise YtmError("the token file must hold the token alone on one line")
        if not WIN and p.stat().st_mode & 0o077:
            print(f"ytm: warning: {p} can be read by other users; run: chmod 600 {p}", file=sys.stderr)
        ref = {"token_file": str(p)}
    elif not token:
        if not interactive:
            raise YtmError("no token: pass --token-file <path> or --token-env <NAME>, or run this in a terminal to type it (hidden)")
        import getpass
        token = getpass.getpass("Gateway token (hidden, not shown or stored in config.json): ").strip()
        if not token:
            raise YtmError("no token entered; nothing was changed")
    if token:
        write_private(ai_token_path(), token + "\n")
        ref = {"token_file": str(ai_token_path())}
    try:
        cur = json.loads(CONFIG_FILE.read_text())
        cur = cur if isinstance(cur, dict) else {}
    except (OSError, ValueError):
        cur = {}
    old = cur.get("ai") if isinstance(cur.get("ai"), dict) else {}
    cur["ai"] = dict({k: v for k, v in old.items() if k in ("reasoning_effort", "timeout")}, url=url, model=model, **ref)
    save_config(cur)
    print(f"saved the ai settings in {CONFIG_FILE}" + (f" and the token in {ai_token_path()} (readable by you only)" if token else ""))
    try:
        print("ai test: " + ai_test())
    except YtmError as exc:
        print(f"ai test failed: {exc}", file=sys.stderr)
        print("the settings are saved; fix the cause and check again with: ytm ai test", file=sys.stderr)
        return 1
    return 0


# ---- ytm sync (setup of this machine as a device)

def cmd_sync(rest: list[str]) -> int:
    sub = rest[0] if rest else "status"
    if sub == "status":
        raw = read_sync_raw()
        cfg = sync_cfg()
        if not cfg:
            print("sync: off (set it up with: ytm sync setup --url <address>)")
            return 1
        print(f"sync: on\nurl: {cfg['url']}\ndevice: {cfg['device']}\ntoken: {mask(cfg['token'])}\nyield: {'on' if raw.get('yield', True) is not False else 'off'}")
        try:
            r = sync_req("GET", "/v1/sessions", None, 4, cfg)
            print(f"service: reachable, {len(r.get('devices') or {})} device(s)")
        except YtmError as exc:
            print(f"service: {exc}")
            return 1
        return 0
    if sub == "off":
        had = SYNC_FILE.is_file()
        if had:
            SYNC_FILE.unlink()
        print("sync: off" + (" (sync.json removed; ytm works as a single machine player)" if had else " (it was not set up)"))
        return 0
    if sub != "setup":
        raise YtmError("usage: ytm sync [status | setup --url <address> [--device NAME] [--token-file F | --token-env NAME] | off]")
    args = rest[1:]
    url, args = take_value(args, "--url")
    dev, args = take_value(args, "--device")
    tfile, args = take_value(args, "--token-file")
    tenv, args = take_value(args, "--token-env")
    if args:
        raise YtmError("usage: ytm sync setup --url <address> [--device NAME] [--token-file F | --token-env NAME]")
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    raw = read_sync_raw()
    url = url or raw.get("url") or (input("Sync service address (http://host:8996): ").strip() if interactive else "")
    try:
        url = _p_url(url or "")
    except ValueError as exc:
        raise YtmError(f"the sync service address {exc}; pass --url <address>") from None
    token = ""
    if tenv:
        token = os.environ.get(tenv, "")
        if not token:
            raise YtmError(f"the environment variable {tenv} is not set in this shell")
    elif tfile:
        try:
            token = Path(os.path.expanduser(tfile)).read_text().strip()
        except OSError:
            raise YtmError(f"cannot read the token file {tfile}") from None
    elif not raw.get("token"):
        if not interactive:
            raise YtmError("no token: pass --token-file <path> or --token-env <NAME>, or run this in a terminal to type it (hidden)")
        import getpass
        token = getpass.getpass("Sync token (hidden): ").strip()
    token = token or raw.get("token") or ""
    if len(token) < 8:
        raise YtmError("the token is missing or too short")
    if dev:
        try:
            dev = _p_name(dev)
        except ValueError as exc:
            raise YtmError(f"--device: {exc}") from None
    raw.update(url=url, token=token, device=dev or raw.get("device") or socket.gethostname().split(".")[0])
    write_sync_raw(raw)
    print(f"saved {SYNC_FILE}: device {raw['device']!r} (readable by you only)")
    try:
        r = sync_req("GET", "/v1/sessions", None, 5, sync_cfg())
        print(f"sync test: ok, service reachable, {len(r.get('devices') or {})} device(s) known")
    except YtmError as exc:
        print(f"sync test failed: {exc}", file=sys.stderr)
        return 1
    return 0


def history_enabled() -> bool:
    return cfg_get("history", True) is not False


def hist_db():
    import sqlite3
    HOME.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(HIST_DB), timeout=10)
    db.execute("CREATE TABLE IF NOT EXISTS plays (id INTEGER PRIMARY KEY, vid TEXT NOT NULL, title TEXT, artist TEXT, "
               "started INTEGER NOT NULL, seconds REAL, dur REAL, source TEXT)")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS plays_uniq ON plays(vid, started)")
    db.execute("CREATE INDEX IF NOT EXISTS plays_time ON plays(started)")
    return db


def hist_run(sql: str, args: tuple = (), many: list | None = None) -> list:
    """One short transaction on the history database; returns the rows of a SELECT."""
    import contextlib
    with contextlib.closing(hist_db()) as db:
        with db:
            if many is not None:
                db.executemany(sql, many)
                return []
            cur = db.execute(sql, args)
            return cur.fetchall() if cur.description else []


class PlayTracker:
    """Decides what counts as a play. Pure logic: update() gets the clock and the player state once a second and
    returns events ("count", rec) when a track has been heard long enough and ("end", rec) when it is over.
    Time only accrues while the player is really playing (not paused, not idle)."""

    def __init__(self) -> None:
        self.cur: dict | None = None

    @staticmethod
    def threshold(dur) -> float:
        try:
            d = float(dur or 0)
        except (TypeError, ValueError):
            d = 0.0
        return min(COUNT_AFTER, d / 2) if d >= 2 else COUNT_AFTER

    def update(self, now: float, vid: str, active: bool, playing: bool, dur=None) -> list[tuple[str, dict]]:
        ev: list[tuple[str, dict]] = []
        if self.cur and (not active or vid != self.cur["vid"]):
            ev.append(("end", self.cur))
            self.cur = None
        if active and vid and self.cur is None:
            self.cur = {"vid": vid, "since": now, "last": now, "heard": 0.0, "dur": 0.0, "counted": False, "row": None, "flushed": now}
        c = self.cur
        if c:
            if playing:
                c["heard"] += max(0.0, min(now - c["last"], 5.0))
            c["last"] = now
            if dur:
                c["dur"] = float(dur)
            if not c["counted"] and c["heard"] >= self.threshold(c["dur"]):
                c["counted"] = True
                ev.append(("count", c))
        return ev


class HistoryLogger:
    """Runs in the daemon: logs every counted play into history.db (when history is on) and scrobbles it (when scrobble is on)."""

    def __init__(self) -> None:
        self.t = PlayTracker()
        self.warned = False

    def info(self, vid: str, props: dict) -> tuple[str, str, str]:
        meta = read_meta()
        title = artist = ""
        pair = (meta.get("info") or {}).get(vid) if isinstance(meta.get("info"), dict) else None
        if isinstance(pair, list) and len(pair) == 2:
            title, artist = str(pair[0]), str(pair[1])
        else:
            full = (meta.get("titles") or {}).get(vid) or str(props.get("media-title") or "")
            title, artist = split_title(full)
        srcs = meta.get("src") if isinstance(meta.get("src"), dict) else {}
        return title, artist, str(srcs.get(vid) or "search")

    def tick(self, props: dict, now: float | None = None) -> None:
        now = time.time() if now is None else now
        vid = vid_of(str(props.get("path") or ""))
        active = bool(vid) and not props.get("idle-active", True)
        playing = active and not props.get("pause")
        for kind, rec in self.t.update(now, vid, active, playing, props.get("duration")):
            if kind == "count":
                self.counted(rec, props)
            elif rec.get("row") is not None:
                self.flush(rec)
        c = self.t.cur
        if c and c.get("row") is not None and now - c["flushed"] >= 10:
            c["flushed"] = now
            self.flush(c)

    def counted(self, rec: dict, props: dict) -> None:
        title, artist, src = self.info(rec["vid"], props)
        if history_enabled():
            try:
                hist_run("INSERT OR IGNORE INTO plays (vid, title, artist, started, seconds, dur, source) VALUES (?,?,?,?,?,?,?)",
                         (rec["vid"], title, artist, int(rec["since"]), rec["heard"], rec["dur"] or None, src))
                rows = hist_run("SELECT id FROM plays WHERE vid=? AND started=?", (rec["vid"], int(rec["since"])))
                rec["row"] = rows[0][0] if rows else None
            except Exception as exc:  # noqa: BLE001 - a full disk must not stop playback
                self.complain(f"history could not be written ({exc.__class__.__name__})")
        if cfg_get("scrobble", False) is True and BROWSER_FILE.is_file():
            threading.Thread(target=self.scrobble, args=(rec["vid"],), daemon=True).start()

    def flush(self, rec: dict) -> None:
        try:
            hist_run("UPDATE plays SET seconds=?, dur=COALESCE(?, dur) WHERE id=?", (rec["heard"], rec["dur"] or None, rec["row"]))
        except Exception as exc:  # noqa: BLE001
            self.complain(f"history could not be updated ({exc.__class__.__name__})")

    def scrobble(self, vid: str) -> None:
        try:
            yt = browser_yt()
            yt.add_history_item(yt.get_song(vid))
        except Exception as exc:  # noqa: BLE001 - expired headers, network: say it once, keep playing
            self.complain(f"scrobble to YouTube Music failed ({exc.__class__.__name__}); headers may have expired, run: ytm login")

    def complain(self, msg: str) -> None:
        if not self.warned:
            self.warned = True
            print("ytm:", msg, flush=True)

    def close(self) -> None:
        for kind, rec in self.t.update(time.time(), "", False, False):
            pass
        c = self.t.cur
        if c and c.get("row") is not None:
            self.flush(c)


async def history_loop(props: dict, lg: HistoryLogger) -> None:
    while True:
        await asyncio.sleep(1)
        try:
            await asyncio.to_thread(lg.tick, props)
        except Exception as exc:  # noqa: BLE001
            lg.complain(f"history logger error ({exc.__class__.__name__})")


def take_value(rest: list[str], *flags: str) -> tuple[str | None, list[str]]:
    """Remove `--flag value` from rest; (value or None, remaining)."""
    for fl in flags:
        if fl in rest:
            i = rest.index(fl)
            if i + 1 >= len(rest):
                raise SystemExit(f"ytm: {fl} needs a value")
            return rest[i + 1], rest[:i] + rest[i + 2:]
    return None, rest


def take_flag(rest: list[str], *flags: str) -> tuple[bool, list[str]]:
    hit = any(f in rest for f in flags)
    return hit, [a for a in rest if a not in flags]


def note(o: dict, msg: str) -> None:
    """A context line: on stdout for a person at a terminal, on stderr when the output is for a pipe."""
    print(msg, file=sys.stdout if (sys.stdout.isatty() and not o.get("any")) else sys.stderr)


MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]


def local_ts(y: int, m: int = 1, d: int = 1) -> float:
    from datetime import datetime
    return datetime(y, m, d).timestamp()


def month_end_ts(y: int, m: int) -> float:
    return local_ts(y + (m == 12), 1 if m == 12 else m + 1, 1)


def month_num(word: str) -> int | None:
    w = word.lower()
    if len(w) >= 3:
        for i, name in enumerate(MONTHS):
            if name.startswith(w):
                return i + 1
    return None


def parse_since(text: str, now: float | None = None) -> float:
    """`7d`, `2w`, `3m` (30 days each), `1y`, `12h` or a date (2026-08-01) as a timestamp."""
    import re
    from datetime import datetime
    now = time.time() if now is None else now
    t = text.strip().lower()
    m = re.fullmatch(r"(\d+)\s*(h|d|w|m|y)", t)
    if m:
        return now - int(m.group(1)) * {"h": 3600, "d": 86400, "w": 7 * 86400, "m": 30 * 86400, "y": 365 * 86400}[m.group(2)]
    try:
        return datetime.strptime(t, "%Y-%m-%d").timestamp()
    except ValueError:
        raise YtmError(f"cannot read {text!r} as a date or span; use 2026-08-01, 7d, 2w, 3m or 1y") from None


def parse_range(text: str, now: float | None = None) -> tuple[float, float, str]:
    """(start, end, label) for aug-nov, aug-nov 2025, nov, 2026, last 30d, this month, last month, this year, today,
    2026-08-01..2026-09-30, or a bare date (that day until now). End is exclusive."""
    import re
    from datetime import datetime
    now = time.time() if now is None else now
    dt = datetime.fromtimestamp(now)
    t = re.sub(r"\s+", " ", text.strip().lower())
    label = t
    if t in ("today",):
        return local_ts(dt.year, dt.month, dt.day), now + 1, label
    if t == "this month":
        return local_ts(dt.year, dt.month), now + 1, label
    if t == "last month":
        y, m = (dt.year - 1, 12) if dt.month == 1 else (dt.year, dt.month - 1)
        return local_ts(y, m), month_end_ts(y, m), label
    if t == "this year":
        return local_ts(dt.year), now + 1, label
    if t == "last year":
        return local_ts(dt.year - 1), local_ts(dt.year), label
    if t in ("all", "all time", "everything"):
        return 0.0, now + 1, label
    m = re.fullmatch(r"(?:last |past )?(\d+) ?(d|day|days|w|week|weeks|m|month|months|y|year|years)", t)
    if m:
        return now - int(m.group(1)) * {"d": 86400, "w": 7 * 86400, "m": 30 * 86400, "y": 365 * 86400}[m.group(2)[0]], now + 1, label
    m = re.fullmatch(r"(\d{4})", t)
    if m:
        y = int(m.group(1))
        return local_ts(y), local_ts(y + 1), label
    m = re.fullmatch(r"([a-z]{3,9}) ?(?:-|to|\.\.) ?([a-z]{3,9})(?: (\d{4}))?", t)
    if m and month_num(m.group(1)) and month_num(m.group(2)):
        sm, em = month_num(m.group(1)), month_num(m.group(2))
        ey = int(m.group(3)) if m.group(3) else (dt.year if em <= dt.month else dt.year - 1)
        sy = ey if sm <= em else ey - 1
        return local_ts(sy, sm), month_end_ts(ey, em), label
    m = re.fullmatch(r"([a-z]{3,9})(?: (\d{4}))?", t)
    if m and month_num(m.group(1)):
        mo = month_num(m.group(1))
        y = int(m.group(2)) if m.group(2) else (dt.year if mo <= dt.month else dt.year - 1)
        return local_ts(y, mo), month_end_ts(y, mo), label
    m = re.fullmatch(r"(\d{4}-\d\d-\d\d) ?(?:\.\.|to) ?(\d{4}-\d\d-\d\d)", t)
    if m:
        try:
            return parse_since(m.group(1)), parse_since(m.group(2)) + 86400, label
        except YtmError:
            pass
    if re.fullmatch(r"\d{4}-\d\d-\d\d", t):
        return parse_since(t), now + 1, label
    raise YtmError(f"cannot read {text!r} as a time range. Try: aug-nov, 2026, last 30d, this month, last month, this year, 2026-08-01..2026-09-30")


def history_start() -> float | None:
    rows = hist_run("SELECT MIN(started) FROM plays")
    return float(rows[0][0]) if rows and rows[0][0] is not None else None


def day_str(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def stamp_str(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def coverage_line() -> str:
    st = history_start()
    if st is None:
        return "The play history is empty."
    return (f"Your history starts {day_str(st)}. It only covers plays through ytm (and imported history) since then, "
            "not what you played in the YouTube Music app or elsewhere.")


def cmd_history(rest: list[str]) -> int:
    sub = rest[0] if rest else ""
    if sub in ("on", "off"):
        cfg_set("history", sub == "on")
        print(f"history: {sub}" + (" (the player logs each track it plays; restart the player once to start logging)" if sub == "on" and daemon_alive() else ""))
        return 0
    if sub == "clear":
        if "--yes" not in rest:
            raise YtmError("this deletes your whole play history; run: ytm history clear --yes")
        n = hist_run("SELECT COUNT(*) FROM plays")[0][0]
        hist_run("DELETE FROM plays")
        print(f"cleared {n} plays")
        return 0
    if sub == "import":
        if len(rest) < 2:
            raise YtmError("usage: ytm history import <watch-history.json from Google Takeout>")
        return history_import(" ".join(rest[1:]))
    o, rest = out_opts(rest)
    since, rest = take_value(rest, "--since")
    lim, rest = take_value(rest, "-n", "--limit")
    if rest:
        raise YtmError(f"unknown history option {rest[0]!r}; use: ytm history [--since 7d|2026-08-01] [-n 50] [--json], on, off, clear --yes, import <file>")
    try:
        limit = int(lim) if lim else 50
    except ValueError:
        raise YtmError("-n needs a number") from None
    t0 = parse_since(since) if since else 0.0
    rows = [{"id": r[0], "title": r[1] or "?", "artist": r[2] or "", "started": stamp_str(r[3]), "at": r[3], "seconds": int(r[4] or 0),
             "source": r[5] or "", "duration": ""}
            for r in hist_run("SELECT vid, title, artist, started, seconds, source FROM plays WHERE started>=? ORDER BY started DESC LIMIT ?", (t0, limit))]
    for i, r in enumerate(rows):
        r["n"] = i + 1
    if not rows:
        note(o, "No plays logged" + (" since then" if since else " yet") + ("" if history_enabled() else " (history is off: ytm history on)")
             + ". " + coverage_line())
        return 1
    remember_search("history", [dict(r) for r in rows])
    emit_rows(rows, o, ("id", "title", "artist", "started", "seconds", "source"),
              lambda r, i: f"{r['n']:>3}. {r['title']}" + (f" - {r['artist']}" if r["artist"] else "") +
              f"   {r['started']}  {mmss(r['seconds']) if r['seconds'] else 'imported'}  [{r['source']}]")
    if not history_enabled():
        print("history is off (ytm history on)", file=sys.stderr)
    return 0


def _utc_ts(iso: str) -> int | None:
    import calendar
    import re
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", str(iso or ""))
    if not m:
        return None
    return calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0))


def takeout_rows(data) -> tuple[list[tuple], int]:
    """(vid, title, artist, started) for the YouTube Music entries of a Takeout watch-history list, and how many other entries there were."""
    if not isinstance(data, list):
        raise YtmError("that file is not a Takeout watch-history list (a JSON array)")
    out, other = [], 0
    for e in data:
        if not isinstance(e, dict):
            continue
        if str(e.get("header") or "").strip().lower() != "youtube music":
            other += 1
            continue
        vid = vid_of(str(e.get("titleUrl") or ""))
        ts = _utc_ts(e.get("time"))
        if not vid or ts is None:
            continue
        title = str(e.get("title") or "").strip()
        title = title[len("Watched "):] if title.startswith("Watched ") else title
        subs = e.get("subtitles")
        artist = str((subs[0] or {}).get("name") or "") if isinstance(subs, list) and subs and isinstance(subs[0], dict) else ""
        out.append((vid, title, artist.removesuffix(" - Topic"), ts))
    return out, other


def history_import(path: str) -> int:
    p = Path(path).expanduser()
    try:
        if p.suffix.lower() == ".zip":
            import zipfile
            with zipfile.ZipFile(p) as z:
                names = [n for n in z.namelist() if re.search(r"watch-history.*\.json$", n)]
                if not names:
                    raise YtmError("no watch-history JSON in that zip (in Takeout choose YouTube and YouTube Music, history, format JSON)")
                raw = z.read(names[0])
        else:
            raw = p.read_bytes()
    except OSError as exc:
        raise YtmError(f"could not read that file: {exc.strerror or exc.__class__.__name__}") from None
    except Exception as exc:  # noqa: BLE001 - a damaged zip
        if isinstance(exc, YtmError):
            raise
        raise YtmError(f"could not open that file ({exc.__class__.__name__})") from None
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        raise YtmError("that file is not JSON; in Google Takeout choose the JSON format for YouTube history (not HTML)") from None
    rows, other = takeout_rows(data)
    added = 0
    import contextlib
    with contextlib.closing(hist_db()) as db:
        with db:
            for vid, title, artist, ts in rows:
                near = db.execute("SELECT 1 FROM plays WHERE vid=? AND started BETWEEN ? AND ? LIMIT 1", (vid, ts - 300, ts + 300)).fetchone()
                if near:
                    continue
                db.execute("INSERT OR IGNORE INTO plays (vid, title, artist, started, seconds, dur, source) VALUES (?,?,?,?,NULL,NULL,'import')",
                           (vid, title, artist, ts))
                added += 1
    print(f"Imported {added} plays ({len(rows)} YouTube Music entries in the file, {len(rows) - added} already known or repeats within 5 minutes, "
          f"{other} other YouTube entries ignored).")
    print(coverage_line())
    return 0


def cmd_scrobble(rest: list[str]) -> int:
    if not rest:
        print("scrobble: " + ("on" if cfg_get("scrobble", False) is True else "off") +
              " (report terminal plays to your YouTube Music history; needs ytm login (browser headers); ytm scrobble on|off)")
        return 0
    if rest[0] not in ("on", "off"):
        raise YtmError("usage: ytm scrobble [on|off]")
    if rest[0] == "on" and not BROWSER_FILE.is_file():
        if has_oauth():
            raise YtmError("scrobbling needs the browser-headers login: YouTube Music's history can only be written with it, and the Google sign-in "
                           "(OAuth) is rejected there. Run: ytm login   then: ytm scrobble on")
        raise YtmError("scrobbling needs your account. Run: ytm login (browser headers), then: ytm scrobble on")
    cfg_set("scrobble", rest[0] == "on")
    print(f"scrobble: {rest[0]}" + (" (each counted play is added to your YouTube Music history; restart the player to start)" if rest[0] == "on" else ""))
    return 0


def recap_rows(start: float, end: float, top: int) -> tuple[list[dict], int, int]:
    """(top rows ranked by listening time then play count, tracks in range, plays in range)."""
    q = ("SELECT vid, MAX(title), MAX(artist), SUM(COALESCE(seconds, ?)) AS secs, COUNT(*) AS plays FROM plays "
         "WHERE started>=? AND started<? GROUP BY vid ORDER BY secs DESC, plays DESC, MAX(started) DESC")
    allrows = hist_run(q, (UNKNOWN_SECONDS, start, end))
    rows = [{"n": i + 1, "id": r[0], "url": watch_url(r[0]), "title": r[1] or "?", "artist": r[2] or "", "duration": "",
             "seconds": int(r[3]), "plays": r[4]} for i, r in enumerate(allrows[:top])]
    return rows, len(allrows), sum(r[4] for r in allrows)


def save_playlist(name: str, ids: list[str], yes: bool, o: dict) -> None:
    """Create a private playlist on his account. Data API sign-in: 50 quota units for the playlist plus 50 per track (confirm above 1000)."""
    name = " ".join(name.split())[:150]
    if not name:
        raise YtmError("--save needs a playlist name")
    if not ids:
        raise YtmError("nothing to save")
    kind, acct = account()
    if kind == "data":
        cost = 50 + 50 * len(ids)
        note(o, f"Saving {len(ids)} tracks as a private playlist costs about {cost} YouTube Data API quota units (10000 a day by default).")
        if cost > 1000 and not yes:
            raise YtmError(f"that is over 1000 quota units; add --yes to go ahead")
        pid, added = acct.create_playlist(name, ids)
    else:
        note(o, "Saving through the browser login (no Data API quota used).")
        res = browser_call(acct.create_playlist, name, "Made with ytm", "PRIVATE", ids)
        pid, added = (res if isinstance(res, str) else str(res)), len(ids)
    note(o, f'Saved private playlist "{name}" ({added} tracks): {pid}')


def check_save_cost(n: int, yes: bool) -> None:
    """Fail early (before the slow parts) when --save would need --yes."""
    kind, _acct = account()
    cost = 50 + 50 * n
    if kind == "data" and cost > 1000 and not yes:
        raise YtmError(f"saving up to {n} tracks costs about {cost} YouTube Data API quota units (over 1000); add --yes to go ahead")


def cmd_recap(rest: list[str]) -> int:
    o, rest = out_opts(rest)
    yt_flag, rest = take_flag(rest, "--youtube")
    dry, rest = take_flag(rest, "--dry")
    yes, rest = take_flag(rest, "--yes")
    save, rest = take_value(rest, "--save")
    top_s, rest = take_value(rest, "--top")
    if yt_flag:
        return recap_youtube(rest, o, dry)
    if not rest:
        raise YtmError('usage: ytm recap <range> [--top 40] [--dry] [--save "Name"] [--yes]   e.g. aug-nov, 2026, last 30d, this month')
    try:
        top = int(top_s) if top_s else 40
    except ValueError:
        raise YtmError("--top needs a number") from None
    if not 1 <= top <= 500:
        raise YtmError("--top must be between 1 and 500")
    start, end, label = parse_range(" ".join(rest))
    if save:
        check_save_cost(top, yes)
    first = history_start()
    if first is None:
        raise YtmError("there is no play history yet. It fills as you listen through ytm (ytm history on); import past months from a "
                       "Google Takeout export with: ytm history import <watch-history.json>")
    rows, ntracks, nplays = recap_rows(start, end, top)
    cover = coverage_line()
    if not rows:
        raise YtmError(f"no plays between {day_str(start)} and {day_str(min(end, time.time()) - 1)}. {cover}")
    note(o, f"Recap {label}: {day_str(start)} to {day_str(min(end, time.time()) - 1)}, top {len(rows)} of {ntracks} tracks ({nplays} plays).")
    note(o, cover)
    if first > start + 86400:
        note(o, f"Note: this range begins before the history does, so only {day_str(first)} onwards is counted.")
    if o["any"] or dry:
        remember_search("recap " + label, [dict(r) for r in rows])
        emit_rows(rows, o, ("id", "title", "artist", "plays", "seconds"),
                  lambda r, i: f"{r['n']:>3}. {r['title']}" + (f" - {r['artist']}" if r["artist"] else "") +
                  f"   {r['plays']} plays, {mmss(r['seconds'])}")
        if save:
            save_playlist(save, [r["id"] for r in rows], yes, o)
        return 0
    remember_search("recap " + label, [dict(r) for r in rows])
    for i, r in enumerate(rows):
        print(fmt(r, i) + f"   ({r['plays']} plays)")
    if save:
        save_playlist(save, [r["id"] for r in rows], yes, o)
    play_items([dict(r, src="playlist") for r in rows], False, "", True)
    return 0


RECAP_WORDS = ("replay", "recap", "wrapped", "year in review", "your 20")
LAST_RECAPS = HOME / "last-recaps.json"


def recap_playlists(yt) -> list[dict]:
    """YouTube Music's own recap playlists (Your Replay, ...) visible in his library or home feed, or []."""
    found: dict[str, dict] = {}

    def add(title, pid):
        if title and pid and any(w in str(title).lower() for w in RECAP_WORDS):
            found.setdefault(pid, {"id": pid, "title": str(title)})
    for p in browser_call(yt.get_library_playlists, limit=None) or []:
        add(p.get("title"), p.get("playlistId"))
    try:
        for shelf in browser_call(yt.get_home, limit=6) or []:
            for it in shelf.get("contents") or []:
                if isinstance(it, dict):
                    add(it.get("title"), it.get("playlistId"))
    except YtmError:
        pass     # the library alone is still an answer
    return list(found.values())


def recap_youtube(rest: list[str], o: dict, dry: bool) -> int:
    if not BROWSER_FILE.is_file():
        if has_oauth():
            raise YtmError("YouTube Music's own recap playlists need the browser-headers login; the Google sign-in cannot read them. Run: ytm login")
        raise SystemExit(NEED_LOGIN)
    yt = browser_yt()
    pls = recap_playlists(yt)
    if not pls:
        raise YtmError("no recap playlist (Your Replay, recap, wrapped) was found in your library or home feed right now; "
                       "YouTube Music adds them around the end of the year")
    for i, p in enumerate(pls):
        p["n"] = i + 1
    save_json(LAST_RECAPS, pls)
    pick = None
    if rest:
        refs = parse_refs(rest) if len(rest) == 1 else None
        if refs and len(refs) == 1 and 1 <= refs[0] <= len(pls):
            pick = pls[refs[0] - 1]
        else:
            low = " ".join(rest).lower()
            pick = next((p for p in pls if low in p["title"].lower()), None)
            if not pick:
                raise YtmError(f"no recap playlist matches {' '.join(rest)!r}; run ytm recap --youtube to list them")
    elif len(pls) == 1 and not dry and not o["any"]:
        pick = pls[0]
    if pick is None or dry or o["any"]:
        emit_rows(pls, o, ("id", "title"), lambda r, i: f"{r['n']:>2}. {r['title']}   ({r['id']})")
        if not (dry or o["any"]) and sys.stdout.isatty():
            print("play one with: ytm recap --youtube <number>")
        return 0
    items = track_items(browser_call(yt.get_playlist, pick["id"], limit=None).get("tracks", []))
    print(f"Playlist: {pick['title']}")
    play_items(items, False, pick["id"], True, src="playlist")
    return 0


# ---------------------------------------------------------------- mix (start mix from a seed track)

def mix_batch(seed: str, n: int = 24) -> list[dict]:
    from ytmusicapi import YTMusic
    tracks = YTMusic().get_watch_playlist(videoId=seed, radio=True, limit=n + 10).get("tracks") or []
    items = radio_pick(tracks, {seed}, n)
    for it in items:
        it.pop("radio", None)
        it["mix"], it["src"] = True, "mix"
    return items


def artist_top_songs(name: str) -> list[dict]:
    """The artist's top songs from the public API: one search for the artist, one call for the page."""
    from ytmusicapi import YTMusic
    yt = YTMusic()
    hits = yt.search(name, filter="artists", limit=1)
    if not hits or not hits[0].get("browseId"):
        raise YtmError(f"no artist found for {name!r}")
    page = yt.get_artist(hits[0]["browseId"])
    songs = ((page.get("songs") or {}).get("results")) or []
    out = []
    for t in songs:
        if t.get("videoId"):
            artists = ", ".join(a["name"] for a in t.get("artists") or [] if a.get("name")) or hits[0].get("artist") or name
            ttl, artists = tidy(t.get("title", "?"), artists)
            out.append({"id": t["videoId"], "url": watch_url(t["videoId"]), "title": ttl, "artist": artists,
                        "duration": "", "mix": True, "src": "mix"})
    if not out:
        raise YtmError(f"{hits[0].get('artist') or name} has no top songs listed")
    return out


def current_track() -> tuple[str, float]:
    """(video id, position) of what plays here."""
    if not daemon_alive():
        return "", 0.0
    try:
        vid = vid_of(str(ipc(["get_property", "path"]) or ""))
        pos = float(ipc(["get_property", "time-pos"]) or 0)
    except (OSError, RuntimeError):
        return "", 0.0
    return vid, pos


def cmd_mix(rest: list[str]) -> int:
    dry, rest = take_flag(rest, "--dry")
    append, rest = take_flag(rest, "--append")
    o, rest = out_opts(rest)
    artist = None
    if "--artist" in rest:
        i = rest.index("--artist")
        artist = " ".join(rest[i + 1:]).strip()
        rest = rest[:i]
        if not artist or rest:
            raise YtmError('usage: ytm mix --artist "<name>"')
    start_at, seed_item, first = 0.0, None, []
    if artist:
        first = artist_top_songs(artist)[:5]
        seed_item, label = first[0], f"top songs of {artist}"
    elif not rest or rest == ["current"]:
        vid, start_at = current_track()
        if not vid:
            raise YtmError('nothing is playing to start a mix from; give a song: ytm mix "<song>" (or a number from ytm search)')
        seed_item = {"id": vid, "url": watch_url(vid), "title": (split_title(str(ipc(["get_property", "media-title"]) or ""))[0] or vid),
                     "artist": split_title(str(ipc(["get_property", "media-title"]) or ""))[1], "duration": "", "mix": True, "src": "mix"}
        label = "the current track"
    else:
        items, _labels = pick_items(rest, 1, False, False)
        if not items:
            raise YtmError("no results for that seed")
        h = items[0]
        vid = h.get("id") or vid_of(h.get("url", ""))
        if not vid:
            raise YtmError("could not tell which track to seed from")
        seed_item = dict(h, id=vid, mix=True, src="mix")
        label = fmt(h)
    seed = seed_item["id"]
    seed_item = dict(seed_item, mix=True, src="mix")
    queue = ([dict(x) for x in first] if first else [seed_item])
    seen = {x["id"] for x in queue}
    try:
        extra = [x for x in mix_batch(seed) if x["id"] not in seen]
    except Exception as exc:  # noqa: BLE001 - network or API change
        raise YtmError(f"could not fetch the mix from YouTube Music ({exc.__class__.__name__})") from None
    items = queue + extra
    if len(items) < 2:
        raise YtmError("YouTube Music returned no related tracks for that seed")
    if dry or o["any"]:
        remember_search("mix", [dict(x) for x in items])
        emit_rows(items, o, ("id", "title", "artist", "duration"), lambda h, i: fmt(h, i))
        return 0
    ensure_daemon()
    if append:
        load(items, "append", src="mix")
        print(f"Appended {len(items)} mix tracks after the current queue")
        return 0
    load(items, "replace", "", False, start=(0, start_at) if start_at > 0 else None, autoplay=True, src="mix", mix_seed=seed)
    ipc(["set_property", "pause", False])
    remember_search("mix", [dict(x) for x in items])
    print(f"Mix from {label}: playing {len(items)} tracks, then YouTube Music's radio for it keeps the queue filled. First: {fmt(items[0])}")
    return 0


# ---------------------------------------------------------------- ask (AI generated playlist)

AI_SYSTEM = ('You build music playlists. Reply with ONLY one JSON object and nothing else: '
             '{"title": "short playlist title", "items": [{"title": "song title", "artist": "main artist"}]}. '
             "Use real, released songs that exist on YouTube Music, each song once, in an order that flows well. "
             "Give the original studio title and the main artist only (no remix or live tags unless asked).")
AI_STRICT = (" Your previous answer was not valid JSON. Output exactly one JSON object: it starts with { and ends with }, "
             "has no code fences, no comments, no trailing commas, and no text before or after it.")


def read_env_file(path: Path) -> dict:
    env = {}
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[7:]
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    return env


def ai_cfg() -> dict:
    """The "ai" section of config.json resolved into {url, model, token, effort, timeout}. Off (a one-line YtmError) until configured."""
    off = 'ask is off until you set up an AI endpoint: run  ytm ai setup  (or: ytm config set ai.url <address>)'
    raw = cfg_get("ai")
    if not isinstance(raw, dict) or not (raw.get("url") or raw.get("url_env")):
        raise YtmError(off)
    tf = Path(os.path.expanduser(str(raw["token_file"]))) if raw.get("token_file") else None
    fileenv = read_env_file(tf) if tf else {}
    url = str(raw.get("url") or os.environ.get(str(raw.get("url_env"))) or fileenv.get(str(raw.get("url_env")), "")).strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise YtmError(f'the AI url is missing or not http(s): run  ytm config set ai.url <address>')
    if not raw.get("model"):
        raise YtmError('the AI model is not set: run  ytm config set ai.model auto')
    tok = ""
    if raw.get("token_env"):
        name = str(raw["token_env"])
        tok = os.environ.get(name) or fileenv.get(name, "")
    elif tf:
        try:
            lines = [ln.strip() for ln in tf.read_text().splitlines() if ln.strip() and not ln.strip().startswith("#")]
            tok = lines[0] if len(lines) == 1 and "=" not in lines[0] else ""
        except OSError:
            tok = ""
    if (raw.get("token_env") or raw.get("token_file")) and not tok:
        raise YtmError('the AI token is not available: run  ytm ai setup  to store it again')
    if not url.endswith("/chat/completions"):
        url += "/chat/completions" if url.endswith("/v1") else "/v1/chat/completions"
    try:
        timeout = float(raw.get("timeout") or 60)
    except (TypeError, ValueError):
        timeout = 60.0
    return {"url": url, "model": str(raw["model"]), "token": tok, "effort": str(raw.get("reasoning_effort") or ""), "timeout": min(timeout, 120.0)}


def ai_complete(cfg: dict, messages: list[dict]) -> str:
    """One chat completion (OpenAI compatible; streamed or plain answers both work). Errors never include the url or token."""
    import socket as _socket
    import urllib.error
    import urllib.request
    body = {"model": cfg["model"], "stream": True, "messages": messages}
    if cfg.get("effort"):
        body["reasoning_effort"] = cfg["effort"]
    hdr = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    if cfg.get("token"):
        hdr["Authorization"] = "Bearer " + cfg["token"]
    req = urllib.request.Request(cfg["url"], data=json.dumps(body).encode(), headers=hdr, method="POST")
    deadline = time.time() + cfg["timeout"]
    out: list[str] = []
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout"]) as r:
            ctype = r.headers.get("Content-Type", "")
            if "event-stream" in ctype:
                for raw in r:
                    if time.time() > deadline:
                        raise TimeoutError
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        ch = json.loads(data)["choices"][0]
                    except (ValueError, KeyError, IndexError, TypeError):
                        continue
                    out.append(str((ch.get("delta") or {}).get("content") or ""))
                    if sum(len(x) for x in out) > 200_000:
                        break
            else:
                j = json.loads(r.read(2_000_000).decode("utf-8", "replace"))
                out.append(str(j["choices"][0]["message"]["content"] or ""))
    except urllib.error.HTTPError as e:
        hint = " (check the token)" if e.code in (401, 403) else " (check the url and model)" if e.code in (404, 400, 422) else ""
        raise YtmError(f"the AI endpoint answered HTTP {e.code}{hint}") from None
    except (TimeoutError, _socket.timeout):
        raise YtmError(f"the AI endpoint did not answer within {int(cfg['timeout'])} s") from None
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), (TimeoutError, _socket.timeout)):
            raise YtmError(f"the AI endpoint did not answer within {int(cfg['timeout'])} s") from None
        raise YtmError(f"cannot reach the AI endpoint ({exc.reason.__class__.__name__})") from None
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise YtmError(f"the AI endpoint gave an unreadable answer ({exc.__class__.__name__})") from None
    return "".join(out)


def parse_ai_playlist(text: str, n: int, request: str = "") -> tuple[str, list[dict]]:
    """(title, [{title, artist}]) from the model's text; ValueError when it is not the JSON asked for."""
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[4:] if t[:4].lower() == "json" else t
    a, b = t.find("{"), t.rfind("}")
    if a < 0 or b <= a:
        raise ValueError("no JSON object")
    d = json.loads(t[a:b + 1])
    if not isinstance(d, dict) or not isinstance(d.get("items"), list):
        raise ValueError("no items list")
    items, seen = [], set()
    for e in d["items"]:
        if not isinstance(e, dict) or not isinstance(e.get("title"), str) or not e["title"].strip():
            continue
        title, artist = e["title"].strip(), str(e.get("artist") or "").strip()
        key = (title.lower(), artist.lower())
        if key not in seen:
            seen.add(key)
            items.append({"title": title, "artist": artist})
    if len(items) < 3:
        raise ValueError("too few items")
    name = d.get("title") if isinstance(d.get("title"), str) and d["title"].strip() else (request[:60] or "ytm ask")
    return " ".join(name.split())[:100], items[:n]


def ai_playlist(cfg: dict, request: str, n: int, liked: list[str] | None = None) -> tuple[str, list[dict]]:
    user = f"Request: {request}\nNumber of songs: {n}"
    if liked:
        user += "\nSongs this listener likes (a hint about taste only, do not just repeat them):\n" + "\n".join("- " + x for x in liked)
    for attempt in (0, 1):
        text = ai_complete(cfg, [{"role": "system", "content": AI_SYSTEM + (AI_STRICT if attempt else "")}, {"role": "user", "content": user}])
        try:
            return parse_ai_playlist(text, n, request)
        except ValueError:
            continue
    raise YtmError("the AI did not return a usable playlist (not valid JSON, twice); try again or rephrase the request")


def _norm(s: str) -> str:
    import re
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", s.lower())
    return " ".join(re.sub(r"[^\w ]+", " ", s).split())


def match_hit(title: str, artist: str, hits: list[dict]) -> dict | None:
    """The hit for a requested song: an exact title and artist match first, else a close title (and artist when given); None for a miss."""
    import difflib
    tn, an = _norm(title), _norm(artist)
    best, best_s = None, 0.0
    for h in hits:
        hn, ha = _norm(h.get("title", "")), _norm(h.get("artist", ""))
        art_ok = not an or an in ha or ha in an or any(p and p in ha for p in an.split(" and ")) or difflib.SequenceMatcher(None, an, ha).ratio() >= 0.75
        if hn == tn and art_ok:
            return h
        s = difflib.SequenceMatcher(None, tn, hn).ratio()
        if art_ok and s >= 0.8 and s > best_s:
            best, best_s = h, s
    return best


def resolve_suggestions(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """(found hits in order, missed suggestions) using the no-login search, a few at a time."""
    from concurrent.futures import ThreadPoolExecutor

    def one(it):
        try:
            return match_hit(it["title"], it["artist"], search(f"{it['title']} {it['artist']}".strip(), 6)), None
        except Exception as exc:  # noqa: BLE001
            return None, exc
    with ThreadPoolExecutor(max_workers=6) as ex:
        res = list(ex.map(one, items))
    if res and all(e is not None for _h, e in res):
        raise YtmError("YouTube Music search is not reachable right now")
    found, missed, seen = [], [], set()
    for it, (h, _e) in zip(items, res):
        if h is None:
            missed.append(it)
        elif h["id"] not in seen:
            seen.add(h["id"])
            found.append(dict(h, url=watch_url(h["id"]), src="ask"))
    return found, missed


def liked_sample(k: int = 40) -> list[str]:
    if not signed_in():
        raise YtmError("--like-me needs your account: run ytm login (or ytm login --oauth)")
    kind, acct = account()
    items = acct.liked() if kind == "data" else track_items(browser_call(acct.get_liked_songs, limit=200).get("tracks", []))
    import random
    pick = random.sample(items, min(k, len(items)))
    return [f"{t['title']} - {t['artist']}" if t.get("artist") else t["title"] for t in pick]


ASK_USAGE = 'usage: ytm ask "<request>" [--n 25] [--queue] [--dry] [--json] [--like-me] [--save "Name" [--yes]]'


def ask_tracks(cfg: dict, request: str, n: int = 20, liked: list[str] | None = None) -> tuple[str, list[dict], list[dict]]:
    """The code path of `ytm ask`, shared with the viewer: the AI gateway makes a playlist, YouTube Music search resolves it.
    Returns (title, found hits, missed suggestions)."""
    title, wanted = ai_playlist(cfg, request, n, liked)
    found, missed = resolve_suggestions(wanted)
    if not found:
        raise YtmError(f"none of the {len(wanted)} suggested songs were found on YouTube Music")
    return title, found, missed


def cmd_ask(rest: list[str]) -> int:
    dry, rest = take_flag(rest, "--dry")
    queue, rest = take_flag(rest, "--queue")
    like, rest = take_flag(rest, "--like-me")
    yes, rest = take_flag(rest, "--yes")
    save, rest = take_value(rest, "--save")
    n_s, rest = take_value(rest, "--n", "-n")
    o, rest = out_opts(rest)
    request = " ".join(rest).strip()
    if not request:
        raise SystemExit(ASK_USAGE)
    try:
        n = int(n_s) if n_s else 20
    except ValueError:
        raise YtmError("--n needs a number") from None
    if not 5 <= n <= 50:
        raise YtmError("--n must be between 5 and 50")
    cfg = ai_cfg()
    if save:
        check_save_cost(n, yes)
    liked = None
    if like:
        liked = liked_sample()
        print(f"ytm: --like-me sends {len(liked)} of your liked song titles to the configured AI endpoint", file=sys.stderr)
    title, found, missed = ask_tracks(cfg, request, n, liked)
    wanted = found + missed
    if missed:
        print(f"ytm: {len(missed)} of {len(wanted)} suggested songs were not found on YouTube Music and were skipped", file=sys.stderr)
    remember_search("ask: " + request, [dict(h) for h in found])
    if o["json"]:
        print(json.dumps({"title": title, "not_found": len(missed), "items": found}, ensure_ascii=False))
    elif o["any"] or dry:
        if not o["any"]:
            print(f'Playlist: "{title}" ({len(found)} tracks)')
        emit_rows(found, o, ("id", "title", "artist", "duration"), lambda h, i: fmt(h, i) + f"   ({h['id']})")
    else:
        print(f'Playlist: "{title}" ({len(found)} tracks)')
        for i, h in enumerate(found):
            print(fmt(h, i))
    if save:
        save_playlist(save or title, [h["id"] for h in found], yes, o)
    if dry or o["any"]:
        return 0
    ensure_daemon()
    idle = bool(ipc(["get_property", "idle-active"]))
    replace = idle or not queue
    load(found, "replace" if replace else "append", autoplay=True if replace else None, src="ask")
    if replace:
        ipc(["set_property", "pause", False])
    print(f"{'Playing' if replace else 'Queued'} {len(found)} tracks")
    return 0


HELP = """ytm: a terminal YouTube Music player (mpv + yt-dlp + ytmusicapi)

PLAY
  ytm play "daft punk get lucky"       search, play the top hit (-n 5 queues five hits; -i to pick; --no-autoplay)
  ytm play "https://music.youtube.com/..."   a link: video, playlist, radio or album (put links in quotes in cmd), or: ytm clip
  ytm clip [--queue]                   play (or queue) the link or text on the clipboard (alias: ytm paste)
  ytm play 3                           play result #3 of your last `ytm search` (also: 1 4 6, 2-5)
  ytm playlist 2                       play playlist #2 from `ytm playlist` (or a name; --shuffle; needs ytm login)
  ytm liked --shuffle                  your liked songs   ytm play-playlist "<name or id>"

QUEUE
  ytm queue "song name"                add to the queue (numbers, ranges, -, -i work like play; --next adds it after the current track)
  ytm queue                            show the queue (alias: ytm q, ytm list)
  ytm jump 3 | ytm remove 3 | ytm clear [--after N | --before N]
  ytm move 9 2 | move 9 next | move 9 top|bottom (alias mv) | ytm next-up 9      reorder (numbers as in ytm queue)
  ytm shuffle [on|off] | ytm unshuffle   shuffle the upcoming tracks, or restore the original order

CONTROL
  ytm play (no argument) | p            resume, or start the loaded queue, or point at another device's session
  ytm pause | resume | toggle | next | prev | stop        ytm vol 50 | vol +5
  ytm seek 5s | -30s | 1m30s | 1:30 | @90 | 50%          ytm ff [s] | rw [s] | restart (this song again)
  ytm reload              restart the background player on the installed code, keeping queue, track, position and paused state
  ytm status [--json | --format '{state} {title} {pos}/{dur}' | -q | --local]     ytm pause --all | resume --all

DISCOVER
  ytm ask "calm piano for studying"    an AI-made playlist (--n 25 --queue --dry --json --like-me --save "Name"); needs the "ai" config
  ytm mix "song name"                  play it, then keep going with its YouTube Music radio, marked [mix] (also: ytm mix 3, ytm mix,
                                       ytm mix --artist "name")

HISTORY AND RECAP
  ytm history [--since 7d] [--json]    what ytm played (on by default; ytm history off | on | clear --yes | import <Takeout file>)
  ytm recap aug-nov                    play your most listened tracks of a range (2026, last 30d, this month; --top 40 --dry --save "Name")
  ytm recap --youtube                  YouTube Music's own recap playlists (needs ytm login)     ytm scrobble on|off

LIBRARY AND SEARCH
  ytm search "some artist" [-n 8]        numbered results; lists accept --ids, --json, --jsonl, --format '{title} - {artist}'
  ytm playlists | lib | login [--oauth]

DEVICES
  ytm devices [--forget <name>]        ytm take [device]      ytm send <device>      ytm resume --from <device>

VIEWER
  ytm view [--mono]                    full-screen ASCII art, progress, level bars, queue, search (alias: viz); ? shows the keys
  ytm view <device>                    watch and control another device's session (D switches devices inside the viewer)

SETTINGS (everything can be set from the command line; no file needs editing)
  ytm config                           every setting with its value and where it comes from (--json, or tab separated in a pipe)
  ytm config get <key> | set <key> <value> | unset <key> | edit | path [--all]       keys: autoplay history scrobble art_brightness
                                       art_contrast yield device.name sync.url sync.token ai.url ai.model ai.* jam.relay jam.vote jam.latency
  ytm ai setup [--from-env]            set up the AI gateway for ytm ask (asks for url, model and the token, hidden); ytm ai status | test | off
  ytm sync setup --url <address> [--device NAME] [--token-file F]      join your devices' sync service; ytm sync status | off
  ytm jam start | join [code] | leave | status | end        listen together: one host, the others follow (same track, same position)
                                       host: ytm jam accept|decline|kick <device>, lock | unlock, transfer <name> (public jam: hand it over); anyone: add <song>, remove <queue number> (yours at once, others' ask the host), skip (a vote, again takes it back), unskip
  ytm doctor            self-check of this machine (tools, audio output, player, sync service, publisher, yield)
  ytm update-cloudflared  download or refresh cloudflared in the ytm folder (public jams need it)
  ytm yield [on|off]    pause when another of your sessions starts playing
  ytm autoplay [on|off] keep going with related tracks when the queue runs out

PIPES   ytm search "some artist" | head -3 | ytm queue -     ytm liked --ids | shuf | head -20 | ytm play -
ALIASES skip=next  back,previous=prev  np,now=status  q=list  ff/rw  restart  pl=playlist  viz=view
"""

ALIASES = {"shuf": "shuffle", "shuff": "shuffle", "mv": "move", "skip": "next", "back": "prev", "previous": "prev", "np": "status", "now": "status", "q": "list",
           "playpause": "toggle", "unpause": "resume", "pl": "playlist", "viz": "view", "ls": "list"}
KNOWN = ["play", "queue", "search", "pause", "resume", "toggle", "next", "prev", "stop", "seek", "vol", "status", "list", "login", "lib",
         "playlists", "play-playlist", "playlist", "liked", "devices", "take", "send", "yield", "autoplay", "view", "help", "ff", "rw",
         "restart", "reload", "jump", "remove", "clear", "doctor", "p", "clip", "paste", "shuffle", "unshuffle", "shuf", "shuff", "move", "mv", "next-up", "skip", "back", "previous", "np", "now", "q", "pl", "viz", "library", "pause-all", "resume-all",
         "ask", "mix", "history", "recap", "scrobble", "config", "ai", "sync", "jam", "update-cloudflared"]


def cmd_play_queue(cmd: str, rest: list[str]) -> int:
    rest, n = parse_n(rest, 1)
    autoplay = False if "--no-autoplay" in rest else None
    interactive = "-i" in rest
    force = "--search" in rest
    play_next = "--next" in rest
    rest = [a for a in rest if a not in ("--no-autoplay", "-i", "--search", "--next")]
    only = "song" if "--song" in rest else "playlist" if "--playlist" in rest else None
    shuffle = "--shuffle" in rest
    rest = [a for a in rest if a not in ("--song", "--playlist", "--shuffle")]
    if cmd == "queue" and not rest and not piped_stdin():
        return cmd_queue_list(rest)
    q_text = " ".join(rest)
    if rest and rest != ["-"] and not interactive and not force and parse_refs(rest) is None and not looks_like_target(q_text):
        tgt = account_target(q_text, only)
        if tgt and tgt[0] == "liked":
            if cmd == "play":
                return account_cmd(cmd_library, ["liked"] + (["--shuffle"] if shuffle else []) + (["--no-autoplay"] if autoplay is False else []))
            raise SystemExit("ytm: queueing all liked songs is not supported; use ytm play liked")
        if tgt:
            row = tgt[1]
            dup = f" (first of {row['of']} with that name; use the number or id from ytm playlists)" if row["of"] > 1 else ""
            kind, acct = account()
            pl = {"playlistId": row["id"], "title": row["title"]}
            items = acct.tracks(pl["playlistId"]) if kind == "data" else track_items(browser_call(acct.get_playlist, pl["playlistId"], limit=None).get("tracks", []))
            if cmd == "queue":
                ensure_daemon()
                load(items, "append", src="playlist")
                print(f'Queued playlist "{pl["title"]}" ({len(items)} tracks){dup}')
                return 0
            print(f'Playing playlist "{pl["title"]}" ({len(items)} tracks){dup}')
            play_items(items, shuffle, pl["playlistId"], autoplay is not False, quiet=True, src="playlist")
            return 0
    if cmd == "play" and not rest and not piped_stdin():
        return play_bare()
    if len(rest) == 1 and rest[0].startswith(("http://", "https://")):
        u = parse_yt_url(rest[0])
        if u:
            return play_url(cmd, u, autoplay, shuffle)
        if cut_url_hint(rest[0]):
            print(TIP_CUT, file=sys.stderr)
    items, labels = pick_items(rest, n, interactive, force)
    if not items:
        raise SystemExit("ytm: no results")
    ensure_daemon()
    idle = bool(ipc(["get_property", "idle-active"]))
    replace = cmd == "play" or idle
    before = int(ipc(["get_property", "playlist-count"]) or 0)
    load(items, "replace" if replace else "append", autoplay=autoplay if autoplay is not None else (True if replace else None), src="search")
    if replace:
        ipc(["set_property", "pause", False])
    elif play_next:
        cur = ipc(["get_property", "playlist-pos"])
        cur = cur if isinstance(cur, int) and cur >= 0 else 0
        for i in range(len(items)):
            ipc(["playlist-move", before + i, cur + 1 + i])
    else:
        shuffle_additions(before)
    for i, h in enumerate(items):
        print(("Playing" if replace and i == 0 or cmd == "play" else "Queued") + (f" {labels[i]}" if labels[i] else "") + ": " + fmt(h))
    return 0


def clear_plan(mode: str, h: int, cur: int, count: int) -> list[int]:
    """0-based queue indices to remove (never the playing track): "after" the highlighted item h; "before" it (the tracks between the
    current one and h, or the played history above h when h is not ahead of the current track); "all" every other track."""
    if mode == "after":
        return [i for i in range(h + 1, count) if i != cur]
    if mode == "before":
        return list(range(cur + 1, h)) if h > cur else list(range(0, min(h, cur)))
    return [i for i in range(count) if i != cur]


def apply_clear(mode: str, h: int) -> int:
    """Remove the tracks `clear_plan` names from the live queue; returns how many."""
    count = int(ipc(["get_property", "playlist-count"]) or 0)
    cur = ipc(["get_property", "playlist-pos"])
    cur = cur if isinstance(cur, int) and cur >= 0 else 0
    drop = clear_plan(mode, max(0, min(h, count - 1)), cur, count)
    if mode == "all":
        ipc(["playlist-clear"])
    else:
        for i in sorted(drop, reverse=True):
            ipc(["playlist-remove", i])
    return len(drop)


def plan_move(src: int, where, count: int, cur: int) -> tuple[int, int, int]:
    """(source index, mpv playlist-move target, final index), all 0-based, for moving queue item `src`.
    where: a final 0-based index (int) or "next" (right after the current track), "top", "bottom".
    mpv's playlist-move inserts BEFORE the target index of the original list, so moving down needs final + 1."""
    if not 0 <= src < count:
        raise YtmError(f"the queue has {count} tracks, there is no #{src + 1}")
    if where == "top":
        dst = 0
    elif where == "bottom":
        dst = count - 1
    elif where == "next":
        if src == cur:
            raise YtmError("that is the track playing now")
        dst = cur + 1 if src > cur else cur
    else:
        dst = int(where)
        if not 0 <= dst < count:
            raise YtmError(f"the queue has {count} tracks, there is no #{dst + 1}")
    return src, (dst if dst < src else dst + 1), dst


def cmd_move(cmd: str, rest: list[str]) -> int:
    if cmd == "next-up":
        rest = rest[:1] + ["next"]
    if len(rest) != 2:
        raise YtmError("usage: ytm move <n> <to | next | top | bottom>   (numbers as in ytm queue; also: ytm next-up <n>)")
    rows = queue_rows()
    count = len(rows)
    cur = next((i for i, r in enumerate(rows) if r["current"]), 0)
    try:
        src = int(rest[0]) - 1
        where = rest[1] if rest[1] in ("next", "top", "bottom") else int(rest[1]) - 1
    except ValueError:
        raise YtmError("usage: ytm move <n> <to | next | top | bottom>   (numbers as in ytm queue)") from None
    a, to, final = plan_move(src, where, count, cur)
    if final != src:
        ipc(["playlist-move", a, to])
    r = rows[src]
    print(f'moved #{src + 1} "{r["title"]}" to #{final + 1}')
    return 0


def meta_update(**kw) -> None:
    m = read_meta()
    m.update(kw)
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        META.write_text(json.dumps(m))
    except OSError:
        pass


def reorder_upcoming(order: list[str]) -> None:
    """Make the tracks after the current one follow `order` (video ids) using playlist-move; others stay where they are."""
    for i, vid in enumerate(order):
        q = queue_vids()
        cur = ipc(["get_property", "playlist-pos"])
        cur = cur if isinstance(cur, int) and cur >= 0 else 0
        target = cur + 1 + i
        if vid not in q:
            continue
        idx = q.index(vid, cur + 1) if vid in q[cur + 1:] else q.index(vid)
        if idx != target and target < len(q):
            ipc(["playlist-move", idx, target if target < idx else target + 1])


def do_shuffle(mode: str = "on") -> str:
    """shuffle / on: shuffle the upcoming tracks (current one keeps playing) and keep new additions shuffled; off: back to the original order."""
    import random
    q = queue_vids()
    cur = ipc(["get_property", "playlist-pos"])
    cur = cur if isinstance(cur, int) and cur >= 0 else 0
    meta = read_meta()
    if mode == "off":
        orig = [v for v in meta.get("orig_order") or [] if isinstance(v, str)]
        rest_ids = q[cur + 1:]
        order = [v for v in orig if v in rest_ids] + [v for v in rest_ids if v not in orig]
        reorder_upcoming(order)
        meta_update(shuffle=False, orig_order=[])
        return "shuffle off: original order restored"
    rest_ids = q[cur + 1:]
    if not meta.get("shuffle") or not meta.get("orig_order"):
        meta_update(orig_order=q)
    random.shuffle(rest_ids)
    reorder_upcoming(rest_ids)
    meta_update(shuffle=True)
    return f"shuffled the {len(rest_ids)} upcoming tracks" + ("" if mode == "shuffle" else "; new additions stay shuffled")


def shuffle_additions(count_before: int) -> None:
    """After tracks were appended to a session that is in shuffle mode: put each at a random place among the upcoming ones."""
    import random
    if not read_meta().get("shuffle"):
        return
    cur = ipc(["get_property", "playlist-pos"])
    cur = cur if isinstance(cur, int) and cur >= 0 else 0
    total = int(ipc(["get_property", "playlist-count"]) or 0)
    for idx in range(count_before, total):
        to = random.randint(cur + 1, idx)
        if to < idx:
            ipc(["playlist-move", idx, to])


def suggest_command(cmd: str) -> list[str]:
    """Up to three commands the user may have meant: prefix matches first, then close names, short aliases last."""
    import difflib
    names = [k for k in KNOWN if k not in ALIASES and len(k) > 3 and k not in ("pause-all", "resume-all")]
    out = sorted((n for n in names if n.startswith(cmd)), key=len)
    out += [n for n in difflib.get_close_matches(cmd, names, n=3, cutoff=0.5) if n not in out]
    out += [ALIASES.get(a, a) for a in difflib.get_close_matches(cmd, list(ALIASES) + ["ff", "rw"], n=2, cutoff=0.6)]
    seen, res = set(), []
    for n in out:
        if n not in seen:
            seen.add(n)
            res.append(n)
    return res[:3]


def play_bare() -> int:
    """`ytm play` with no argument: resume a paused player, start a loaded queue that stopped, else point at another device's
    session; only with nothing at all show the usage."""
    if daemon_alive():
        try:
            idle = bool(ipc(["get_property", "idle-active"]))
            count = int(ipc(["get_property", "playlist-count"]) or 0)
            if not idle:
                if ipc(["get_property", "pause"]):
                    ipc(["set_property", "pause", False])
                    time.sleep(0.15)
                    print(status_text())
                else:
                    print("already playing: " + status_text())
                return 0
            if count:
                pos = ipc(["get_property", "playlist-pos"])
                ipc(["playlist-play-index", pos if isinstance(pos, int) and pos >= 0 else 0])
                ipc(["set_property", "pause", False])
                time.sleep(0.15)
                print(status_text())
                return 0
        except (OSError, RuntimeError):
            pass
    if resume_hint():
        return 0
    raise SystemExit("usage: ytm play <query | number | -> [-n N] [-i] [--no-autoplay]   (nothing is loaded to resume)")


def cmd_playlist_pick(cmd: str, rest: list[str]) -> int:
    """`ytm playlist` / `ytm pl`: numbered list, play by number, by name (fuzzy). `play-playlist` keeps its exact behaviour."""
    o, rest = out_opts(rest)
    kind, acct = account()
    pls = acct.playlists() if kind == "data" else browser_call(acct.get_library_playlists, limit=None)
    rows = playlist_rows(pls)
    shuffle = "--shuffle" in rest
    autoplay = "--no-autoplay" not in rest
    rest = [a for a in rest if a not in ("--shuffle", "--no-autoplay")]
    if not rest or o["any"]:
        save_json(LAST_PLAYLISTS, {"t": time.time(), "rows": rows})
        emit_rows(rows, o, ("id", "title", "count"),
                  lambda r, i: f"{i + 1:>2}. {r['title']}" + (f" ({r['nth']} of {r['of']})" if r["of"] > 1 else "")
                  + (f"  [{r['count']} tracks]" if r.get("count") not in (None, "") else ""))
        if not rows:
            print("No playlists on this account.", file=sys.stderr)
        elif sys.stdout.isatty() and not o["any"]:
            print("ytm playlist <number or name> [--shuffle]")
        return 0
    if rest == ["-"]:
        rest = [sys.stdin.readline().split("\t")[0].strip()]
    refs = parse_refs(rest) if len(rest) == 1 else None
    if refs and len(refs) == 1:
        cached = (load_json(LAST_PLAYLISTS) or {}).get("rows") if isinstance(load_json(LAST_PLAYLISTS), dict) else None
        if not cached:
            save_json(LAST_PLAYLISTS, {"t": time.time(), "rows": rows})
            cached = rows
        if not 1 <= refs[0] <= len(cached):
            raise SystemExit(f"ytm: you have {len(cached)} playlists, there is no #{refs[0]} (list them: ytm playlist)")
        pl = {"playlistId": cached[refs[0] - 1]["id"], "title": cached[refs[0] - 1]["title"]}
    else:
        name = " ".join(rest)
        low = name.lower()
        exact = [p for p in pls if p["playlistId"] == name or p["title"].lower() == low]
        part = exact or [p for p in pls if low in p["title"].lower()]
        if not part:
            import difflib
            close = difflib.get_close_matches(low, [p["title"].lower() for p in pls], n=3, cutoff=0.6)
            part = [p for p in pls if p["title"].lower() in close]
        if not part:
            return cmd_library_fallback(name, shuffle, autoplay, pls, kind, acct)
        if len(part) > 1 and len({p["title"].lower() for p in part}) == 1:
            print(f"ytm: {len(part)} playlists are called {part[0]['title']!r}; playing the first (use the number or id from ytm playlists for another)", file=sys.stderr)
            part = part[:1]
        if len(part) > 1:
            print(f"ytm: {len(part)} playlists match {name!r}; pick one:", file=sys.stderr)
            for p in part:
                print(f"  {pls.index(p) + 1:>2}. {p['title']}", file=sys.stderr)
            return 1
        pl = part[0]
    return play_playlist_obj(kind, acct, pl, shuffle, autoplay)


def cmd_library_fallback(name, shuffle, autoplay, pls, kind, acct) -> int:
    pl = find_playlist(pls, name)     # an id or URL that is not one of his own: exits with one line if it is not valid
    return play_playlist_obj(kind, acct, pl, shuffle, autoplay)


def play_playlist_obj(kind, acct, pl: dict, shuffle: bool, autoplay: bool) -> int:
    items = acct.tracks(pl["playlistId"]) if kind == "data" else track_items(browser_call(acct.get_playlist, pl["playlistId"], limit=None).get("tracks", []))
    print(f"Playlist: {pl['title']}")
    play_items(items, shuffle, pl["playlistId"], autoplay)
    return 0


def cmd_reload() -> int:
    """ytm reload: stop the background player and start it again on the installed code (after an update), keeping the queue,
    the current track, the position and the paused state."""
    if not daemon_alive():
        print("the player is not running; the next ytm command starts it on the installed code")
        return 0
    saved = None
    try:
        if not ipc(["get_property", "idle-active"]):
            rows = [r for r in queue_rows() if r.get("id")]
            idx = ipc(["get_property", "playlist-pos"])
            if rows and idx is not None and idx >= 0:
                pos = ipc(["get_property", "time-pos"]) or 0.0
                paused = bool(ipc(["get_property", "pause"]))
                saved = {"queue": [{"id": r["id"], "title": r.get("title") or ""} for r in rows], "index": int(idx), "pos": float(pos), "paused": paused}
    except (OSError, RuntimeError):
        saved = None
    if saved:
        save_json(RUN / "reload.json", saved)
    ipc(["quit"])
    for _ in range(100):
        if not daemon_alive():
            break
        time.sleep(0.1)
    else:
        raise YtmError("the old player did not stop (ytm stop, then start again)")
    ensure_daemon()
    if not saved:
        print("reloaded: the player runs the installed code (nothing was playing)")
        return 0
    start_session(saved["queue"], saved["index"], saved["pos"], paused=saved["paused"])
    if saved["paused"]:
        mark_pause("ytm reload")
        ipc(["set_property", "pause", True])
    (RUN / "reload.json").unlink(missing_ok=True)
    print(f"reloaded: {len(saved['queue'])} track(s), track {saved['index'] + 1} at {mmss(saved['pos'])}, " + ("paused" if saved["paused"] else "playing"))
    return 0


def dispatch(argv: list[str]) -> int:
    if argv and argv[0] in ALIASES:
        argv = [ALIASES[argv[0]]] + argv[1:]
    if WIN:
        for st in (sys.stdout, sys.stderr):
            try:
                st.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(HELP)
        if not argv:
            resume_hint()
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "p":      # short for toggle-or-play
        if local_loaded():
            mark_pause("ytm toggle")
            ipc(["cycle", "pause"])
            time.sleep(0.15)
            print(status_text())
            return 0
        return play_bare()
    if cmd == "stop" and not daemon_alive():
        return 0
    if cmd == "reload":
        return cmd_reload()
    if cmd == "restart" and not daemon_alive():
        print("nothing is playing")
        return 0
    if cmd == "_jamtunnel":
        return ytm_tunnel.main(rest[0] if rest else str(TUNNEL_STATUS))
    if cmd == "_daemon":
        run_daemon()
        return 0
    if cmd == "login":
        return account_cmd(lambda a: cmd_login(a[1:]), argv)
    if cmd == "playlist":
        return account_cmd(lambda a: cmd_playlist_pick(cmd, a[1:]), argv)
    if cmd in ("lib", "library", "playlists", "play-playlist", "liked"):
        return account_cmd(cmd_library, argv)
    if cmd == "search":
        o, rest = out_opts(rest)
        rest, n = parse_n(rest, 8)
        if not rest:
            raise SystemExit("usage: ytm search <query> [-n N] [--ids | --json | --jsonl | --format '{title} - {artist}']")
        q = " ".join(rest)
        hits = search(q, n)
        remember_search(q, hits)
        emit_rows(hits, o, ("id", "title", "artist", "duration"), lambda h, i: fmt(h, i) + f"   ({h['id']})")
        return 0 if hits else 1
    if cmd in ("play", "queue"):
        return cmd_play_queue(cmd, rest)
    if cmd in ("resume-all", "resumeall") or (cmd in ("resume", "unpause") and "--all" in rest):
        return pause_all(True)
    if cmd in ("pause-all", "pauseall") or (cmd == "pause" and "--all" in rest):
        return pause_all()
    if cmd == "devices":
        return sync_cmd(cmd_devices, argv)
    if cmd == "take" or (cmd in ("resume", "unpause") and "--from" in rest):
        if cmd != "take":
            i = rest.index("--from")
            rest = rest[i + 1:i + 2]
            if not rest:
                raise SystemExit("usage: ytm resume --from <device>")
            argv = ["take"] + rest
        return sync_cmd(cmd_take, argv)
    if cmd == "send":
        return sync_cmd(cmd_send, argv)
    if cmd == "yield":
        return sync_cmd(cmd_yield, argv)
    if cmd == "autoplay":
        return sync_cmd(lambda r: cmd_toggle_config(r, "autoplay", "keep playing related tracks when the queue runs out"), argv)
    if cmd == "jam":
        return sync_cmd(cmd_jam, argv)
    if cmd == "view":
        return cmd_view(rest)
    if cmd in ("config", "ai", "sync"):
        return {"config": cmd_config, "ai": cmd_ai, "sync": cmd_sync}[cmd](rest)
    if cmd == "doctor":
        return cmd_doctor(rest)
    if cmd == "update-cloudflared":
        return cmd_update_cloudflared(rest)
    if cmd in ("clip", "paste"):
        return cmd_clip(rest)
    if cmd in ("ask", "mix", "history", "recap", "scrobble"):
        return {"ask": cmd_ask, "mix": cmd_mix, "history": cmd_history, "recap": cmd_recap, "scrobble": cmd_scrobble}[cmd](rest)
    if cmd in ("resume", "unpause") and not local_loaded():
        resume_hint()
    if cmd == "status":
        if not daemon_alive() and "--local" not in rest and not any(a in rest for a in ("-q", "--quiet", "--json", "--format")):
            lines = also_playing()
            if lines:
                print(status_text())
                print("\n".join(lines))
                return 1
        if not daemon_alive() and not any(a in rest for a in ("-q", "--quiet", "--json", "--format")):
            raise SystemExit("ytm: nothing is playing (start with: ytm play <query>)")
        return cmd_status(rest)
    if cmd == "list" and not daemon_alive():
        raise SystemExit("ytm: nothing is playing (start with: ytm play <query>)")
    if cmd in ("list",):
        return cmd_queue_list(rest)
    if cmd not in KNOWN:
        near = suggest_command(cmd)
        raise SystemExit(f"ytm: unknown command {cmd!r}" + (f" (did you mean: {', '.join(near)}?)" if near else " (try: ytm help)"))
    need_daemon()
    if cmd == "pause":
        if ipc(["get_property", "pause"]) and not ipc(["get_property", "idle-active"]):
            print("already paused: " + status_text())
            return 0
        mark_pause("ytm pause")
        ipc(["set_property", "pause", True])
    elif cmd in ("resume", "unpause"):
        ipc(["set_property", "pause", False])
    elif cmd in ("toggle", "playpause"):
        mark_pause("ytm toggle")
        ipc(["cycle", "pause"])
    elif cmd == "next":
        go_next()
    elif cmd == "prev":
        go_previous()
    elif cmd == "stop":
        ipc(["quit"])
        print("stopped")
        return 0
    elif cmd in ("seek", "ff", "rw"):
        if cmd == "seek":
            if not rest:
                raise SystemExit(SEEK_USAGE)
            return do_seek(rest[0])
        step = rest[0] if rest else "10"
        try:
            kind, v = parse_seek(step.lstrip("+-"))
        except ValueError:
            raise SystemExit(f"usage: ytm {cmd} [seconds]   (default 10; e.g. 30, 1m)") from None
        if kind != "rel":
            raise SystemExit(f"usage: ytm {cmd} [seconds]   (default 10; e.g. 30, 1m)")
        return do_seek(("+" if cmd == "ff" else "-") + str(int(v)) + "s")
    elif cmd == "restart":
        if not daemon_alive() or ipc(["get_property", "playlist-pos"]) in (None, -1) or ipc(["get_property", "idle-active"]):
            print("nothing is playing")
            return 0
        ipc(["seek", 0, "absolute"])
    elif cmd == "shuffle" or cmd == "unshuffle":
        mode = "off" if cmd == "unshuffle" or rest[:1] == ["off"] else ("on" if rest[:1] == ["on"] else "shuffle")
        if rest and rest[0] not in ("on", "off"):
            raise SystemExit("usage: ytm shuffle [on|off]   (ytm unshuffle restores the original order)")
        print(do_shuffle(mode))
        return 0
    elif cmd in ("move", "next-up"):
        return cmd_move(cmd, rest)
    elif cmd == "vol":
        if not rest:
            raise SystemExit("usage: ytm vol <0-150 | +N | -N>")
        v = rest[0]
        try:
            num = float(v)
        except ValueError:
            raise SystemExit(f"usage: ytm vol <0-150 | +N | -N>   (not a number: {v!r})") from None
        if v[0] in "+-":
            ipc(["add", "volume", num])
        else:
            if not 0 <= num <= 150:
                raise SystemExit("usage: ytm vol <0-150 | +N | -N>   (0 to 150)")
            ipc(["set_property", "volume", num])
    elif cmd in ("jump", "remove", "clear"):
        count = int(ipc(["get_property", "playlist-count"]) or 0)
        if cmd == "clear":
            opt = rest[:1]
            if opt in (["--after"], ["--before"]):
                if len(rest) < 2:
                    raise SystemExit(f"usage: ytm clear {opt[0]} <position>   (see: ytm queue)")
                h = queue_index(rest[1], count)
                removed = apply_clear(opt[0][2:], h)
                print(f"removed {removed} tracks {opt[0][2:]} #{h + 1}")
                return 0
            if rest:
                raise SystemExit("usage: ytm clear [--after N | --before N]")
            ipc(["playlist-clear"])      # keeps the track that is playing
            print(f"cleared {max(0, count - 1)} tracks from the queue")
            cur = status_fields()
            if cur["title"] and session_autoplay():
                print(f'autoplay will continue with radio from "{cur["title"]}"' + (f" - {cur['artist']}" if cur["artist"] else ""))
            return 0
        if not rest:
            raise SystemExit(f"usage: ytm {cmd} <position>   (see: ytm queue)")
        i = queue_index(rest[0], count)
        if cmd == "jump":
            ipc(["playlist-play-index", i])
            ipc(["set_property", "pause", False])
        else:
            ipc(["playlist-remove", i])
    else:
        raise SystemExit(f"ytm: unknown command {cmd!r} (try: ytm help)")
    time.sleep(0.15)
    print(status_text())
    return 0


def main(argv: list[str]) -> int:
    """Run one command. Whatever goes wrong ends as one line on stderr and a non-zero exit, never a traceback."""
    try:
        return int(dispatch(argv) or 0)
    except SystemExit:
        raise
    except KeyboardInterrupt:
        print("ytm: cancelled", file=sys.stderr)
        return 130
    except BrokenPipeError:       # `ytm search x | head -1`
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):
            pass
        return 0
    except YtmError as exc:
        print(f"ytm: {exc}", file=sys.stderr)
        return 1
    except (ConnectionError, FileNotFoundError) as exc:
        if os.environ.get("YTM_DEBUG"):
            raise
        what = "the player is not running" if isinstance(exc, (ConnectionError, FileNotFoundError)) and "mpv" in str(exc) + str(getattr(exc, "filename", "")) else \
            f"{exc.__class__.__name__}: {(str(exc).splitlines() or [''])[0][:120]}"
        print(f"ytm: {what}; run with YTM_DEBUG=1 for details", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        if os.environ.get("YTM_DEBUG"):
            raise
        print(f"ytm: {exc.__class__.__name__}: {(str(exc).splitlines() or [''])[0][:140]}; run with YTM_DEBUG=1 for details", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
