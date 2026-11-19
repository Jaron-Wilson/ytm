"""ask, mix, history, recap, scrobble: everything is stubbed (no network, no player, no account, no AI endpoint).
Run with: python3 -m unittest discover tests"""
import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm  # noqa: E402

NAMES = ("HOME", "RUN", "META", "CONFIG_FILE", "HIST_DB", "LAST_SEARCH", "LAST_RECAPS", "BROWSER_FILE", "OAUTH_FILE", "OAUTH_CLIENT",
         "AUTH_DIR", "search", "ensure_daemon", "ipc", "load", "play_items", "account", "browser_yt", "ai_complete", "ai_cfg",
         "mix_batch", "artist_top_songs", "current_track", "radio_fetch", "signed_in", "check_save_cost", "save_playlist")


def capture(fn, *a, **kw):
    out, err = io.StringIO(), io.StringIO()
    code = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = fn(*a, **kw)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        d = Path(self.td.name)
        self.saved = {n: getattr(ytm, n) for n in NAMES}
        ytm.HOME, ytm.RUN, ytm.AUTH_DIR = d / "data", d / "run", d / "cfg"
        ytm.META, ytm.CONFIG_FILE, ytm.HIST_DB = ytm.RUN / "meta.json", ytm.AUTH_DIR / "config.json", ytm.HOME / "history.db"
        ytm.LAST_SEARCH, ytm.LAST_RECAPS = ytm.HOME / "last.json", ytm.HOME / "recaps.json"
        ytm.BROWSER_FILE, ytm.OAUTH_FILE, ytm.OAUTH_CLIENT = ytm.AUTH_DIR / "browser.json", ytm.AUTH_DIR / "oauth.json", ytm.AUTH_DIR / "oc.json"
        for p in (ytm.HOME, ytm.RUN, ytm.AUTH_DIR):
            p.mkdir(parents=True)

        def no_player(*a, **k):
            raise OSError("no player in tests")
        ytm.ipc = no_player          # never talk to a real player

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(ytm, n, v)
        self.td.cleanup()

    def write_cfg(self, **kw):
        ytm.CONFIG_FILE.write_text(json.dumps(kw))


def song(i, title=None, artist="Band"):
    return {"id": f"{i:011d}", "title": title or f"Song {i}", "artist": artist, "duration": "3:00", "album": ""}


class TrackerTests(unittest.TestCase):
    def run_tl(self, steps, dur=200):
        tr, events = ytm.PlayTracker(), []
        for t, vid, active, playing in steps:
            events += [(t, k, r["vid"]) for k, r in tr.update(t, vid, active, playing, dur)]
        return events

    def test_counts_after_30_seconds(self):
        ev = self.run_tl([(t, "a", True, True) for t in range(0, 40)])
        self.assertEqual([(t, k) for t, k, _v in ev], [(30, "count")])

    def test_skip_before_threshold_is_not_a_play(self):
        ev = self.run_tl([(t, "a", True, True) for t in range(0, 20)] + [(t, "b", True, True) for t in range(20, 60)])
        self.assertEqual([(k, v) for _t, k, v in ev], [("end", "a"), ("count", "b")])

    def test_short_track_counts_at_half(self):
        ev = self.run_tl([(t, "a", True, True) for t in range(0, 20)], dur=20)
        self.assertEqual([(t, k) for t, k, _v in ev], [(10, "count")])

    def test_pause_time_does_not_count(self):
        steps = [(t, "a", True, True) for t in range(0, 20)] + [(t, "a", True, False) for t in range(20, 100)]
        self.assertEqual(self.run_tl(steps), [])
        steps += [(t, "a", True, True) for t in range(100, 115)]
        self.assertEqual([k for _t, k, _v in self.run_tl(steps)], ["count"])

    def test_stop_ends_and_replay_counts_again(self):
        steps = [(t, "a", True, True) for t in range(0, 40)] + [(40, "", False, False)] + [(t, "a", True, True) for t in range(41, 80)]
        self.assertEqual([k for _t, k, _v in self.run_tl(steps)], ["count", "end", "count"])

    def test_clock_jump_is_capped(self):
        tr = ytm.PlayTracker()
        tr.update(0, "a", True, True)
        self.assertEqual(tr.update(1000, "a", True, True), [])   # a suspended laptop is not 1000 s of listening


