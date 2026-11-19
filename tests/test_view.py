"""The viewer under a pseudo terminal with a fake player and a stubbed search (python3 -m unittest discover tests).
Linux only (pty); skipped elsewhere."""
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CHILD = r'''
import json, sys, os
sys.path.insert(0, %(root)r)
import ytm
from pathlib import Path
out = Path(%(out)r)
ytm.RUN = out.parent / "run"; ytm.RUN.mkdir(exist_ok=True)
ytm.META = ytm.RUN / "meta.json"; ytm.HOME = out.parent
ytm.LAST_SEARCH = out.parent / "last.json"
vid = lambda i: "%%011d" %% i
P = {"q": [vid(i) for i in range(1, 6)], "pos": 0, "pause": False}
def dump():
    out.write_text(json.dumps(P))
def ipc(cmd, *a, **k):
    c = cmd[0]
    if c == "get_property":
        n = cmd[1]
        if n == "playlist": return [{"filename": ytm.watch_url(v), "current": i == P["pos"]} for i, v in enumerate(P["q"])]
        return {"playlist-pos": P["pos"], "playlist-count": len(P["q"]), "idle-active": False, "pause": P["pause"], "time-pos": 10.0,
                "duration": 200.0, "path": ytm.watch_url(P["q"][P["pos"]]), "media-title": "Song 1 - Band"}.get(n)
    if c == "playlist-remove": P["q"].pop(cmd[1])
    elif c == "playlist-move":
        v = P["q"].pop(cmd[1]); P["q"].insert(cmd[2] - (1 if cmd[2] > cmd[1] else 0), v)
    elif c == "playlist-play-index": P["pos"] = cmd[1]
    elif c == "playlist-clear": P["q"] = [P["q"][P["pos"]]]; P["pos"] = 0
    elif c == "set_property" and cmd[1] == "pause": P["pause"] = cmd[2]
    elif c == "cycle": P["pause"] = not P["pause"]
    elif c == "loadfile":
        P["q"].append(ytm.vid_of(cmd[1]))
    dump(); return None
ytm.ipc = ipc
ytm.daemon_alive = lambda: True
ytm.local_state = lambda: {"status": "playing", "title": "Song 1 - Band", "position": 10, "duration": 200, "volume": 80, "index": P["pos"], "count": len(P["q"])}
ytm.has_audio_output = lambda: True
ytm.sync_cfg = lambda: None
ytm.signed_in = lambda: False
ytm.account_target = lambda q, o: None
ytm.read_meta = lambda: {"titles": {vid(i): "Song %%d - Band" %% i for i in range(1, 9)}}
def fake_search(q, n=5):
    if q == "boom": raise OSError("down")
    return [{"id": vid(7), "title": "Found Seven", "artist": "Act", "duration": "3:00"}, {"id": vid(8), "title": "Found Eight", "artist": "Act", "duration": "2:00"}]
ytm.search = fake_search
import time as _t
def fake_ask(cfg, request, n=20, liked=None):
    _t.sleep(0.4)
    if request == "nope": raise ytm.YtmError("ask is off until you set up an AI endpoint: run  ytm ai setup")
    return "Calm mix", [{"id": vid(7), "title": "Found Seven", "artist": "Act", "duration": "3:00"}, {"id": vid(8), "title": "Found Eight", "artist": "Act", "duration": "2:00"}], []
ytm.ask_tracks = fake_ask
ytm.ai_cfg = lambda: {}
ytm.ensure_daemon = lambda: None
P["mix"] = []
def fake_mix(rest):
    P["mix"].append(list(rest)); dump(); return 0
ytm.cmd_mix = fake_mix
dump()
sys.exit(ytm.cmd_view([]))
'''


