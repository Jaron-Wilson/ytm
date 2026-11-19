"""Public jams end to end against the local relay (no network beyond loopback): the host panel's waiting list, accept and decline
through the bridge, the CLI helpers, and a machine joining a public link as a guest."""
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
import ytm  # noqa: E402
import ytm_relay  # noqa: E402
import ytm_tunnel  # noqa: E402

VID, VID2 = "aaaaaaaaaaa", "bbbbbbbbbbb"
SECRET = "s3cret-" + "x" * 30
NAMES = ("SYNC_FILE", "RUN", "LOG", "RELAY_STATUS", "RELAY_ASKS", "RELAY_CMD", "RELAY_GUEST_STATUS")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ytm-pub-"))
        self.saved = {k: getattr(ytm, k) for k in NAMES}
        ytm.SYNC_FILE = self.tmp / "sync.json"
        ytm.RUN = self.tmp / "run"
        ytm.RUN.mkdir()
        ytm.LOG = ytm.RUN / "daemon.log"
        ytm.RELAY_STATUS, ytm.RELAY_ASKS, ytm.RELAY_CMD = ytm.RUN / "s.json", ytm.RUN / "a.json", ytm.RUN / "c.json"
        ytm.RELAY_GUEST_STATUS = ytm.RUN / "g.json"
        code = ytm_tunnel.new_code()
        self.relay = ytm_tunnel.LocalRelay(code, SECRET, {"approval": True, "add": True, "review": True, "listen": True, "vote": 50, "max": 10, "locked": False})
        self.relay.start()
        self.code, self.base = code, f"http://127.0.0.1:{self.relay.port}"
        self.host = ytm_relay.HostLink(self.base, code, SECRET)

        def done():
            self.host.close()
            self.relay.stop()
            for k, v in self.saved.items():
                setattr(ytm, k, v)
            shutil.rmtree(self.tmp, ignore_errors=True)
        self.addCleanup(done)

    def pump(self, until, seconds=6.0):
        """Run what the bridge does with host frames until `until()` is true."""
        end = time.time() + seconds
        while time.time() < end and not until():
            f = self.host.next_frame(0.3)
            if f:
                ytm.relay_handle(self.host, f)
        return until()


class HostPanelState(Base):
    def test_request_reaches_the_waiting_list_and_accept_lets_the_guest_in(self):
        g = ytm_relay.GuestLink(self.base, self.code)
        g.hello("Mia")
        self.assertTrue(self.pump(lambda: any(w["kind"] == "join" for w in ytm.relay_waiting())))
        w = ytm.relay_waiting()[0]
        self.assertEqual((w["kind"], w["name"]), ("join", "Mia"))
        self.assertIn("Mia wants to join", ytm.relay_waiting_text(w))
        self.assertIn("Accepted Mia", ytm.relay_decide(w, True))
        ytm.relay_apply_cmd(self.host)
        j = g.wait_joined(5)
        self.assertEqual(j.get("t"), "joined")
        self.assertTrue(self.pump(lambda: [m.get("name") for m in ytm.relay_members()] == ["Mia"]))
        self.assertEqual(ytm.relay_waiting(), [])
        g.close()

    def test_decline_and_pick_by_name(self):
        g = ytm_relay.GuestLink(self.base, self.code)
        g.hello("Bo")
        self.assertTrue(self.pump(lambda: ytm.relay_waiting()))
        who = ytm.relay_pick("bo", "accept")
        self.assertEqual(who["name"], "Bo")
        self.assertEqual(ytm.relay_pick("1", "decline")["name"], "Bo")
        with self.assertRaises(ytm.YtmError):
            ytm.relay_pick("nobody", "accept")
        ytm.relay_decide(ytm.relay_waiting()[0], False)
        ytm.relay_apply_cmd(self.host)
        self.assertEqual(g.wait_joined(5).get("t"), "denied")
        g.close()

    def test_song_request_and_drop(self):
        g = ytm_relay.GuestLink(self.base, self.code)
        g.hello("Cy")
        self.assertTrue(self.pump(lambda: ytm.relay_waiting()))
        ytm.relay_decide(ytm.relay_waiting()[0], True)
        ytm.relay_apply_cmd(self.host)
        g.wait_joined(5)
        g.add(VID2, "Song B", "Band")
        self.assertTrue(self.pump(lambda: any(w["kind"] == "add" for w in ytm.relay_waiting())))
        w = [x for x in ytm.relay_waiting() if x["kind"] == "add"][0]
        self.assertIn("Cy asks to add: Song B - Band", ytm.relay_waiting_text(w))
        self.assertIn("Dropped", ytm.relay_decide(w, False))
        ytm.relay_apply_cmd(self.host)
        self.assertEqual([x for x in ytm.relay_waiting() if x["kind"] == "add"], [])
        g.close()