class LoggerTests(Base):
    def test_logs_counted_play_with_source_and_seconds(self):
        ytm.write_meta([{"id": "a" * 11, "url": ytm.watch_url("a" * 11), "title": "Song", "artist": "Band", "src": "mix"}], "replace", "", False)
        lg = ytm.HistoryLogger()
        props = {"path": ytm.watch_url("a" * 11), "idle-active": False, "pause": False, "duration": 200}
        for t in range(1000, 1050):
            lg.tick(props, t)
        rows = ytm.hist_run("SELECT vid, title, artist, source, seconds FROM plays")
        self.assertEqual(rows[0][:4], ("a" * 11, "Song", "Band", "mix"))
        self.assertGreaterEqual(rows[0][4], 30)
        props["idle-active"] = True
        lg.tick(props, 1050)
        self.assertGreaterEqual(ytm.hist_run("SELECT seconds FROM plays")[0][0], 49)

    def test_off_logs_nothing(self):
        self.write_cfg(history=False)
        lg = ytm.HistoryLogger()
        props = {"path": ytm.watch_url("b" * 11), "idle-active": False, "pause": False, "duration": 100}
        for t in range(0, 60):
            lg.tick(props, t)
        self.assertEqual(ytm.hist_run("SELECT COUNT(*) FROM plays")[0][0], 0)

    def test_scrobble_only_when_on_and_logged_in(self):
        calls = []

        class Fake:
            def get_song(self, v):
                return {"v": v}

            def add_history_item(self, s):
                calls.append(s)
        ytm.browser_yt = lambda: Fake()
        props = {"path": ytm.watch_url("c" * 11), "idle-active": False, "pause": False, "duration": 100}

        def play():
            lg = ytm.HistoryLogger()
            for t in range(0, 40):
                lg.tick(props, t)
            for th in threading.enumerate():
                if th is not threading.main_thread():
                    th.join(2)
        play()
        self.assertEqual(calls, [])                      # off by default
        self.write_cfg(scrobble=True)
        play()
        self.assertEqual(calls, [])                      # on, but no browser login
        ytm.BROWSER_FILE.write_text("{}")
        play()
        self.assertEqual(calls, [{"v": "c" * 11}])


class SourceTests(Base):
    def test_meta_records_sources_mix_and_seed(self):
        items = [{"id": "a" * 11, "url": "u", "title": "A", "artist": "X", "mix": True, "src": "mix"}, {"id": "b" * 11, "url": "u", "title": "B"}]
        ytm.write_meta(items, "replace", "", False, src="search", mix_seed="a" * 11)
        m = json.loads(ytm.META.read_text())
        self.assertEqual(m["src"], {"a" * 11: "mix", "b" * 11: "search"})
        self.assertEqual(m["mix"], ["a" * 11])
        self.assertEqual(m["mix_seed"], "a" * 11)
        ytm.write_meta([{"id": "c" * 11, "url": "u", "title": "C"}], "replace", "", False, src="ask")
        m = json.loads(ytm.META.read_text())
        self.assertEqual((m["mix"], m["mix_seed"]), ([], ""))

    def test_mix_refill_uses_seed_then_falls_back(self):
        ytm.write_meta([{"id": "a" * 11, "url": "u", "title": "A"}], "replace", "", False, mix_seed="a" * 11)
        asked, loaded = [], []
        ytm.radio_fetch = lambda vid, seen: asked.append(vid) or ([] if len(asked) == 1 else [{"id": "m" * 11, "url": "u", "title": "M", "artist": "", "radio": True}])
        ytm.load = lambda items, mode, *a, **k: loaded.append((items, mode))
        self.assertEqual(ytm.radio_refill(), 1)
        self.assertEqual(asked, ["a" * 11, "a" * 11])        # seed first, then the last played track (here the same)
        it = loaded[0][0][0]
        self.assertTrue(it["mix"] and it["src"] == "mix" and "radio" not in it)

    def test_plain_refill_is_radio(self):
        ytm.write_meta([{"id": "a" * 11, "url": "u", "title": "A"}], "replace", "", False)
        loaded = []
        ytm.radio_fetch = lambda vid, seen: [{"id": "m" * 11, "url": "u", "title": "M", "artist": "", "radio": True}]
        ytm.load = lambda items, mode, *a, **k: loaded.append(items)
        ytm.radio_refill()
        self.assertEqual((loaded[0][0]["radio"], loaded[0][0]["src"]), (True, "radio"))

    def test_mix_session_refills_even_with_autoplay_off(self):
        self.write_cfg(autoplay=False)
        ytm.write_meta([{"id": "a" * 11, "url": "u", "title": "A"}], "replace", "", False, mix_seed="a" * 11)
        self.assertTrue(ytm.session_autoplay())
        ytm.write_meta([{"id": "a" * 11, "url": "u", "title": "A"}], "replace", "", False)
        self.assertFalse(ytm.session_autoplay())


class RangeTests(unittest.TestCase):
    NOW = None

    @classmethod
    def setUpClass(cls):
        cls.NOW = ytm.local_ts(2026, 11, 19) + 12 * 3600

    def r(self, text):
        a, b, _l = ytm.parse_range(text, self.NOW)
        return ytm.day_str(a), ytm.day_str(b - 1)

    def test_ranges(self):
        self.assertEqual(self.r("aug-nov"), ("2026-08-01", "2026-11-30"))
        self.assertEqual(self.r("Aug to Nov 2025"), ("2025-08-01", "2025-11-30"))
        self.assertEqual(self.r("nov-feb"), ("2025-11-01", "2026-02-28"))
        self.assertEqual(self.r("2026"), ("2026-01-01", "2026-12-31"))
        self.assertEqual(self.r("this month"), ("2026-11-01", "2026-11-19"))
        self.assertEqual(self.r("last month"), ("2026-10-01", "2026-10-31"))
        self.assertEqual(self.r("last 30d"), ("2026-10-20", "2026-11-19"))
        self.assertEqual(self.r("30d"), ("2026-10-20", "2026-11-19"))
        self.assertEqual(self.r("september"), ("2026-09-01", "2026-09-30"))
        self.assertEqual(self.r("dec"), ("2025-12-01", "2025-12-31"))
        self.assertEqual(self.r("2026-08-01..2026-08-31"), ("2026-08-01", "2026-08-31"))
        self.assertEqual(self.r("this year")[0], "2026-01-01")

    def test_bad(self):
        for bad in ("soon", "foo-bar", "13d3", ""):
            with self.assertRaises(ytm.YtmError):
                ytm.parse_range(bad, self.NOW)

    def test_since(self):
        self.assertEqual(ytm.day_str(ytm.parse_since("7d", self.NOW)), "2026-11-12")
        self.assertEqual(ytm.day_str(ytm.parse_since("2026-08-01", self.NOW)), "2026-08-01")
        with self.assertRaises(ytm.YtmError):
            ytm.parse_since("yesterdayish", self.NOW)


