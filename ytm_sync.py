#!/usr/bin/env python3
"""ytm-sync: the tiny shared service behind `ytm devices / take / send` and the phone page.

Stdlib only. Keeps the last session of every device (so "what was playing" survives), a small
per-device command queue (long-polled by each ytm daemon, so no ssh between machines), and one
plain mobile page at /m. Bind it to the tailnet address only; every route needs the token.

    python3 ytm_sync.py --bind <tailnet address> --port 8996 --config ~/.config/ytm/sync.json

API (Authorization: Bearer <token>)
    GET  /v1/sessions            {"now": t, "devices": {name: session}}
    PUT  /v1/session/<device>    a daemon publishes its session
    POST /v1/cmd/<device>        queue a command {"action": "pause" | "play", ...}
    GET  /v1/cmd/<device>?wait=N long-poll: returns and clears queued commands
    DELETE /v1/device/<name>     forget a device (its last session, external sessions, queued commands)
    PUT  /v1/external/<device>   the per-machine publisher (ytm_external.py) reports non-ytm media sessions
                                 (browser tabs, apps); GET /v1/sessions then also returns {"external": {...}}
    GET  /m?t=<token>            phone page (forms, no JS needed to use it)
    /v1/jam/...                  Jam hub (ytm_jam.py): poll, status, list, and POST start, join, accept, decline,
                                 kick, lock, publish, queue, add, skip, leave, end
External sessions live in memory only and expire 45 s after the publisher last reported. Commands for a
machine's publisher use the queue name "<device>.ext" (actions: pause, open, play_ext for ytm daemons).
"""
from __future__ import annotations

import argparse
import hmac
import html
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import ytm_jam

LOCK = threading.Condition()
HUB = ytm_jam.Hub()               # Jam state; has its own lock, so a long-poll never holds LOCK
DEVICES: dict[str, dict] = {}     # name -> session
EXTERNAL: dict[str, dict] = {}    # device -> {"seen": t, "sessions": [non-ytm media sessions]}, memory only
CMDS: dict[str, list] = {}        # name -> [command]
DATA = Path(os.environ.get("YTM_SYNC_DATA", Path.home() / ".local/share/ytm/sync-data.json"))
TOKEN = ""
UP_SECS = 45          # a daemon that has not checked in for this long counts as not running
CMD_TTL = 90          # a queued command older than this is dropped (nobody wants a stale "play")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PLAYER_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
PL_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")


def save() -> None:
    try:
        tmp = DATA.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(DEVICES, f)
        tmp.replace(DATA)
    except OSError:
        pass


def load() -> None:
    try:
        d = json.loads(DATA.read_text())
        if isinstance(d, dict):
            DEVICES.update({k: v for k, v in d.items() if isinstance(v, dict)})
    except (OSError, ValueError):
        pass


def clean_queue(q) -> list[dict]:
    out = []
    for it in (q or [])[:2000]:
        if isinstance(it, dict) and ID_RE.match(str(it.get("id") or "")):
            out.append({"id": it["id"], "title": str(it.get("title") or "")[:200]})
    return out


def put_session(name: str, s: dict) -> None:
    now = time.time()
    old = DEVICES.get(name, {})
    queue = clean_queue(s.get("queue"))
    new = {"device": name, "daemon": bool(s.get("daemon")), "seen": now}
    if queue:
        state = s.get("state") if s.get("state") in ("playing", "paused", "stopped") else "stopped"
        new.update(state=state, queue=queue, index=max(0, min(int(s.get("index") or 0), len(queue) - 1)),
                   position=float(s.get("position") or 0), duration=float(s.get("duration") or 0),
                   shuffle=bool(s.get("shuffle")), autoplay=s.get("autoplay", True) is not False, list=str(s.get("list") or "")[:64], title=str(s.get("title") or "")[:200],
                   updated=now, taken_by=str(s.get("taken_by") or "")[:40], fail=str(s.get("fail") or "")[:200])
    elif old.get("queue"):
        # idle daemon (queue finished or just started): keep what was playing, only say it is stopped
        new.update({k: old[k] for k in ("queue", "index", "position", "duration", "shuffle", "autoplay", "list", "title") if k in old})
        new["state"] = "stopped"
        new["updated"] = now
        new["fail"] = str(s.get("fail") or "")[:200]
    else:
        new.update(state="stopped", queue=[], index=0, position=0, duration=0, shuffle=False, list="", title="", updated=now)
    new["played_at"] = now if new["state"] == "playing" else old.get("played_at", 0)
    DEVICES[name] = new


def num(v, hi: float = 86400.0 * 10) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if 0 <= f <= hi else None


