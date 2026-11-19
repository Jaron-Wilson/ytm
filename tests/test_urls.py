"""Link handling for play, queue and clip (stubbed, no network, no player)."""
import contextlib
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ytm  # noqa: E402

V = "dQw4w9WgXcQ"


class ParseTests(unittest.TestCase):
    TABLE = [
        (f"https://music.youtube.com/watch?v={V}", ("video", V, "", 0)),
        (f"https://music.youtube.com/watch?v={V}&list=PLabcdefghijk&si=XYZ&feature=share", ("video", V, "PLabcdefghijk", 0)),
        (f"https://www.youtube.com/watch?v={V}&t=90s", ("video", V, "", 90)),
        (f"https://www.youtube.com/watch?v={V}&t=1m30s&pp=abc&playnext=1&drli=1", ("video", V, "", 90)),
        (f"https://youtu.be/{V}?si=trackingtoken", ("video", V, "", 0)),
        (f"https://youtu.be/{V}?t=45", ("video", V, "", 45)),
        (f"https://m.youtube.com/shorts/{V}", ("video", V, "", 0)),
        ("https://music.youtube.com/playlist?list=RDCLAK5uy_abcdefghijklmnopqrstuvwxyz0123456&si=x", ("playlist", "", "RDCLAK5uy_abcdefghijklmnopqrstuvwxyz0123456", 0)),
        ("https://music.youtube.com/playlist?list=OLAK5uy_abcdefghijklmnopqrstuvwxyz012345678", ("playlist", "", "OLAK5uy_abcdefghijklmnopqrstuvwxyz012345678", 0)),
        (f"https://music.youtube.com/playlist?list=RDAMVM{V}", ("playlist", "", f"RDAMVM{V}", 0)),
        ("https://www.youtube.com/playlist?list=PLabcdefghijklmnop", ("playlist", "", "PLabcdefghijklmnop", 0)),
        ("https://music.youtube.com/browse/MPREb_abcdefghijk", ("browse", "", "", 0)),
    ]

    def test_table(self):
        for url, (kind, vid, lst, t) in self.TABLE:
            u = ytm.parse_yt_url(url)
            self.assertIsNotNone(u, url)
            self.assertEqual((u["kind"], u["vid"], u["list"], u["t"]), (kind, vid, lst, float(t)), url)
        self.assertEqual(ytm.parse_yt_url("https://music.youtube.com/browse/MPREb_abcdefghijk")["browse"], "MPREb_abcdefghijk")

    def test_not_links(self):
        for bad in ("daft punk", V, "https://example.com/watch?v=" + V, "https://music.youtube.com/", "https://music.youtube.com/watch?v=short",
                    "https://music.youtube.com/playlist?list=", "ftp://youtu.be/" + V, ""):
            self.assertIsNone(ytm.parse_yt_url(bad), bad)

    def test_times(self):
        self.assertEqual([ytm.parse_time(x) for x in ("90", "90s", "1m30s", "1h2m3s", "", "x", "m")], [90, 90, 90, 3723, 0, 0, 0])

    def test_cut_links_get_the_tip(self):
        for cut in ("https://music.youtube.com/watch?", "https://music.youtube.com/watch?v=", f"https://www.youtube.com/watch?v={V}&", "https://www.youtube.com/watch",
                    "https://music.youtube.com/playlist?"):
            self.assertTrue(ytm.cut_url_hint(cut), cut)
        for fine in (f"https://music.youtube.com/watch?v={V}", "https://example.com/x?", "daft punk", ""):
            self.assertFalse(ytm.cut_url_hint(fine), fine)


class PlayUrlTests(unittest.TestCase):
    def setUp(self):
        self.old = {n: getattr(ytm, n) for n in ("ensure_daemon", "ipc", "load", "video_info", "playlist_from_url", "read_clipboard", "cmd_play_queue")}
        self.loaded = []
        ytm.ensure_daemon = lambda: None
        ytm.ipc = lambda cmd, *a, **k: True if cmd[1:2] == ["idle-active"] else None
        ytm.load = lambda items, mode, plist="", shuffle=False, **k: self.loaded.append((items, mode, plist, k))
        ytm.video_info = lambda vid: {"id": vid, "url": ytm.watch_url(vid), "title": "Real Title", "artist": "Real Artist", "duration": "3:00"}
        ytm.playlist_from_url = lambda u: ("My Mix", [{"id": f"{i:011d}", "url": "u", "title": f"T{i}", "artist": "A", "duration": ""} for i in range(1, 4)], u["list"] or "PLx")

    def tearDown(self):
        for n, v in self.old.items():
            setattr(ytm, n, v)

    def run_play(self, cmd, url, **kw):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ytm.play_url(cmd, ytm.parse_yt_url(url), kw.get("autoplay"), kw.get("shuffle", False))
        return buf.getvalue()

    def test_video_prints_the_real_title_and_starts_at_t(self):
        out = self.run_play("play", f"https://youtu.be/{V}?t=1m5s")
        self.assertIn("Playing: Real Title - Real Artist [3:00]", out)
        self.assertNotIn("http", out)
        self.assertEqual(self.loaded[0][3]["start"], (0, 65.0))

    def test_playlist_loads_all_tracks_and_says_so(self):
        out = self.run_play("play", "https://music.youtube.com/playlist?list=RDCLAK5uy_abcdefghijklmn&si=x&feature=share")
        self.assertIn('Playing playlist "My Mix" (3 tracks)', out)
        items, mode, plist, k = self.loaded[0]
        self.assertEqual((len(items), mode, plist), (3, "replace", "RDCLAK5uy_abcdefghijklmn"))

    def test_queue_appends_when_something_plays(self):
        ytm.ipc = lambda cmd, *a, **k: False if cmd[1:2] == ["idle-active"] else None
        out = self.run_play("queue", "https://music.youtube.com/playlist?list=PLabcdefghijk")
        self.assertIn('Queued playlist "My Mix"', out)
        self.assertEqual(self.loaded[0][1], "append")

    def test_video_in_a_playlist(self):
        out = self.run_play("play", f"https://music.youtube.com/watch?v={V}&list=PLabcdefghijk")
        self.assertIn("(+2 more from its playlist)", out)


class ClipTests(unittest.TestCase):
    def test_clip_plays_the_first_nonblank_line(self):
        old = (ytm.read_clipboard, ytm.cmd_play_queue)
        calls = []
        ytm.read_clipboard = lambda: "\n  https://youtu.be/dQw4w9WgXcQ  \nsecond line"
        ytm.cmd_play_queue = lambda cmd, rest: calls.append((cmd, rest)) or 0
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                ytm.cmd_clip([])
                ytm.cmd_clip(["--queue"])
            ytm.read_clipboard = lambda: "   \n"
            with self.assertRaises(ytm.YtmError):
                ytm.cmd_clip([])
        finally:
            ytm.read_clipboard, ytm.cmd_play_queue = old
        self.assertEqual(calls, [("play", ["https://youtu.be/dQw4w9WgXcQ"]), ("queue", ["https://youtu.be/dQw4w9WgXcQ"])])

    def test_no_clipboard_tool_is_one_line(self):
        old = ytm.shutil.which
        ytm.shutil.which = lambda n, **k: None
        try:
            if not ytm.WIN and sys.platform != "darwin":
                with self.assertRaises(ytm.YtmError):
                    ytm.read_clipboard()
        finally:
            ytm.shutil.which = old


if __name__ == "__main__":
    unittest.main()