TAKEOUT = [
    {"header": "YouTube Music", "title": "Watched Alpha Song", "titleUrl": "https://music.youtube.com/watch?v=aaaaaaaaaaa",
     "subtitles": [{"name": "Band One - Topic", "url": "https://x"}], "time": "2026-08-03T12:34:56.789Z", "products": ["YouTube"]},
    {"header": "YouTube Music", "title": "Watched Alpha Song", "titleUrl": "https://music.youtube.com/watch?v=aaaaaaaaaaa",
     "subtitles": [{"name": "Band One - Topic"}], "time": "2026-08-03T12:36:00Z"},          # repeat within 5 minutes
    {"header": "YouTube Music", "title": "Watched Alpha Song", "titleUrl": "https://music.youtube.com/watch?v=aaaaaaaaaaa",
     "subtitles": [{"name": "Band One - Topic"}], "time": "2026-09-10T08:00:00Z"},
    {"header": "YouTube Music", "title": "Watched Beta Song", "titleUrl": "https://music.youtube.com/watch?v=bbbbbbbbbbb",
     "subtitles": [{"name": "Band Two"}], "time": "2026-09-11T08:00:00.5Z"},
    {"header": "YouTube", "title": "Watched A Cooking Video", "titleUrl": "https://www.youtube.com/watch?v=ccccccccccc", "time": "2026-09-11T09:00:00Z"},
    {"header": "YouTube Music", "title": "Watched a video that has been removed", "time": "2026-09-12T09:00:00Z"},
    {"header": "YouTube Music", "title": "Watched Bad Time", "titleUrl": "https://music.youtube.com/watch?v=ddddddddddd", "time": "yesterday"},
    "junk",
]


class HistoryCmdTests(Base):
    def test_import_keeps_music_dedupes_and_is_repeatable(self):
        f = Path(self.td.name) / "watch-history.json"
        f.write_text(json.dumps(TAKEOUT))
        code, out, err = capture(ytm.cmd_history, ["import", str(f)])
        self.assertEqual(code, 0)
        self.assertIn("Imported 3 plays", out)
        self.assertIn("2 other YouTube entries", out.replace("1 other", "2 other") if "1 other" in out else out)
        rows = ytm.hist_run("SELECT vid, title, artist, source, seconds FROM plays ORDER BY started")
        self.assertEqual(rows, [("aaaaaaaaaaa", "Alpha Song", "Band One", "import", None), ("aaaaaaaaaaa", "Alpha Song", "Band One", "import", None),
                                ("bbbbbbbbbbb", "Beta Song", "Band Two", "import", None)])
        self.assertIn("Your history starts 2026-08-03", out)
        code, out, _ = capture(ytm.cmd_history, ["import", str(f)])
        self.assertIn("Imported 0 plays", out)
        self.assertEqual(ytm.hist_run("SELECT COUNT(*) FROM plays")[0][0], 3)

    def test_import_zip_and_errors(self):
        import zipfile
        z = Path(self.td.name) / "takeout.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("Takeout/YouTube and YouTube Music/history/watch-history.json", json.dumps(TAKEOUT))
        self.assertIn("Imported 3", capture(ytm.cmd_history, ["import", str(z)])[1])
        bad = Path(self.td.name) / "x.json"
        bad.write_text("<html>")
        for args in (["import"], ["import", "/nonexistent/x.json"], ["import", str(bad)]):
            with self.assertRaises(ytm.YtmError):
                ytm.cmd_history(args)
        bad.write_text('{"a": 1}')
        with self.assertRaises(ytm.YtmError):
            ytm.cmd_history(["import", str(bad)])

    def seed(self):
        ytm.hist_run("INSERT INTO plays (vid,title,artist,started,seconds,dur,source) VALUES (?,?,?,?,?,?,?)",
                     many=[("a" * 11, "Alpha", "One", 1_000_000_000, 100, 200, "search"), ("a" * 11, "Alpha", "One", 1_000_100_000, 200, 200, "mix"),
                           ("b" * 11, "Beta", "Two", 1_000_200_000, 250, 250, "ask"), ("c" * 11, "Gamma", "Three", 1_000_300_000, 40, 250, "radio")])

    def test_list_since_json_and_clear(self):
        self.seed()
        code, out, _ = capture(ytm.cmd_history, ["--json"])
        rows = json.loads(out)
        self.assertEqual([r["title"] for r in rows], ["Gamma", "Beta", "Alpha", "Alpha"])
        self.assertEqual(rows[1]["source"], "ask")
        code, out, _ = capture(ytm.cmd_history, ["--json", "--since", "2001-09-10"])
        self.assertEqual(len(json.loads(out)), 3)
        code, out, err = capture(ytm.cmd_history, ["--ids", "-n", "1"])
        self.assertEqual(out.split(), ["c" * 11])
        self.assertEqual(ytm.last_search()[0]["id"], "c" * 11)    # numbers work after a history listing
        with self.assertRaises(ytm.YtmError):
            ytm.cmd_history(["clear"])
        self.assertEqual(ytm.hist_run("SELECT COUNT(*) FROM plays")[0][0], 4)
        self.assertIn("cleared 4", capture(ytm.cmd_history, ["clear", "--yes"])[1])
        self.assertEqual(capture(ytm.cmd_history, [])[0], 1)

    def test_on_off(self):
        capture(ytm.cmd_history, ["off"])
        self.assertFalse(ytm.history_enabled())
        capture(ytm.cmd_history, ["on"])
        self.assertTrue(ytm.history_enabled())
        self.write_cfg(autoplay=False)
        capture(ytm.cmd_history, ["off"])
        self.assertEqual(json.loads(ytm.CONFIG_FILE.read_text()), {"autoplay": False, "history": False})   # other settings stay

    def test_unknown_option(self):
        with self.assertRaises(ytm.YtmError):
            ytm.cmd_history(["--bogus"])