def put_external(device: str, body: dict) -> None:
    """Replace this device's external sessions with what the publisher just saw."""
    now = time.time()
    old = {s["key"]: s for s in EXTERNAL.get(device, {}).get("sessions", [])}
    out = []
    for raw in (body.get("sessions") or [])[:12]:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or raw.get("id") or "")[:80]
        title = str(raw.get("title") or "")[:200]
        if not key or not title:
            continue
        state = raw.get("state") if raw.get("state") in ("playing", "paused", "stopped") else "stopped"
        vid, pl = str(raw.get("vid") or ""), str(raw.get("list") or "")
        s = {"device": device, "key": key, "kind": "browser" if raw.get("kind") == "browser" else "app",
             "app": str(raw.get("app") or "")[:40], "title": title, "artist": str(raw.get("artist") or "")[:200],
             "state": state, "position": num(raw.get("position")), "duration": num(raw.get("duration")),
             "vid": vid if ID_RE.match(vid) else "", "list": pl if PL_RE.match(pl) else "",
             "url": str(raw.get("url") or "")[:300], "updated": now}
        via, player = str(raw.get("via") or ""), str(raw.get("player") or "")
        if raw.get("remote") == "phone" and via in ("kdeconnect", "bluetooth") and PLAYER_RE.match(player):
            s.update(remote="phone", via=via, player=player)   # a phone seen through this machine's MPRIS proxy
        s["played_at"] = now if state == "playing" else old.get(key, {}).get("played_at", 0)
        out.append(s)
    EXTERNAL[device] = {"seen": now, "sessions": out}
    for d in [d for d, e in EXTERNAL.items() if now - e["seen"] > 3600]:   # publishers that left an hour ago
        del EXTERNAL[d]


def external_list(now: float) -> list[dict]:
    """Fresh external sessions, newest activity first."""
    out = []
    for dev, e in EXTERNAL.items():
        if now - e["seen"] < UP_SECS:
            for s in e["sessions"]:
                s = dict(s, host=dev)
                if s.get("remote") == "phone":      # logical device "phone", reached through the host's publisher
                    s["device"] = "phone"
                    s["label"] = f"phone (via {dev} {s['via']})"
                    s["pausable"] = True
                else:
                    s["label"] = ext_label(s)
                    s["pausable"] = dev != "phone"   # the notification-forwarding phone cannot be paused from here
                out.append(s)
    return sorted(out, key=lambda s: -(s.get("played_at") or 0))


def ext_label(s: dict) -> str:
    return f"{s['device']} ({'browser' if s['kind'] == 'browser' else 'app'}: {s['app'] or '?'})"


def pause_cmd(x: dict) -> tuple[str, dict]:
    """(command queue, command) that pauses one external session: just that player for a proxied phone,
    else everything through the host's flowlink."""
    if x.get("remote") == "phone":
        return x["host"] + ".ext", {"action": "pause_player", "player": x["player"]}
    return x["device"] + ".ext", {"action": "pause"}


def ext_pos(s: dict, now: float) -> float:
    pos = s.get("position") or 0
    if s.get("state") == "playing":
        pos += max(0, now - s.get("updated", now))
    return pos


def snapshot() -> dict:
    now = time.time()
    devs = {}
    for n, s in DEVICES.items():
        d = dict(s)
        d["daemon_up"] = bool(s.get("daemon")) and now - s.get("seen", 0) < UP_SECS
        if s.get("state") == "playing" and not d["daemon_up"]:
            d["state"] = "stopped"
        devs[n] = d
    return {"now": now, "devices": devs, "external": external_list(now),
            "ext_devices": [d for d, e in EXTERNAL.items() if now - e["seen"] < UP_SECS]}


def push_cmd(name: str, cmd: dict) -> None:
    cmd = dict(cmd, ts=time.time())
    CMDS.setdefault(name, []).append(cmd)
    LOCK.notify_all()


def take_cmds(name: str, wait: float) -> list:
    end = time.time() + wait
    while True:
        now = time.time()
        q = [c for c in CMDS.get(name, []) if now - c.get("ts", 0) < CMD_TTL]
        CMDS[name] = []
        if q:
            return q
        left = end - now
        if left <= 0:
            return []
        LOCK.wait(min(left, 5))


def clean_ext_cmd(c: dict) -> dict:
    """play_ext (a daemon resolves title/artist or a video id and plays it) and open (a publisher opens
    music.youtube.com in the default browser). Only fixed fields, never a free URL."""
    vid, pl = str(c.get("vid") or ""), str(c.get("list") or "")
    out = {"action": c["action"], "vid": vid if ID_RE.match(vid) else "", "list": pl if PL_RE.match(pl) else "",
           "title": str(c.get("title") or "")[:200], "artist": str(c.get("artist") or "")[:200],
           "position": num(c.get("position")) or 0.0, "duration": num(c.get("duration")) or 0.0,
           "from": str(c.get("from") or "")[:60]}
    if c["action"] == "pause_player":
        p = str(c.get("player") or "")
        return {"action": "pause_player", "player": p} if PLAYER_RE.match(p) else {}
    if c["action"] == "open":
        return out if out["vid"] else {}
    return out if out["vid"] or out["title"] else {}


