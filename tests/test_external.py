"""ytm_external: normalize(), the KDE Connect playing inference and the poll back-off (no bus, no network)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ytm_external as ext  # noqa: E402


def raw(id_, app, status="Playing", title="t", **kw):
    return {"id": id_, "app": app, "status": status, "title": title, "artist": "a", "position": 1.0, "duration": 100.0, **kw}


class NormalizeWindows(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(ext, "WINDOWS", True)
        p.start()
        self.addCleanup(p.stop)

    def test_browser_and_pwa_source_ids_are_kept(self):
        for ident in ("chrome.exe", "msedge.exe", "Chrome._crx_abcdefgh", "MSEdge.PWA.xyz", "Microsoft.Edge.Stable", "Spotify.exe"):
            with self.subTest(ident=ident):
                out = ext.normalize([raw(ident, ident, title="song " + ident)])
                self.assertEqual(len(out), 1)
                self.assertEqual(out[0]["state"], "playing")

    def test_browser_kinds(self):
        self.assertEqual(ext.normalize([raw("msedge.exe", "msedge.exe")])[0]["kind"], "browser")
        self.assertEqual(ext.normalize([raw("Spotify.exe", "Spotify.exe")])[0]["kind"], "app")

    def test_mpv_and_ytm_are_dropped(self):
        for ident in ("mpv.exe", "mpv", "ytm.exe", "ytm"):
            with self.subTest(ident=ident):
                self.assertEqual(ext.normalize([raw(ident, ident)]), [])

    def test_mpv_filter_is_exact_not_substring(self):
        self.assertTrue(ext.is_mpv("mpv.exe mpv.exe"))
        self.assertFalse(ext.is_mpv("chrome._crx_mpvfoo chrome"))

    def test_stopped_and_untitled_dropped(self):
        self.assertEqual(ext.normalize([raw("chrome.exe", "chrome.exe", status="Stopped")]), [])
        self.assertEqual(ext.normalize([raw("chrome.exe", "chrome.exe", title="")]), [])


class NormalizeLinux(unittest.TestCase):
    def test_ytm_player_dropped_others_kept(self):
        with mock.patch.object(ext, "WINDOWS", False):
            self.assertEqual(ext.normalize([raw("ytm", "ytm")]), [])
            self.assertEqual(len(ext.normalize([raw("chromium.instance1", "Chromium")])), 1)

    def test_kdeconnect_marks_phone(self):
        with mock.patch.object(ext, "WINDOWS", False):
            s = ext.normalize([raw("kdeconnect.mpris_abc", "Phone app")])[0]
            self.assertEqual((s["remote"], s["via"]), ("phone", "kdeconnect"))


class KdeInference(unittest.TestCase):
    def test_idle_phone_stays_paused(self):
        k = ext.KdeTracker()
        for t in range(0, 120, 5):
            self.assertEqual(k.update("Paused", False, 0.0, "x", 1000.0 + t), "Paused")

    def test_status_playing_or_remote_playing(self):
        self.assertEqual(ext.KdeTracker().update("Playing", False, 0.0, "x", 1.0), "Playing")
        self.assertEqual(ext.KdeTracker().update("Paused", True, 0.0, "x", 1.0), "Playing")

    def test_position_advancing_means_playing_then_holds_then_expires(self):
        k = ext.KdeTracker()
        self.assertEqual(k.update("Paused", False, 10.0, "x", 1000.0), "Paused")
        self.assertEqual(k.update("Paused", False, 15.0, "x", 1005.0), "Playing")
        self.assertEqual(k.update("Paused", False, 15.0, "x", 1010.0), "Playing")   # held
        self.assertEqual(k.update("Paused", False, 15.0, "x", 1000.0 + 5 + ext.KDE_POS_HOLD + 1), "Paused")

    def test_tiny_position_jitter_is_not_playing(self):
        k = ext.KdeTracker()
        k.update("Paused", False, 10.0, "x", 1000.0)
        self.assertEqual(k.update("Paused", False, 10.2, "x", 1005.0), "Paused")

    def test_recent_title_change_means_playing_for_the_window(self):
        k = ext.KdeTracker()
        self.assertEqual(k.update("Paused", False, 0.0, "one", 1000.0), "Paused")     # first sighting is not a change
        self.assertEqual(k.update("Paused", False, 0.0, "two", 1010.0), "Playing")
        self.assertEqual(k.update("Paused", False, 0.0, "two", 1010.0 + ext.KDE_TITLE_WINDOW - 1), "Playing")
        self.assertEqual(k.update("Paused", False, 0.0, "two", 1010.0 + ext.KDE_TITLE_WINDOW + 1), "Paused")

    def test_session_uses_inferred_status(self):
        st = {"ident": "Phone", "status": "Paused", "eff": "Playing", "md": {"xesam:title": "x", "mpris:length": 100_000_000},
              "pos": 10.0, "pos_at": 1000.0}
        s = ext.session_from("kdeconnect.mpris_abc", st, 1004.0)
        self.assertEqual((s["status"], s["position"], s["duration"]), ("Playing", 14.0, 100.0))
        for key in ("id", "player", "app", "status", "title", "artist", "album", "url", "position", "duration", "position_at"):
            self.assertIn(key, s)


class Backoff(unittest.TestCase):
    def test_short_interval_only_while_playing(self):
        self.assertEqual(ext.poll_interval(True), ext.PLAY_POLL)
        self.assertEqual(ext.poll_interval(False), ext.IDLE_POLL)
        self.assertLess(ext.PLAY_POLL, ext.IDLE_POLL)
        self.assertLessEqual(ext.PLAY_POLL, 5.0)

    def test_idle_interval_stays_under_the_service_freshness(self):
        self.assertLess(ext.IDLE_POLL, 45)    # ytm_sync UP_SECS; the publisher also heartbeats every 15 s

    def test_player_list_refresh_rate_limited(self):
        self.assertFalse(ext.refresh_due(100.0, 100.0 + ext.KDE_REFRESH - 1))
        self.assertTrue(ext.refresh_due(100.0, 100.0 + ext.KDE_REFRESH))

    def test_reader_any_playing_with_stub_state(self):
        r = ext.MprisReader()
        r.players = {"a": {"status": "Paused", "eff": "Paused"}, "b": {"status": "Paused", "eff": "Playing"}}
        self.assertTrue(r.any_playing())
        r.players["b"]["eff"] = "Paused"
        self.assertFalse(r.any_playing())


if __name__ == "__main__":
    unittest.main()