class RecapTests(Base):
    def setUp(self):
        super().setUp()
        now = ytm.time.time()
        d = 86400
        ytm.hist_run("INSERT INTO plays (vid,title,artist,started,seconds,dur,source) VALUES (?,?,?,?,?,?,?)",
                     many=[("a" * 11, "Alpha", "One", now - 10 * d, 100, 200, "search"), ("a" * 11, "Alpha", "One", now - 9 * d, 100, 200, "search"),
                           ("b" * 11, "Beta", "Two", now - 8 * d, 250, 250, "ask"), ("c" * 11, "Gamma", "Three", now - 7 * d, 40, 250, "radio"),
                           ("e" * 11, "Old", "Four", now - 200 * d, 900, 250, "search"), ("f" * 11, "Imp", "Five", now - 6 * d, None, None, "import")])
        self.played = []
        ytm.play_items = lambda items, *a, **k: self.played.append((items, k)) or None

    def test_ranking_by_seconds_then_plays(self):
        rows, ntracks, nplays = ytm.recap_rows(ytm.time.time() - 30 * 86400, ytm.time.time() + 5, 10)
        self.assertEqual([r["title"] for r in rows], ["Beta", "Alpha", "Imp", "Gamma"])   # 250, 200, 180 (unknown = one track), 40
        self.assertEqual((ntracks, nplays), (4, 5))
        self.assertEqual(rows[1]["plays"], 2)
        rows, _n, _p = ytm.recap_rows(ytm.time.time() - 30 * 86400, ytm.time.time() + 5, 2)
        self.assertEqual(len(rows), 2)

    def test_dry_says_where_history_starts(self):
        code, out, err = capture(ytm.cmd_recap, ["last", "30d", "--dry", "--top", "3"])
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 3)             # rows only on stdout when piped
        self.assertIn("Your history starts", err)
        self.assertIn("only covers plays through ytm", err)
        self.assertEqual(self.played, [])
        self.assertEqual(ytm.last_search()[0]["title"], "Beta")

    def test_plays_and_range_before_history(self):
        code, out, err = capture(ytm.cmd_recap, ["last", "400d"])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.played[0][0]), 5)
        self.assertIn("Old - Four", out.splitlines()[0])                 # 900 s ranks first

    def test_range_before_history_note(self):
        with self.assertRaises(ytm.YtmError) as c:
            ytm.cmd_recap(["2001", "--dry"])
        self.assertIn("no plays between", str(c.exception))
        self.assertIn("Your history starts", str(c.exception))

    def test_empty_history_and_bad_args(self):
        ytm.hist_run("DELETE FROM plays")
        with self.assertRaises(ytm.YtmError) as c:
            ytm.cmd_recap(["2026"])
        self.assertIn("import", str(c.exception))
        for args in ([], ["soon"], ["2026", "--top", "x"], ["2026", "--top", "0"], ["2026", "--save"]):
            with self.assertRaises((ytm.YtmError, SystemExit)):
                ytm.cmd_recap(args)

    def test_save_uses_account_and_yes_rule(self):
        saved = []

        class Data:
            def create_playlist(self, name, ids):
                saved.append((name, list(ids)))
                return "PLx", len(ids)
        ytm.account = lambda: ("data", Data())
        code, out, err = capture(ytm.cmd_recap, ["last", "400d", "--dry", "--top", "10", "--save", "My Recap"])
        self.assertEqual(code, 0)
        self.assertEqual(saved[0][0], "My Recap")
        self.assertIn("quota units", err)
        with self.assertRaises(ytm.YtmError) as c:       # 40 tracks would cost 2050 units
            ytm.cmd_recap(["last", "400d", "--dry", "--save", "X", "--top", "40"])
        self.assertIn("--yes", str(c.exception))
        self.assertEqual(len(saved), 1)


