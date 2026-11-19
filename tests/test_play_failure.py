"""A track that cannot play is skipped, a stop in a jam keeps the room, and the guests are told."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ytm  # noqa: E402
import ytm_tunnel  # noqa: E402


class Writer:
    def __init__(self):
        self.cmds = []

    def write(self, b):
        self.cmds.append(json.loads(b)["command"])


class StopInJam(unittest.TestCase):
    def test_jam_keeps_queue_and_notes(self):
        w, props = Writer(), {}
        with mock.patch.object(ytm, "jam_active", return_value=True), mock.patch.object(ytm, "dlog") as dl:
            ytm.stop_playback(w, props, "5 tracks in a row failed")
        self.assertEqual(w.cmds, [["stop", "keep-playlist"]])
        self.assertTrue(props["note"].startswith("host player stopped"))
        self.assertIn("room stays up", dl.call_args[0][0])

    def test_alone_clears(self):
        w = Writer()
        with mock.patch.object(ytm, "jam_active", return_value=False), mock.patch.object(ytm, "dlog"):
            ytm.stop_playback(w, {}, "x")
        self.assertEqual(w.cmds, [["playlist-clear"], ["stop"]])

    def test_retry_pause_pauses_then_resumes(self):
        w, props = Writer(), {}
        asyncio.run(ytm.retry_pause(w, props, 0.01))
        self.assertEqual(w.cmds, [["set_property", "pause", True], ["set_property", "pause", False]])
        self.assertFalse(props["_backoff"])

    def test_mpv_error_tail(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d, "mpv.log")
            f.write_text("[ytdl_hook] ERROR: [youtube] abc: Sign in to confirm\nfine line\n")
            with mock.patch.object(ytm, "MPVLOG", f):
                self.assertIn("Sign in to confirm", ytm.mpv_error_tail())
            with mock.patch.object(ytm, "MPVLOG", Path(d, "none")):
                self.assertEqual(ytm.mpv_error_tail(), "")


class NoteField(unittest.TestCase):
    def test_play_note_is_kept_and_cleaned(self):
        p = ytm_tunnel.sanitize_play({"vid": "abcdefghijk", "note": "skipped: can't play X"}, 1000, 1)
        self.assertEqual(p["note"], "skipped: can't play X")
        self.assertEqual(ytm_tunnel.sanitize_play({"vid": "abcdefghijk"}, 1000, 1)["note"], "")

    def test_state_file_note_expires(self):
        import time
        props = {"idle-active": True, "note": "n", "note_at": time.time() - 60}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ytm, "STATE", Path(d, "state.json")):
            ytm.write_state(props)
            self.assertEqual(json.loads(Path(d, "state.json").read_text())["note"], "")
            props["note_at"] = time.time()
            ytm.write_state(props)
            self.assertEqual(json.loads(Path(d, "state.json").read_text())["note"], "n")


if __name__ == "__main__":
    unittest.main()
