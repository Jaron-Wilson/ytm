#!/usr/bin/env python3
"""ytm Jam: several of your machines listen to the same track at the same position.

The hub lives in ytm-sync (routes /v1/jam/...) and is plain in-memory state: a host starts a jam, other
devices ask to join, the host accepts or declines, the host publishes what is playing, members follow it.
Everything here is stdlib and takes the clock as an argument, so it can be tested with scripted time.

Hub API (ytm_sync.py does the HTTP; every body is JSON with "device" = the caller's device name)
    GET  /v1/jam/poll?device=D&since=R&wait=N   long-poll: answers when the hub revision passes R, or after N s
    GET  /v1/jam/status?device=D                this device's view (no wait)
    GET  /v1/jam/list                           open jams (for `ytm jam join` with no code)
    POST /v1/jam/start    {vote}                host a new jam (returns its code)
    POST /v1/jam/join     {code}                ask to join (the host must accept)
    POST /v1/jam/accept   {member}              host only
    POST /v1/jam/decline  {member}              host only
    POST /v1/jam/kick     {member}              host only
    POST /v1/jam/lock     {on}                  host only: members may not add songs while on
    POST /v1/jam/publish  {vid, title, index, pos, state, duration}   host only, every ~2 s
    POST /v1/jam/queue    {queue, base}         host only: replace the queue; tracks members added past `base` are kept
    POST /v1/jam/add      {vid, title}          any member (not while locked)
    POST /v1/jam/skip                           host: skip now; member: a vote (skips when enough members voted)
    POST /v1/jam/leave                          members leave; the host leaving ends the jam
    POST /v1/jam/end                            host only
"""
from __future__ import annotations

import math
import re
import secrets
import threading
import time

CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"    # no 0, O, 1, I, L
SEEN_TTL = 90.0        # a member that has not polled for this long is gone (members poll every 2 s)
HOST_TTL = 60.0        # the host publishes every 2 s; silent this long, the jam ends
ASK_TTL = 600.0        # a join request nobody answers expires
QUEUE_MAX = 2000
SEEK_OVER = 2.0        # a follower this many seconds off is seeked (smaller gaps are closed by speed nudges, which are silent)
NUDGE_OVER = 0.15      # a follower this far off (up to SEEK_OVER) plays a little faster or slower
NUDGE = 0.05           # the speed change used for that
VID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
STATES = ("playing", "paused", "stopped")
ADD_MODES = ("everyone", "host", "approval")     # who may add songs
INSERT_MODES = ("end", "next")                   # where an added song goes
AI_MODES = ("host", "guest")                     # whose AI answers a guest's request


class JamError(Exception):
    """A refused request; `code` is the HTTP status the service answers with."""

    def __init__(self, msg: str, code: int = 400) -> None:
        super().__init__(msg)
        self.code = code


# ---------------------------------------------------------------- pure rules

def new_code(taken) -> str:
    while True:
        c = "".join(secrets.choice(CODE_CHARS) for _ in range(6))
        if c not in taken:
            return c


def norm_code(text) -> str:
    """What someone typed as a jam code (case and dashes do not matter) -> the code."""
    return "".join(ch for ch in str(text or "").upper() if ch.isalnum())


def votes_needed(members: int, vote_pct: int) -> int:
    """Votes that skip a track: more than vote_pct percent of the members (the host does not count).
    0 means anyone may skip at once. Never more than the members there are."""
    if vote_pct <= 0 or members <= 0:
        return 0
    return min(members, math.floor(members * vote_pct / 100) + 1)


def expected_pos(state: dict, now: float) -> float:
    """Where the host's track is at hub time `now`, from the last published position and the hub time it arrived."""
    pos = float(state.get("pos") or 0.0)
    if state.get("state") == "playing":
        pos += max(0.0, now - float(state.get("t") or now))
    return pos


