"""Remote viewing logic, control commands and the service's whitelist (stubbed, no network)."""
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm  # noqa: E402
import ytm_sync  # noqa: E402


def sess(**kw):
    q = [{"id": f"{i:011d}", "title": f"Song {i} - Band"} for i in range(1, 5)]
    d = {"state": "playing", "queue": q, "index": 1, "position": 30.0, "duration": 200.0, "updated": 1000.0, "daemon_up": True}
    d.update(kw)
    return d


class RemoteDisplayTests(unittest.TestCase):
    def view(self, devs, ext=(), fetched=5000.0, svc_now=1010.0):
        V = ytm.ViewState("pc")
        V.all = (svc_now, devs, "me", list(ext), fetched)
        return V

    def test_position_interpolates_from_the_service_clock(self):
        V = self.view({"pc": sess()})
        d = ytm.remote_display(V, 5002.0)            # 2 s after the fetch; the session was updated 10 + 2 s ago on the service clock
        self.assertAlmostEqual(d["pos"], 30 + 12, places=3)
        self.assertEqual((d["title"], d["next"], d["index"], d["count"]), ("Song 2 - Band", "Song 3 - Band", 1, 4))
        self.assertEqual(d["header"], "viewing: pc (remote)")
        self.assertTrue(d["queue"][1]["current"])

    def test_paused_does_not_advance_and_taken_is_shown(self):
        V = self.view({"pc": sess(state="paused", taken_by="laptop")})
        d = ytm.remote_display(V, 5100.0)
        self.assertEqual(d["pos"], 30.0)
        self.assertEqual((d["kind"], d["by"]), ("taken", "laptop"))

    def test_optimistic_pause_until_the_next_fetch(self):
        V = self.view({"pc": sess()})
        V.ov = {"t": 5001.0, "state": "paused", "pos": 41.0}
        self.assertEqual(ytm.remote_display(V, 5001.5)["status"], "paused")
        V.all = (1020.0, {"pc": sess(state="paused", position=41.0, updated=1019.0)}, "me", [], 5003.0)
        self.assertEqual(ytm.remote_display(V, 5003.5)["status"], "paused")

    def test_external_session_has_no_queue_and_only_pause(self):
        x = {"device": "pc", "label": "pc (browser: Chrome)", "title": "T", "artist": "A", "state": "playing", "position": 10, "duration": 100,
             "updated": 1000.0, "vid": "a" * 11, "pausable": True, "key": "k", "kind": "browser"}
        d = ytm.remote_display(self.view({}, [x]), 5000.0)
        self.assertEqual((d["title"], d["vid"]), ("T - A", "a" * 11))
        self.assertIn("not available", d["noqueue"])
        self.assertIn("m mix  ", d["disabled"])

    def test_unknown_device_and_not_connected(self):
        V = ytm.ViewState("nobody")
        self.assertIn("connecting", ytm.remote_display(V, 1.0)["note"])
        V.all = (1.0, {}, "me", [], 1.0)
        self.assertIn("no session", ytm.remote_display(V, 1.0)["note"])


class CtlTests(unittest.TestCase):
    def test_service_whitelist(self):
        c = ytm_sync.clean_ctl({"op": "seek", "value": -10, "by": "laptop", "n": "3"})
        self.assertEqual((c["op"], c["value"], c["n"]), ("seek", -10.0, 3))
        self.assertEqual(ytm_sync.clean_ctl({"op": "rm -rf"}), {})
        self.assertEqual(ytm_sync.clean_ctl({"op": "add", "vid": "not an id"}), {})
        self.assertEqual(ytm_sync.clean_ctl({"op": "add", "vid": "a" * 11, "title": "T" * 500})["title"], "T" * 200)
        self.assertEqual(ytm_sync.clean_ctl({"op": "jump", "n": "x"}), {})

    def test_daemon_runs_ops_with_the_origin_in_the_pause_reason(self):
        calls, marks = [], []
        old = (ytm.ipc, ytm.mark_pause, ytm.load)
        ytm.ipc = lambda cmd, *a, **k: calls.append(cmd) or (False if cmd[1:2] in (["pause"], ["idle-active"]) else 0 if cmd[1:2] == ["playlist-count"] else None)
        ytm.mark_pause = marks.append
        try:
            ytm.run_ctl({"op": "pause", "by": "laptop"})
            self.assertEqual(marks, ["remote: remote view on laptop"])
            ytm.run_ctl({"op": "jump", "n": 3})
            self.assertIn(["playlist-play-index", 3], calls)
            ytm.run_ctl({"op": "move", "n": 1, "to": 3})
            self.assertIn(["playlist-move", 1, 3], calls)
            ytm.run_ctl({"op": "vol", "value": -5})
            self.assertIn(["add", "volume", -5.0], calls)
            ytm.run_ctl({"op": "seek", "value": 10, "local": True})
            self.assertIn(["seek", 10.0], calls)
            self.assertEqual(ytm.why_kind("remote: remote view on laptop"), ("paused", ""))
        finally:
            ytm.ipc, ytm.mark_pause, ytm.load = old


if __name__ == "__main__":
    unittest.main()
