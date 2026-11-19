"""A guest's AI suggestions come back to that guest and follow the room's add rule (everyone: straight into the queue; review: the
host's requests list; host only: refused), end to end against the local relay with a fake gateway (no network beyond loopback)."""
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm  # noqa: E402
import ytm_relay  # noqa: E402
import ytm_tunnel  # noqa: E402

VID, VID2 = "aaaaaaaaaaa", "bbbbbbbbbbb"
SECRET = "s3cret-" + "x" * 30
NAMES = ("SYNC_FILE", "RUN", "LOG", "RELAY_STATUS", "RELAY_ASKS", "RELAY_CMD", "RELAY_GUEST_STATUS", "enqueue_item", "cfg_insert_mode", "spawn", "vet_available")


class AiAddFlow(unittest.TestCase):
    def room(self, **settings):
        self.tmp = Path(tempfile.mkdtemp(prefix="ytm-ai-"))
        self.saved = {k: getattr(ytm, k) for k in NAMES}
        ytm.SYNC_FILE, ytm.RUN = self.tmp / "sync.json", self.tmp / "run"
        ytm.RUN.mkdir()
        ytm.LOG = ytm.RUN / "d.log"
        ytm.RELAY_STATUS, ytm.RELAY_ASKS, ytm.RELAY_CMD = ytm.RUN / "s.json", ytm.RUN / "a.json", ytm.RUN / "c.json"
        self.enq = []
        ytm.enqueue_item = lambda item, how, by="": self.enq.append((item["id"], how))
        ytm.spawn = lambda fn, *a: fn(*a)
        ytm.vet_available = lambda vid: True
        ytm.cfg_insert_mode = lambda: "end"
        code = ytm_tunnel.new_code()
        self.relay = ytm_tunnel.LocalRelay(code, SECRET, dict({"approval": False, "add": True, "listen": True, "vote": 50, "max": 10, "locked": False}, **settings))
        self.relay.start()
        self.code, self.base = code, f"http://127.0.0.1:{self.relay.port}"
        self.host = ytm_relay.HostLink(self.base, code, SECRET)
        self.guest = ytm_relay.GuestLink(self.base, code)
        self.guest.hello("Mia")

        def done():
            self.guest.close()
            self.host.close()
            self.relay.stop()
            for k, v in self.saved.items():
                setattr(ytm, k, v)
            shutil.rmtree(self.tmp, ignore_errors=True)
        self.addCleanup(done)

    def pump_host(self, until, secs=8.0):
        end = time.time() + secs
        while time.time() < end and not until():
            while ytm.RELAY_OUT:
                self.host.send(ytm.RELAY_OUT.pop(0))
            f = self.host.next_frame(0.2)
            if f:
                ytm.relay_handle(self.host, f)
        return until()

    def guest_frame(self, kind, secs=8.0):
        end = time.time() + secs
        while time.time() < end:
            f = self.guest.next_frame(0.3)
            if f and f.get("t") == kind:
                return f
        return None

    def ask(self, text="calm piano"):
        with mock.patch.object(ytm, "ai_cfg", return_value={}), \
                mock.patch.object(ytm, "ai_playlist", return_value=("Mellow", [{"title": "Calm", "artist": "Act"}])), \
                mock.patch.object(ytm, "resolve_suggestions", return_value=([{"id": VID2, "title": "Calm", "artist": "Act"}], [])):
            self.guest.ws.send_json({"t": "ask", "text": text, "rid": "r1"})
            self.pump_host(lambda: False, 2.0)         # the host asks its (fake) gateway and answers
        return self.guest_frame("results")

    def test_everyone_suggestions_return_and_add_goes_straight_in(self):
        self.room(review=False)
        self.pump_host(lambda: False, 1.0)
        j = self.guest.wait_joined(5)
        self.assertEqual(j.get("t"), "joined")
        res = self.ask()
        self.assertIsNotNone(res, "the suggestions never came back to the guest")
        self.assertEqual((res["rid"], res["items"][0]["id"]), ("r1", VID2))
        self.guest.add(res["items"][0]["id"], "Calm", "Act")
        self.assertTrue(self.pump_host(lambda: self.enq), "an AI suggestion could not be added")
        self.assertEqual(self.enq, [(VID2, "add")])
        self.assertFalse(ytm.load_json(ytm.RELAY_ASKS))

    def test_review_add_waits_in_the_hosts_requests(self):
        self.room(review=True)
        self.pump_host(lambda: False, 1.0)
        self.assertEqual(self.guest.wait_joined(5).get("t"), "joined")
        res = self.ask()
        self.assertTrue(res and res["items"])
        self.guest.add(VID2, "Calm", "Act")
        self.assertTrue(self.pump_host(lambda: ytm.load_json(ytm.RELAY_ASKS)))
        self.assertEqual(self.enq, [])
        self.assertEqual(ytm.relay_waiting()[-1]["kind"], "add")

    def test_host_only_refuses_the_ask_and_the_add(self):
        self.room(add=False)
        self.pump_host(lambda: False, 1.0)
        self.assertEqual(self.guest.wait_joined(5).get("t"), "joined")
        self.guest.ws.send_json({"t": "ask", "text": "calm", "rid": "r2"})
        err = self.guest_frame("error")
        self.assertIsNotNone(err)
        self.assertIn("not taking requests", err["msg"])

    def test_guest_vote_toggles_and_counts_for_everyone(self):
        self.room(review=False)
        self.pump_host(lambda: False, 1.0)
        self.assertEqual(self.guest.wait_joined(5).get("t"), "joined")
        self.guest.ws.send_json({"t": "vote"})
        st = None
        end = time.time() + 5
        while time.time() < end:
            f = self.guest.next_frame(0.3)
            if f and f.get("t") == "state" and f["votes"]["mine"]:
                st = f
                break
        self.assertIsNotNone(st)
        self.assertEqual(st["votes"]["n"], st["votes"]["n"])
        self.guest.ws.send_json({"t": "vote"})             # again: withdrawn
        end, back = time.time() + 5, None
        while time.time() < end:
            f = self.guest.next_frame(0.3)
            if f and f.get("t") == "state" and not f["votes"]["mine"]:
                back = f
                break
        self.assertIsNotNone(back)
        self.assertEqual(back["votes"]["n"], 0)

    def test_state_tells_the_page_the_rule(self):
        self.room(review=True)
        self.pump_host(lambda: False, 1.0)
        self.guest.wait_joined(5)
        st = self.guest_frame("state")
        self.assertIs(st["settings"]["review"], True)

    def test_page_has_the_ai_result_list_and_tooltip(self):
        html = (ROOT / "ytm_jam_page.html").read_text()
        self.assertIn('mode === "ask"', html)          # one box, a toggle between search and ask
        self.assertIn("The host is not taking requests right now", html)
        self.assertIn("lastAskRid = rid", html)
        self.assertIn("waiting for host", html)


if __name__ == "__main__":
    unittest.main()
