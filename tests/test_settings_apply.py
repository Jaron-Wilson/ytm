"""Settings changed mid-jam reach the running jam and every guest, and "applied" is only reported once the jam confirmed it
(local relay, a fake guest, the bridge's own functions, no network beyond loopback)."""
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm  # noqa: E402
import ytm_relay  # noqa: E402
import ytm_tunnel  # noqa: E402

VID = "bbbbbbbbbbb"
SECRET = "s3cret-" + "x" * 30
NAMES = ("SYNC_FILE", "RUN", "LOG", "RELAY_STATUS", "RELAY_ASKS", "RELAY_CMD", "RELAY_WANT", "CONFIG_FILE", "enqueue_item", "relay_host_cfg", "cfg_insert_mode", "spawn", "vet_available")


class SettingsApply(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ytm-set-"))
        self.saved = {k: getattr(ytm, k) for k in NAMES}
        ytm.SYNC_FILE, ytm.RUN = self.tmp / "sync.json", self.tmp / "run"
        ytm.RUN.mkdir()
        ytm.LOG = ytm.RUN / "d.log"
        ytm.CONFIG_FILE = self.tmp / "config.json"
        ytm.RELAY_STATUS, ytm.RELAY_ASKS, ytm.RELAY_CMD = ytm.RUN / "s.json", ytm.RUN / "a.json", ytm.RUN / "c.json"
        ytm.RELAY_WANT = ytm.RUN / "w.json"
        self.enq = []
        ytm.enqueue_item = lambda item, how, by="": self.enq.append((item["id"], how))
        ytm.spawn = lambda fn, *a: fn(*a)
        ytm.vet_available = lambda vid: True
        ytm.cfg_insert_mode = lambda: str(ytm.setting_value("jam.insert")[0] or "end")     # the real reader (other tests stub it)
        ytm.relay_host_cfg = lambda: {"code": "X", "url": "http://127.0.0.1:1", "secret": SECRET}
        code = ytm_tunnel.new_code()
        self.relay = ytm_tunnel.LocalRelay(code, SECRET, {"approval": False, "add": True, "listen": True, "vote": 50, "max": 10, "locked": False})
        self.relay.start()
        self.base = f"http://127.0.0.1:{self.relay.port}"
        self.host = ytm_relay.HostLink(self.base, code, SECRET)
        self.guest = ytm_relay.GuestLink(self.base, code)
        self.guest.hello("Mia")
        self.stop = threading.Event()

        def bridge():                       # what the player's bridge thread does
            while not self.stop.is_set():
                ytm.relay_apply_cmd(self.host)
                while ytm.RELAY_OUT:
                    self.host.send(ytm.RELAY_OUT.pop(0))
                f = self.host.next_frame(0.1)
                if f:
                    ytm.relay_handle(self.host, f)
        self.t = threading.Thread(target=bridge, daemon=True)
        self.t.start()

        def done():
            self.stop.set()
            self.t.join(3)
            self.guest.close()
            self.host.close()
            self.relay.stop()
            for k, v in self.saved.items():
                setattr(ytm, k, v)
            shutil.rmtree(self.tmp, ignore_errors=True)
        self.addCleanup(done)
        self.assertEqual(self.guest.wait_joined(8).get("t"), "joined")

    def state(self, until, secs=6.0):
        end = time.time() + secs
        last = None
        while time.time() < end:
            f = self.guest.next_frame(0.2)
            if f and f.get("t") == "state":
                last = f
                if until(f):
                    return f
        return last

    def frame(self, kind, secs=5.0):
        end = time.time() + secs
        while time.time() < end:
            f = self.guest.next_frame(0.2)
            if f and f.get("t") == kind:
                return f
        return None

    def test_add_mode_host_only_refuses_then_everyone_adds_then_approval_waits(self):
        ytm.jam_apply_settings({"add": "host"})
        st = self.state(lambda f: f["settings"]["add"] is False)
        self.assertIs(st["settings"]["add"], False)               # the guest sees the new rule
        self.guest.add(VID, "t", "a")
        self.assertIn("turned off", self.frame("error")["msg"])
        ytm.jam_apply_settings({"add": "everyone"})
        self.state(lambda f: f["settings"]["add"] and not f["settings"]["review"])
        self.guest.add(VID, "t", "a")
        self.assertTrue(self._wait(lambda: self.enq))
        ytm.jam_apply_settings({"add": "approval"})
        st = self.state(lambda f: f["settings"]["review"])
        self.assertIs(st["settings"]["review"], True)
        self.enq.clear()
        self.guest.add(VID, "t", "a")
        self.assertTrue(self._wait(lambda: ytm.load_json(ytm.RELAY_ASKS)))
        self.assertEqual(self.enq, [])

    def _wait(self, pred, secs=5.0):
        end = time.time() + secs
        while time.time() < end:
            if pred():
                return True
            time.sleep(0.1)
        return False

    def test_insert_position_changes_where_adds_go(self):
        ytm.jam_apply_settings({"insert": "next"})
        self.guest.add(VID, "t", "a")
        self.assertTrue(self._wait(lambda: self.enq))
        self.assertEqual(self.enq[-1], (VID, "playnext"))
        ytm.jam_apply_settings({"insert": "end"})
        self.enq.clear()
        self.guest.add(VID, "t", "a")
        self.assertTrue(self._wait(lambda: self.enq))
        self.assertEqual(self.enq[-1], (VID, "add"))

    def test_bridge_refuses_search_and_ask_when_the_host_turned_them_off_even_if_the_room_was_never_told(self):
        ytm.relay_want_set({"search": False, "ask": False})        # the host chose it; the room still allows both
        self.guest.search("calm", "r1")
        f = self.frame("results")
        self.assertEqual(f["items"], [])
        self.assertIn("host turned search off", f["off"])
        self.guest.ws.send_json({"t": "ask", "text": "calm", "rid": "r2"})
        f = self.frame("results")
        self.assertEqual(f["items"], [])
        self.assertIn("asking the AI", f["off"])
        # and the bridge says the rules again until the room agrees (needs the room's own report to compare with)
        ytm.save_json(ytm.RELAY_STATUS, {"settings": dict(self.relay.settings), "members": [], "pending": []})
        ytm.relay_resync(self.host, {})
        self.assertTrue(self._wait(lambda: self.relay.settings["search"] is False and self.relay.settings["ask"] is False))

    def test_panel_keys_toggle_search_and_ai_off_on_off_on_and_the_guest_sees_each(self):
        class V:                                        # what the Jam panel reads
            jam_view, jam_presettings = {}, {}
        for key, field in (("4", "search"), ("3", "ask")):
            for want in (False, True, False, True):
                self.assertTrue(self._wait(lambda: ytm.jam_setting_values(V)[("search" if field == "search" else "ai")] is not None))
                step = ytm.jam_settings_step(V, key)
                ytm.jam_apply_settings(step)
                self.state(lambda f: f["settings"][field] is want)
                self.assertTrue(self._wait(lambda: (ytm.load_json(ytm.RELAY_STATUS) or {}).get("settings", {}).get(field) is want))
                self.assertIs(self.relay.settings[field], want)
                shown = ytm.jam_setting_values(V)
                self.assertIs(shown["search"] if field == "search" else (shown["ai"] == "host"), want)      # the panel shows the truth
                self.guest.search("calm", "r" + key + str(want))
                if want:
                    ytm.relay_resync(self.host, {})        # the host's kept choice agrees with the room: nothing is re-sent against it
                    self.assertTrue(self.frame("results", 8) is not None or field == "ask")
                elif field == "search":
                    self.assertIn("host turned search off", self.frame("error")["msg"])
        self.assertEqual(ytm.load_json(ytm.RELAY_WANT)["settings"], {"search": True, "ask": True})

    def test_vote_lock_search_and_ai_reach_the_guest_and_change_behaviour(self):
        ytm.jam_apply_settings({"vote": 75, "locked": True})
        st = self.state(lambda f: f["settings"]["vote"] == 75 and f["settings"]["locked"])
        self.assertEqual((st["settings"]["vote"], st["settings"]["locked"]), (75, True))
        ytm.jam_apply_settings({"search": False})
        self.state(lambda f: f["settings"]["search"] is False)
        self.guest.search("calm", "r1")
        self.assertIn("the host turned search off", self.frame("error")["msg"])
        ytm.jam_apply_settings({"ai": "guest"})
        st = self.state(lambda f: f["settings"]["ask"] is False)
        self.assertIs(st["settings"]["ask"], False)
        self.guest.ws.send_json({"t": "ask", "text": "calm", "rid": "r2"})
        self.assertIn("not taking requests", self.frame("error")["msg"])
        ytm.jam_apply_settings({"search": True, "ai": "host"})
        st = self.state(lambda f: f["settings"]["search"] and f["settings"]["ask"])
        self.assertTrue(st["settings"]["search"] and st["settings"]["ask"])

    def test_unconfirmed_change_is_an_error_not_applied(self):
        self.stop.set()
        self.t.join(3)                       # the bridge is gone: nobody confirms
        with self.assertRaises(ytm.YtmError) as cm:
            ytm.relay_push_settings({"locked": True}, wait=0.5)
        self.assertIn("did not confirm", str(cm.exception))

    def test_config_set_pushes_to_the_live_jam(self):
        self.assertIn("applied", ytm.jam_config_push("jam.vote", 80))
        st = self.state(lambda f: f["settings"]["vote"] == 80)
        self.assertEqual(st["settings"]["vote"], 80)
        self.assertIn("applied", ytm.jam_config_push("jam.insert", "next"))
        self.assertEqual(ytm.cfg_insert_mode(), "next")
        self.assertIsNone(ytm.jam_config_push("jam.latency", 5))


if __name__ == "__main__":
    unittest.main()