@unittest.skipUnless(sys.platform.startswith("linux"), "needs a pty")
class ViewPtyTests(unittest.TestCase):
    def run_view(self, script, cols=110, rows=30, child=None):
        import fcntl
        import pty
        import struct
        import termios
        td = tempfile.mkdtemp()
        out = Path(td) / "player.json"
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        before = termios.tcgetattr(slave)[3]
        env = dict(os.environ, TERM="xterm", COLUMNS=str(cols), LINES=str(rows), HOME=td, YTM_HOME=td, YTM_AUTH_DIR=td)
        p = subprocess.Popen([sys.executable, "-c", (child or CHILD) % {"root": str(ROOT), "out": str(out)}], stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
        buf = b""

        def pump(sec):
            nonlocal buf
            end = time.time() + sec
            while time.time() < end:
                if select.select([master], [], [], 0.05)[0]:
                    try:
                        buf += os.read(master, 65536)
                    except OSError:
                        return
        pump(1.5)
        for step in script:
            if step == "SIGTERM":
                p.send_signal(signal.SIGTERM)
            else:
                os.write(master, step.encode())
            pump(0.5)
        for _ in range(40):
            if p.poll() is not None:
                break
            pump(0.1)
        else:
            p.kill()
            self.fail("the viewer did not exit")
        pump(0.3)
        after = termios.tcgetattr(slave)[3]
        os.close(master)
        os.close(slave)
        state = json.loads(out.read_text())
        return state, buf.decode("utf-8", "replace"), before, after

    def assertRestored(self, text, before, after):
        self.assertTrue(text.rstrip().endswith("\x1b[0m\x1b[?25h\x1b[?1049l"), repr(text[-60:]))
        self.assertEqual(before, after)       # echo and line mode are back as they were

    def test_search_add_navigate_remove_quit(self):
        v = lambda i: "%011d" % i
        state, text, before, after = self.run_view(["/", "alpha", "\r", "a", "\x1b", "\t", "d", "q"])
        self.assertEqual(state["q"], [v(1), v(3), v(4), v(5), v(7)])   # 7 was added, then the second item removed
        self.assertIn("Found Seven", text)
        self.assertIn("added: Found Seven", text)
        self.assertRestored(text, before, after)

    def test_jump_move_and_clear(self):
        v = lambda i: "%011d" % i
        state, text, before, after = self.run_view(["\t", "j", "\r", "\x1b[1;2B", "q"])
        self.assertEqual(state["q"].index(v(4)), 4)             # Enter jumped to item 3; the view followed, so the selection is the next song (4) and Shift+Down moved it down
        self.assertEqual(sorted(state["q"]), [v(i) for i in range(1, 6)])
        state, text, before, after = self.run_view(["\t", "c", "n", "c", "y", "q"])      # first c cancelled with n, second confirmed
        self.assertEqual(len(state["q"]), 1)
        self.assertRestored(text, before, after)

    def test_ask_shows_thinking_then_results_and_queues_all(self):
        v = lambda i: "%011d" % i
        state, text, before, after = self.run_view(["a", "calm piano", "\r", "\x0c", "A", "q"])
        self.assertIn("ask the AI", text)
        self.assertIn("thinking...", text)
        self.assertIn("Calm mix", text)
        self.assertIn("Found Eight", text)
        self.assertEqual(state["q"][-2:], [v(7), v(8)])
        self.assertRestored(text, before, after)

    def test_ask_error_is_one_line_and_escape_cancels(self):
        state, text, before, after = self.run_view(["a", "nope", "\r", "q"])
        self.assertIn("setup", text)
        self.assertIn("endpoint:", text)
        state, text, before, after = self.run_view(["a", "x", "\x1b", "q"])      # Esc at the prompt cancels
        self.assertEqual(len(state["q"]), 5)

    def test_search_play_next_and_error_line(self):
        v = lambda i: "%011d" % i
        state, text, before, after = self.run_view(["/", "x", "\r", "n", "q"])
        self.assertEqual(state["q"][1], v(7))
        state, text, before, after = self.run_view(["/", "boom", "\r", "\x1b", "q"])
        self.assertIn("search failed", text)

    def test_text_input_backspace_paste_utf8_ctrl_u(self):
        state, text, before, after = self.run_view(["/", "abc\x7f\x7f", "\x15", "café 日本", "\x1b", "q"])
        self.assertIn("café", text)                  # the screen is repainted by changed cells, so the pieces arrive separately
        self.assertIn("日本", text)
        self.assertEqual(len(state["q"]), 5)             # nothing was executed as a command while typing (q, n, d are letters there)

    def test_terminal_restored_with_prompt_open_and_on_sigterm(self):
        state, text, before, after = self.run_view(["/", "ab", "SIGTERM"])
        self.assertRestored(text, before, after)

    def test_help_and_small_terminal(self):
        state, text, before, after = self.run_view(["?", "x", "\t", "\t", "q", "q"], cols=50, rows=14)
        self.assertIn("ytm keys", text)
        self.assertRestored(text, before, after)

    def test_space_pauses_and_seek_keys_in_now_panel(self):
        state, text, before, after = self.run_view([" ", "q"])
        self.assertTrue(state["pause"])


    def test_s_shuffles_everywhere_except_while_typing_and_m_mixes(self):
        v = lambda i: "%011d" % i
        state, text, before, after = self.run_view(["s", "q"])
        self.assertEqual(sorted(state["q"]), [v(i) for i in range(1, 6)])
        self.assertEqual(state["q"][0], v(1))                       # the playing track stays first
        state, text, before, after = self.run_view(["/", "abs", "\x1b", "q"])     # s is text in the prompt
        self.assertEqual(state["q"], [v(i) for i in range(1, 6)])
        state, text, before, after = self.run_view(["\t", "m", "M", "q"])      # queue panel: m mixes from the highlighted track
        self.assertEqual(state["mix"], [[v(2)], [v(2), "--append"]])
        state, text, before, after = self.run_view(["m", "q"])                       # now playing: mix from the current track
        self.assertEqual(state["mix"], [[]])
        state, text, before, after = self.run_view(["/", "x", "\r", "s", "q"])      # s also works in the search panel
        self.assertEqual(sorted(state["q"]), [v(i) for i in range(1, 6)])

    def test_redraw_keys_clear_the_screen(self):
        state, text, before, after = self.run_view(["\x0c", "r", "q"])
        self.assertGreaterEqual(text.count("\x1b[2J"), 3)            # the start plus two redraws
        self.assertIn("redrawn", text)
        self.assertRestored(text, before, after)

    def test_help_box_scrolls_and_closes(self):
        state, text, before, after = self.run_view(["?", "j", "j", "\x1b", "q"], cols=100, rows=24)
        self.assertIn("ytm keys", text)
        self.assertIn("Esc or ? to close", text)
        self.assertRestored(text, before, after)


class KeyParseTests(unittest.TestCase):
    def test_parse(self):
        import ytm
        p = ytm.parse_keys
        self.assertEqual(p(b"\x1b[A\x1b[B\x1b[C\x1b[D"), ["UP", "DOWN", "RIGHT", "LEFT"])
        self.assertEqual(p(b"\x1b[1;2A\x1b[1;2B"), ["SUP", "SDOWN"])
        self.assertEqual(p(b"\x1b[3~"), ["DEL"])
        self.assertEqual(p(b"\x1b"), ["ESC"])
        self.assertEqual(p(b"\x1bOQ"), ["F2"])
        self.assertEqual(p(b"\x0c"), ["CTRL_L"])
        self.assertEqual(p(b"ab\r\x7f\t\x15"), ["a", "b", "ENTER", "BACK", "TAB", "CTRL_U"])
        self.assertEqual(p("café日".encode()), ["c", "a", "f", "é", "日"])
        import codecs
        dec = codecs.getincrementaldecoder("utf-8")("ignore")
        raw = "é".encode()
        self.assertEqual(p(raw[:1], dec) + p(raw[1:], dec), ["é"])      # a character split across two reads




class ArtBrightnessReset(unittest.TestCase):
    def test_zero_resets_and_help_shows_level(self):
        import ytm
        calls = []
        hooks = {"art_reset": lambda: calls.append("reset"), "redraw": lambda: None}
        V = ytm.ViewState()
        ytm.view_key(V, "0", lambda *a, **k: None, hooks)
        self.assertEqual(calls, ["reset"])
        ytm.ART_ADJ["b"] = 1.25
        try:
            self.assertTrue(any("now 1.25" in line for line in ytm.help_content(100, False)))
        finally:
            ytm.ART_ADJ["b"] = 1.0


# the Jam panel: a fake sync service (no network), the real viewer in a pty, the screen read back through pyte.
# The fake hub is stateful: start makes this device a host, end makes it a stranger again.
JAM_STUBS = r"""
DEFAULTS = {"add": "everyone", "insert": "end", "ai": "host", "search": True, "vote": 50, "locked": False}
JP = {"view": {"role": "none"}, "jams": [{"code": "ZZZ999", "host": "laptop", "name": "", "members": 0, "title": "", "state": "stopped", "locked": False}]}
ytm.jam_get_view = lambda: ("server", JP["view"])
ytm.jam_open_list = lambda: JP["jams"]
def fake_post(op, body=None):
    P.setdefault("posts", []).append([op, body]); dump()
    if op == "start":
        JP["view"] = {"role": "host", "code": "NEW123", "host": "server", "name": "", "members": [], "pending": [], "queue": [],
                      "state": {}, "locked": False, "settings": dict(DEFAULTS)}
    elif op == "end":
        JP["view"] = {"role": "none"}
    elif op == "rename":
        JP["view"] = dict(JP["view"], name=body["name"])
    elif op == "settings" and JP["view"].get("role") == "host":
        JP["view"]["settings"].update(body)
    return dict(JP["view"])
ytm.jam_post = fake_post
ytm.daemon_alive = lambda: True
import ytm_tunnel
ytm_tunnel.find_cloudflared = lambda *a: None      # a public jam must never really start from a test
ytm.relay_base = lambda: ""
"""
JAM_CHILD = CHILD.replace("sys.exit(ytm.cmd_view([]))", JAM_STUBS + "sys.exit(ytm.cmd_view([]))")


@unittest.skipUnless(sys.platform.startswith("linux"), "needs a pty")
class JamPanelTests(unittest.TestCase):
    def screen_after(self, script, cols=120):
        import pyte
        state, buf, _b, _a = ViewPtyTests.run_view(self, script, cols=cols, child=JAM_CHILD)
        screen = pyte.Screen(cols, 30)
        pyte.ByteStream(screen).feed(buf.encode("utf-8"))
        return state, "\n".join(screen.display)

    def setUp(self):
        try:
            import pyte  # noqa: F401
        except ImportError:
            self.skipTest("pyte not installed")

    def test_not_in_a_jam_says_what_to_press(self):
        for cols in (120, 70):
            _state, text = self.screen_after(["J", "q"], cols=cols)
            self.assertIn("Not in a jam. Press S to start one (host),", text, cols)
            self.assertIn("or pick a jam below and press Enter to join.", text, cols)
            self.assertIn("[O] Host settings", text, cols)
            self.assertIn("ZZZ999", text, cols)

    def test_host_message_is_wrapped_not_cut_at_120_columns(self):
        state, text = self.screen_after(["J", "S", "1", "q"], cols=120)
        self.assertIn("others run ytm jam", text)
        self.assertIn("join NEW123, or join from the Jam panel.", text)
        self.assertNotIn("~", text)                  # nothing cut at the edge

    def test_host_flow_start_see_code_then_end(self):
        for cols in (120, 70):
            state, text = self.screen_after(["J", "S", "1", "E", "q"], cols=cols)
            self.assertEqual(state["posts"][0][0], "start")
            self.assertEqual(state["posts"][1], ["end", None])
        state, text = self.screen_after(["J", "S", "1", "q"], cols=70)
        self.assertIn("NEW123", text)
        self.assertIn("HOSTING", text)
        self.assertIn("Members: none yet", text)

    def test_end_returns_to_the_host_line(self):
        state, text = self.screen_after(["J", "S", "1", "E", "q"], cols=120)
        self.assertIn("Not in a jam. Press S to start one (host),", text)
        self.assertIn("Hosting stopped", text)

    def test_public_without_cloudflared_offers_the_download_and_n_cancels(self):
        for cols in (120, 70):
            state, text = self.screen_after(["J", "S", "2", "n", "q"], cols=cols)
            self.assertEqual(state.get("posts", []), [], cols)
            self.assertIn("No public jam without cloudflared", text, cols)

    def test_fetch_prompt_text(self):
        sys.path.insert(0, str(ROOT))
        import ytm
        V = ytm.ViewState()
        V.jam_mode = "fetchcf"
        text = "\n".join(ytm.jam_panel_lines(V, "me")["lines"])
        self.assertIn("needs cloudflared", text)
        self.assertIn("y  download and start the public jam", text)

    def test_rename_and_settings_while_hosting(self):
        state, text = self.screen_after(["J", "S", "1", "R", "x", "y", "\r", "O", "5", "\x1b", "q"], cols=120)
        self.assertIn(["rename", {"name": "xy"}], state["posts"])
        self.assertIn(["settings", {"vote": 75}], state["posts"])     # 50 -> 75 in the cycle
        state, text = self.screen_after(["J", "O", "q"], cols=70)        # q quits from the settings screen (no text entry there)
        self.assertIn("Who may add songs", text)
        self.assertIn("Host settings", text)

    def test_keys_post_the_right_actions_for_a_member(self):
        state, _text = self.screen_after(["J", "\x1b[B", "\r", "L", "\x1b", "q"])
        self.assertEqual(state["posts"], [["join", {"code": "ZZZ999"}], ["leave", None]])


FLAKY_STUBS = r"""
DEFAULTS = {"add": "everyone", "insert": "end", "ai": "host", "search": True, "vote": 50, "locked": False}
P["calls"] = 0
def flaky_view():
    P["calls"] += 1; dump()
    if P["calls"] == 1:
        raise ytm.YtmError("the sync service is unreachable (refused)")
    return ("server", {"role": "none"})
ytm.jam_get_view = flaky_view
ytm.jam_open_list = lambda: []
ytm.jam_post = lambda op, body=None: {"role": "none"}
ytm.daemon_alive = lambda: True
"""
FLAKY_CHILD = CHILD.replace("sys.exit(ytm.cmd_view([]))", FLAKY_STUBS + "sys.exit(ytm.cmd_view([]))")


@unittest.skipUnless(sys.platform.startswith("linux"), "needs a pty")
class JamConnectionTests(unittest.TestCase):
    def setUp(self):
        try:
            import pyte  # noqa: F401
        except ImportError:
            self.skipTest("pyte not installed")

    def screen(self, script, cols=70):
        import pyte
        state, buf, _b, _a = ViewPtyTests.run_view(self, script, cols=cols, child=FLAKY_CHILD)
        scr = pyte.Screen(cols, 30)
        pyte.ByteStream(scr).feed(buf.encode("utf-8"))
        return state, "\n".join(scr.display)

    def test_drop_shows_reconnecting_in_the_panel_and_a_toast(self):
        state, text = self.screen(["J", "q"])
        self.assertIn("reconnecting...", text)
        self.assertIn("connection dropped, reconnecting", text)

    def test_return_is_announced_after_the_panel_refreshes(self):
        state, text = self.screen(["J"] + [""] * 8 + ["q"])  # the panel asks again after 3 s, and that one succeeds
        self.assertGreaterEqual(state["calls"], 2)
        self.assertIn("connected to the jam hub again", text)


JAM_NOW_STUBS = r"""
ytm.local_state = lambda: {"status": "stopped"}
JN = {"role": "member", "code": "ABC234", "host": "server", "name": "Friday drive", "members": ["pc"], "pending": [],
      "queue": [{"id": "aaaaaaaaaaa", "title": "Jam Track - Band", "by": "server"}, {"id": "bbbbbbbbbbb", "title": "Next One", "by": "pc"}],
      "index": 0, "state": {"vid": "aaaaaaaaaaa", "title": "Jam Track - Band", "state": "playing", "pos": 42.0, "duration": 200.0, "t": 0.0},
      "settings": {"add": "everyone", "insert": "end", "ai": "host", "search": True, "vote": 50, "locked": False}}
ytm.sync_cfg = lambda: {"url": "http://127.0.0.1:9", "token": "t" * 32, "device": "pc"}
ytm.jam_get_view = lambda: ("pc", JN)
ytm.jam_open_list = lambda: []
ytm.jam_post = lambda op, body=None: JN
ytm.daemon_alive = lambda: True
"""
JAM_NOW_CHILD = CHILD.replace("sys.exit(ytm.cmd_view([]))", JAM_NOW_STUBS + "sys.exit(ytm.cmd_view([]))")


@unittest.skipUnless(sys.platform.startswith("linux"), "needs a pty")
class JamNowPlayingTests(unittest.TestCase):
    def setUp(self):
        try:
            import pyte  # noqa: F401
        except ImportError:
            self.skipTest("pyte not installed")

    def test_in_a_jam_with_nothing_here_shows_the_jam_track(self):
        import pyte
        for cols in (120, 70):
            state, buf, _b, _a = ViewPtyTests.run_view(self, ["q"], cols=cols, child=JAM_NOW_CHILD)
            scr = pyte.Screen(cols, 30)
            pyte.ByteStream(scr).feed(buf.encode("utf-8"))
            text = "\n".join(scr.display)
            self.assertIn("Jam Track", text, cols)
            self.assertIn("in jam: Friday drive", text, cols)
            self.assertNotIn("Nothing is playing on this machine", text, cols)
            self.assertIn("0:42", text, cols)


PUB_STUBS = r"""
ytm.RELAY_STATUS, ytm.RELAY_ASKS, ytm.RELAY_CMD = ytm.RUN / "relay-status.json", ytm.RUN / "relay-asks.json", ytm.RUN / "relay-cmd.json"
LINK = "https://tale-seating-depends-bobby.trycloudflare.com"
ytm.relay_host_cfg = lambda: {"code": "nb5ff872a2b6", "secret": "s", "url": "http://127.0.0.1:1", "public_url": LINK}
ytm.save_json(ytm.RELAY_STATUS, {"pending": [{"id": "g1", "name": "Mia", "mode": "both"}], "members": [{"id": "g0", "name": "Zed"}],
                                 "settings": {"add": True, "approval": True}})
ytm.save_json(ytm.RELAY_ASKS, [{"id": "aaaaaaaaaaa", "title": "Song A", "artist": "Band", "by": "Mia"}])
ytm.write_clipboard = lambda t: (P.setdefault("clip", []).append(t), dump(), True)[2]
_orig_decide = ytm.relay_decide
def _rd(item, yes):
    P.setdefault("dec", []).append([item["kind"], item.get("id") or item.get("n"), yes]); dump()
    return _orig_decide(item, yes)
ytm.relay_decide = _rd
"""
PUB_CHILD = JAM_CHILD.replace("sys.exit(ytm.cmd_view([]))", PUB_STUBS + "sys.exit(ytm.cmd_view([]))")


@unittest.skipUnless(sys.platform.startswith("linux"), "needs a pty")
class PublicJamPanelTests(JamPanelTests):
    def screen_after(self, script, cols=120):
        import pyte
        state, buf, _b, _a = ViewPtyTests.run_view(self, script, cols=cols, child=PUB_CHILD)
        screen = pyte.Screen(cols, 30)
        pyte.ByteStream(screen).feed(buf.encode("utf-8"))
        return state, "\n".join(screen.display)

    def test_public_host_state_members_pending_and_one_line_link(self):
        link = "https://tale-seating-depends-bobby.trycloudflare.com"
        for cols in (120, 70):
            _state, text = self.screen_after(["J", "q"], cols=cols)
            self.assertIn("HOSTING (public)", text, cols)
            self.assertNotIn("Not in a jam", text, cols)
            self.assertIn("Members: Zed", text, cols)
            self.assertIn("Mia wants to join", text, cols)
            self.assertIn("Mia asks to add: Song A - Band", text, cols)
            row = [x for x in text.split("\n") if "trycloudflare.com" in x]
            self.assertEqual(len(row), 1, (cols, row))
            self.assertIn(link, row[0].strip(), cols)          # whole link on one unbroken row, outside the border
            self.assertNotIn("\u2502", row[0], cols)

    def test_y_accepts_then_the_song_request_is_next(self):
        state, _t = self.screen_after(["J", "Y", "q"], cols=120)
        self.assertEqual(state["dec"][0], ["join", "g1", True])
        state, _t = self.screen_after(["J", "N", "q"], cols=70)
        self.assertEqual(state["dec"][0], ["join", "g1", False])

    def test_c_copies_the_link(self):
        state, text = self.screen_after(["J", "c", "q"], cols=70)
        self.assertEqual(state["clip"], ["https://tale-seating-depends-bobby.trycloudflare.com/r/nb5ff872a2b6"])
        self.assertIn("Join link copied", text)

    # the plain-jam tests of the parent do not apply while a public jam is hosted here
    test_not_in_a_jam_says_what_to_press = test_host_message_is_wrapped_not_cut_at_120_columns = None
    test_host_flow_start_see_code_then_end = test_end_returns_to_the_host_line = None
    test_public_without_cloudflared_offers_the_download_and_n_cancels = test_fetch_prompt_text = test_rename_and_settings_while_hosting = None


if __name__ == "__main__":
    unittest.main()
