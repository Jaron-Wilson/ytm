"""The public jam relay, end to end: the Python client against `wrangler dev --local` (started by this test, on its own
port, no Cloudflare account, no deploy). A host and fake guests talk through the Worker's Room object.

Skipped when node or the jam-relay dependencies are missing."""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm_relay  # noqa: E402

RELAY = ROOT / "jam-relay"
VID = "dQw4w9WgXcQ"
VID2 = "aaaaaaaaaaa"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


_RELAYS: list = []


def stop_relay(proc: subprocess.Popen) -> None:
    """End a relay started by start_relay with everything under it: npx starts wrangler, which starts workerd and esbuild, and
    killing only the first leaves the rest running. The whole process group gets TERM, then KILL after a short wait."""
    import signal
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        try:
            proc.wait(5 if sig == signal.SIGTERM else 2)
            break
        except subprocess.TimeoutExpired:
            continue
    try:
        proc.wait(1)
    except subprocess.TimeoutExpired:
        pass
    if proc in _RELAYS:
        _RELAYS.remove(proc)
    for stream in (proc.stdout,):
        try:
            stream and stream.close()
        except OSError:
            pass


def _stop_all_relays() -> None:
    for p in list(_RELAYS):
        stop_relay(p)


import atexit  # noqa: E402
atexit.register(_stop_all_relays)           # a crash or a timeout of the test run still ends every wrangler tree