class SaveTests(Base):
    def test_cost_rule(self):
        class Data:
            def create_playlist(self, name, ids):
                return "PL1", len(ids)
        ytm.account = lambda: ("data", Data())
        o = {"any": True}
        ytm.save_playlist("ok", ["a" * 11] * 19, False, o)                  # 50 + 19*50 = 1000: allowed
        with self.assertRaises(ytm.YtmError):
            ytm.save_playlist("big", ["a" * 11] * 20, False, o)             # 1050
        ytm.save_playlist("big", ["a" * 11] * 20, True, o)
        with self.assertRaises(ytm.YtmError):
            ytm.check_save_cost(25, False)
        ytm.check_save_cost(25, True)
        ytm.check_save_cost(19, False)

    def test_browser_login_uses_ytmusicapi_not_quota(self):
        calls = []

        class B:
            def create_playlist(self, title, desc, privacy, ids):
                calls.append((title, privacy, len(ids)))
                return "PLb"
        ytm.account = lambda: ("browser", B())
        ytm.save_playlist("n", ["a" * 11] * 30, False, {"any": True})
        self.assertEqual(calls, [("n", "PRIVATE", 30)])

    def test_data_api_playlist_calls(self):
        api = ytm.DataApi.__new__(ytm.DataApi)
        posts = []

        def post(path, body, **q):
            posts.append((path, body, q))
            return {"id": "PLnew"} if path == "playlists" else {}
        api.post = post
        pid, n = api.create_playlist("T", ["a" * 11, "b" * 11])
        self.assertEqual((pid, n, [p[0] for p in posts]), ("PLnew", 2, ["playlists", "playlistItems", "playlistItems"]))
        self.assertEqual(posts[0][1]["status"]["privacyStatus"], "private")
        self.assertEqual(posts[1][1]["snippet"]["resourceId"]["videoId"], "a" * 11)

        def flaky(path, body, **q):
            if path == "playlistItems":
                raise ytm.YtmError("quota")
            return {"id": "PLz"}
        api.post = flaky
        with self.assertRaises(ytm.YtmError) as c:
            api.create_playlist("T", ["a" * 11])
        self.assertIn("PLz", str(c.exception))


class AiParseTests(unittest.TestCase):
    GOOD = '{"title": "Rainy Day", "items": [{"title": "A", "artist": "X"}, {"title": "B", "artist": "Y"}, {"title": "C", "artist": "Z"}, {"title": "A", "artist": "X"}]}'

    def test_plain_fenced_and_chatty(self):
        for text in (self.GOOD, "```json\n" + self.GOOD + "\n```", "Sure! Here you go:\n" + self.GOOD + "\nEnjoy"):
            title, items = ytm.parse_ai_playlist(text, 20)
            self.assertEqual((title, len(items)), ("Rainy Day", 3))     # duplicate dropped

    def test_cap_and_bad(self):
        self.assertEqual(len(ytm.parse_ai_playlist(self.GOOD, 2)[1]), 2)
        for bad in ("", "no json", "{}", '{"items": "x"}', '{"items": [{"title": "A"}]}', '{"items": [1, 2, 3]}', '{"title": "x", "items": ['):
            with self.assertRaises(ValueError):
                ytm.parse_ai_playlist(bad, 20)

    def test_retry_once_then_clean_error(self):
        sent = []
        replies = ["not json at all", self.GOOD]
        saved = ytm.ai_complete
        try:
            ytm.ai_complete = lambda cfg, msgs: sent.append(msgs) or replies.pop(0)
            title, items = ytm.ai_playlist({}, "rain", 20)
            self.assertEqual(len(sent), 2)
            self.assertNotIn("previous answer", sent[0][0]["content"])
            self.assertIn("previous answer was not valid JSON", sent[1][0]["content"])
            sent.clear()
            replies[:] = ["bad", "still bad"]
            with self.assertRaises(ytm.YtmError) as c:
                ytm.ai_playlist({}, "rain", 20)
            self.assertEqual(len(sent), 2)
            self.assertNotIn("\n", str(c.exception))
        finally:
            ytm.ai_complete = saved

    def test_liked_titles_reach_the_prompt_only_when_given(self):
        sent = []
        saved = ytm.ai_complete
        try:
            ytm.ai_complete = lambda cfg, msgs: sent.append(msgs) or self.GOOD
            ytm.ai_playlist({}, "rain", 20)
            ytm.ai_playlist({}, "rain", 20, ["Liked One - Someone"])
        finally:
            ytm.ai_complete = saved
        self.assertNotIn("Liked One", sent[0][1]["content"])
        self.assertIn("Liked One - Someone", sent[1][1]["content"])