CTL_OPS = ("pause", "resume", "toggle", "next", "prev", "seek", "vol", "jump", "remove", "move", "clear", "clear_after", "clear_before", "watch", "shuffle", "add", "playnext", "playnow")


def clean_ctl(c: dict) -> dict:
    """A remote-control command for a ytm daemon (from `ytm view <device>`): a fixed list of ops with numeric or video id arguments."""
    op = str(c.get("op") or "")
    if op not in CTL_OPS:
        return {}
    out = {"action": "ctl", "op": op, "by": str(c.get("by") or "")[:60], "n": 0, "to": 0, "value": 0.0, "vid": "", "title": "", "artist": ""}
    for k in ("n", "to"):
        try:
            out[k] = int(c.get(k) or 0)
        except (TypeError, ValueError):
            return {}
    try:
        out["value"] = max(-1000.0, min(1000.0, float(c.get("value") or 0)))
    except (TypeError, ValueError):
        return {}
    if op in ("add", "playnext", "playnow"):
        vid = str(c.get("vid") or "")
        if not ID_RE.match(vid):
            return {}
        out.update(vid=vid, title=str(c.get("title") or "")[:200], artist=str(c.get("artist") or "")[:200])
    return out


LEVELS: dict[str, dict] = {}     # device -> {"v": [0..1 floats], "t": time}; only written while someone watches


def fmt_time(sec: float) -> str:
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


def live_pos(d: dict, now: float) -> float:
    pos = d.get("position") or 0
    if d.get("state") == "playing" and d.get("daemon_up"):
        pos += max(0, now - d.get("updated", now))
    return pos


def session_cmd(src: dict, now: float, offset: float = 2.0) -> dict:
    return {"action": "play", "queue": src["queue"], "index": src.get("index", 0),
            "position": max(0.0, live_pos(src, now) - offset), "list": src.get("list", ""),
            "shuffle": bool(src.get("shuffle")), "autoplay": src.get("autoplay", True) is not False, "from": src.get("device", "")}


def parse_link(text: str) -> tuple[str, str, str]:
    """A YouTube or YouTube Music link, or a bare video id -> (video id, seconds as text, playlist id)."""
    text = text.strip()
    vid = sec = pl = ""
    if ID_RE.match(text):
        return text, "", ""
    u = urlparse(text if "://" in text else "https://" + text)
    q = parse_qs(u.query)
    if u.netloc.endswith("youtu.be"):
        vid = u.path.strip("/")[:11]
    else:
        vid = (q.get("v") or [""])[0]
        if not vid and u.path.startswith(("/shorts/", "/embed/", "/live/")):
            vid = u.path.split("/")[2][:11]
    sec = ((q.get("t") or q.get("start") or [""])[0]).rstrip("s")
    pl = (q.get("list") or [""])[0]
    return (vid if ID_RE.match(vid) else ""), sec, pl


def parse_time(text: str) -> float:
    text = (text or "").strip().rstrip("s")
    if not text:
        return 0.0
    try:
        parts = [float(p) for p in text.split(":")]
    except ValueError:
        return 0.0
    sec = 0.0
    for p in parts[-3:]:
        sec = sec * 60 + p
    return max(0.0, sec)


# ---------------------------------------------------------------- phone page

CSS = """
body{margin:0;padding:14px;background:#0f1115;color:#e8e8ea;font:18px/1.35 system-ui,sans-serif}
h1{font-size:22px;margin:4px 0 12px}h2{font-size:19px;margin:0 0 4px}
.card{background:#1b1e26;border-radius:14px;padding:14px;margin:0 0 14px}
.sub{color:#9aa0ab;font-size:15px;margin:0 0 10px}
.btn,button{display:block;box-sizing:border-box;width:100%;min-height:56px;margin:8px 0 0;padding:14px;border:0;border-radius:12px;
background:#2f6df6;color:#fff;font:600 18px system-ui,sans-serif;text-align:center;text-decoration:none}
.btn.alt,button.alt{background:#2a2f3b}
input,select{box-sizing:border-box;width:100%;min-height:52px;margin:8px 0 0;padding:12px;border-radius:12px;border:1px solid #3a4150;
background:#12151b;color:#e8e8ea;font:18px system-ui,sans-serif}
.btn.big,button.big{background:#d6402f;min-height:72px}
.bar{height:6px;border-radius:3px;background:#2a2f3b;margin:2px 0 6px}.fill{display:block;height:6px;border-radius:3px;background:#2f6df6;width:0}
.note{color:#9aa0ab;font-size:14px}.ok{color:#7ddc8a}.bad{color:#ff8b8b}
"""