class Links(unittest.TestCase):
    def test_parse(self):
        ok = ytm.parse_public_link("https://tale-seating-depends-bobby.trycloudflare.com/r/nb5ff872a2b6")
        self.assertEqual(ok, ("https://tale-seating-depends-bobby.trycloudflare.com", "nb5ff872a2b6"))
        self.assertEqual(ytm.parse_public_link("https://relay.example.workers.dev/r/abc234def567/"), ("https://relay.example.workers.dev", "abc234def567"))
        self.assertEqual(ytm.parse_public_link("http://127.0.0.1:8123/r/abc234def567"), ("http://127.0.0.1:8123", "abc234def567"))
        for bad in ("http://evil.example/r/abc234def567", "https://x.example/room/abc234def567", "https://u:p@x.example/r/abc234def567",
                    "https://x.example/r/abc234def567?x=1", "abc234def567", "ftp://x.example/r/abc234def567", "https://x.example/r/a"):
            self.assertIsNone(ytm.parse_public_link(bad), bad)


class GuestBridge(Base):
    def test_a_machine_joins_a_link_and_follows(self):
        ytm.SYNC_FILE.write_text(json.dumps({"relay_guest": {"url": self.base, "code": self.code, "name": "laptop"}}))
        calls = []
        saved = (ytm.jam_follow, ytm.jam_apply_role)
        ytm.jam_follow = lambda view, props: calls.append(view)
        ytm.jam_apply_role = lambda view, props: calls.append(("role", view.get("role")))
        self.addCleanup(lambda: (setattr(ytm, "jam_follow", saved[0]), setattr(ytm, "jam_apply_role", saved[1]), ytm.JAM.update(relay_guest=False)))
        threading.Thread(target=ytm.relay_guest_thread, args=({},), daemon=True).start()
        # the host sees a join request and accepts it
        self.assertTrue(self.pump(lambda: ytm.relay_waiting()))
        self.assertEqual(ytm.relay_waiting()[0]["name"], "laptop")
        ytm.relay_decide(ytm.relay_waiting()[0], True)
        ytm.relay_apply_cmd(self.host)
        self.host.publish({"vid": VID, "title": "Host song", "pos": 12.0, "dur": 200.0, "state": "playing", "idx": 0,
                           "t": int(time.time() * 1000)}, [{"id": VID, "title": "Host song"}, {"id": VID2, "title": "Next"}])
        end = time.time() + 8
        while time.time() < end and not any(isinstance(c, dict) for c in calls):
            self.host.next_frame(0.2)
            time.sleep(0.2)
        views = [c for c in calls if isinstance(c, dict)]
        self.assertTrue(views, calls)
        self.assertEqual([q["id"] for q in views[-1]["queue"]], [VID, VID2])
        self.assertEqual(views[-1]["state"]["state"], "playing")
        self.assertEqual(json.loads(ytm.RELAY_GUEST_STATUS.read_text())["state"], "joined")
        self.assertTrue(ytm.relay_guest_cfg().get("token"))               # kept for reconnecting
        ytm.relay_guest_set(None)                                          # ytm jam leave
        end = time.time() + 6
        while time.time() < end and ("role", "none") not in calls:
            time.sleep(0.2)
        self.assertIn(("role", "none"), calls)


class JoinCommand(Base):
    def test_ytm_jam_join_link_waits_for_the_host_and_reports_joined(self):
        saved = (ytm.ensure_daemon, ytm.jam_follow, ytm.jam_apply_role, ytm.sync_cfg)
        ytm.ensure_daemon = lambda: threading.Thread(target=ytm.relay_guest_thread, args=({},), daemon=True).start()
        ytm.jam_follow = ytm.jam_apply_role = lambda *a: None
        ytm.sync_cfg = lambda: None
        self.addCleanup(lambda: (setattr(ytm, "ensure_daemon", saved[0]), setattr(ytm, "jam_follow", saved[1]),
                                 setattr(ytm, "jam_apply_role", saved[2]), setattr(ytm, "sync_cfg", saved[3]), ytm.JAM.update(relay_guest=False),
                                 ytm.relay_guest_set(None)))
        res = {}

        def run():
            try:
                res["rc"] = ytm.cmd_jam(["join", f"{self.base}/r/{self.code}"])
            except ytm.YtmError as exc:
                res["err"] = str(exc)
        t = threading.Thread(target=run)
        t.start()
        self.assertTrue(self.pump(lambda: ytm.relay_waiting(), 10))
        ytm.relay_decide(ytm.relay_waiting()[0], True)
        ytm.relay_apply_cmd(self.host)
        t.join(15)
        self.assertEqual(res.get("rc"), 0, res)

    def test_declined_is_an_error(self):
        saved = (ytm.ensure_daemon, ytm.sync_cfg)
        ytm.ensure_daemon = lambda: threading.Thread(target=ytm.relay_guest_thread, args=({},), daemon=True).start()
        ytm.sync_cfg = lambda: None
        self.addCleanup(lambda: (setattr(ytm, "ensure_daemon", saved[0]), setattr(ytm, "sync_cfg", saved[1]), ytm.relay_guest_set(None)))
        res = {}

        def run():
            try:
                ytm.cmd_jam(["join", f"{self.base}/r/{self.code}"])
            except ytm.YtmError as exc:
                res["err"] = str(exc)
        t = threading.Thread(target=run)
        t.start()
        self.assertTrue(self.pump(lambda: ytm.relay_waiting(), 10))
        ytm.relay_decide(ytm.relay_waiting()[0], False)
        ytm.relay_apply_cmd(self.host)
        t.join(15)
        self.assertIn("declined", res.get("err", ""))
        self.assertIsNone(ytm.relay_guest_cfg())


if __name__ == "__main__":
    unittest.main()