def drift_action(local: float, target: float) -> tuple[str, float]:
    """What a follower does about its position. Returns (kind, value): ("seek", target seconds), ("speed", playback
    speed) or ("steady", 1.0). Under 0.15 s is left alone; over 1 s is a seek; in between it plays a little
    faster or slower until it is back."""
    err = local - target
    if abs(err) > SEEK_OVER:
        return "seek", target
    if abs(err) > NUDGE_OVER:
        return "speed", (1.0 - NUDGE) if err > 0 else (1.0 + NUDGE)
    return "steady", 1.0


class JamLink:
    """The connection to the hub, as a state machine with a short history (for the status file and the panel).

    ok() after a good answer, fail() after an error. Silence for STALE seconds counts as a failure too (check()).
    fail() returns the wait before the next try (backoff). Pure: the clock is passed in."""

    STALE = 10.0
    BACKOFF = (1.0, 2.0, 4.0, 8.0, 10.0)
    KEEP = 30

    def __init__(self, clock=time.time) -> None:
        self.clock = clock
        self.state = "ok"
        self.last_ok = clock()
        self.down_since = 0.0
        self.fails = 0
        self.events: list[dict] = []

    def _event(self, what: str) -> None:
        self.events = (self.events + [{"t": round(self.clock(), 1), "what": what}])[-self.KEEP:]

    def ok(self) -> str:
        """A good answer. Returns "back" when this ends an outage, else ""."""
        now = self.clock()
        self.last_ok = now
        self.fails = 0
        if self.state == "down":
            self.state = "ok"
            self._event(f"connection back after {int(now - self.down_since)} s")
            return "back"
        return ""

    def fail(self, why: str = "no answer") -> float:
        """An error or a silence. Returns how long to wait before the next try."""
        now = self.clock()
        if self.state == "ok":
            self.state = "down"
            self.down_since = now
            self._event(f"connection dropped: {why}")
        self.fails += 1
        return self.BACKOFF[min(self.fails - 1, len(self.BACKOFF) - 1)]

    def check(self) -> bool:
        """True (and a failure is recorded) when the hub has been silent for STALE seconds."""
        if self.state == "ok" and self.clock() - self.last_ok > self.STALE:
            self.fail("no reply for 10 s")
            return True
        return False

    def snapshot(self) -> dict:
        return {"state": self.state, "since": self.down_since if self.state == "down" else self.last_ok,
                "events": list(self.events)}


def clock_offset(t_sent: float, t_recv: float, hub_now: float) -> float:
    """Seconds to add to this machine's clock to get the hub's (NTP style, from one poll: the hub stamped its
    answer halfway through the round trip)."""
    return hub_now - (t_sent + t_recv) / 2.0


def clean_queue(items, by: str = "") -> list[dict]:
    out = []
    for it in (items or [])[:QUEUE_MAX]:
        if isinstance(it, dict) and VID_RE.match(str(it.get("id") or "")):
            out.append({"id": it["id"], "title": str(it.get("title") or "")[:200], "by": str(it.get("by") or by)[:40]})
    return out


# ---------------------------------------------------------------- the hub