JS = """
(function () {
  var cards = document.getElementById('cards'), live = document.getElementById('live');
  var skew = 0, last = 0, items = {}, busy = false;
  function mmss(s) { s = Math.max(0, Math.floor(s)); return Math.floor(s / 60) + ':' + ('0' + (s % 60)).slice(-2); }
  function ago(s) { s = Math.max(0, Math.floor(s)); return s < 5 ? 'updated just now' : s < 90 ? 'updated ' + s + ' s ago' : 'updated ' + Math.floor(s / 60) + ' min ago'; }
  function nowS() { return Date.now() / 1000 + skew; }
  function paint() {
    var cs = cards.querySelectorAll('.card[data-k]');
    for (var i = 0; i < cs.length; i++) {
      var it = items[cs[i].getAttribute('data-k')];
      if (!it) { continue; }
      var pos = it.pos + (it.ticking ? Math.max(0, nowS() - it.upd) : 0);
      if (it.dur) { pos = Math.min(pos, it.dur); }
      cs[i].querySelector('.pp').textContent = mmss(pos);
      cs[i].querySelector('.fill').style.width = (it.dur ? Math.min(100, 100 * pos / it.dur) : 0) + '%';
      cs[i].querySelector('.ag').textContent = ago(nowS() - it.upd);
    }
  }
  function apply(j) {
    skew = j.now - Date.now() / 1000;
    items = j.items;
    var cs = cards.querySelectorAll('.card[data-k]');
    for (var i = 0; i < cs.length; i++) {
      var it = items[cs[i].getAttribute('data-k')];
      if (!it) { continue; }
      cs[i].querySelector('.st').textContent = it.head;
      cs[i].querySelector('.ti').textContent = it.title;
      cs[i].querySelector('.qq').textContent = it.q;
      cs[i].querySelector('a.btn').setAttribute('href', it.link);
    }
    paint();
  }
  function poll() {
    if (document.hidden || busy) { return; }
    busy = true;
    fetch('/m/state?t=' + encodeURIComponent(YTM_TOKEN), {cache: 'no-store'}).then(function (r) { return r.json(); }).then(function (j) {
      if (j.layout !== cards.getAttribute('data-layout')) {
        return fetch('/m/cards?t=' + encodeURIComponent(YTM_TOKEN), {cache: 'no-store'}).then(function (r) { return r.text(); }).then(function (h) {
          cards.innerHTML = h; cards.setAttribute('data-layout', j.layout); apply(j);
        });
      }
      apply(j); last = Date.now(); live.textContent = 'live';
    }).catch(function () { live.textContent = 'offline, retrying'; }).then(function () { busy = false; });
  }
  setInterval(poll, 2000);
  setInterval(paint, 250);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) { poll(); } });
  poll();
})();
"""


def watch_link(d: dict, now: float) -> str:
    cur = d["queue"][min(d.get("index", 0), len(d["queue"]) - 1)]
    url = f"https://music.youtube.com/watch?v={cur['id']}&t={int(live_pos(d, now))}s"
    if d.get("list"):
        url += "&list=" + quote(d["list"], safe="")
    return url


def ext_watch_link(x: dict, now: float) -> str:
    """Exact when the page URL gave a video id, else a YouTube Music search for title and artist."""
    if x.get("vid"):
        url = f"https://music.youtube.com/watch?v={x['vid']}&t={int(max(0, ext_pos(x, now) - 2))}s"
        if x.get("list"):
            url += "&list=" + quote(x["list"], safe="")
        return url
    return "https://music.youtube.com/search?q=" + quote(f"{x['title']} {x.get('artist') or ''}".strip(), safe="")


def card_items(snap: dict) -> list[dict]:
    """The session cards, in page order, as plain data: used for the HTML, the layout fingerprint and the live JSON."""
    now, devs = snap["now"], snap["devices"]
    items = []
    for n in sorted((n for n, d in devs.items() if d.get("queue")), key=lambda n: -devs[n].get("updated", 0)):
        d = devs[n]
        cur = d["queue"][min(d.get("index", 0), len(d["queue"]) - 1)]
        items.append({"k": "d:" + n, "kind": "ytm", "name": n, "state": d["state"], "taken_by": d.get("taken_by") or "", "title": cur["title"] or cur["id"], "artist": "",
                      "pos": d.get("position") or 0, "dur": d.get("duration") or 0, "upd": d.get("updated", now),
                      "ticking": d["state"] == "playing" and d["daemon_up"], "q": f"track {d.get('index', 0) + 1} of {len(d['queue'])}" + (" (shuffled)" if d.get("shuffle") else ""),
                      "link": watch_link(d, now), "pause": d["state"] == "playing" and d["daemon_up"],
                      "played_at": d.get("played_at") or d.get("updated", now)})
    for x in snap["external"]:
        if x["state"] == "stopped":
            continue
        items.append({"k": f"x:{x['device']}:{x['key']}", "kind": "ext", "name": x["label"], "state": x["state"], "title": x["title"],
                      "artist": x.get("artist") or "", "pos": x.get("position") or 0, "dur": x.get("duration") or 0,
                      "upd": x.get("updated", now), "ticking": x["state"] == "playing", "q": "" if x.get("vid") else "matched by name",
                      "link": ext_watch_link(x, now), "pause": x["state"] == "playing" and x["pausable"], "x": x})
    return items


