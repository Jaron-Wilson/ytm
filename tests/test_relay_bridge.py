"""The host's bridge to a public room, end to end: the real relay (`wrangler dev --local`, its own port and state folder),
the bridge thread from ytm.py, a fake guest, and a fake player (no mpv, no YouTube, no real sync service or settings)."""
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import ytm  # noqa: E402
import ytm_relay  # noqa: E402
from test_relay_client import free_port, start_relay, VID  # noqa: E402

VID2 = "bbbbbbbbbbb"


class BridgeEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ytm-bridge-"))
        cls.port = free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.relay_state = tempfile.mkdtemp(prefix="ytm-relay-state-")
        cls.proc = start_relay(cls.port, cls.relay_state)
        # everything the bridge touches lives in a temp folder: its own sync settings, run files and log
        cls.saved = {k: getattr(ytm, k) for k in ("SYNC_FILE", "RELAY_STATUS", "RELAY_ASKS", "RELAY_CMD", "RUN", "LOG")}
        ytm.SYNC_FILE = cls.tmp / "sync.json"
        ytm.SYNC_FILE.write_text(json.dumps({"url": "http://127.0.0.1:9", "token": "t" * 32, "device": "pc"}))
        ytm.RUN = cls.tmp / "run"
        ytm.RUN.mkdir()
        ytm.RELAY_STATUS, ytm.RELAY_ASKS, ytm.RELAY_CMD = ytm.RUN / "relay-status.json", ytm.RUN / "relay-asks.json", ytm.RUN / "relay-cmd.json"
        ytm.LOG = ytm.RUN / "daemon.log"
        cls.played = {"vid": VID, "title": "Host song", "pos": 12.0, "state": "playing", "queue": [{"id": VID, "title": "Host song"}],
                      "index": 0, "dur": 200.0}
        cls.enqueued = []
        ytm.jam_local = lambda props: {"queue": cls.played["queue"], "index": cls.played["index"], "state": cls.played["state"],
                                       "pos": cls.played["pos"], "dur": cls.played["dur"], "title": cls.played["title"], "vid": cls.played["vid"]}
        ytm.search = lambda q, n=5: [{"id": VID2, "title": "Found: " + q, "artist": "Act", "duration": "2:30"}]
        ytm.enqueue_item = lambda item, how: cls.enqueued.append((item["id"], how))
        ytm.relay_base = lambda: cls.base
        ytm.cfg_insert_mode = lambda: "end"
        room = ytm.relay_start()
        cls.code = room["code"]
        threading.Thread(target=ytm.relay_thread, args=({},), daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        try:
            ytm.relay_end()
        except Exception:  # noqa: BLE001 - teardown only
            pass
        cls.proc.terminate()
        try:
            cls.proc.wait(10)
        except Exception:  # noqa: BLE001
            cls.proc.kill()
        for k, v in cls.saved.items():
            setattr(ytm, k, v)
        shutil.rmtree(cls.relay_state, ignore_errors=True)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.played["pos"] = 12.0          # each test starts from the same host position (tests run in name order)

    def wait_for(self, pred, secs=20):
        end = time.time() + secs
        while time.time() < end:
            v = pred()
            if v:
                return v
            time.sleep(0.2)
        return None

    def test_b_guest_ask_becomes_suggestions_the_host_approves(self):
        """A guest's request goes to the host's machine; the host's gateway (stubbed here, no AI call) suggests songs; nothing
        plays until the host approves the suggestion, and the token-bearing config never goes into the room."""
        from unittest import mock
        guest = ytm_relay.GuestLink(self.base, self.code)
        guest.hello("Cy")
        pending = self.wait_for(lambda: [p for p in (ytm.load_json(ytm.RELAY_STATUS) or {}).get("pending", []) if p["name"] == "Cy"])
        self.assertTrue(pending)
        ytm.save_json(ytm.RELAY_CMD, {"op": "accept", "id": pending[0]["id"]})
        self.assertEqual(guest.wait_joined(20).get("t"), "joined")
        ai_calls = []

        def fake_playlist(cfg, text, n):
            ai_calls.append((text, n))
            return "Mellow", [{"title": "Found: calm", "artist": "Act"}]
        with mock.patch.object(ytm, "ai_cfg", return_value={"url": "http://gateway.invalid", "token": "secret-token"}), \
                mock.patch.object(ytm, "ai_playlist", side_effect=fake_playlist), \
                mock.patch.object(ytm, "resolve_suggestions", return_value=([{"id": VID2, "title": "Calm", "artist": "Act"}], [])):
            guest.ask("calm piano for reading")
            asks = self.wait_for(lambda: [a for a in (ytm.load_json(ytm.RELAY_ASKS) or []) if a.get("kind") == "suggest"])
        self.assertTrue(asks, "the guest's request never produced suggestions for the host")
        self.assertEqual(ai_calls, [("calm piano for reading", 5)])
        self.assertEqual(asks[0]["tracks"][0]["id"], VID2)
        self.assertEqual(asks[0]["by"], "Cy")
        self.assertEqual(self.enqueued, [], "a suggestion played without the host's approval")
        idx = [i for i, a in enumerate(ytm.load_json(ytm.RELAY_ASKS)) if a.get("kind") == "suggest"][0]
        ytm.save_json(ytm.RELAY_CMD, {"op": "approve_add", "n": idx})
        self.assertTrue(self.wait_for(lambda: self.enqueued or None), "approving the suggestion did not queue it")
        self.assertEqual(self.enqueued[0], (VID2, "add"))
        self.enqueued.clear()
        guest.close()

    def test_guest_joins_after_host_accepts_and_hears_the_host(self):
        guest = ytm_relay.GuestLink(self.base, self.code)
        guest.hello("Ana")
        pending = self.wait_for(lambda: (ytm.load_json(ytm.RELAY_STATUS) or {}).get("pending"))
        self.assertTrue(pending, "the host never saw the pending guest")
        self.assertEqual(pending[0]["name"], "Ana")
        ytm.save_json(ytm.RELAY_CMD, {"op": "accept", "id": pending[0]["id"]})     # what `ytm jam accept` writes
        self.assertEqual(guest.wait_joined(20).get("t"), "joined")
        st = None
        for _ in range(30):
            f = guest.next_frame(1.0)
            if f and f.get("t") == "state" and f.get("play", {}).get("vid") == VID and abs(f["play"].get("pos", 0) - 12.0) < 0.5:
                st = f                     # the bridge's fresh publish of the host's position (the room may hold an older one)
                break
        self.assertIsNotNone(st, "the guest never heard the host's current position")
        self.assertEqual(st["play"]["title"], "Host song")
        self.assertAlmostEqual(st["play"]["pos"], 12.0, delta=0.1)
        guest.add(VID2, "Ask", "Act")
        asks = self.wait_for(lambda: ytm.load_json(ytm.RELAY_ASKS))
        self.assertTrue(asks, "the guest's add never reached the host")
        self.assertEqual(asks[0]["id"], VID2)
        self.assertEqual(self.enqueued, [], "an add played without the host's approval")
        ytm.save_json(ytm.RELAY_CMD, {"op": "approve_add", "n": 0})
        self.assertTrue(self.wait_for(lambda: self.enqueued or None), "approval did not queue the song")
        self.assertEqual(self.enqueued[0], (VID2, "add"))
        guest.search("calm piano", "r9")
        res = None
        for _ in range(20):
            f = guest.next_frame(1.0)
            if f and f.get("t") == "results":
                res = f
                break
        self.assertIsNotNone(res, "no search results came back")
        self.assertEqual(res["rid"], "r9")
        self.assertEqual(res["items"][0]["id"], VID2)
        guest.close()

    def test_a_guest_end_frame_is_ignored_and_publishing_goes_on(self):
        guest = ytm_relay.GuestLink(self.base, self.code)
        guest.hello("Bo")
        pending = self.wait_for(lambda: [p for p in (ytm.load_json(ytm.RELAY_STATUS) or {}).get("pending", []) if p["name"] == "Bo"])
        self.assertTrue(pending)
        ytm.save_json(ytm.RELAY_CMD, {"op": "accept", "id": pending[0]["id"]})
        self.assertEqual(guest.wait_joined(20).get("t"), "joined")
        guest.ws.send_json({"t": "end"})                        # a guest cannot end the room
        self.played["pos"] = 40.0
        seen = None
        for _ in range(20):
            f = guest.next_frame(1.0)
            if f and f.get("t") == "state" and f.get("play", {}).get("pos", 0) >= 39.0:
                seen = f
                break
        self.assertIsNotNone(seen, "the host stopped publishing after a guest's end frame")
        guest.close()


    def test_z_the_join_link_and_the_end(self):
        """Runs last (its name sorts last): the link is the relay's guest page for this room, and ending the room forgets it."""
        self.assertEqual(ytm.relay_join_link(self.code), f"{self.base}/r/{self.code}")
        self.assertEqual(ytm.relay_host_cfg()["code"], self.code)
        ytm.relay_end()
        self.assertIsNone(ytm.relay_host_cfg())
        guest = ytm_relay.GuestLink(self.base, self.code)
        guest.hello("Late")
        f = guest.wait_joined(10)
        self.assertNotEqual(f.get("t"), "joined", "a guest joined a room that was ended")
        guest.close()


if __name__ == "__main__":
    unittest.main()
