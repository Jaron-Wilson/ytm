"""Radio seed, title cleaning, runaway guard, taken state, wide characters (python3 -m unittest discover tests)."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ytm  # noqa: E402


class TitleTests(unittest.TestCase):
    TABLE = [
        (("Artist - Song (Official Video)", "ArtistVEVO"), ("Song", "Artist")),
        (("Artist - Song [Label Official Music Video]", "Artist"), ("Song", "Artist")),
        (("Artist - Song (Lyrics)", "Artist - Topic"), ("Song", "Artist")),
        (("Song - Artist (Audio)", "Artist"), ("Song", "Artist")),                       # Y names the artist: title is X
        (("Band - Song (Animated Video)", "Band"), ("Song", "Band")),
        (("Song Title HD", "Someone"), ("Song Title", "Someone")),
        (("Love - Part 2", "Some Artist"), ("Love - Part 2", "Some Artist")),            # a title that really contains " - "
        (("Artist - Song [Label Official Music Video]", "Label Channel"), ("Artist - Song", "Label Channel")),   # neither matches: not guessed
        (("Song - Remastered 2011", "Band - Topic"), ("Song - Remastered 2011", "Band")),
        (("Plain Song", "Plain Artist"), ("Plain Song", "Plain Artist")),
        (("\u6b4c\u624b - \u66f2\u540d (Official Audio)", "\u6b4c\u624b - Topic"), ("\u66f2\u540d", "\u6b4c\u624b")),
        (("\u0410\u0440\u0442\u0438\u0441\u0442 - \u041f\u0435\u0441\u043d\u044f [Official Video]", "\u0410\u0440\u0442\u0438\u0441\u0442VEVO"), ("\u041f\u0435\u0441\u043d\u044f", "\u0410\u0440\u0442\u0438\u0441\u0442")),
        (("Song (Live at the Hall)", "Band"), ("Song (Live at the Hall)", "Band")),      # real parentheses are kept
        (("Song (feat. Guest)", "Band"), ("Song (feat. Guest)", "Band")),
        (("Rihanna - Pon de Replay (Internet Version)", "Rihanna"), ("Pon de Replay (Internet Version)", "Rihanna")),
        (("Song (Official Music Video)", "Band"), ("Song", "Band")),
        (("Song (Official HD Video)", "Band"), ("Song", "Band")),
        (("Song (VIDEO video version with Breakout Outro)", "Band"), ("Song", "Band")),
        (("Song [Official Lyric Video]", "Band"), ("Song", "Band")),
        (("Song (Official Visualizer)", "Band"), ("Song", "Band")),
        (("Song (Remastered 2011)", "Band"), ("Song (Remastered 2011)", "Band")),
        (("Artist - Song", "Artist, Guest"), ("Song", "Artist, Guest")),
        (("", "X"), ("", "X")),
    ]

    def test_table(self):
        for args, want in self.TABLE:
            self.assertEqual(ytm.clean_track(*args), want, args)

    def test_data_api_items_keep_original_and_id(self):
        api = ytm.DataApi.__new__(ytm.DataApi)
        api.pages = lambda *a, **k: iter([{"snippet": {"title": "Artist - Song (Official Video)", "videoOwnerChannelTitle": "ArtistVEVO",
                                                      "resourceId": {"videoId": "a" * 11}}}])
        it = api.tracks("PLx")[0]
        self.assertEqual((it["id"], it["title"], it["artist"], it["orig_title"], it["orig_artist"]),
                         ("a" * 11, "Song", "Artist", "Artist - Song (Official Video)", "ArtistVEVO"))


class SeedTests(unittest.TestCase):
    def test_seed_is_the_last_live_queue_item_after_clear(self):
        old = ytm.ipc
        try:
            queue = [{"filename": ytm.watch_url(f"{i:011d}"), "current": i == 1} for i in range(1, 101)]
            ytm.ipc = lambda cmd, *a, **k: queue if cmd[1] == "playlist" else None
            self.assertEqual(ytm.radio_seed(["x" * 11]), f"{100:011d}")
            queue = queue[:1]                                  # ytm clear while on item 1
            self.assertEqual(ytm.radio_seed([f"{100:011d}"]), f"{1:011d}")
            queue = []
            self.assertEqual(ytm.radio_seed(["s" * 11]), "s" * 11)
        finally:
            ytm.ipc = old


class GuardTests(unittest.TestCase):
    def test_five_failures_stop_not_two(self):
        g = ytm.PlayGuard()
        out = [g.end("error" if i % 2 else "eof", 0.2) for i in range(4)]
        self.assertEqual(out, [""] * 4)
        self.assertIn("5 tracks in a row", g.end("error", 0))

    def test_skips_between_failures_do_not_clear_or_count(self):
        g = ytm.PlayGuard()
        for _ in range(4):
            self.assertEqual(g.end("error", 0), "")
            self.assertEqual(g.end("stop", 1.0), "")        # a skip: neither counted nor a reset
        self.assertEqual(g.fails, 4)
        self.assertTrue(g.end("error", 0))

    def test_a_good_play_resets_and_backoff_grows(self):
        g = ytm.PlayGuard()
        self.assertEqual(g.backoff(), 0)
        steps = []
        for _ in range(4):
            g.end("error", 0)
            steps.append(g.backoff())
        self.assertEqual(steps, [1.0, 2.0, 4.0, 8.0])
        g.end("eof", 120)
        self.assertEqual((g.fails, g.backoff()), (0, 0))

    def test_real_plays_reset(self):
        g = ytm.PlayGuard()
        for _ in range(5):
            self.assertEqual(g.end("eof", 0.1) if _ % 2 == 0 else g.end("eof", 200), "")

    def test_user_skip_is_not_a_failure(self):
        g = ytm.PlayGuard()
        for _ in range(5):
            self.assertEqual(g.end("stop", 0.5), "")

    def test_rate_limit(self):
        g = ytm.PlayGuard()
        res = [g.start(t * 1.0) for t in range(6)]
        self.assertEqual(res, [""] * 6)
        self.assertIn("too fast", g.start(6.5))
        g2 = ytm.PlayGuard()
        self.assertEqual([g2.start(t * 3.0) for t in range(20)], [""] * 20)      # a normal pace never trips


class TakenTests(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(ytm.why_kind("remote: take on pc"), ("taken", "pc"))
        self.assertEqual(ytm.why_kind("yield to laptop"), ("yielded", "laptop"))
        self.assertEqual(ytm.why_kind("ytm pause"), ("paused", ""))

    def test_status_text_and_json(self):
        with tempfile.TemporaryDirectory() as d:
            old = (ytm.STATE, ytm.daemon_alive)
            ytm.STATE = Path(d) / "state.json"
            ytm.daemon_alive = lambda: True
            try:
                ytm.STATE.write_text(json.dumps({"status": "paused", "title": "S - A", "position": 5, "duration": 100, "why": "remote: take on pc",
                                                 "kind": "taken", "by": "pc", "taken_at": 7}))
                self.assertTrue(ytm.status_text().startswith("taken by pc: S - A"))
                f = ytm.status_fields()
                self.assertEqual((f["state"], f["taken_by"], f["taken_at"]), ("taken", "pc", 7))
                ytm.STATE.write_text(json.dumps({"status": "paused", "title": "S - A", "kind": "yielded", "by": "laptop", "why": "yield to laptop"}))
                self.assertTrue(ytm.status_text().startswith("yielded to laptop"))
                ytm.STATE.write_text(json.dumps({"status": "paused", "title": "S - A", "kind": "paused", "by": "", "why": "ytm pause"}))
                self.assertTrue(ytm.status_text().startswith("paused:"))
            finally:
                ytm.STATE, ytm.daemon_alive = old

    def test_viewer_marks_taken_and_never_overflows(self):
        base = {"local": True, "status": "paused", "title": "S - A", "kind": "taken", "by": "pc", "index": 0, "count": 3, "pos": 5, "dur": 100}
        frame = ytm.build_frame(80, 24, base, None, None, False)
        self.assertTrue(any("TAKEN by pc" in ln for ln in frame))

    def test_handoff_lease(self):
        with tempfile.TemporaryDirectory() as d:
            old = (ytm.HANDOFF, ytm.RUN)
            ytm.HANDOFF, ytm.RUN = Path(d) / "h.json", Path(d)
            try:
                self.assertIsNone(ytm.handoff_active())
                ytm.handoff_set("take on pc", True)
                self.assertTrue(ytm.handoff_active()["from_remote"])
                oldaud = ytm.has_audio_output
                ytm.has_audio_output = lambda: True
                with self.assertRaises(ytm.YtmError) as c:      # a counter-take of the session just taken from here
                    ytm.cmd_take([])
                self.assertIn("just took", str(c.exception))
                ytm.has_audio_output = lambda: False
                ytm.HANDOFF.unlink()
                with self.assertRaises(ytm.YtmError) as c:
                    ytm.cmd_take([])
                self.assertIn("no audio output", str(c.exception))
                ytm.has_audio_output = oldaud
            finally:
                ytm.HANDOFF, ytm.RUN = old


class WidthTests(unittest.TestCase):
    def test_wide_and_narrow(self):
        self.assertEqual(ytm.swidth("abc"), 3)
        self.assertEqual(ytm.swidth("日本"), 4)
        self.assertEqual(ytm.swidth("á"), 1)
        self.assertEqual(ytm.swidth("\U0001F600"), 2)
        for w in range(1, 12):
            self.assertLessEqual(ytm.swidth(ytm.fit("日本語のタイトル\U0001F600abc", w)), w)

    def test_frame_never_reaches_last_column(self):
        d = {"local": True, "status": "playing", "title": "日本語のとても長いタイトル\U0001F600 - アーティスト", "pos": 125, "dur": 1234, "vol": 80,
             "index": 0, "count": 3, "next": "x" * 200}
        for cols in (20, 30, 40, 64, 80, 120, 200):
            for rows in (10, 24, 50):
                for ln in ytm.build_frame(cols, rows, d, None, None, False):
                    self.assertLess(ytm.swidth(ln.replace("\x00", "")), cols, (cols, rows))
        frame = ytm.build_frame(80, 24, d, None, None, False)
        bar = next(ln for ln in frame if "[" in ln and "]" in ln and "20:34" in ln)
        self.assertTrue(bar.rstrip().endswith("20:34"))       # the total time is always whole

    def test_pause_and_stop_are_quiet_commands(self):
        import subprocess
        import os
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, HOME=d, YTM_HOME=d + "/data", YTM_AUTH_DIR=d + "/cfg", XDG_RUNTIME_DIR=d + "/run", APPDATA=d, LOCALAPPDATA=d)
            r = subprocess.run([sys.executable, str(Path(ytm.__file__)), "stop"], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
            r = subprocess.run([sys.executable, str(Path(ytm.__file__)), "play"], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
            self.assertIn("usage: ytm play", r.stderr)


if __name__ == "__main__":
    unittest.main()