def layout_key(snap: dict, items: list[dict]) -> str:
    """Changes whenever the set of cards or their buttons change (then the page swaps the cards in place)."""
    targets = sorted(n for n, d in snap["devices"].items() if d["daemon_up"])
    return "|".join(f"{i['k']}:{i['state']}:{int(i['pause'])}:{i.get('q') == 'matched by name'}" for i in items) + "#" + ",".join(targets)


def cards_html(tok: str, snap: dict, items: list[dict]) -> str:
    now, devs = snap["now"], snap["devices"]
    e = html.escape
    targets = [n for n, d in devs.items() if d["daemon_up"]]
    out = []
    for it in items:
        head = f"{it['name']}: {state_word(it)}"
        art = f" - {e(it['artist'])}" if it["artist"] else ""
        out.append(f"<div class=card data-k='{e(it['k'])}'><h2><span class=st>{e(head)}</span></h2>"
                   f"<p class=sub><span class=ti>{e(it['title'])}{art}</span><br>"
                   f"<span class=pp>{fmt_time(it['pos'])}</span>{' / <span class=dd>' + fmt_time(it['dur']) + '</span>' if it['dur'] else ''}"
                   f" &middot; <span class=qq>{e(it['q'])}</span> <span class=ag></span></p>"
                   f"<div class=bar><i class=fill></i></div>"
                   f"<a class=btn href='{e(it['link'])}'>Play on this phone</a>")
        if it["pause"]:
            if it["kind"] == "ytm":
                hidden = f"<input type=hidden name=dev value='{e(it['name'])}'>"
            else:
                hidden = f"<input type=hidden name=dev value='{e(it['x']['device'])}'><input type=hidden name=key value='{e(it['x']['key'])}'>"
            out.append(f"<form method=post action='/m/pause'><input type=hidden name=t value='{e(tok)}'>{hidden}"
                       f"<button class=alt>Pause {e(it['name'])}</button></form>")
        for tgt in targets:
            if it["kind"] == "ytm":
                if tgt == it["name"]:
                    continue
                hidden = f"<input type=hidden name=src value='{e(it['name'])}'>"
                action = "/m/play"
            else:
                hidden = f"<input type=hidden name=src value='{e(it['x']['device'])}'><input type=hidden name=key value='{e(it['x']['key'])}'>"
                action = "/m/playx"
            out.append(f"<form method=post action='{action}'><input type=hidden name=t value='{e(tok)}'>{hidden}"
                       f"<input type=hidden name=dst value='{e(tgt)}'><button class=alt>Play on {e(tgt)}</button></form>")
        out.append("</div>")
    if not items:
        out.append("<div class=card><p class=sub>No computer has played anything yet.</p></div>")
    return "".join(out)


def state_word(it: dict) -> str:
    if it["state"] == "playing":
        return "playing now"
    if it.get("taken_by") and it["state"] == "paused":
        return "taken by " + it["taken_by"]
    return it["state"]


def state_json(snap: dict) -> dict:
    items = card_items(snap)
    return {"now": snap["now"], "layout": layout_key(snap, items),
            "items": {i["k"]: {"state": i["state"], "head": f"{i['name']}: " + state_word(i),
                               "title": i["title"] + (f" - {i['artist']}" if i["artist"] else ""), "pos": i["pos"], "dur": i["dur"],
                               "upd": i["upd"], "ticking": i["ticking"], "q": i["q"], "link": i["link"]} for i in items}}


