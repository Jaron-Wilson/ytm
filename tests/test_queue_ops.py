"""move, shuffle, did-you-mean and the queue panel window (fake player, no network)."""
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ytm  # noqa: E402


def vid(i):
    return f"{i:011d}"


class Fake:
    """An mpv playlist with the real playlist-move semantics: the item is inserted BEFORE the target index of the original list."""

    def __init__(self, n=10, pos=0):
        self.q, self.pos = [vid(i) for i in range(1, n + 1)], pos

    def ipc(self, cmd, *a, **k):
        if cmd[0] == "get_property":
            if cmd[1] == "playlist":
                return [{"filename": ytm.watch_url(v), "current": i == self.pos} for i, v in enumerate(self.q)]
            return {"playlist-pos": self.pos, "playlist-count": len(self.q)}.get(cmd[1])
        if cmd[0] == "playlist-remove":
            cur = self.q[self.pos]
            self.q.pop(cmd[1])
            self.pos = self.q.index(cur)
        if cmd[0] == "playlist-clear":
            self.q, self.pos = [self.q[self.pos]], 0
        if cmd[0] == "playlist-move":
            src, to = cmd[1], cmd[2]
            cur = self.q[self.pos]
            item = self.q.pop(src)
            self.q.insert(to - 1 if to > src else to, item)
            self.pos = self.q.index(cur)
        return None


class MoveTests(unittest.TestCase):
    def moved(self, n, pos, src1, where):
        f = Fake(n, pos)
        a, to, final = ytm.plan_move(src1 - 1, where, n, pos)
        if final != a:
            f.ipc(["playlist-move", a, to])
        return f, final

    def test_up_down_next_top_bottom_and_current(self):
        f, final = self.moved(10, 0, 9, 1)                # #9 to #2
        self.assertEqual((final, f.q[1]), (1, vid(9)))
        f, final = self.moved(10, 0, 3, 5)                # #3 down to #6 is index 5; here "to #6"
        self.assertEqual(f.q[5], vid(3))
        f, final = self.moved(10, 0, 3, 3)                # down by one: #3 to #4
        self.assertEqual(f.q[3], vid(3))
        f, final = self.moved(10, 3, 9, "next")           # after the current (#4)
        self.assertEqual(f.q[4], vid(9))
        f, final = self.moved(10, 5, 2, "next")           # an earlier item goes right after the current one
        self.assertEqual(f.q[f.pos + 1], vid(2))
        f, final = self.moved(10, 4, 7, "top")
        self.assertEqual((f.q[0], f.pos), (vid(7), 5))
        f, final = self.moved(10, 4, 2, "bottom")
        self.assertEqual(f.q[-1], vid(2))
        f, final = self.moved(10, 2, 3, 6)                # moving the current track itself
        self.assertEqual((f.q[6], f.pos), (vid(3), 6))

    def test_errors_are_one_line(self):
        for src, where in ((99, 0), (0, 99), (4, "next")):
            with self.assertRaises(ytm.YtmError):
                ytm.plan_move(src, where, 10, 4)

    def test_command_prints_the_result(self):
        f = Fake(10, 0)
        old = (ytm.ipc, ytm.queue_rows)
        ytm.ipc = f.ipc
        ytm.queue_rows = lambda: [{"n": i + 1, "id": v, "title": f"T{i + 1}", "artist": "", "current": i == f.pos} for i, v in enumerate(f.q)]
        import contextlib
        import io
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                ytm.cmd_move("move", ["9", "2"])
                ytm.cmd_move("next-up", ["5"])
            self.assertIn('moved #9 "T9" to #2', buf.getvalue())
            self.assertIn("to #2", buf.getvalue().splitlines()[1])
            for bad in (["x", "2"], ["1"], ["99", "2"]):
                with self.assertRaises(ytm.YtmError):
                    ytm.cmd_move("move", bad)
        finally:
            ytm.ipc, ytm.queue_rows = old


class ShuffleTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.old = (ytm.ipc, ytm.META, ytm.RUN)
        ytm.RUN = Path(self.td.name)
        ytm.META = ytm.RUN / "meta.json"
        self.f = Fake(12, 2)
        ytm.ipc = self.f.ipc

    def tearDown(self):
        ytm.ipc, ytm.META, ytm.RUN = self.old
        self.td.cleanup()

    def test_shuffle_keeps_current_and_past_then_off_restores(self):
        random.seed(3)
        before = list(self.f.q)
        ytm.do_shuffle("shuffle")
        self.assertEqual(self.f.q[:3], before[:3])                  # played and current stay put
        self.assertEqual(sorted(self.f.q), sorted(before))
        self.assertNotEqual(self.f.q[3:], before[3:])
        self.assertEqual(self.f.q[self.f.pos], before[2])
        self.assertTrue(ytm.read_meta()["shuffle"])
        ytm.do_shuffle("off")
        self.assertEqual(self.f.q, before)
        self.assertFalse(ytm.read_meta()["shuffle"])

    def test_additions_are_shuffled_in_when_on(self):
        ytm.do_shuffle("on")
        self.f.q += [vid(100), vid(101), vid(102)]
        random.seed(1)
        ytm.shuffle_additions(12)
        self.assertEqual(sorted(self.f.q), sorted([vid(i) for i in range(1, 13)] + [vid(100), vid(101), vid(102)]))
        self.assertEqual(self.f.q[self.f.pos], vid(3))
        ytm.do_shuffle("off")
        ytm.shuffle_additions(15)       # off: nothing moves
        self.assertEqual(self.f.q[:3], [vid(1), vid(2), vid(3)])


class ClearTests(unittest.TestCase):
    def test_plan_edges(self):
        p = ytm.clear_plan
        self.assertEqual(p("after", 5, 3, 10), [6, 7, 8, 9])
        self.assertEqual(p("after", 9, 3, 10), [])                      # on the last track
        self.assertEqual(p("after", 3, 3, 10), [4, 5, 6, 7, 8, 9])      # on the current one
        self.assertEqual(p("after", 1, 3, 10), [2, 4, 5, 6, 7, 8, 9])   # on an earlier one: the playing track is spared
        self.assertEqual(p("before", 6, 3, 10), [4, 5])
        self.assertEqual(p("before", 4, 3, 10), [])                     # right after the current: nothing between
        self.assertEqual(p("before", 1, 3, 10), [0])                    # earlier than current: the played history above it
        self.assertEqual(p("before", 3, 3, 10), [0, 1, 2])
        self.assertEqual(p("before", 0, 3, 10), [])
        self.assertEqual(p("all", 5, 3, 10), [0, 1, 2, 4, 5, 6, 7, 8, 9])
        for mode in ("after", "before", "all"):
            for h in range(10):
                self.assertNotIn(3, p(mode, h, 3, 10))

    def run_clear(self, mode, h, pos=3):
        f = Fake(10, pos)
        old = ytm.ipc
        ytm.ipc = f.ipc
        try:
            n = ytm.apply_clear(mode, h)
        finally:
            ytm.ipc = old
        return f, n

    def test_applied_to_a_queue(self):
        f, n = self.run_clear("after", 5)
        self.assertEqual((f.q, n), ([vid(i) for i in range(1, 7)], 4))
        f, n = self.run_clear("before", 6)
        self.assertEqual(f.q, [vid(i) for i in (1, 2, 3, 4, 7, 8, 9, 10)])
        self.assertEqual(f.q[f.pos], vid(4))
        f, n = self.run_clear("before", 1)
        self.assertEqual(f.q[0], vid(2))
        f, n = self.run_clear("all", 0)
        self.assertEqual((f.q, n), ([vid(4)], 9))
        f, n = self.run_clear("after", 9)
        self.assertEqual((len(f.q), n), (10, 0))

    def test_cli_and_radio_seed_after_clear(self):
        f = Fake(10, 3)
        old = (ytm.ipc, ytm.status_fields, ytm.session_autoplay)
        ytm.ipc = f.ipc
        import contextlib
        import io
        try:
            ytm.apply_clear("after", 5)
            self.assertEqual(ytm.radio_seed(["z" * 11]), vid(6))      # the last remaining item
            ytm.apply_clear("all", 0)
            self.assertEqual(ytm.radio_seed(["z" * 11]), vid(4))      # only the current one left
        finally:
            ytm.ipc, ytm.status_fields, ytm.session_autoplay = old

    def test_view_prompt_counts_and_keys(self):
        V = ytm.ViewState()
        V.panel = "queue"
        rows = [{"n": i + 1, "id": vid(i), "title": f"S{i}", "artist": "", "current": i == 3} for i in range(10)]
        calls = []
        hooks = {"queue": lambda: rows}
        act = lambda op, **kw: calls.append((op, kw))
        V.qsel = 6
        ytm.view_key(V, "c", act, hooks)
        self.assertEqual(V.confirm, "clear")
        ytm.view_key(V, "a", act, hooks)
        ytm.view_key(V, "c", act, hooks)
        ytm.view_key(V, "b", act, hooks)
        ytm.view_key(V, "c", act, hooks)
        ytm.view_key(V, "u", act, hooks)
        ytm.view_key(V, "c", act, hooks)
        ytm.view_key(V, "x", act, hooks)                                # anything else cancels
        self.assertEqual(calls, [("clear_after", {"n": 6}), ("clear_before", {"n": 6}), ("clear", {})])
        d = {"panel": "queue", "queue": rows, "confirm": "clear", "clear_counts": (3, 2, 9), "qsel": 6}
        self.assertIn("[a] after this song (3)  [b] before this song (2)  [u] all upcoming (9)", "\n".join(ytm.panel_lines(d, 120, 12, False)))