def start_relay(port: int, state_dir: str) -> subprocess.Popen:
    """A fresh local relay with its own state folder: the Worker's per-IP limits (rooms per hour) start from zero."""
    env = dict(os.environ, WRANGLER_SEND_METRICS="false", CI="1")
    proc = subprocess.Popen(["npx", "wrangler", "dev", "--local", "--port", str(port), "--ip", "127.0.0.1",
                             "--persist-to", state_dir], cwd=RELAY, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    deadline = time.time() + 120
    while time.time() < deadline:
        line = proc.stdout.readline()
        if not line:
            break
        if "Ready on" in line:
            return proc
    stop_relay(proc)
    raise RuntimeError("wrangler dev did not start")


@unittest.skipUnless(shutil.which("npx") and (RELAY / "node_modules").is_dir(), "needs node and jam-relay's node_modules")
class RelayEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.state = tempfile.mkdtemp(prefix="ytm-relay-state-")
        cls.proc = start_relay(cls.port, cls.state)

    @classmethod
    def tearDownClass(cls):
        stop_relay(cls.proc)
        shutil.rmtree(cls.state, ignore_errors=True)

    def frame_of(self, link, kind, tries=12, want=None):
        """The next frame of one kind (others are skipped; `want` picks one by its content), or None."""
        for _ in range(tries):
            f = link.next_frame(1.0)
            if f and f.get("t") == kind and (want is None or want(f)):
                return f
        return None

    def open_room(self, settings=None):
        room = ytm_relay.create_room(self.base, settings or {})
        host = ytm_relay.HostLink(self.base, room["code"], room["secret"])
        return room, host

    def test_full_flow_host_guest_search_add(self):
        room, host = self.open_room({"approval": False})
        try:
            guest = ytm_relay.GuestLink(self.base, room["code"])
            guest.hello("Ana")
            joined = guest.wait_joined(10)
            self.assertEqual(joined.get("t"), "joined", joined)
            self.assertTrue(joined.get("token"))
            host.publish({"vid": VID, "title": "Song", "artist": "Band", "pos": 42.0, "dur": 200, "state": "playing", "idx": 0,
                          "t": int(time.time() * 1000)}, [{"id": VID, "title": "Song", "artist": "Band", "by": "pc"}])
            st = self.frame_of(guest, "state", want=lambda f: f.get("play", {}).get("vid") == VID)
            self.assertIsNotNone(st)
            self.assertEqual(st["play"]["vid"], VID)
            self.assertEqual(st["play"]["state"], "playing")
            guest.add(VID2, "Next", "Act")
            add = self.frame_of(host, "add")
            self.assertIsNotNone(add, "the host never got the add")
            self.assertEqual(add["vid"], VID2)
            self.assertEqual(add["name"], "Ana")
            guest.search("calm piano", "r1")
            s = self.frame_of(host, "search")
            self.assertIsNotNone(s, "the host never got the search")
            self.assertEqual(s["q"], "calm piano")
            host.send({"t": "results", "to": s["from"], "rid": s["rid"], "items": [{"id": VID2, "title": "Next", "artist": "Act", "duration": 120}]})
            res = self.frame_of(guest, "results")
            self.assertIsNotNone(res)
            self.assertEqual(res["rid"], "r1")
            self.assertEqual(res["items"][0]["id"], VID2)
            guest.close()
        finally:
            host.close()

    def test_guest_cannot_end_the_room_or_change_settings(self):
        room, host = self.open_room({"approval": False})
        try:
            guest = ytm_relay.GuestLink(self.base, room["code"])
            guest.hello("Ben")
            self.assertEqual(guest.wait_joined(10).get("t"), "joined")
            guest.ws.send_json({"t": "end"})
            guest.ws.send_json({"t": "settings", "settings": {"locked": True}})
            guest.ws.send_json({"t": "accept", "id": "x"})
            time.sleep(1.0)
            host.publish({"vid": VID, "title": "Still", "pos": 1, "state": "playing", "idx": 0, "t": int(time.time() * 1000)}, [])
            st = self.frame_of(guest, "state", want=lambda f: f.get("play", {}).get("vid") == VID)
            self.assertIsNotNone(st, "the room ended after a guest's end frame")
            self.assertFalse(st["settings"]["locked"])
            guest.close()
        finally:
            host.close()

    def test_host_approves_a_guest_when_the_room_asks(self):
        room, host = self.open_room({"approval": True})
        try:
            guest = ytm_relay.GuestLink(self.base, room["code"])
            guest.hello("Cy")
            pending = []
            for _ in range(12):                     # the first roster may be the empty one; wait for the pending guest
                f = host.next_frame(1.0)
                if f and f.get("t") == "roster" and f.get("pending"):
                    pending = [x["id"] for x in f["pending"]]
                    break
            self.assertTrue(pending)
            host.send({"t": "accept", "id": pending[0]})
            self.assertEqual(guest.wait_joined(10).get("t"), "joined")
            guest.close()
        finally:
            host.close()

    def test_the_room_refuses_when_full_and_when_locked(self):
        room, host = self.open_room({"approval": False, "max": 1})
        try:
            a = ytm_relay.GuestLink(self.base, room["code"])
            a.hello("One")
            self.assertEqual(a.wait_joined(10).get("t"), "joined")
            b = ytm_relay.GuestLink(self.base, room["code"])
            b.hello("Two")
            self.assertEqual(b.wait_joined(10).get("t"), "full")
            a.close()
            b.close()
        finally:
            host.close()
        room, host = self.open_room({"approval": False})
        try:
            host.send({"t": "lock", "on": True})
            time.sleep(0.5)
            c = ytm_relay.GuestLink(self.base, room["code"])
            c.hello("Three")
            self.assertEqual(c.wait_joined(10).get("t"), "locked")
            c.close()
        finally:
            host.close()

    def test_a_bad_video_id_is_refused(self):
        room, host = self.open_room({"approval": False})
        try:
            guest = ytm_relay.GuestLink(self.base, room["code"])
            guest.hello("Dee")
            self.assertEqual(guest.wait_joined(10).get("t"), "joined")
            guest.add("not an id!!")
            err = self.frame_of(guest, "error")
            self.assertIsNotNone(err)
            guest.close()
        finally:
            host.close()

    def test_host_sends_only_video_ids_and_text(self):
        q = ytm_relay.clean_track({"id": VID, "title": "T" * 500, "artist": "A", "path": "/secret", "token": "x"})
        self.assertEqual(set(q), {"id", "title", "artist"})
        self.assertEqual(len(q["title"]), 200)
        self.assertEqual(ytm_relay.clean_track({"id": "not valid"}), {})


class ClientUnits(unittest.TestCase):
    def test_ws_url(self):
        self.assertEqual(ytm_relay.ws_url("https://relay.example", "/api/rooms/ABC/ws", {"role": "guest"}),
                         "wss://relay.example/api/rooms/ABC/ws?role=guest")
        self.assertEqual(ytm_relay.ws_url("http://127.0.0.1:8787/", "/x"), "ws://127.0.0.1:8787/x")

    def test_refuses_a_non_websocket_scheme(self):
        with self.assertRaises(ytm_relay.RelayError):
            ytm_relay.WS("ftp://example/x")


if __name__ == "__main__":
    unittest.main()
