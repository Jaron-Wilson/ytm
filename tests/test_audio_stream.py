"""Background audio for public jams: the relay encodes the host's song into one MP3 stream (ffmpeg), only joined guests get it, listeners are
capped, and nothing is left running. Real LocalRelay on its own port and a real ffmpeg on a generated file: no YouTube, no network."""
import http.client
import json
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import ytm  # noqa: E402
import ytm_relay  # noqa: E402
import ytm_tunnel  # noqa: E402
from test_localrelay import SECRET, VID, VID2, join  # noqa: E402

FFMPEG = ytm_tunnel.find_ffmpeg()


def leftovers(tag: str) -> list[str]:
    out = subprocess.run(["pgrep", "-f", f"[{tag[0]}]{tag[1:]}"], capture_output=True, text=True).stdout.split()
    return out


@unittest.skipUnless(FFMPEG, "ffmpeg is not installed here")
class AudioStream(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tag = "ytmaudiotest" + uuid.uuid4().hex[:8]
        cls.tmp = Path(tempfile.mkdtemp(prefix="ytm-audio-"))
        cls.src = cls.tmp / f"{cls.tag}.mp3"
        subprocess.run([FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=90", "-c:a", "libmp3lame", "-b:a", "64k", str(cls.src)], check=True)

    def make(self, **settings):
        code = ytm_tunnel.new_code()
        self.r = ytm_tunnel.LocalRelay(code, SECRET, dict({"audio": True, "audio_max": 2}, **settings), audio_any_url=True)
        self.r.start()
        self.code, self.base, self.port = code, f"http://127.0.0.1:{self.r.port}", self.r.port
        self.host = ytm_relay.HostLink(self.base, code, SECRET)
        self.addCleanup(self.r.stop)
        self.addCleanup(self.host.close)
        self.guest, self.joined = join(self.base, code, "ann", host=self.host)
        self.addCleanup(self.guest.close)
        self.token = self.joined["token"]

    def play(self, vid=VID, pos=3.0):
        self.host.publish({"vid": vid, "title": "T", "pos": pos, "dur": 90, "state": "playing", "idx": 0, "t": int(time.time() * 1000)}, [{"id": vid, "title": "T"}])

    def open_stream(self, token=None, code=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", f"/api/rooms/{code or self.code}/audio?t={self.token if token is None else token}")
        return c, c.getresponse()

    def answer_need(self, secs=8):
        end = time.time() + secs
        while time.time() < end:
            f = self.host.next_frame(0.3)
            if f and f.get("t") == "audio_need":
                self.host.send({"t": "audio_url", "vid": f["vid"], "url": str(self.src)})
                return f
        self.fail("the room never asked for the media address")

    def test_stream_starts_with_a_listener_serves_mp3_and_stops_with_the_setting(self):
        self.make()
        self.play()
        c, resp = self.open_stream()
        self.assertEqual((resp.status, resp.getheader("Content-Type")), (200, "audio/mpeg"))
        self.answer_need()
        data = resp.read(4096)
        self.assertGreaterEqual(len(data), 1000)
        self.assertTrue(data[:3] == b"ID3" or data[0] == 0xFF)       # an MP3 stream (ffmpeg starts it with an ID3 tag)
        self.assertTrue(leftovers(self.tag))                      # ffmpeg runs while someone listens
        self.assertEqual(self.r.audio.count(), 1)
        # the host's roster shows the listener and the upload
        seen = None
        for _ in range(20):
            f = self.host.next_frame(0.3)
            if f and f.get("t") == "roster" and (f.get("audio") or {}).get("listeners") == 1:
                seen = f["audio"]
                break
        self.assertEqual((seen["listeners"], seen["kbps"], seen["on"]), (1, 128, True))
        self.host.send({"t": "settings", "settings": {"audio": False}})
        rest = resp.read()                                        # the stream ends
        self.assertIsInstance(rest, bytes)
        c.close()
        end = time.time() + 5
        while leftovers(self.tag) and time.time() < end:
            time.sleep(0.2)
        self.assertEqual(leftovers(self.tag), [])
        self.assertIsNone(self.r.audio.proc)

    def test_no_listener_no_encoder_and_the_last_one_leaving_stops_it(self):
        self.make()
        self.play()
        time.sleep(0.8)
        self.assertEqual(leftovers(self.tag), [])
        self.assertIsNone(self.host.next_frame(0.5) and None)
        c, resp = self.open_stream()
        self.answer_need()
        resp.read(2048)
        self.assertTrue(leftovers(self.tag))
        resp.close()
        c.close()
        end = time.time() + 6
        while leftovers(self.tag) and time.time() < end:
            time.sleep(0.2)
        self.assertEqual(leftovers(self.tag), [])

    def test_token_is_required(self):
        self.make()
        self.play()
        for tok in ("", "x" * 16, "short"):
            c, resp = self.open_stream(tok)
            self.assertEqual(resp.status, 403, tok)
            c.close()
        c, resp = self.open_stream(code="a" * 12)
        self.assertEqual(resp.status, 403)
        c.close()
        # a guest still waiting for the host's approval has no token that works
        pend = ytm_relay.GuestLink(self.base, self.code)
        pend.hello("bob")
        self.addCleanup(pend.close)
        c, resp = self.open_stream("y" * 16)
        self.assertEqual(resp.status, 403)
        c.close()
        self.assertEqual(self.r.audio.count(), 0)

    def test_listener_cap(self):
        self.make(audio_max=1)
        self.play()
        c1, r1 = self.open_stream()
        self.assertEqual(r1.status, 200)
        c2, r2 = self.open_stream()
        self.assertEqual(r2.status, 503)
        c2.close()
        c1.close()

    def test_off_by_default_and_hidden_from_guests(self):
        self.make(audio=False)
        c, resp = self.open_stream()
        self.assertEqual(resp.status, 403)
        c.close()
        for _ in range(10):
            f = self.guest.next_frame(0.3)
            if f and f.get("t") == "state" and not f.get("light"):
                self.assertNotIn("audio", f["settings"])
                break

    def test_guests_see_audio_when_the_host_turns_it_on(self):
        self.make(audio=False)
        self.host.send({"t": "settings", "settings": {"audio": True}})
        end = time.time() + 4
        while time.time() < end:
            f = self.guest.next_frame(0.3)
            if f and f.get("t") == "state" and not f.get("light") and f["settings"].get("audio"):
                return
        self.fail("guest never saw audio: true")

    def test_rate_limit_per_visitor(self):
        self.make()
        codes = []
        for _ in range(34):
            c, resp = self.open_stream("z" * 16)
            codes.append(resp.status)
            resp.read()
            c.close()
        self.assertIn(429, codes)

    def test_only_youtube_media_addresses_are_accepted_in_a_real_room(self):
        r = ytm_tunnel.LocalRelay(ytm_tunnel.new_code(), SECRET, {"audio": True}, ffmpeg=FFMPEG)
        r.start()
        self.addCleanup(r.stop)
        f = r.audio
        self.assertTrue(f.url_ok("https://rr3---sn-abc.googlevideo.com/videoplayback?expire=1&id=o-x"))
        for bad in ("file:///etc/passwd", "http://rr3.googlevideo.com/x", "https://evil.example/googlevideo.com/x", "https://googlevideo.com.evil.example/x", "/tmp/a.mp3", 5, ""):
            self.assertFalse(f.url_ok(bad), bad)
        self.assertFalse(f.start(VID, "file:///etc/passwd", 0))

    def test_without_ffmpeg_the_option_stays_off(self):
        r = ytm_tunnel.LocalRelay(ytm_tunnel.new_code(), SECRET, {"audio": True}, ffmpeg=None)
        r.start()
        self.addCleanup(r.stop)
        self.assertFalse(r.settings["audio"])
        host = ytm_relay.HostLink(f"http://127.0.0.1:{r.port}", r.code, SECRET)
        self.addCleanup(host.close)
        host.send({"t": "settings", "settings": {"audio": True}})
        end = time.time() + 3
        while time.time() < end:
            f = host.next_frame(0.3)
            if f and f.get("t") == "error":
                self.assertIn("ffmpeg", f["msg"])
                break
        else:
            self.fail("no error")
        self.assertFalse(r.settings["audio"])

    def test_ending_the_room_leaves_nothing_running(self):
        self.make()
        self.play()
        c, resp = self.open_stream()
        self.answer_need()
        resp.read(2048)
        self.assertTrue(leftovers(self.tag))
        self.host.send({"t": "end"})
        self.assertIsInstance(resp.read(), bytes)
        c.close()
        end = time.time() + 5
        while leftovers(self.tag) and time.time() < end:
            time.sleep(0.2)
        self.assertEqual(leftovers(self.tag), [])


class HostSide(unittest.TestCase):
    def test_the_host_resolves_the_media_address_for_the_room(self):
        out = mock.Mock(returncode=0, stdout="https://rr1---sn-x.googlevideo.com/videoplayback?a=b\n", stderr="")
        with mock.patch("subprocess.run", return_value=out) as run, mock.patch.object(ytm, "ytdlp_path", return_value="yt-dlp"), mock.patch.object(ytm, "tool_env", return_value={}):
            ytm.AUDIO_URLS.clear()
            ytm.RELAY_OUT.clear()
            ytm.relay_audio_url(VID)
            ytm.relay_audio_url(VID)                       # the second one comes from the short cache
        self.assertEqual(run.call_count, 1)
        self.assertIn("bestaudio", " ".join(run.call_args[0][0]))
        self.assertEqual(ytm.RELAY_OUT[0], {"t": "audio_url", "vid": VID, "url": "https://rr1---sn-x.googlevideo.com/videoplayback?a=b"})
        ytm.RELAY_OUT.clear()
        ytm.AUDIO_URLS.clear()
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=1, stdout="", stderr="ERROR")), mock.patch.object(ytm, "dlog"), \
                mock.patch.object(ytm, "ytdlp_path", return_value="yt-dlp"), mock.patch.object(ytm, "tool_env", return_value={}):
            ytm.relay_audio_url(VID2)
        self.assertEqual(ytm.RELAY_OUT, [])

    def test_audio_need_frame_is_answered_in_a_thread(self):
        with mock.patch.object(ytm, "spawn") as sp:
            ytm.relay_handle(mock.Mock(), {"t": "audio_need", "vid": VID})
        sp.assert_called_once_with(ytm.relay_audio_url, VID)

    def test_settings_rules(self):
        with mock.patch.object(ytm, "relay_host_cfg", return_value={"code": "x"}), mock.patch.object(ytm, "relay_base", return_value="https://worker.example"):
            with self.assertRaises(ytm.YtmError) as e:
                ytm.jam_apply_settings({"audio": True})
            self.assertIn("Worker", str(e.exception))
        with mock.patch.object(ytm, "relay_host_cfg", return_value={"code": "x"}), mock.patch.object(ytm, "relay_base", return_value=""), \
                mock.patch.object(ytm, "ffmpeg_path", return_value=None):
            with self.assertRaises(ytm.YtmError) as e:
                ytm.jam_apply_settings({"audio": True})
            self.assertIn("ffmpeg", str(e.exception))
        with mock.patch.object(ytm, "relay_host_cfg", return_value=None):
            with self.assertRaises(ytm.YtmError) as e:
                ytm.jam_apply_settings({"audio": True})
            self.assertIn("public jams only", str(e.exception))
        with mock.patch.object(ytm, "relay_host_cfg", return_value={"code": "x"}), mock.patch.object(ytm, "relay_base", return_value=""), \
                mock.patch.object(ytm, "ffmpeg_path", return_value="/usr/bin/ffmpeg"), mock.patch.object(ytm, "relay_push_settings") as push:
            ytm.jam_apply_settings({"audio": True, "audio_max": 99})
        self.assertEqual(push.call_args[0][0], {"audio": True, "audio_max": 50})

    def test_status_lines_show_listeners_and_upload(self):
        self.assertEqual(ytm.audio_line({"listeners": 3, "kbps": 128}), "Background audio: 3 guests on the stream, about 384 kbps upload (3 x 128)")
        self.assertIn("1 guest on", ytm.audio_line({"listeners": 1, "kbps": 128}))
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(ytm, "RELAY_STATUS", tmp / "s.json"):
            ytm.relay_handle(mock.Mock(), {"t": "roster", "pending": [], "members": [], "settings": {"audio": True}, "audio": {"listeners": 2, "kbps": 128}})
            self.assertEqual(ytm.load_json(ytm.RELAY_STATUS)["audio"]["listeners"], 2)

    def test_panel_key_and_value(self):
        V = mock.Mock(jam_view={}, jam_presettings={})
        rs = {"settings": {"add": True, "audio": True, "audio_max": 4}}
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(ytm, "RELAY_STATUS", tmp / "s.json"), mock.patch.object(ytm, "relay_host_cfg", return_value={"code": "x"}):
            ytm.save_json(ytm.RELAY_STATUS, rs)
            vals = ytm.jam_setting_values(V)
            self.assertEqual((vals["audio"], vals["audio_max"]), (True, 4))
            self.assertEqual(ytm.jam_settings_step(V, "9"), {"audio": False})

    def test_installers_mention_ffmpeg_without_installing_it(self):
        self.assertIn("ffmpeg", (ROOT / "install.sh").read_text())
        self.assertIn("ffmpeg", (ROOT / "install.ps1").read_text())
        self.assertNotIn("apt install -y", (ROOT / "install.sh").read_text())


class PageSwitch(unittest.TestCase):
    def test_switch_audio_element_and_media_session_in_both_copies(self):
        for f in (ROOT / "ytm_jam_page.html", ROOT / "jam-relay" / "src" / "page.js"):
            s = f.read_text()
            for needle in ('id="bg-sw"', 'id="bga"', 'function bgSet', '"jam_bg_"', '/audio?t=', 'if (bgOn) { bgUserPaused = true',
                           "uses the host's upload", 'bgEl.onerror', 'S.settings.audio', 'bg audio'):
                self.assertIn(needle, s, f"{f.name}: {needle}")
            self.assertIn("setSync(\"background audio\")", s)

    def test_local_relay_page_csp_allows_its_own_media(self):
        import http.client as hc
        r = ytm_tunnel.LocalRelay(ytm_tunnel.new_code(), SECRET, None, ffmpeg=None)
        r.start()
        self.addCleanup(r.stop)
        c = hc.HTTPConnection("127.0.0.1", r.port, timeout=5)
        c.request("GET", f"/r/{r.code}")
        resp = c.getresponse()
        self.assertIn("media-src 'self'", resp.getheader("Content-Security-Policy"))
        resp.read()
        c.close()


if __name__ == "__main__":
    unittest.main()