class MixKeyTests(unittest.TestCase):
    def keys(self, n_manual, key):
        V = ytm.ViewState()
        V.panel = "queue"
        rows = [{"n": i + 1, "id": vid(i), "title": f"S{i}", "artist": "", "current": i == 0, "radio": False, "mix": False} for i in range(n_manual + 1)]
        calls = []
        hooks = {"queue": lambda: rows, "mix": lambda r, append=False: calls.append((r["id"], append)),
                 "mix_current": lambda a=False: calls.append(("cur", a)), "redraw": lambda: None}
        V.qsel = 1
        ytm.view_key(V, key, lambda *a, **k: None, hooks)
        return V, calls, hooks

    def test_few_manual_tracks_mix_at_once_many_ask_first(self):
        V, calls, _ = self.keys(5, "m")
        self.assertEqual(calls, [(vid(1), False)])
        V, calls, hooks = self.keys(15, "m")
        self.assertEqual((V.confirm, calls), ("mix", []))
        ytm.view_key(V, "y", lambda *a, **k: None, hooks)
        self.assertEqual(calls, [(vid(1), False)])
        V, calls, hooks = self.keys(15, "m")
        ytm.view_key(V, "M", lambda *a, **k: None, hooks)           # M: add the mix after the queue instead
        self.assertEqual(calls, [(vid(1), True)])
        V, calls, hooks = self.keys(15, "m")
        ytm.view_key(V, "n", lambda *a, **k: None, hooks)           # anything else cancels
        self.assertEqual(calls, [])
        V, calls, _ = self.keys(5, "M")
        self.assertEqual(calls, [(vid(1), True)])


class SuggestTests(unittest.TestCase):
    def test_prefix_and_names_before_short_aliases(self):
        self.assertEqual(ytm.suggest_command("shuff")[0], "shuffle")
        self.assertNotIn("ff", ytm.suggest_command("shuff")[:1])
        self.assertIn("playlist", ytm.suggest_command("playl"))
        self.assertLessEqual(len(ytm.suggest_command("pla")), 3)
        self.assertEqual(ytm.suggest_command("zzzzzz"), [])
        self.assertIn("devices", ytm.suggest_command("devic"))


class QueuePanelTests(unittest.TestCase):
    def lines(self, n, cur, sel, room=12, start=None):
        d = {"panel": "queue", "queue": [{"n": i + 1, "id": vid(i), "title": f"Song {i}", "artist": "B", "duration": "", "current": i == cur} for i in range(n)],
             "qsel": sel, "qauto": sel is None}
        if start is not None:
            d["qstart"] = start
        return ytm.panel_lines(d, 60, room, False), d

    def test_current_in_top_third_markers_and_numbers(self):
        lines, d = self.lines(141, 50, None, 12)
        text = "\n".join(lines)
        self.assertEqual(len(lines), 12)
        self.assertIn("50 played above", lines[0])                  # played tracks stay, counted in the header
        self.assertIn("now playing: Song 50", lines[1])             # the current track is pinned on its own line
        self.assertIn(" 52 Song 51", lines[2])                      # the next song is the top row of the list, numbers right aligned to 3 digits
        self.assertNotIn("more above", text)
        self.assertIn("more below", text)
        self.assertTrue(all(len(ln) <= 60 for ln in lines))

    def test_selection_stays_visible_while_scrolling(self):
        for sel in (0, 30, 140, 70):
            lines, d = self.lines(141, 3, sel, 10)
            self.assertTrue(any(f"Song {sel}" in ln for ln in lines), sel)
            self.assertLessEqual(len(lines), 10)
        lines, d = self.lines(5, 0, 2, 12)
        self.assertNotIn("more", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
