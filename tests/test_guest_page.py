"""The guest page: one design in both relays (the local page and the Worker's generated copy), the Simple/Terminal toggle, no
innerHTML, a script that parses."""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "ytm_jam_page.html").read_text()
WORKER = (ROOT / "jam-relay" / "src" / "page.js").read_text()


class GuestPage(unittest.TestCase):
    def test_both_looks_and_the_remembered_toggle(self):
        for needle in ('id="look"', 'id="term"', "ytm_jam_look", "Up next", "waiting for host", "Tap to start", 'id="sync-dot"', "joinStep"):
            self.assertIn(needle, HTML, needle)

    def test_a_song_that_cannot_embed_is_said_and_skipped_not_left_silent(self):
        for needle in ("This song can't play in the browser", "blockedVid", "can't play here", "next song"):
            self.assertIn(needle, HTML, needle)
            self.assertIn(needle.replace("'", "'"), WORKER, needle)

    def test_ios_safe_player_and_no_youtube_links(self):
        import re
        for needle in ("youtube-nocookie.com", "playsinline: 1", "fs: 0", "disablekb: 1", "modestbranding: 1", "origin: location.origin", "controls: 0", "rel: 0"):
            self.assertIn(needle, HTML, needle)
        for text in (HTML, WORKER):
            self.assertIsNone(re.search(r"href\s*=\s*[\"'][^\"']*(youtube\.com|youtu\.be)", text))
            self.assertNotIn("music.youtube.com", text)                       # a link there opens the app on an iPhone
            self.assertNotIn("youtu.be/", text)
        self.assertNotIn("display:none", HTML.split("#yt-wrap{")[1].split("}")[0])    # the player stays visible (small), iOS refuses hidden ones
        self.assertIn("player.playVideo();", HTML.split('$("tap").onclick')[1].split("function makePlayer")[0])   # inside the tap handler

    def test_safe_by_construction(self):
        for bad in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write", "eval("):
            self.assertNotIn(bad, HTML, bad)

    def test_worker_copy_matches(self):
        for needle in ("ytm_jam_look", "joinStep", "waiting for host", "Tap to start", "search is turned off" if False else "turned off"):
            self.assertIn(needle, WORKER, needle)
        self.assertIn("function termLines", WORKER)

    def test_script_parses(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = HTML[HTML.index("<script>") + 8:HTML.index("</script>")]
        r = subprocess.run(["node", "-e", "new Function(require('fs').readFileSync(0,'utf8'))"], input=js, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