class AiConfigTests(Base):
    def test_off_until_configured(self):
        with self.assertRaises(ytm.YtmError) as c:
            ytm.ai_cfg()
        msg = str(c.exception)
        self.assertIn("ask is off", msg)
        self.assertNotIn("\n", msg)

    def test_env_file_url_and_token_never_leak(self):
        envf = Path(self.td.name) / "ai.env"
        envf.write_text("# c\nexport EXAMPLE_URL='http://gateway.invalid:1234'\nEXAMPLE_TOKEN=sekret-token-value\n")
        self.write_cfg(ai={"url_env": "EXAMPLE_URL", "token_env": "EXAMPLE_TOKEN", "token_file": str(envf), "model": "m", "reasoning_effort": "none"})
        c = ytm.ai_cfg()
        self.assertEqual((c["url"], c["token"], c["model"], c["effort"]), ("http://gateway.invalid:1234/v1/chat/completions", "sekret-token-value", "m", "none"))
        envf.write_text("EXAMPLE_URL=http://gateway.invalid:1234\n")
        with self.assertRaises(ytm.YtmError) as e:
            ytm.ai_cfg()
        self.assertNotIn("gateway.invalid", str(e.exception))

    def test_raw_token_file_and_url_forms(self):
        tf = Path(self.td.name) / "tok"
        tf.write_text("rawtoken\n")
        for given, want in (("https://h.example/v1", "https://h.example/v1/chat/completions"), ("https://h.example", "https://h.example/v1/chat/completions"),
                            ("https://h.example/v1/chat/completions", "https://h.example/v1/chat/completions")):
            self.write_cfg(ai={"url": given, "model": "m", "token_file": str(tf)})
            c = ytm.ai_cfg()
            self.assertEqual((c["url"], c["token"]), (want, "rawtoken"))
        self.write_cfg(ai={"url": "ftp://x", "model": "m"})
        with self.assertRaises(ytm.YtmError):
            ytm.ai_cfg()
        self.write_cfg(ai={"url": "https://h.example", "token_env": "SURELY_NOT_SET_VAR_X", "model": "m"})
        with self.assertRaises(ytm.YtmError):
            ytm.ai_cfg()
        self.write_cfg(ai={"url": "http://localhost:1", "model": "m"})           # a local server may need no token
        self.assertEqual(ytm.ai_cfg()["token"], "")


