"""Skip keys as votes in a jam, the jam strip on the main viewer screen, ytm restart and ytm reload."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import ytm  # noqa: E402
import ytm_jam  # noqa: E402
from test_view import CHILD, ViewPtyTests  # noqa: E402


class VoteUnit(unittest.TestCase):
    def test_skip_try_routes_by_role(self):
        with mock.patch.object(ytm, "relay_guest_joined", return_value=False), mock.patch.object(ytm, "sync_cfg", return_value={"device": "pc"}), \
                mock.patch.object(ytm, "sync_req", return_value={"skipped": False, "votes": 1, "needed": 2}) as req:
            with mock.patch.dict(ytm.JAM, {"role": "member"}):
                self.assertEqual(ytm.jam_skip_try(), "vote counted: 1 of 2 needed")
            self.assertEqual(req.call_args[0][1], "/v1/jam/skip")
            with mock.patch.dict(ytm.JAM, {"role": "host"}):
                self.assertIsNone(ytm.jam_skip_try())
            with mock.patch.dict(ytm.JAM, {"role": "none"}), mock.patch.dict(ytm.JAM_VIEW_CACHE, {}, clear=True):
                self.assertIsNone(ytm.jam_skip_try())
            req.return_value = {"skipped": True, "votes": 0, "needed": 2}
            with mock.patch.dict(ytm.JAM, {"role": "member"}):
                self.assertEqual(ytm.jam_skip_try(), "skipped")

    def test_public_guest_vote_goes_through_the_bridge_files(self):
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(ytm, "RELAY_GUEST_CMD", tmp / "cmd.json"), mock.patch.object(ytm, "RELAY_GUEST_STATUS", tmp / "st.json"), \
                mock.patch.object(ytm, "relay_guest_joined", return_value=True):
            def bridge():
                for _ in range(100):
                    c = ytm.load_json(tmp / "cmd.json")
                    if c:
                        ytm.save_json(tmp / "st.json", {"state": "joined", "vote_result": {"seq": c["seq"], "skipped": False, "n": 1, "needed": 3}})
                        return
                    time.sleep(0.05)
            t = threading.Thread(target=bridge)
            t.start()
            self.assertEqual(ytm.jam_skip_try(), "vote counted: 1 of 3 needed")
            t.join()

    def test_a_skip_frame_from_the_room_moves_the_player_on(self):
        """The room tells the host's bridge to skip once enough guests voted: relay_handle must run go_next (it once crashed
        with UnboundLocalError because of a function-local import)."""
        ran = threading.Event()
        with mock.patch.object(ytm, "go_next", ran.set):
            ytm.relay_handle(mock.Mock(), {"t": "skip"})
            self.assertTrue(ran.wait(3), "go_next never ran for a skip frame")

    def test_restart_with_nothing_playing_does_not_crash(self):
        with mock.patch.object(ytm, "daemon_alive", return_value=False):
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ytm.dispatch(["restart"])
            self.assertEqual((rc, buf.getvalue().strip()), (0, "nothing is playing"))
        with mock.patch.object(ytm, "daemon_alive", return_value=True), mock.patch.object(ytm, "ipc", side_effect=lambda c, *a, **k: True if c[1] == "idle-active" else None):
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                ytm.dispatch(["restart"])
            self.assertEqual(buf.getvalue().strip(), "nothing is playing")

    def test_reload_keeps_queue_track_position_and_pause(self):
        tmp = Path(tempfile.mkdtemp())
        calls, alive = [], {"up": True}

        def ipc(cmd, *a, **k):
            calls.append(cmd)
            if cmd[0] == "quit":
                alive["up"] = False
            if cmd[0] == "get_property":
                return {"idle-active": False, "playlist-pos": 2, "time-pos": 41.5, "pause": True}[cmd[1]]
        rows = [{"id": f"{i:011d}", "title": f"T{i}"} for i in range(4)]
        started = []
        with mock.patch.object(ytm, "RUN", tmp), mock.patch.object(ytm, "ipc", ipc), mock.patch.object(ytm, "daemon_alive", lambda: alive["up"]), \
                mock.patch.object(ytm, "queue_rows", lambda: rows), mock.patch.object(ytm, "ensure_daemon", lambda: alive.update(up=True)), \
                mock.patch.object(ytm, "mark_pause", lambda *a: None), \
                mock.patch.object(ytm, "start_session", lambda q, i, p, **k: started.append((len(q), i, p, k))):
            self.assertEqual(ytm.cmd_reload(), 0)
        self.assertIn(["quit"], calls)
        self.assertEqual(started, [(4, 2, 41.5, {"paused": True})])
        self.assertIn(["set_property", "pause", True], calls)


STUB_COMMON = r"""
P["posts"] = []; P["next"] = 0
ytm.go_next = lambda: (P.__setitem__("next", P["next"] + 1), dump())
ytm.jam_open_list = lambda: []
def fake_post(op, body=None):
    P["posts"].append([op, body]); dump()
    return {"role": "none"}
