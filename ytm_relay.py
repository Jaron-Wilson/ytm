#!/usr/bin/env python3
"""Public jams: the Python side of the jam relay (jam-relay/, a Cloudflare Worker).

Stdlib only. A WebSocket client (RFC 6455, client frames masked), the room call (POST /api/rooms) and two small
link classes: HostLink (the host's side: publishes what plays here and answers the guests) and GuestLink (a guest's
side, used by tests and by the guest page's protocol).

What travels through the relay is jam state only: video ids, titles, positions, the queue, names, adds, searches and
their results. Never a sync token, never a command. The relay does not get the local sync service's token and this module
never sends it. The host's secret (the room's bearer token) is kept in the sync settings file like the sync token, with the
same permissions; it is shown once when the room is created.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import ssl
import struct
import urllib.parse
import urllib.request

VID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class RelayError(Exception):
    pass


class RelayBusy(RelayError):
    """The relay answered 429: wait retry_after seconds before the next try."""

    def __init__(self, msg: str, retry_after: float = 60.0) -> None:
        super().__init__(msg)
        self.retry_after = retry_after


class RelayClosed(RelayError):
    """The relay closed the socket (with the code and the reason it gave, when it gave one)."""

    def __init__(self, code: int = 1000, reason: str = "") -> None:
        super().__init__(f"the relay closed the connection ({code} {reason})".strip())
        self.code, self.reason = code, reason


def ws_url(base: str, path: str, query: dict | None = None) -> str:
    u = urllib.parse.urlparse(base.rstrip("/"))
    scheme = "wss" if u.scheme == "https" else "ws"
    q = ("?" + urllib.parse.urlencode(query)) if query else ""
    return f"{scheme}://{u.netloc}{path}{q}"


class WS:
    """A client WebSocket: connect, send and receive text frames (JSON), answer pings, report a close."""

    def __init__(self, url: str, headers: dict | None = None, timeout: float = 10.0) -> None:
        u = urllib.parse.urlparse(url)
        if u.scheme not in ("ws", "wss"):
            raise RelayError("the relay address must start with http:// or https://")
        port = u.port or (443 if u.scheme == "wss" else 80)
        try:
            raw = socket.create_connection((u.hostname, port), timeout=timeout)
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname) if u.scheme == "wss" else raw
        except OSError as exc:        # refused (the room is gone), no DNS yet, TLS trouble: one kind of error for the callers
            raise RelayError(f"cannot reach the relay ({exc.__class__.__name__})") from None
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (("?" + u.query) if u.query else "")
        lines = [f"GET {path} HTTP/1.1", f"Host: {u.netloc}", "Upgrade: websocket", "Connection: Upgrade",
                 f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise RelayError("the relay closed during the handshake")
            head += chunk
            if len(head) > 16384:
                raise RelayError("the relay sent a too long handshake")
        head, self.buf = head.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 429 " in status:
            m = re.search(r"(?im)^retry-after:\s*(\d+)", head.decode("latin-1", "replace"))
            raise RelayBusy("the relay refused the connection (429 Too Many Requests)", min(600.0, float(m.group(1)) if m else 60.0))
        if " 101 " not in status:
            raise RelayError(f"the relay refused the connection ({status.split(' ', 1)[-1][:60]})")
        want = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        if f"sec-websocket-accept: {want}".lower() not in head.decode("latin-1").lower():
            raise RelayError("the relay's handshake answer is wrong")
        self.closed = False

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RelayClosed(1006, "connection lost")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send_text(self, text: str) -> None:
        data = text.encode("utf-8")
        mask = os.urandom(4)
        head = bytearray([0x81])
        n = len(data)
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(head) + mask + masked)

    def send_json(self, obj: dict) -> None:
        self.send_text(json.dumps(obj, separators=(",", ":")))

    def recv_frame(self) -> tuple[int, bytes]:
        b1, b2 = self._read(2)
        op, n = b1 & 0x0F, b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._read(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._read(8))[0]
        if n > 1 << 20:
            raise RelayError("a frame from the relay is too big")
        payload = self._read(n) if n else b""
        return op, payload

    def recv_json(self, timeout: float | None = None) -> dict | None:
        """The next JSON frame, or None when nothing arrived within `timeout` seconds. Pings are answered here."""
        self.sock.settimeout(timeout)
        try:
            while True:
                op, payload = self.recv_frame()
                if op == 0x9:                       # ping -> pong with the same payload (masked, as a client must)
                    self._pong(payload)
                    continue
                if op == 0xA:
                    continue
                if op == 0x8:
                    code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 1005
                    raise RelayClosed(code, payload[2:].decode("utf-8", "replace"))
                if op == 0x1:
                    try:
                        obj = json.loads(payload.decode("utf-8"))
                    except ValueError:
                        continue
                    return obj if isinstance(obj, dict) else None
        except socket.timeout:
            return None
        except OSError as exc:
            raise RelayClosed(1006, str(exc.__class__.__name__)) from None

    def _pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        self.sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            mask = os.urandom(4)
            self.sock.sendall(bytes([0x88, 0x82]) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(struct.pack(">H", 1000))))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def create_room(base: str, settings: dict | None = None, timeout: float = 10.0) -> dict:
    """POST /api/rooms: {code, secret, settings}. The secret is the host's bearer token; it is returned once."""
    req = urllib.request.Request(base.rstrip("/") + "/api/rooms", method="POST",
                                 data=json.dumps({"settings": settings or {}}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            why = json.loads(exc.read().decode() or "{}").get("error") or ""
        except (ValueError, OSError):
            why = ""
        raise RelayError(why or f"the relay refused to make a room (HTTP {exc.code})") from None
    except (OSError, ValueError) as exc:
        raise RelayError(f"the relay is unreachable ({exc.__class__.__name__})") from None


def clean_track(item: dict) -> dict:
    """What the relay takes for one track: a video id, a title and an artist (both short)."""
    vid = str(item.get("id") or item.get("vid") or "")
    if not VID_RE.match(vid):
        return {}
    return {"id": vid, "title": str(item.get("title") or "")[:200], "artist": str(item.get("artist") or "")[:200]}


class HostLink:
    """The host's socket to its room. publish() sends what plays here; frames() yields what the guests sent."""

    def __init__(self, base: str, code: str, secret: str, timeout: float = 10.0) -> None:
        self.ws = WS(ws_url(base, f"/api/rooms/{code}/ws", {"role": "host"}), {"Authorization": f"Bearer {secret}"}, timeout)
        self.code = code

    def publish(self, play: dict, queue: list[dict], settings: dict | None = None) -> None:
        """play: {vid, title, artist, pos, dur, state, idx, t}; queue: tracks. Only video ids and text go out."""
        q = [dict(clean_track(x), by=str(x.get("by") or "")[:24]) for x in queue[:300]]
        q = [x for x in q if x.get("id")]
        frame = {"t": "state", "play": {"vid": play.get("vid") or "", "title": str(play.get("title") or "")[:200],
                                        "artist": str(play.get("artist") or "")[:200], "pos": float(play.get("pos") or 0),
                                        "dur": float(play.get("dur") or 0), "state": play.get("state") or "stopped",
                                        "idx": int(play.get("idx", -1)), "t": int(play.get("t") or 0),
                                        "note": str(play.get("note") or "")[:120],
                                        "embed": str(play.get("embed") or "")[:11]},
                 "queue": q}
        if settings is not None:
            frame["settings"] = settings
        self.ws.send_json(frame)

    def send(self, obj: dict) -> None:
        self.ws.send_json(obj)

    def next_frame(self, timeout: float | None = 1.0) -> dict | None:
        return self.ws.recv_json(timeout)

    def close(self) -> None:
        self.ws.close()


class GuestLink:
    """A guest's socket: join with a name (waits for the host to let them in if the room asks), then listen and ask."""

    def __init__(self, base: str, code: str, timeout: float = 10.0) -> None:
        self.ws = WS(ws_url(base, f"/api/rooms/{code}/ws", {"role": "guest"}), None, timeout)
        self.code = code
        self.token = ""
        self.id = ""

    def hello(self, name: str, mode: str = "both", token: str = "", xt: str = "", client: str = "") -> None:
        """Ask to join. The answer ("joined", "pending", "denied", "locked", "full") comes through wait_joined().
        xt: a one-time ticket from a host transfer (no request needed); client="ytm" marks a ytm player (it may be offered the jam)."""
        frame = {"t": "hello", "name": name[:24], "mode": mode}
        if token:
            frame["token"] = token
        if xt:
            frame["xt"] = xt
        if client:
            frame["client"] = client
        self.ws.send_json(frame)

    def wait_joined(self, timeout: float = 60.0) -> dict:
        """Waits past "pending" for the host's answer. Returns the frame that ended the wait ("joined", "denied", ...)."""
        import time as _t
        end = _t.time() + timeout
        while _t.time() < end:
            f = self.ws.recv_json(max(0.1, end - _t.time()))
            if not f:
                continue
            if f.get("t") == "joined":
                self.id, self.token = f.get("id", ""), f.get("token", "")
                return f
            if f.get("t") in ("denied", "kicked", "full", "locked", "ended", "error"):
                return f
        return {"t": "timeout"}

    def add(self, vid: str, title: str = "", artist: str = "") -> None:
        self.ws.send_json({"t": "add", "vid": vid, "title": title, "artist": artist})

    def remove(self, idx: int, vid: str) -> None:
        self.ws.send_json({"t": "remove", "idx": int(idx), "vid": vid})

    def search(self, q: str, rid: str) -> None:
        self.ws.send_json({"t": "search", "q": q, "rid": rid})

    def ask(self, text: str) -> None:
        self.ws.send_json({"t": "ask", "text": text})

    def next_frame(self, timeout: float | None = 1.0) -> dict | None:
        return self.ws.recv_json(timeout)

    def close(self) -> None:
        self.ws.close()