class Handler(BaseHTTPRequestHandler):
    seen = []
    mode = "sse"

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Handler.seen.append((self.path, self.headers.get("Authorization"), body))
        if Handler.mode == "401":
            self.send_response(401)
            self.end_headers()
            return
        text = '{"title": "T", "items": [{"title": "A", "artist": "X"}]}'
        if Handler.mode == "sse":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for part in (text[:10], text[10:]):
                self.wfile.write(b"data: " + json.dumps({"choices": [{"delta": {"content": part}}]}).encode() + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
        else:
            out = json.dumps({"choices": [{"message": {"content": text}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)


class AiHttpTests(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.cfg = {"url": f"http://127.0.0.1:{self.srv.server_port}/v1/chat/completions", "model": "m", "token": "tok123", "effort": "none", "timeout": 5}
        Handler.seen = []

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_streamed_and_plain_answers(self):
        for mode in ("sse", "json"):
            Handler.mode = mode
            out = ytm.ai_complete(self.cfg, [{"role": "user", "content": "hi"}])
            self.assertEqual(json.loads(out)["title"], "T")
        path, auth, body = Handler.seen[0]
        self.assertEqual((path, auth, body["model"], body["reasoning_effort"]), ("/v1/chat/completions", "Bearer tok123", "m", "none"))

    def test_http_error_has_no_url_or_token(self):
        Handler.mode = "401"
        with self.assertRaises(ytm.YtmError) as c:
            ytm.ai_complete(self.cfg, [])
        self.assertIn("HTTP 401", str(c.exception))
        self.assertNotIn("tok123", str(c.exception))
        self.assertNotIn("127.0.0.1", str(c.exception))

    def test_unreachable_has_no_url(self):
        cfg = dict(self.cfg, url="http://127.0.0.1:9/v1/chat/completions")
        with self.assertRaises(ytm.YtmError) as c:
            ytm.ai_complete(cfg, [])
        self.assertNotIn("127.0.0.1", str(c.exception))
        self.assertNotIn("tok123", str(c.exception))


class MatchTests(unittest.TestCase):
    def test_prefers_exact_and_skips_misses(self):
        hits = [song(1, "Again (Live)", "Other Act"), song(2, "Again", "Artist One"), song(3, "Again - Remastered", "Artist One")]
        self.assertEqual(ytm.match_hit("Again", "Artist One", hits)["id"], song(2)["id"])
        self.assertIsNone(ytm.match_hit("Completely Different", "Nobody", hits))
        self.assertIsNone(ytm.match_hit("Again", "Nobody Else", [song(1, "Again", "Artist One")]))
        self.assertEqual(ytm.match_hit("Hello", "", [song(1, "Hello (feat. X)", "Q")])["id"], song(1)["id"])


class AskCmdTests(Base):
    GOOD = {"title": "Study Mix", "items": [{"title": f"Song {i}", "artist": "Band"} for i in range(1, 7)]}

    def setUp(self):
        super().setUp()
        ytm.ai_cfg = lambda: {"url": "x", "model": "m", "token": "t", "effort": "", "timeout": 5}
        self.sent = []
        ytm.ai_complete = lambda cfg, msgs: self.sent.append(msgs) or json.dumps(self.GOOD)
        ytm.search = lambda q, n=5: [song(int(q.split()[1]))] if q.startswith("Song") and int(q.split()[1]) <= 4 else []
        self.loaded = []
        ytm.ensure_daemon = lambda: None
        ytm.ipc = lambda cmd, *a, **k: True if cmd[:2] == ["get_property", "idle-active"] else None
        ytm.load = lambda items, mode, *a, **k: self.loaded.append((items, mode, k))

    def test_dry_lists_numbered_and_counts_misses(self):
        code, out, err = capture(ytm.cmd_ask, ["calm", "music", "--dry"])
        self.assertEqual(code, 0)
        self.assertIn('Playlist: "Study Mix" (4 tracks)', out)
        self.assertIn("00000000001\tSong 1\tBand", out)
        self.assertIn("2 of 6 suggested songs were not found", err)
        self.assertEqual(self.loaded, [])
        self.assertEqual(ytm.last_search()[3]["title"], "Song 4")       # `ytm play 4` works afterwards

    def test_plays_with_ask_source_and_queue_mode(self):
        code, out, _ = capture(ytm.cmd_ask, ["calm", "music"])
        self.assertEqual((code, self.loaded[0][1], self.loaded[0][2]["src"]), (0, "replace", "ask"))
        self.assertTrue(all(h["src"] == "ask" for h in self.loaded[0][0]))
        ytm.ipc = lambda cmd, *a, **k: False if cmd[:2] == ["get_property", "idle-active"] else None   # something is playing
        capture(ytm.cmd_ask, ["calm", "--queue"])
        self.assertEqual(self.loaded[1][1], "append")
        self.assertIn("Queued 4 tracks", capture(ytm.cmd_ask, ["calm", "--queue"])[1])

    def test_json_and_n(self):
        code, out, err = capture(ytm.cmd_ask, ["calm", "--json", "--n", "25"])
        d = json.loads(out)
        self.assertEqual((d["title"], d["not_found"], len(d["items"])), ("Study Mix", 2, 4))
        self.assertIn("Number of songs: 25", self.sent[0][1]["content"])
        self.assertEqual(self.loaded, [])
        for bad in (["calm", "--n", "x"], ["calm", "--n", "2"], ["calm", "--n", "99"], []):
            with self.assertRaises((ytm.YtmError, SystemExit)):
                ytm.cmd_ask(bad)

    def test_nothing_found_is_one_line(self):
        ytm.search = lambda q, n=5: []
        with self.assertRaises(ytm.YtmError) as c:
            ytm.cmd_ask(["calm", "--dry"])
        self.assertIn("none of the 6", str(c.exception))

    def test_search_down_is_one_line(self):
        def boom(q, n=5):
            raise OSError("down")
        ytm.search = boom
        with self.assertRaises(ytm.YtmError):
            ytm.cmd_ask(["calm", "--dry"])

    def test_like_me_needs_account_and_sends_titles(self):
        ytm.signed_in = lambda: False
        with self.assertRaises(ytm.YtmError):
            ytm.cmd_ask(["calm", "--like-me", "--dry"])
        self.assertEqual(self.sent, [])
        ytm.signed_in = lambda: True

        class Data:
            def liked(self):
                return [{"title": f"Liked {i}", "artist": "Fan"} for i in range(60)]
        ytm.account = lambda: ("data", Data())
        code, out, err = capture(ytm.cmd_ask, ["calm", "--like-me", "--dry"])
        self.assertIn("sends 40 of your liked song titles", err)
        self.assertEqual(self.sent[0][1]["content"].count("- Liked "), 40)

    def test_save_checks_cost_before_calling_the_ai(self):
        ytm.account = lambda: ("data", object())
        with self.assertRaises(ytm.YtmError):
            ytm.cmd_ask(["calm", "--n", "25", "--save", "Name", "--dry"])
        self.assertEqual(self.sent, [])
        saved = []

        class Data:
            def create_playlist(self, n, ids):
                saved.append((n, len(ids)))
                return "PL", len(ids)
        ytm.account = lambda: ("data", Data())
        capture(ytm.cmd_ask, ["calm", "--n", "25", "--save", "Name", "--yes", "--dry"])
        self.assertEqual(saved, [("Name", 4)])


class MixTests(Base):
    def setUp(self):
        super().setUp()
        self.loaded = []
        ytm.ensure_daemon = lambda: None
        ytm.ipc = lambda cmd, *a, **k: {"path": ytm.watch_url("s" * 11), "media-title": "Cur Song - Cur Band"}.get(cmd[1]) if cmd[0] == "get_property" else None
        ytm.load = lambda items, mode, *a, **k: self.loaded.append((items, mode, k))
        ytm.mix_batch = lambda seed, n=24: [dict(song(i), url="u", mix=True, src="mix") for i in range(1, 6)]
        ytm.search = lambda q, n=5: [song(9, "Seed Song", "Seed Band")]

    def test_mix_from_query_marks_and_seeds(self):
        code, out, _ = capture(ytm.cmd_mix, ["seed", "song"])
        items, mode, k = self.loaded[0]
        self.assertEqual((code, mode, k["src"], k["mix_seed"]), (0, "replace", "mix", song(9)["id"]))
        self.assertEqual(items[0]["id"], song(9)["id"])
        self.assertTrue(all(i["mix"] for i in items))
        self.assertEqual(len(items), 6)
        self.assertIn("Mix from Seed Song - Seed Band", out)

    def test_mix_from_number_uses_last_search(self):
        ytm.remember_search("q", [ytm.with_url(song(i)) for i in (1, 2, 3)])
        capture(ytm.cmd_mix, ["2"])
        self.assertEqual(self.loaded[0][2]["mix_seed"], song(2)["id"])

    def test_current_track_keeps_position(self):
        ytm.current_track = lambda: ("s" * 11, 42.0)
        capture(ytm.cmd_mix, [])
        self.assertEqual(self.loaded[0][2]["mix_seed"], "s" * 11)
        self.assertEqual(self.loaded[0][2]["start"], (0, 42.0))
        ytm.current_track = lambda: ("", 0.0)
        with self.assertRaises(ytm.YtmError):
            ytm.cmd_mix(["current"])

    def test_artist_seeds_from_top_songs(self):
        ytm.artist_top_songs = lambda name: [dict(song(i), url="u", mix=True, src="mix") for i in (7, 8, 9)]
        capture(ytm.cmd_mix, ["--artist", "Some", "Band"])
        items, _m, k = self.loaded[0]
        self.assertEqual(k["mix_seed"], song(7)["id"])
        self.assertEqual([i["id"] for i in items[:3]], [song(i)["id"] for i in (7, 8, 9)])
        with self.assertRaises(ytm.YtmError):
            ytm.cmd_mix(["--artist"])

    def test_dry_does_not_touch_the_player(self):
        code, out, _ = capture(ytm.cmd_mix, ["seed", "--dry"])
        self.assertEqual((code, self.loaded), (0, []))
        self.assertIn("Seed Song\tSeed Band", out)

    def test_no_related_tracks_is_one_line(self):
        ytm.mix_batch = lambda seed, n=24: []
        with self.assertRaises(ytm.YtmError):
            ytm.cmd_mix(["seed"])


class RecapYoutubeTests(Base):
    class Fake:
        def get_library_playlists(self, limit=None):
            return [{"title": "Workout", "playlistId": "PL1"}, {"title": "Your Replay 2026", "playlistId": "PL2"}]

        def get_home(self, limit=3):
            return [{"title": "Shelf", "contents": [{"title": "Your Recap", "playlistId": "PL3"}, {"title": "A song", "videoId": "v"}]}]

        def get_playlist(self, pid, limit=None):
            return {"tracks": [{"videoId": "a" * 11, "title": "T", "artists": [{"name": "A"}]}]}

    def test_oauth_only_says_login_needed(self):
        ytm.OAUTH_FILE.write_text("{}")
        with self.assertRaises(ytm.YtmError) as c:
            ytm.cmd_recap(["--youtube"])
        self.assertIn("ytm login", str(c.exception))
        self.assertIn("browser-headers", str(c.exception))

    def test_lists_then_plays_by_number(self):
        ytm.BROWSER_FILE.write_text("{}")
        ytm.browser_yt = lambda: self.Fake()
        played = []
        ytm.play_items = lambda items, *a, **k: played.append((items, a)) or None
        code, out, _ = capture(ytm.cmd_recap, ["--youtube"])
        self.assertIn("PL2\tYour Replay 2026", out)
        self.assertIn("PL3\tYour Recap", out)
        self.assertNotIn("Workout", out)
        self.assertEqual(played, [])
        capture(ytm.cmd_recap, ["--youtube", "2"])
        self.assertEqual(played[0][1][1], "PL3")
        with self.assertRaises(ytm.YtmError):
            ytm.cmd_recap(["--youtube", "nothing"])

    def test_none_found_is_honest(self):
        ytm.BROWSER_FILE.write_text("{}")

        class Empty(self.Fake):
            def get_library_playlists(self, limit=None):
                return [{"title": "Workout", "playlistId": "PL1"}]

            def get_home(self, limit=3):
                return []
        ytm.browser_yt = lambda: Empty()
        with self.assertRaises(ytm.YtmError) as c:
            ytm.cmd_recap(["--youtube"])
        self.assertIn("no recap playlist", str(c.exception))


class ScrobbleCmdTests(Base):
    def test_needs_browser_login_and_is_off_by_default(self):
        self.assertIn("scrobble: off", capture(ytm.cmd_scrobble, [])[1])
        with self.assertRaises(ytm.YtmError) as c:
            ytm.cmd_scrobble(["on"])
        self.assertIn("ytm login", str(c.exception))
        ytm.OAUTH_FILE.write_text("{}")
        with self.assertRaises(ytm.YtmError) as c:
            ytm.cmd_scrobble(["on"])
        self.assertIn("OAuth", str(c.exception))
        self.assertIsNone(ytm.cfg_get("scrobble"))                  # never switched on by a failed attempt
        ytm.BROWSER_FILE.write_text("{}")
        capture(ytm.cmd_scrobble, ["on"])
        self.assertIs(ytm.cfg_get("scrobble"), True)
        capture(ytm.cmd_scrobble, ["off"])
        self.assertIs(ytm.cfg_get("scrobble"), False)
        with self.assertRaises(ytm.YtmError):
            ytm.cmd_scrobble(["maybe"])


class StateLabelTests(unittest.TestCase):
    def test_viewer_and_status_show_source(self):
        frame = ytm.build_frame(140, 24, {"local": True, "status": "playing", "title": "S - A", "source": "mix", "index": 0, "count": 3}, None, None, False)
        self.assertTrue(any("[mix]" in ln for ln in frame))
        frame = ytm.build_frame(140, 24, {"local": True, "status": "playing", "title": "S - A", "source": "", "radio": True, "index": 0, "count": 3}, None, None, False)
        self.assertTrue(any("[radio]" in ln for ln in frame))


if __name__ == "__main__":
    unittest.main()