def render_page(tok: str, msg: str = "", bad: bool = False) -> str:
    snap = snapshot()
    devs = snap["devices"]
    e = html.escape
    t = quote(tok, safe="")
    items = card_items(snap)
    targets = [n for n, d in devs.items() if d["daemon_up"]]
    out = [f"<!doctype html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
           f"<title>ytm</title><style>{CSS}</style></head><body><h1>ytm: resume on another device</h1>"]
    if msg:
        out.append(f"<p class='{'bad' if bad else 'ok'}'>{e(msg)}</p>")
    out.append(f"<div class=card><form method=post action='/m/pauseall'><input type=hidden name=t value='{e(tok)}'>"
               "<button class=big>I'm listening on this phone now: pause everything else</button></form>"
               "<p class=note>Pauses every ytm player and, through each computer's publisher, browser tabs and apps playing there.</p></div>")
    out.append(f"<div id=cards data-layout='{e(layout_key(snap, items))}'>{cards_html(tok, snap, items)}</div>")
    opts = "".join(f"<option value='{e(n)}'>{e(n)}</option>" for n in targets)
    out.append("<div class=card><h2>Send a link to a computer</h2>"
               "<p class=note>The YouTube Music app on a phone does not tell anyone what it is playing, unless it is Bluetooth or KDE Connect "
               "connected to a computer running the publisher (then it shows up above). Otherwise use Share, copy the link, paste it here, "
               "and pick the computer.</p>")
    if targets:
        out.append(f"<form method=post action='/m/link'><input type=hidden name=t value='{e(tok)}'>"
                   "<input class=link name=link placeholder='YouTube Music link or video id' autocomplete=off autocapitalize=off>"
                   "<input name=time placeholder='start time, optional (1:23 or 83)' inputmode=numeric autocomplete=off>"
                   f"<select name=dst>{opts}</select><button>Play on that computer</button></form>")
    else:
        out.append("<input class=link disabled placeholder='no computer is running ytm right now'>")
    out.append("</div>")
    down = [n for n, d in devs.items() if not d["daemon_up"]]
    if down:
        out.append("<p class=note>Not running ytm now (cannot receive): " + e(", ".join(down)) + ". Start ytm there first.</p>")
    out.append(f"<p class=note id=live>live</p><script>var YTM_TOKEN={json.dumps(tok)};{JS}</script></body></html>")
    return "".join(out)


# ---------------------------------------------------------------- http

