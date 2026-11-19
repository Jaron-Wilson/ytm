"""CLI behaviour with stubbed search: no network, no player, no account (python3 -m unittest discover tests)."""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm  # noqa: E402

HITS = [{"id": f"{i:011d}", "title": t, "artist": a, "duration": "3:00", "album": ""} for i, (t, a) in
        enumerate([("Again", "Artist One"), ("Again (feat. X)", "Artist Two"), ("Other Song", "Some Band")], 1)]


class Tmp(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self._old = (ytm.LAST_SEARCH, ytm.search)
        ytm.LAST_SEARCH = Path(self.d.name) / "last.json"
        ytm.search = lambda q, n=5: [dict(h) for h in HITS][:n]

    def tearDown(self):
        ytm.LAST_SEARCH, ytm.search = self._old
        self.d.cleanup()


class NumberTests(Tmp):
    def test_refs(self):
        self.assertEqual(ytm.parse_refs(["3"]), [3])
        self.assertEqual(ytm.parse_refs(["1", "4", "6"]), [1, 4, 6])
        self.assertEqual(ytm.parse_refs(["2-5"]), [2, 3, 4, 5])
        self.assertIsNone(ytm.parse_refs(["again"]))

    def test_number_uses_last_search(self):
        ytm.remember_search("again", [ytm.with_url(h) for h in HITS])
        items, labels = ytm.pick_items(["1"], 1, False, False)
        self.assertEqual((items[0]["title"], labels), ("Again", ["#1"]))
        items, labels = ytm.pick_items(["2-3"], 1, False, False)
        self.assertEqual([i["artist"] for i in items], ["Artist Two", "Some Band"])
        with self.assertRaises(SystemExit):
            ytm.pick_items(["9"], 1, False, False)

    def test_text_matches_unique_title_then_searches(self):
        ytm.remember_search("x", [ytm.with_url(h) for h in HITS])
        items, labels = ytm.pick_items(["other"], 1, False, False)
        self.assertEqual(labels, ["#3"])
        items, labels = ytm.pick_items(["again"], 1, False, False)   # two titles contain it: fresh search, top hit
        self.assertEqual(labels, [""])

    def test_search_flag_forces_text(self):
        ytm.remember_search("x", [ytm.with_url(h) for h in HITS])
        items, labels = ytm.pick_items(["3"], 1, False, True)
        self.assertEqual(labels, [""])


class StdinTests(Tmp):
    def feed(self, text):
        old = sys.stdin
        sys.stdin = io.StringIO(text)
        try:
            return ytm.stdin_items()
        finally:
            sys.stdin = old

    def test_lines(self):
        items = self.feed("dQw4w9WgXcQ\nhttps://music.youtube.com/watch?v=aaaaaaaaaaa&list=PLx\n"
                          f"{HITS[2]['id']}\tOther Song\tSome Band\t3:00\nfree text query\n\n")
        self.assertEqual([i["id"] for i in items][:3], ["dQw4w9WgXcQ", "aaaaaaaaaaa", HITS[2]["id"]])
        self.assertEqual(items[3]["title"], "Again")        # the stubbed search answered the free text
        self.assertEqual(items[2]["artist"], "Some Band")


class OutputTests(Tmp):
    def run_emit(self, o):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ytm.emit_rows(HITS, o, ("id", "title", "artist", "duration"), lambda r, i: "human")
        return buf.getvalue()

    def test_tsv_when_piped(self):
        o, _ = ytm.out_opts([])
        out = self.run_emit(o).splitlines()
        self.assertEqual(out[0].split("\t"), [HITS[0]["id"], "Again", "Artist One", "3:00"])

    def test_ids_json_format(self):
        o, rest = ytm.out_opts(["x", "--ids"])
        self.assertEqual(rest, ["x"])
        self.assertEqual(self.run_emit(o).split(), [h["id"] for h in HITS])
        o, _ = ytm.out_opts(["--json"])
        import json
        self.assertEqual(json.loads(self.run_emit(o))[1]["artist"], "Artist Two")
        o, _ = ytm.out_opts(["--jsonl"])
        self.assertEqual(len(self.run_emit(o).splitlines()), 3)
        o, _ = ytm.out_opts(["--format", "{title} - {artist}"])
        self.assertEqual(self.run_emit(o).splitlines()[0], "Again - Artist One")
        with self.assertRaises(SystemExit):
            self.run_emit(ytm.out_opts(["--format", "{nope}"])[0])


class SeekTests(unittest.TestCase):
    def test_parse(self):
        p = ytm.parse_seek
        self.assertEqual(p("+10"), ("rel", 10))
        self.assertEqual(p("-12"), ("rel", -12))
        self.assertEqual(p("10"), ("rel", 10))
        self.assertEqual(p("5s"), ("rel", 5))
        self.assertEqual(p("-30s"), ("rel", -30))
        self.assertEqual(p("1m"), ("rel", 60))
        self.assertEqual(p("+1m30s"), ("rel", 90))
        self.assertEqual(p("1:30"), ("abs", 90))
        self.assertEqual(p("0:45"), ("abs", 45))
        self.assertEqual(p("1:02:03"), ("abs", 3723))
        self.assertEqual(p("@90"), ("abs", 90))
        self.assertEqual(p("50%"), ("pct", 50))
        for bad in ("abc", "", "5x", "%", "150%", "1:2:3:4", "--5"):
            with self.assertRaises(ValueError):
                p(bad)


class ExclusionTests(unittest.TestCase):
    def test_ytm_own_mpris_player_is_not_external(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ytm_external", ROOT / "ytm_external.py")
        ext = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ext)
        own = {"id": "ytm", "player": "ytm", "app": "ytm (YouTube Music)", "title": "Song", "artist": "A", "status": "Playing"}
        other = {"id": "chromium.instance1", "app": "Chromium", "title": "Tab", "artist": "", "status": "Playing"}
        phone = {"id": "kdeconnect.mpris_abc", "player": "kdeconnect.mpris_abc", "app": "YouTube Music - Phone", "title": "P", "status": "Playing"}
        out = ext.normalize([own, other, phone])
        self.assertEqual([s["title"] for s in out], ["Tab", "P"])
        self.assertEqual(out[1].get("remote"), "phone")
        self.assertNotIn("remote", out[0])


class NoTracebackTests(unittest.TestCase):
    CASES = [["seek"], ["seek", "abc"], ["seek", "1:2:3:4"], ["ff", "x"], ["rw", "-"], ["vol"], ["vol", "loud"], ["vol", "999"], ["jump"], ["jump", "x"],
             ["remove", "99"], ["clear"], ["search"], ["play"], ["queue", "-i"], ["status"], ["status", "--format"], ["status", "-q"], ["list"],
             ["take"], ["take", "nobody"], ["send"], ["send", "nobody"], ["devices"], ["devices", "--forget"], ["yield", "maybe"],
             ["autoplay", "maybe"], ["login", "--file", "/nonexistent"], ["playlist"], ["playlist", "3"], ["playlists"], ["liked"], ["lib"],
             ["play-playlist"], ["next"], ["prev"], ["pause"], ["resume"], ["toggle"], ["stop"], ["restart"], ["skiip"], ["nonsense"], ["help"], ["doctor"], ["p"], ["play"],
             ["ask"], ["ask", "calm music"], ["ask", "x", "--n"], ["mix"], ["mix", "current"], ["mix", "--artist"], ["history"], ["history", "clear"],
             ["history", "import"], ["history", "import", "/nonexistent"], ["history", "--since", "soon"], ["recap"], ["recap", "soon"],
             ["recap", "2026"], ["recap", "--youtube"], ["scrobble"], ["scrobble", "on"], ["scrobble", "maybe"]]

    def test_no_traceback(self):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, HOME=d, YTM_HOME=d + "/data", YTM_AUTH_DIR=d + "/cfg", XDG_RUNTIME_DIR=d + "/run", APPDATA=d, LOCALAPPDATA=d)
            for args in self.CASES:
                r = subprocess.run([sys.executable, str(ROOT / "ytm.py")] + args, env=env, capture_output=True, text=True, timeout=30,
                                   stdin=subprocess.DEVNULL)
                self.assertNotIn("Traceback", r.stderr + r.stdout, args)
                if args not in (["help"], ["status", "-q"], ["stop"]):
                    self.assertTrue(r.stderr.strip() or r.stdout.strip(), args)


if __name__ == "__main__":
    unittest.main()