ytm.jam_post = fake_post
"""
MEMBER = STUB_COMMON + r"""
JV = {"role": "member", "code": "ABC234", "host": "server", "name": "Drive", "members": ["pc"], "pending": [], "queue": [],
      "state": {}, "index": 0, "settings": {"add": "everyone", "insert": "end", "ai": "host", "vote": 50, "locked": False},
      "skip_votes": 1, "skip_needed": 2}
ytm.sync_cfg = lambda: {"url": "http://127.0.0.1:9", "token": "t" * 32, "device": "pc"}
ytm.jam_get_view = lambda: ("pc", JV)
def sreq(m, path, body=None, t=4, cfg=None):
    P["posts"].append([path, body]); dump()
    return {"skipped": %(skipped)s, "votes": 1, "needed": 2}
ytm.sync_req = sreq
"""
HOST = STUB_COMMON + r"""
JV = {"role": "host", "code": "NEW123", "host": "pc", "name": "Party", "members": ["laptop"], "pending": ["mia"],
      "asks": [{"by": "laptop", "title": "Some Song", "id": "ccccccccccc"}], "queue": [], "state": {}, "index": 0,
      "settings": {"add": "everyone", "insert": "end", "ai": "host", "vote": 50, "locked": False}, "skip_votes": 1, "skip_needed": 2}
ytm.sync_cfg = lambda: {"url": "http://127.0.0.1:9", "token": "t" * 32, "device": "pc"}
ytm.jam_get_view = lambda: ("pc", JV)
"""
GUEST = STUB_COMMON + r"""
ytm.RELAY_GUEST_STATUS = ytm.RUN / "g.json"
ytm.save_json(ytm.RELAY_GUEST_STATUS, {"state": "joined", "votes": {"n": 1, "needed": 2, "mine": True}})
ytm.relay_guest_cfg = lambda: {"url": "https://x.trycloudflare.com", "code": "ABCDEF", "name": "g"}
ytm.relay_guest_vote = lambda wait=6.0: {"skipped": False, "votes": 1, "needed": 2}
ytm.sync_cfg = lambda: None
"""
PUBHOST = STUB_COMMON + r"""
ytm.RELAY_STATUS = ytm.RUN / "rs.json"
ytm.save_json(ytm.RELAY_STATUS, {"pending": [{"id": "g1", "name": "Bo"}], "members": [{"id": "g0", "name": "Ann"}],
              "settings": {"add": True, "review": True, "vote": 50, "locked": False}, "votes": {"n": 1, "needed": 2}})