class H(BaseHTTPRequestHandler):
    server_version = "ytm-sync"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # no access log: it would hold titles and the page token
        pass

    def send_body(self, code: int, body: bytes, ctype: str = "application/json", extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def js(self, obj, code: int = 200) -> None:
        self.send_body(code, json.dumps(obj).encode())

    def authed(self, tok: str | None = None) -> bool:
        if tok is None:
            h = self.headers.get("Authorization", "")
            tok = h[7:] if h.startswith("Bearer ") else ""
        return bool(TOKEN) and hmac.compare_digest(tok.encode(), TOKEN.encode())

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 2_000_000:
            return {}
        raw = self.rfile.read(n) if n else b""
        try:
            d = json.loads(raw or b"{}")
        except ValueError:
            return {}
        return d if isinstance(d, dict) else {}

    def page(self, tok: str, msg: str = "", bad: bool = False, code: int = 200) -> None:
        self.send_body(code, render_page(tok, msg, bad).encode(), "text/html; charset=utf-8")

    def do_GET(self) -> None:
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/m", "/m/", "/"):
            tok = (q.get("t") or [""])[0]
            if not self.authed(tok):
                self.send_body(401, b"<!doctype html><meta name=viewport content='width=device-width'><body style='background:#0f1115;color:#eee;"
                               b"font:18px system-ui;padding:20px'>ytm: open this page with the link that ends in ?t=... (see the README).",
                               "text/html; charset=utf-8")
                return
            with LOCK:
                self.page(tok)
            return
        if u.path in ("/m/state", "/m/cards"):
            if not self.authed((q.get("t") or [""])[0]):
                return self.js({"error": "unauthorized"}, 401)
            with LOCK:
                snap = snapshot()
                if u.path == "/m/state":
                    return self.js(state_json(snap))
                tok = (q.get("t") or [""])[0]
                return self.send_body(200, cards_html(tok, snap, card_items(snap)).encode(), "text/html; charset=utf-8")
        if not self.authed():
            return self.js({"error": "unauthorized"}, 401)
        if u.path.startswith("/v1/jam/"):
            return self.jam_get(u.path[8:], q)
        if u.path == "/v1/sessions":
            with LOCK:
                return self.js(snapshot())
        if u.path.startswith("/v1/levels/") and NAME_RE.match(u.path[11:]):
            with LOCK:
                lv = LEVELS.get(u.path[11:])
                return self.js({"v": lv["v"], "t": lv["t"], "now": time.time()} if lv and time.time() - lv["t"] < 5 else {"v": [], "now": time.time()})
        if u.path.startswith("/v1/cmd/"):
            name = u.path[8:]
            try:
                wait = min(30.0, float((q.get("wait") or ["0"])[0]))
            except ValueError:
                wait = 0.0
            if not NAME_RE.match(name):
                return self.js({"error": "bad device"}, 400)
            with LOCK:
                return self.js({"cmds": take_cmds(name, wait)})
        self.js({"error": "not found"}, 404)

    def do_PUT(self) -> None:
        if not self.authed():
            return self.js({"error": "unauthorized"}, 401)
        u = urlparse(self.path)
        if u.path.startswith("/v1/external/") and NAME_RE.match(u.path[13:]):
            b = self.body()
            with LOCK:
                put_external(u.path[13:], b)
            return self.js({"ok": True})
        if u.path.startswith("/v1/levels/") and NAME_RE.match(u.path[11:]):
            v = self.body().get("v")
            if isinstance(v, list):
                with LOCK:
                    LEVELS[u.path[11:]] = {"v": [max(0.0, min(1.0, float(x))) for x in v[:24] if isinstance(x, (int, float))], "t": time.time()}
            return self.js({"ok": True})
        if u.path.startswith("/v1/session/") and NAME_RE.match(u.path[12:]):
            s = self.body()
            with LOCK:
                put_session(u.path[12:], s)
                save()
            return self.js({"ok": True})
        self.js({"error": "not found"}, 404)

    def do_DELETE(self) -> None:
        """Forget a device: its last session, its external sessions and any queued commands."""
        if not self.authed():
            return self.js({"error": "unauthorized"}, 401)
        u = urlparse(self.path)
        if u.path.startswith("/v1/device/") and NAME_RE.match(u.path[11:]):
            name = u.path[11:]
            with LOCK:
                found = [DEVICES.pop(name, None) is not None, EXTERNAL.pop(name, None) is not None]
                CMDS.pop(name, None)
                CMDS.pop(name + ".ext", None)
                save()
            return self.js({"ok": True, "forgot": any(found)})
        self.js({"error": "not found"}, 404)

    def do_POST(self) -> None:
        u = urlparse(self.path)
        if u.path in ("/m/play", "/m/link", "/m/playx", "/m/pauseall", "/m/pause"):
            n = int(self.headers.get("Content-Length") or 0)
            f = parse_qs(self.rfile.read(min(n, 20000)).decode("utf-8", "replace"))
            g = lambda k: (f.get(k) or [""])[0]  # noqa: E731
            tok = g("t")
            if not self.authed(tok):
                return self.send_body(401, b"unauthorized", "text/plain")
            with LOCK:
                msg, bad = self.page_action(u.path, g)
                return self.page(tok, msg, bad)
        if not self.authed():
            return self.js({"error": "unauthorized"}, 401)
        if u.path.startswith("/v1/jam/"):
            return self.jam_post(u.path[8:], self.body())
        if u.path.startswith("/v1/cmd/") and NAME_RE.match(u.path[8:]):
            c = self.body()
            if c.get("action") not in ("pause", "play", "play_ext", "open", "pause_player", "ctl"):
                return self.js({"error": "bad action"}, 400)
            if c["action"] == "ctl":
                c = clean_ctl(c)
                if not c:
                    return self.js({"error": "bad command"}, 400)
            if c["action"] in ("play_ext", "open", "pause_player"):
                c = clean_ext_cmd(c)
                if not c:
                    return self.js({"error": "bad command"}, 400)
            if c["action"] == "play":
                c["queue"] = clean_queue(c.get("queue"))
                if not c["queue"]:
                    return self.js({"error": "empty queue"}, 400)
            with LOCK:
                push_cmd(u.path[8:], c)
            return self.js({"ok": True})
        self.js({"error": "not found"}, 404)

    def jam_get(self, op: str, q: dict) -> None:
        dev = (q.get("device") or [""])[0]
        if op != "list" and not NAME_RE.match(dev):
            return self.js({"error": "bad device"}, 400)
        try:
            if op == "poll":
                return self.js(HUB.poll(dev, int((q.get("since") or ["0"])[0]), float((q.get("wait") or ["0"])[0])))
            if op == "status":
                return self.js(HUB.status(dev))
            if op == "list":
                return self.js({"jams": HUB.listing()})
        except ValueError:
            return self.js({"error": "bad number"}, 400)
        self.js({"error": "not found"}, 404)

    def jam_post(self, op: str, b: dict) -> None:
        dev = str(b.get("device") or "")
        if not NAME_RE.match(dev):
            return self.js({"error": "bad device"}, 400)
        member = str(b.get("member") or "")
        try:
            if op in ("accept", "decline", "kick", "approve", "notify") and not NAME_RE.match(member):
                return self.js({"error": "bad member"}, 400)
            if op == "start":
                out = HUB.start(dev, int(b.get("vote", 50)))
            elif op == "join":
                out = HUB.join(dev, str(b.get("code") or ""))
            elif op == "accept":
                out = HUB.accept(dev, member)
            elif op == "decline":
                out = HUB.decline(dev, member)
            elif op == "kick":
                out = HUB.kick(dev, member)
            elif op == "lock":
                out = HUB.lock(dev, bool(b.get("on")))
            elif op == "settings":
                out = HUB.settings(dev, {k: v for k, v in b.items() if k != "device"})
            elif op == "rename":
                out = HUB.rename(dev, str(b.get("name") or ""))
            elif op == "approve":
                out = HUB.approve(dev, member, bool(b.get("on", True)))
            elif op == "publish":
                out = HUB.publish(dev, b)
            elif op == "queue":
                out = HUB.set_queue(dev, b.get("queue") or [], b.get("base", 0), b.get("done"))
            elif op == "add":
                out = HUB.add(dev, str(b.get("vid") or ""), str(b.get("title") or ""))
            elif op == "remove":
                out = HUB.remove(dev, b.get("index"), str(b.get("vid") or ""))
            elif op == "notify":
                out = HUB.notify(dev, member, str(b.get("msg") or ""))
            elif op == "remove_decide":
                out = HUB.remove_decide(dev, str(b.get("rid") or "")[:16], bool(b.get("on", True)))
            elif op == "skip":
                out = HUB.skip(dev)
            elif op == "unskip":
                out = HUB.skip(dev, withdraw=True)
            elif op == "leave":
                out = HUB.leave(dev)
            elif op == "end":
                out = HUB.end(dev)
            else:
                return self.js({"error": "not found"}, 404)
        except ytm_jam.JamError as exc:
            return self.js({"error": str(exc)}, exc.code)
        except (TypeError, ValueError):
            return self.js({"error": "bad request"}, 400)
        self.js(out)

    def page_action(self, path: str, g) -> tuple[str, bool]:
        snap = snapshot()
        devs, now = snap["devices"], snap["now"]
        if path == "/m/pauseall":
            names = [n for n, d in devs.items() if d["daemon_up"]]
            exts = [n for n in snap["ext_devices"] if n != "phone"]
            for n in names:
                push_cmd(n, {"action": "pause", "by": "phone page"})
            for n in exts:
                push_cmd(n + ".ext", {"action": "pause"})
            return ("Pausing: " + ", ".join(names + [n + " (browsers, apps)" for n in exts])) if names or exts else "Nothing to pause.", False
        if path == "/m/pause":
            x = next((s for s in snap["external"] if s["device"] == g("dev") and s["key"] == g("key")), None)
            if x:
                if not x["pausable"]:
                    return "That phone session cannot be paused from here.", True
                push_cmd(*pause_cmd(x))
                return f"Pausing {x['label']}.", False
            if g("dev") not in devs:
                return "Unknown device.", True
            push_cmd(g("dev"), {"action": "pause", "by": "phone page"})
            return f"Pausing {g('dev')}.", False
        dst = g("dst")
        if dst not in devs or not devs[dst]["daemon_up"]:
            return f"{dst or 'that device'} is not running ytm, so it cannot receive. Start ytm there first.", True
        if path == "/m/playx":
            x = next((s for s in snap["external"] if s["device"] == g("src") and s["key"] == g("key")), None)
            if not x:
                return "That session is gone.", True
            cmd = clean_ext_cmd(dict(x, action="play_ext", position=max(0.0, ext_pos(x, now) - 2), **{"from": x["label"]}))
            if not cmd:
                return "That session has no title to look up.", True
            push_cmd(dst, cmd)
            if x["state"] == "playing" and x["pausable"]:
                push_cmd(*pause_cmd(x))
            return f"Sent to {dst}" + ("" if x.get("vid") else " (matched by name)") + ". It starts in a few seconds.", False
        if path == "/m/play":
            src = devs.get(g("src"))
            if not src or not src.get("queue"):
                return "That session is gone.", True
            push_cmd(dst, session_cmd(src, now))
            if src["state"] == "playing" and src["daemon_up"] and src["device"] != dst:
                push_cmd(src["device"], {"action": "pause"})
            return f"Sent to {dst}. It starts in a few seconds.", False
        vid, sec, pl = parse_link(g("link"))
        if not vid:
            return "That does not look like a YouTube Music link or a video id.", True
        pos = parse_time(g("time")) or parse_time(sec)
        cmd = {"action": "play", "queue": [{"id": vid, "title": ""}], "index": 0, "position": pos, "list": pl, "shuffle": False, "from": "phone"}
        push_cmd(dst, cmd)
        return f"Sent to {dst}" + (f" from {fmt_time(pos)}" if pos else "") + ". It starts in a few seconds.", False


def main() -> None:
    global TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", required=True, help="the tailnet address; never 0.0.0.0")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--config", default=str(Path.home() / ".config/ytm/sync.json"))
    a = ap.parse_args()
    if a.bind in ("0.0.0.0", "::", ""):
        raise SystemExit("ytm-sync: refusing to bind to every interface; give the tailnet address")
    TOKEN = str(json.loads(Path(a.config).read_text()).get("token") or "")
    if len(TOKEN) < 24:
        raise SystemExit("ytm-sync: no token in the config file")
    load()
    srv = ThreadingHTTPServer((a.bind, a.port), H)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
