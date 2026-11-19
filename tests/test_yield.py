"""Scripted timelines for the yield rule (python3 -m unittest discover tests)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ytm  # noqa: E402


def ext(state, pos=None, upd=0.0, key="tab"):
    return {"key": "ext:laptop:" + key, "label": "laptop (browser: Chrome)", "state": state, "pos": pos, "updated": upd, "trusted": False}


def run(timeline, local_start, tr=None):
    """timeline: [(t, local_playing, [sessions])]; returns the first (t, label) that yields, else None."""
    tr = tr or ytm.YieldTracker()
    for t, playing, sess in timeline:
        who = tr.update(t, local_start, playing, sess)
        if who:
            return t, who
    return None


class YieldTests(unittest.TestCase):
    def test_other_starts_after_us_and_advances(self):
        tl = [(0, True, []), (2, True, []), (4, True, [ext("playing", 10, 4)]), (6, True, [ext("playing", 12, 6)]),
              (8, True, [ext("playing", 16, 8)])]
        self.assertEqual(run(tl, 0.0), (8, "laptop (browser: Chrome)"))

    def test_already_playing_before_us_never_yields(self):
        tl = [(t, True, [ext("playing", 10 + t, t)]) for t in range(0, 40, 2)]
        self.assertIsNone(run(tl, 1.0))

    def test_stuck_position_never_yields(self):
        tl = [(t, True, [ext("playing", 50, t)]) for t in range(1, 40, 2)]
        tr = ytm.YieldTracker()
        tr.update(0, 0.0, True, [])   # tracker is running before the session shows up
        self.assertIsNone(run(tl, 0.0, tr))

    def test_too_short_playing(self):
        tr = ytm.YieldTracker()
        tr.update(0, 0.0, True, [])
        self.assertIsNone(tr.update(2, 0.0, True, [ext("playing", 5, 2)]))
        self.assertIsNone(tr.update(4, 0.0, True, [ext("playing", 7, 4)]))   # only 2 s of playing so far
        self.assertEqual(tr.update(6, 0.0, True, [ext("playing", 9, 6)]), "laptop (browser: Chrome)")

    def test_we_are_not_playing(self):
        tr = ytm.YieldTracker()
        tr.update(0, 0.0, False, [])
        for t in range(2, 20, 2):
            self.assertIsNone(tr.update(t, 0.0, False, [ext("playing", t, t)]))

    def test_started_before_our_playback_is_ignored(self):
        """Another session began playing while ytm was paused; ytm resumes later: not a takeover."""
        tr = ytm.YieldTracker()
        tr.update(0, 0.0, False, [])
        res = [tr.update(t, 20.0, t >= 20, [ext("playing", t, t)]) for t in range(2, 40, 2)]
        self.assertEqual(res, [None] * len(res))

    def test_restart_of_old_session_counts(self):
        tr = ytm.YieldTracker()
        tr.update(0, 1.0, True, [ext("playing", 10, 0)])         # was playing before the tracker looked
        for t in (2, 4, 6, 8):
            self.assertIsNone(tr.update(t, 1.0, True, [ext("playing", 10 + t, t)]))
        self.assertIsNone(tr.update(10, 1.0, True, [ext("paused", 20, 10)]))
        out = [tr.update(t, 1.0, True, [ext("playing", 20 + (t - 10), t)]) for t in (12, 14, 16, 18)]
        self.assertEqual(out[-1], "laptop (browser: Chrome)")

    def test_ytm_device_trusted_no_position_needed(self):
        dev = lambda st: {"key": "ytm:pc", "label": "pc", "state": st, "pos": None, "updated": 0, "trusted": True}  # noqa: E731
        tr = ytm.YieldTracker()
        tr.update(0, 0.0, True, [])
        self.assertIsNone(tr.update(2, 0.0, True, [dev("playing")]))
        self.assertEqual(tr.update(5, 0.0, True, [dev("playing")]), "pc")

    def test_no_ping_pong_between_two_daemons(self):
        """A plays from t=0, B from t=10. A yields to B; B must never yield to A (A's session predates B's)."""
        a, b = ytm.YieldTracker(), ytm.YieldTracker()
        da = lambda st: {"key": "ytm:A", "label": "A", "state": st, "pos": None, "updated": 0, "trusted": True}  # noqa: E731
        db = lambda st: {"key": "ytm:B", "label": "B", "state": st, "pos": None, "updated": 0, "trusted": True}  # noqa: E731
        a_play, b_play, a_start, b_start = True, False, 0.0, 0.0
        a.update(0, 0.0, True, []), b.update(0, 0.0, False, [da("playing")])
        events = []
        for t in range(2, 60, 2):
            if t == 10:
                b_play, b_start = True, 10.0
            a_state, b_state = ("playing" if a_play else "paused"), ("playing" if b_play else "paused")
            ra = a.update(t, a_start, a_play, [db(b_state)])
            rb = b.update(t, b_start, b_play, [da(a_state)])
            if ra:
                a_play = False
                events.append(("A yields", t))
            if rb:
                b_play = False
                events.append(("B yields", t))
        self.assertEqual([e[0] for e in events], ["A yields"])

    def test_phone_session_is_like_any_other(self):
        ph = lambda st, p: {"key": "ext:phone:phone", "label": "phone (app: YouTube Music)", "state": st, "pos": p, "updated": p, "trusted": False}  # noqa: E731
        tr = ytm.YieldTracker()
        tr.update(0, 0.0, True, [])
        self.assertIsNone(tr.update(2, 0.0, True, [ph("playing", 1)]))
        self.assertIsNone(tr.update(4, 0.0, True, [ph("playing", 3)]))
        self.assertEqual(tr.update(6, 0.0, True, [ph("playing", 6)]), "phone (app: YouTube Music)")

    def test_sessions_from_service_answer(self):
        r = {"devices": {"me": {"daemon_up": True, "state": "playing"}, "pc": {"daemon_up": True, "state": "playing", "updated": 1},
                         "dead": {"daemon_up": False, "state": "stopped"}},
             "external": [{"device": "laptop", "key": "k", "label": "L", "state": "playing", "position": 3, "updated": 2}]}
        keys = [s["key"] for s in ytm.yield_sessions(r, "me")]
        self.assertEqual(keys, ["ytm:pc", "ext:laptop:k"])


class StatusTests(unittest.TestCase):
    def test_also_lines(self):
        devs = {"me": {"state": "playing", "daemon_up": True, "queue": [{"id": "a" * 11, "title": "Mine"}], "position": 1, "updated": 0},
                "pc": {"state": "playing", "daemon_up": True, "queue": [{"id": "b" * 11, "title": "Theirs"}], "index": 0, "position": 10,
                       "duration": 100, "updated": 0},
                "old": {"state": "paused", "daemon_up": True, "queue": [{"id": "c" * 11, "title": "Paused"}]}}
        ext = [{"state": "playing", "label": "laptop (browser: Chrome)", "device": "laptop", "title": "Tab", "artist": "Band",
                "position": 85, "duration": 220, "updated": 0, "played_at": 5},
               {"state": "paused", "label": "x", "device": "x", "title": "No"}]
        lines = ytm.also_lines(0, devs, ext, "me")
        self.assertEqual(lines, ['also playing: pc  "Theirs"  0:10/1:40   (ytm take pc)',
                                 'also playing: laptop (browser: Chrome)  "Tab" - Band  1:25/3:40   (ytm take laptop)'])
        self.assertEqual(ytm.also_lines(0, {}, [], "me"), [])


class RadioTests(unittest.TestCase):
    def test_pick_skips_seen_and_repeats(self):
        def tr(i):
            return {"videoId": f"{i:011d}", "title": f"T{i}", "artists": [{"name": "A"}], "duration": "3:00"}
        tracks = [tr(1), tr(2), tr(2), tr(3), {"title": "no id"}] + [tr(i) for i in range(4, 40)]
        got = ytm.radio_pick(tracks, {f"{1:011d}", f"{3:011d}"})
        ids = [g["id"] for g in got]
        self.assertEqual(len(got), 20)
        self.assertEqual(len(set(ids)), 20)
        self.assertNotIn(f"{1:011d}", ids)
        self.assertNotIn(f"{3:011d}", ids)
        self.assertTrue(all(g["radio"] for g in got))
        self.assertEqual(ytm.radio_pick([], set()), [])

    def test_aliases_and_suggestion(self):
        self.assertEqual(ytm.ALIASES["skip"], "next")
        self.assertEqual(ytm.ALIASES["back"], "prev")
        self.assertEqual(ytm.ALIASES["np"], "status")
        self.assertEqual(ytm.ALIASES["q"], "list")


class ViewTests(unittest.TestCase):
    def test_frame_shape_and_levels(self):
        d = {"local": True, "status": "playing", "title": "Some Song - Some Artist", "pos": 83, "dur": 200, "vol": 80,
             "index": 2, "count": 27, "next": "Next One - Band"}
        bars = ytm.Bars().step(40, 0.7, 0.8, 0.6, 1.0)
        for cols, rows in ((100, 30), (80, 24), (40, 12), (20, 6)):
            f = ytm.build_frame(cols, rows, d, ytm.logo_art(20, 10) if cols >= 64 else None, bars, False)
            self.assertEqual(len(f), rows)
            self.assertTrue(all(len(x.replace('\x00', '   ')) <= max(20, cols) for x in f), (cols, rows))
        text = "\n".join(ytm.build_frame(100, 30, d, None, bars, False)).replace("\x00", " ")
        self.assertIn("3/27", text)
        self.assertIn("1:23", text)
        self.assertIn("PLAYING", text)

    def test_levels_parse(self):
        m = {"lavfi.astats.Overall.RMS_level": "-30.0", "lavfi.astats.1.Peak_level": "-6.0", "lavfi.astats.2.Peak_level": "-inf"}
        rms, pl, pr = ytm.read_levels(m)
        self.assertAlmostEqual(rms, 0.5)
        self.assertAlmostEqual(pl, 0.9)
        self.assertEqual(pr, 0.0)
        self.assertEqual(ytm.read_levels(None), (0.0, 0.0, 0.0))

    def test_paint_only_changed_rows(self):
        a = [[("", "a"), ("", " ")], [("", "b"), ("", " ")]]
        b = [[("", "a"), ("", " ")], [("", "c"), ("", " ")]]
        out = ytm.paint_grid(a, b, 3)
        self.assertNotIn("\x1b[1;1H", out)
        self.assertIn("\x1b[2;1H", out)


if __name__ == "__main__":
    unittest.main()