ytm.RELAY_ASKS = ytm.RUN / "ra.json"
ytm.save_json(ytm.RELAY_ASKS, [{"id": "ddddddddddd", "title": "Calm", "artist": "Act", "by": "Ann"}])
ytm.relay_host_cfg = lambda: {"code": "PUB123", "url": "https://x.trycloudflare.com", "public_url": "https://abc-def.trycloudflare.com", "secret": "s"}
ytm.relay_decide = lambda item, yes: (P["posts"].append(["decide", item["kind"], yes]), dump(), "Accepted Bo")[2]
ytm.sync_cfg = lambda: None
"""
NOJAM = STUB_COMMON + r"""
ytm.sync_cfg = lambda: {"url": "http://127.0.0.1:9", "token": "t" * 32, "device": "pc"}
ytm.jam_get_view = lambda: ("pc", {"role": "none"})
"""


def child(stub, **fmt):
    return CHILD.replace("sys.exit(ytm.cmd_view([]))", (stub % fmt if fmt else stub) + "sys.exit(ytm.cmd_view([]))")


@unittest.skipUnless(sys.platform.startswith("linux"), "needs a pty")
class VotePyte(unittest.TestCase):
    def setUp(self):
        try:
            import pyte  # noqa: F401
        except ImportError:
            self.skipTest("pyte not installed")

    def run_screen(self, script, stub, cols=120, rows=30, **fmt):
        import pyte
        state, buf, _b, _a = ViewPtyTests.run_view(self, script, cols=cols, rows=rows, child=child(stub, **fmt))
        scr = pyte.Screen(cols, rows)
        pyte.ByteStream(scr).feed(buf.encode("utf-8"))
        return state, "\n".join(scr.display)

    def test_member_n_casts_a_vote_and_toasts_the_count(self):
        state, text = self.run_screen(["n", "q"], MEMBER, skipped="False")
        self.assertIn(["/v1/jam/skip", {"device": "pc"}], state["posts"])
        self.assertEqual(state["next"], 0)
        self.assertIn("vote counted: 1 of 2 needed", text)

    def test_member_n_toasts_skipped_when_it_fires(self):
        state, text = self.run_screen(["n", "q"], MEMBER, skipped="True")
        self.assertIn("skipped", text)
        self.assertEqual(state["next"], 0)

    def test_host_and_no_jam_n_skip_at_once(self):
        for stub, kw in ((HOST, {}), (NOJAM, {})):
            state, _text = self.run_screen(["n", "q"], stub)
            self.assertEqual(state["next"], 1)
            self.assertEqual([p for p in state["posts"] if "skip" in str(p[0])], [])

    def test_public_guest_n_votes(self):
        state, text = self.run_screen(["n", "q"], GUEST)
        self.assertEqual(state["next"], 0)
        self.assertIn("vote counted: 1 of 2 needed", text)

    def test_jam_panel_shows_the_open_vote(self):
        _state, text = self.run_screen(["J", "q"], MEMBER, skipped="False")
        self.assertIn("Skip vote open: 1 of 2 needed", text)

    def test_strip_as_local_host_at_three_widths_and_keys(self):
        for cols in (160, 120, 70):
            _s, text = self.run_screen(["q"], HOST, cols=cols)
            self.assertIn("HOSTING (local)", text, cols)
            self.assertIn("mia wants to join", text, cols)
            self.assertIn("skip vote: 1 of 2", text, cols)
            self.assertIn("add: everyone", text, cols)
        state, _t = self.run_screen(["y", "q"], HOST)
        self.assertIn(["accept", {"member": "mia"}], state["posts"])
        state, _t = self.run_screen(["x", "q"], HOST)
        self.assertIn(["decline", {"member": "mia"}], state["posts"])
        state, _t = self.run_screen(["z", "y", "q"], HOST)
        self.assertIn(["approve", {"member": "laptop", "on": True}], state["posts"])
        self.assertEqual(state["next"], 0)

    def test_strip_side_column_has_the_link_and_settings_lines(self):
        _s, text = self.run_screen(["q"], HOST, cols=160, rows=30)
        self.assertIn("ytm jam join NEW123", text)
        self.assertIn("lock: off", text)
        self.assertIn("AI requests: this computer", text)

    def test_public_host_strip_flash_toast_and_decide(self):
        for cols in (160, 120, 70):
            _s, text = self.run_screen(["q"], PUBHOST, cols=cols)
            self.assertIn("HOSTING (public)", text, cols)
            self.assertIn("Bo wants to join", text, cols)
        _s, text = self.run_screen(["q"], PUBHOST, cols=160)
        self.assertIn("abc-def.trycloudflare.com/r/PUB123", text)
        self.assertIn("add: approval", text)
        state, _t = self.run_screen(["y", "q"], PUBHOST)
        self.assertIn(["decide", "join", True], state["posts"])

    def test_strip_as_guest_and_off_switch(self):
        for cols in (160, 120, 70):
            _s, text = self.run_screen(["q"], GUEST, cols=cols)
            self.assertIn("LISTENING (public)", text, cols)
            self.assertIn("skip vote: 1 of 2", text, cols)
        _s, text = self.run_screen(["q"], HOST + "ytm.jam_strip_enabled = lambda: False\n")
        self.assertNotIn("HOSTING (local)", text)

    def test_no_strip_outside_a_jam(self):
        _s, text = self.run_screen(["q"], NOJAM)
        self.assertNotIn("JAM ", text)


if __name__ == "__main__":
    unittest.main()