class Hub:
    """All jams of this service. Thread safe. Every change bumps `rev` and wakes the long-polls.

    `clock` is injectable for tests. Waiting in poll() uses the real clock."""

    def __init__(self, clock=time.time) -> None:
        self.clock = clock
        self.cond = threading.Condition()
        self.rev = 0
        self.jams: dict[str, dict] = {}      # code -> jam
        self.where: dict[str, str] = {}      # device -> code of the jam it hosts or is a member of
        self.asking: dict[str, str] = {}     # device -> code it asked to join (pending)
        self.notes: dict[str, str] = {}      # device -> one message for its next poll

    # -- internal helpers (call with the lock held)

    def _bump(self) -> None:
        self.rev += 1
        self.cond.notify_all()

    def _new_jam(self, host: str, vote: int, now: float) -> dict:
        return {"host": host, "vote": vote, "locked": False, "created": now, "host_seen": now, "name": "",
                "members": {}, "pending": {}, "state": {}, "index": 0, "queue": [], "asks": [],
                "settings": {"add": "everyone", "insert": "end", "ai": "host", "search": True},
                "skip": {"seq": 0, "vid": "", "votes": set()}}

    def _end(self, code: str, note: str) -> None:
        jam = self.jams.pop(code, None)
        if not jam:
            return
        for dev in list(jam["members"]) + [jam["host"]]:
            self.where.pop(dev, None)
            if dev != jam["host"]:
                self.notes[dev] = note
        for dev in jam["pending"]:
            if self.asking.get(dev) == code:
                self.asking.pop(dev, None)
                self.notes[dev] = note

    def _leave(self, device: str) -> bool:
        """Take `device` out of whatever jam it is in (as host: the jam ends). True if anything changed."""
        changed = False
        code = self.where.pop(device, None)
        jam = self.jams.get(code) if code else None
        if jam:
            changed = True
            if jam["host"] == device:
                self._end(code, "the host ended the jam")
            else:
                jam["members"].pop(device, None)
        if self.asking.get(device):
            jam = self.jams.get(self.asking.pop(device))
            if jam:
                jam["pending"].pop(device, None)
            changed = True
        return changed

    def _prune(self, now: float) -> bool:
        changed = False
        for code in list(self.jams):
            jam = self.jams[code]
            if now - jam["host_seen"] > HOST_TTL:
                self._end(code, "the host went silent, so the jam ended")
                changed = True
                continue
            for dev in [d for d, m in jam["members"].items() if now - m["seen"] > SEEN_TTL]:
                jam["members"].pop(dev)
                self.where.pop(dev, None)
                changed = True
            for dev in [d for d, t in jam["pending"].items() if now - t > ASK_TTL]:
                jam["pending"].pop(dev)
                self.asking.pop(dev, None)
                changed = True
        return changed

    def _host_jam(self, device: str) -> tuple[str, dict]:
        code = self.where.get(device)
        jam = self.jams.get(code) if code else None
        if not jam or jam["host"] != device:
            raise JamError("you are not hosting a jam", 403)
        return code, jam

    def _view(self, device: str, now: float, pop: bool = True) -> dict:
        out: dict = {"rev": self.rev, "now": now}
        code = self.where.get(device)
        jam = self.jams.get(code) if code else None
        if jam:
            role = "host" if jam["host"] == device else "member"
            out.update(role=role, code=code, host=jam["host"], vote=jam["vote"], locked=jam["locked"], name=jam["name"] or f"{jam['host']}'s jam",
                       members=sorted(jam["members"]), state=dict(jam["state"]), index=jam["index"],
                       queue=[dict(q) for q in jam["queue"]], skip_seq=jam["skip"]["seq"], skip_vid=jam["skip"]["vid"],
                       created=jam["created"], settings=dict(jam["settings"], vote=jam["vote"], locked=jam["locked"]),
                       asks=[dict(a) for a in jam["asks"]])
            sk = jam["skip"]       # the open skip vote for the playing track (0 once it fired or the track changed)
            cur = jam["state"].get("vid") or ""
            out.update(skip_votes=len(sk["votes"]) if cur and sk["vid"] == cur else 0,
                       skip_mine=bool(cur and sk["vid"] == cur and device in sk["votes"]),
                       skip_needed=votes_needed(len(jam["members"]), jam["vote"]))
            if role == "host":
                out["pending"] = sorted(jam["pending"])
        elif self.asking.get(device) in self.jams:
            out.update(role="pending", code=self.asking[device], host=self.jams[self.asking[device]]["host"])
        else:
            out["role"] = "none"
        note = self.notes.pop(device, "") if pop else self.notes.get(device, "")
        if note:
            out["note"] = note
        return out

    def _touch(self, device: str, now: float) -> None:
        code = self.where.get(device)
        jam = self.jams.get(code) if code else None
        if jam:
            if jam["host"] == device:
                jam["host_seen"] = now
            elif device in jam["members"]:
                jam["members"][device]["seen"] = now

    # -- reads

    def poll(self, device: str, since: int, wait: float) -> dict:
        """Block until the revision is past `since` (or `wait` seconds), then answer with this device's view."""
        end = time.time() + max(0.0, min(wait, 25.0))
        with self.cond:
            while True:
                now = self.clock()
                self._touch(device, now)
                if self._prune(now):
                    self._bump()
                if self.rev > since or self.notes.get(device):
                    break
                left = end - time.time()
                if left <= 0:
                    break
                self.cond.wait(min(left, 1.0))
            return self._view(device, self.clock())

    def status(self, device: str) -> dict:
        """This device's view without consuming its note: the daemon's poll delivers kicks and endings."""
        with self.cond:
            now = self.clock()
            if self._prune(now):
                self._bump()
            return self._view(device, now, pop=False)

    def listing(self) -> list[dict]:
        with self.cond:
            now = self.clock()
            if self._prune(now):
                self._bump()
            out = []
            for code, jam in sorted(self.jams.items()):
                out.append({"code": code, "host": jam["host"], "members": len(jam["members"]), "locked": jam["locked"],
                            "title": str(jam["state"].get("title") or ""), "state": str(jam["state"].get("state") or "stopped")})
            return out

    # -- writes (each returns the device's new view)

    def start(self, device: str, vote: int = 50) -> dict:
        with self.cond:
            now = self.clock()
            self._prune(now)
            code = self.where.get(device)
            if code and code in self.jams and self.jams[code]["host"] == device:
                return self._view(device, now)
            self._leave(device)
            code = new_code(self.jams)
            self.jams[code] = self._new_jam(device, max(0, min(100, int(vote))), now)
            self.where[device] = code
            self._bump()
            return self._view(device, now)

    def join(self, device: str, code: str) -> dict:
        code = norm_code(code)
        with self.cond:
            now = self.clock()
            self._prune(now)
            jam = self.jams.get(code)
            if not jam:
                raise JamError("no open jam with that code", 404)
            if self.where.get(device) == code:
                return self._view(device, now)
            self._leave(device)
            jam["pending"][device] = now
            self.asking[device] = code
            self._bump()
            return self._view(device, now)

    def accept(self, device: str, member: str) -> dict:
        with self.cond:
            now = self.clock()
            code, jam = self._host_jam(device)
            if member not in jam["pending"]:
                raise JamError(f"{member} has not asked to join", 404)
            jam["pending"].pop(member)
            self.asking.pop(member, None)
            jam["members"][member] = {"since": now, "seen": now}
            self.where[member] = code
            self.notes.pop(member, None)
            self._bump()
            return self._view(device, now)

    def decline(self, device: str, member: str) -> dict:
        with self.cond:
            now = self.clock()
            code, jam = self._host_jam(device)
            if member not in jam["pending"]:
                raise JamError(f"{member} has not asked to join", 404)
            jam["pending"].pop(member)
            self.asking.pop(member, None)
            self.notes[member] = "the host declined your request to join"
            self._bump()
            return self._view(device, now)

    def kick(self, device: str, member: str) -> dict:
        with self.cond:
            now = self.clock()
            code, jam = self._host_jam(device)
            if member not in jam["members"]:
                raise JamError(f"{member} is not in the jam", 404)
            jam["members"].pop(member)
            self.where.pop(member, None)
            self.notes[member] = "the host removed you from the jam"
            self._bump()
            return self._view(device, now)

    def lock(self, device: str, on: bool) -> dict:
        return self.settings(device, {"locked": bool(on)})

    def settings(self, device: str, body: dict) -> dict:
        """Host only. Any subset of: add (everyone | host | approval), insert (end | next), ai (host | guest),
        search (bool), vote (0 to 100), locked (bool). Members see the change in their next view."""
        with self.cond:
            now = self.clock()
            code, jam = self._host_jam(device)
            new = dict(jam["settings"])
            if "add" in body:
                if body["add"] not in ADD_MODES:
                    raise JamError("add must be everyone, host or approval", 400)
                new["add"] = body["add"]
            if "insert" in body:
                if body["insert"] not in INSERT_MODES:
                    raise JamError("insert must be end or next", 400)
                new["insert"] = body["insert"]
            if "ai" in body:
                if body["ai"] not in AI_MODES:
                    raise JamError("ai must be host or guest", 400)
                new["ai"] = body["ai"]
            if "search" in body:
                new["search"] = bool(body["search"])
            changed = new != jam["settings"]
            jam["settings"] = new
            if "vote" in body:
                try:
                    v = int(body["vote"])
                except (TypeError, ValueError):
                    raise JamError("vote must be a number from 0 to 100", 400) from None
                if not 0 <= v <= 100:
                    raise JamError("vote must be a number from 0 to 100", 400)
                changed = changed or v != jam["vote"]
                jam["vote"] = v
            if "locked" in body:
                changed = changed or bool(body["locked"]) != jam["locked"]
                jam["locked"] = bool(body["locked"])
            if changed:
                self._bump()
            return self._view(device, now)

    def rename(self, device: str, name: str) -> dict:
        """Host only: the name members see for the jam (1 to 40 characters; empty = the default)."""
        with self.cond:
            now = self.clock()
            code, jam = self._host_jam(device)
            clean = " ".join(str(name or "").split())[:40]
            if clean != jam["name"]:
                jam["name"] = clean
                self._bump()
            return self._view(device, now)

    def approve(self, device: str, member: str, on: bool) -> dict:
        """Host only, approval mode: the oldest song that member asked to add goes into the queue (on=True), or is dropped."""
        with self.cond:
            now = self.clock()
            code, jam = self._host_jam(device)
            idx = next((i for i, a in enumerate(jam["asks"]) if a["by"] == member), None)
            if idx is None:
                raise JamError(f"{member} has no song waiting", 404)
            ask = jam["asks"].pop(idx)
            if on:
                self._insert(jam, {"id": ask["id"], "title": ask["title"], "by": member})
            self._bump()
            return self._view(device, now)

    def _insert(self, jam: dict, item: dict) -> None:
        """Where an added song goes: the end of the queue, or right after the track that is playing."""
        if jam["settings"]["insert"] == "next" and jam["queue"]:
            pos = min(len(jam["queue"]), int(jam["index"]) + 1)
            jam["queue"].insert(pos, item)
        else:
            jam["queue"].append(item)

    def publish(self, device: str, st: dict) -> dict:
        """The host's playback. A changed track, index or state, or a position that jumped by more than a second,
        wakes the members; a steady position only refreshes the stored state."""
        with self.cond:
            now = self.clock()
            code, jam = self._host_jam(device)
            vid = str(st.get("vid") or "")
            vid = vid if VID_RE.match(vid) else ""
            state = st.get("state") if st.get("state") in STATES else "stopped"
            try:
                pos = max(0.0, min(float(st.get("pos") or 0.0), 86400.0 * 10))
                dur = max(0.0, min(float(st.get("duration") or 0.0), 86400.0 * 10))
                index = max(0, min(int(st.get("index") or 0), QUEUE_MAX))
            except (TypeError, ValueError):
                raise JamError("bad position", 400) from None
            old = jam["state"]
            prev_expected = expected_pos(old, now) if old else 0.0
            meaningful = (old.get("vid") != vid or old.get("state") != state or jam["index"] != index
                          or abs(pos - prev_expected) > 1.0)
            jam["state"] = {"vid": vid, "title": str(st.get("title") or "")[:200], "state": state, "pos": pos,
                            "duration": dur, "t": now}
            jam["index"] = index
            jam["host_seen"] = now
            if vid != jam["skip"]["vid"]:
                jam["skip"]["vid"], jam["skip"]["votes"] = vid, set()
            if meaningful:
                self._bump()
            return self._view(device, now)

    def set_queue(self, device: str, queue, base: int) -> dict:
        """The host's own queue replaces the jam's, but tracks members added after the host last saw the queue (past
        `base`) are kept at the end, so an add made during the host's change is not lost."""
        with self.cond:
            now = self.clock()
            code, jam = self._host_jam(device)
            mine = clean_queue(queue, device)
            try:
                base = max(0, int(base or 0))
            except (TypeError, ValueError):
                base = 0
            extra = jam["queue"][base:]
            new = (mine + [dict(q) for q in extra])[:QUEUE_MAX]
            if new != jam["queue"]:
                jam["queue"] = new
                self._bump()
            jam["host_seen"] = now
            return self._view(device, now)

    def add(self, device: str, vid: str, title: str) -> dict:
        with self.cond:
            now = self.clock()
            self._prune(now)
            code = self.where.get(device)
            jam = self.jams.get(code) if code else None
            if not jam:
                raise JamError("you are not in a jam", 403)
            if jam["locked"] and jam["host"] != device:
                raise JamError("the host has locked the queue", 423)
            mode = jam["settings"]["add"]
            if mode == "host" and jam["host"] != device:
                raise JamError("only the host adds songs in this jam", 403)
            if not VID_RE.match(str(vid or "")):
                raise JamError("that is not a video id", 400)
            if len(jam["queue"]) >= QUEUE_MAX:
                raise JamError("the jam queue is full", 409)
            item = {"id": vid, "title": str(title or "")[:200], "by": device}
            if mode == "approval" and jam["host"] != device:
                if len(jam["asks"]) >= 50:
                    raise JamError("too many songs wait for approval", 409)
                jam["asks"].append(dict(item, title=item["title"]))
                self._bump()
                out = self._view(device, now)
                out["waiting"] = True
                return out
            self._insert(jam, item)
            self._bump()
            return self._view(device, now)

    def skip(self, device: str, withdraw: bool = False) -> dict:
        """Host: skip now. Member: a vote for the current track; enough votes skip it (see votes_needed). A member who
        votes again (or calls with withdraw=True) takes the vote back; votes belong to the track and reset when it changes."""
        with self.cond:
            now = self.clock()
            self._prune(now)
            code = self.where.get(device)
            jam = self.jams.get(code) if code else None
            if not jam:
                raise JamError("you are not in a jam", 403)
            vid = jam["state"].get("vid") or ""
            if not vid:
                raise JamError("nothing is playing in the jam", 409)
            if jam["skip"]["vid"] != vid:
                jam["skip"]["vid"], jam["skip"]["votes"] = vid, set()
            need = votes_needed(len(jam["members"]), jam["vote"])
            withdrawn = False
            if jam["host"] != device and need and device in jam["skip"]["votes"]:
                jam["skip"]["votes"].discard(device)           # a second press takes the vote back
                fire, withdrawn = False, True
            elif withdraw:
                fire = False
                withdrawn = device in jam["skip"]["votes"]
                jam["skip"]["votes"].discard(device)
            elif jam["host"] == device or need == 0:
                fire = True
            else:
                jam["skip"]["votes"].add(device)
                fire = len(jam["skip"]["votes"]) >= need
            votes = len(jam["skip"]["votes"])
            if fire:
                jam["skip"]["seq"] += 1
                jam["skip"]["vid"], jam["skip"]["votes"] = vid, set()
            self._bump()       # a fired skip or a new vote count: the members hear about it
            out = self._view(device, now)
            out.update(skipped=fire, votes=votes, needed=need, withdrawn=withdrawn)
            return out

    def leave(self, device: str) -> dict:
        with self.cond:
            now = self.clock()
            if self._leave(device):
                self._bump()
            return self._view(device, now)

    def end(self, device: str) -> dict:
        with self.cond:
            now = self.clock()
            code, _jam = self._host_jam(device)
            self._end(code, "the host ended the jam")
            self._bump()
            return self._view(device, now)
