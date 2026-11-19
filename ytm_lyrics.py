#!/usr/bin/env python3
"""Lyrics for the ytm view's now-playing pane.

Source order: YouTube Music (ytmusicapi get_watch_playlist -> get_lyrics with timestamps), then LRCLIB (synced LRC). Nothing
personal is sent: the video id, or the title, artist and length the player already shows, with a generic User-Agent. Results are
cached per video id as small JSON files; fetching happens in a background thread, never in the draw loop. The fetchers are passed
in, so tests never touch the network.

A result is {"kind": "synced" | "plain" | "none", "lines": [[seconds, text], ...], "text": str, "source": str}.
"""
from __future__ import annotations

import bisect
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

USER_AGENT = "ytm-player"
LRCLIB_URL = "https://lrclib.net/api/get"
VID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_TS = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")
NONE_TTL = 6 * 3600.0          # "no lyrics found" is asked again after a few hours; real lyrics are kept
MAX_CHARS = 40000


def parse_lrc(text: str) -> list[list]:
    """Synced LRC text as sorted [[seconds, line], ...]. A line may carry several time tags; metadata tags ([ar:...]) are dropped."""
    out = []
    for raw in (text or "").splitlines():
        tags = _TS.findall(raw)
        if not tags:
            continue
        body = _TS.sub("", raw).strip()
        for mm, ss in tags:
            out.append([int(mm) * 60 + float(ss.replace(":", ".")), body])
    out.sort(key=lambda x: x[0])
    return out


def plain_to_lines(text: str) -> str:
    return "\n".join(x.rstrip() for x in (text or "").replace("\r", "").split("\n"))[:MAX_CHARS].strip("\n")


def result(kind: str = "none", lines=None, text: str = "", source: str = "") -> dict:
    return {"kind": kind, "lines": lines or [], "text": text, "source": source}


def from_ytmusic(vid: str, yt) -> dict | None:
    """Lyrics through ytmusicapi (yt: a YTMusic client). None when the song has none."""
    wp = yt.get_watch_playlist(vid)
    browse = (wp or {}).get("lyrics")
    if not browse:
        return None
    data = yt.get_lyrics(browse, timestamps=True) or {}
    body = data.get("lyrics")
    if isinstance(body, list) and body:
        lines = []
        for ln in body:
            text = getattr(ln, "text", None) if not isinstance(ln, dict) else ln.get("text")
            start = getattr(ln, "start_time", None) if not isinstance(ln, dict) else ln.get("start_time")
            if text is None or start is None:
                continue
            lines.append([float(start) / 1000.0, str(text)])
        if lines:
            lines.sort(key=lambda x: x[0])
            return result("synced", lines, source="YouTube Music")
        return None
    if isinstance(body, str) and body.strip():
        return result("plain", text=plain_to_lines(body), source="YouTube Music")
    return None


def http_get_json(url: str, timeout: float = 8.0):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(2_000_000).decode("utf-8", "replace"))


def from_lrclib(title: str, artist: str, duration: float, get=http_get_json) -> dict | None:
    if not title:
        return None
    q = {"track_name": title, "artist_name": artist}
    if duration and duration > 0:
        q["duration"] = str(int(round(duration)))
    try:
        d = get(LRCLIB_URL + "?" + urllib.parse.urlencode(q))
    except (OSError, ValueError):          # 404 (not found) arrives as an HTTPError, an OSError
        return None
    if not isinstance(d, dict):
        return None
    synced = parse_lrc(str(d.get("syncedLyrics") or ""))
    if synced:
        return result("synced", synced, source="LRCLIB")
    plain = plain_to_lines(str(d.get("plainLyrics") or ""))
    return result("plain", text=plain, source="LRCLIB") if plain else None


def fetch(vid: str, title: str, artist: str, duration: float, yt_factory=None, lrclib_get=http_get_json) -> dict:
    """YouTube Music first, then LRCLIB. Never raises: any failure of one source falls through to the next."""
    if VID_RE.match(vid or "") and yt_factory:
        try:
            r = from_ytmusic(vid, yt_factory())
            if r:
                return r
        except Exception:  # noqa: BLE001 - ytmusicapi raises many kinds; this source just has nothing
            pass
    try:
        r = from_lrclib(title, artist, duration, lrclib_get)
        if r:
            return r
    except Exception:  # noqa: BLE001
        pass
    return result("none")


class Cache:
    """Lyrics per video id: a dict in memory, a JSON file per id under `dir`, and one background thread per fetch."""

    def __init__(self, dir: Path, fetcher=fetch) -> None:
        self.dir = Path(dir)
        self.fetcher = fetcher
        self.mem: dict[str, dict] = {}
        self.busy: set[str] = set()
        self.lock = threading.Lock()

    def _path(self, vid: str) -> Path:
        return self.dir / f"{vid}.json"

    def _load(self, vid: str) -> dict | None:
        try:
            d = json.loads(self._path(vid).read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(d, dict) or d.get("kind") not in ("synced", "plain", "none"):
            return None
        if d["kind"] == "none" and time.time() - float(d.get("at") or 0) > NONE_TTL:
            return None
        return d

    def get(self, vid: str, title: str, artist: str, duration: float) -> dict | None:
        """The lyrics when known (None while they are being fetched); starts the fetch in a thread the first time. Never blocks."""
        if not VID_RE.match(vid or ""):
            return result("none")
        with self.lock:
            if vid in self.mem:
                return self.mem[vid]
            if vid in self.busy:
                return None
            d = self._load(vid)
            if d:
                self.mem[vid] = d
                return d
            self.busy.add(vid)
        threading.Thread(target=self._work, args=(vid, title, artist, duration), daemon=True, name="lyrics").start()
        return None

    def _work(self, vid: str, title: str, artist: str, duration: float) -> None:
        try:
            r = self.fetcher(vid, title, artist, duration)
        except Exception:  # noqa: BLE001
            r = result("none")
        r = dict(r, at=time.time())
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._path(vid).write_text(json.dumps(r))
        except OSError:
            pass
        with self.lock:
            self.mem[vid] = r
            self.busy.discard(vid)
            if len(self.mem) > 200:
                self.mem.pop(next(iter(self.mem)))


def current_index(lines: list[list], pos: float) -> int:
    """Index of the line being sung at `pos` seconds (-1 before the first line)."""
    return bisect.bisect_right([x[0] for x in lines], pos + 0.15) - 1


def window(res: dict, pos: float, dur: float, height: int) -> list[tuple[str, bool]]:
    """`height` lines of lyrics as (text, is_current): synced lyrics centre the current line; plain lyrics scroll in proportion to
    the position in the song."""
    if height <= 0:
        return []
    if res["kind"] == "synced" and res["lines"]:
        lines = res["lines"]
        i = current_index(lines, pos)
        before = (height - 1) // 2
        start = max(0, min(max(0, len(lines) - height), i - before)) if i >= 0 else 0
        rows = []
        for j in range(start, min(len(lines), start + height)):
            rows.append((lines[j][1] or "~", j == i))
        return rows
    if res["kind"] == "plain" and res["text"]:
        ls = res["text"].split("\n")
        frac = min(1.0, max(0.0, pos / dur)) if dur else 0.0
        start = int(max(0, len(ls) - height) * frac)
        return [(x, False) for x in ls[start:start + height]]
    return []
