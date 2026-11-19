"""A guest's add round-trips with the guest's name: guest -> room -> host bridge -> the host's real queue (fake mpv) -> published queue -> what the
guest page receives. Host songs carry the host's name, autoplay songs "radio", never a blank."""
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import ytm  # noqa: E402
import ytm_relay  # noqa: E402
from test_localrelay import SECRET, join, make  # noqa: E402

A, B, C, D = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd"


class FakeMpv:
    def __init__(self):
        self.pl = []                      # [{"filename": url, "current": bool}]

    def __call__(self, cmd):
        if cmd[:2] == ["get_property", "idle-active"]:
            return not self.pl
        if cmd[:2] == ["get_property", "playlist-count"]:
            return len(self.pl)
        if cmd[:2] == ["get_property", "playlist-pos"]:
            return next((i for i, e in enumerate(self.pl) if e.get("current")), 0)
        if cmd[:2] == ["get_property", "playlist"]:
            return [dict(e) for e in self.pl]
        if cmd[0] == "loadfile":
            url, mode = cmd[1], cmd[2]
            if mode == "replace":
                self.pl = []
            self.pl.append({"filename": url, "current": not self.pl})
        elif cmd[0] == "playlist-move":
            e = self.pl.pop(cmd[1])
            self.pl.insert(cmd[2], e)
        return None


class ByRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ytm-by-rt-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        names = ("RUN", "LOG", "META", "RELAY_ASKS", "RELAY_STATUS", "RELAY_WANT", "RELAY_CMD", "RADIO_MODE_FILE", "RADIO_PREV_FILE", "UNAVAIL_FILE", "SYNC_FILE")
        self.saved = {k: getattr(ytm, k) for k in names}
        ytm.RUN, ytm.LOG, ytm.META = self.tmp, self.tmp / "d.log", self.tmp / "meta.json"
        ytm.RELAY_ASKS, ytm.RELAY_STATUS, ytm.RELAY_WANT, ytm.RELAY_CMD = self.tmp / "a.json", self.tmp / "s.json", self.tmp / "w.json", self.tmp / "c.json"
        ytm.RADIO_MODE_FILE, ytm.RADIO_PREV_FILE, ytm.UNAVAIL_FILE, ytm.SYNC_FILE = self.tmp / "r.json", self.tmp / "p.json", self.tmp / "u.json", self.tmp / "sync.json"
        self.addCleanup(lambda: [setattr(ytm, k, v) for k, v in self.saved.items()])
        self.mpv = FakeMpv()
        for p in (mock.patch.object(ytm, "ipc", self.mpv), mock.patch.object(ytm, "jam_host_name", return_value="lappy"), mock.patch.object(ytm, "dlog"),
                  mock.patch.object(ytm, "spawn", lambda fn, *a: fn(*a)), mock.patch.object(ytm, "vet_available", return_value=True),
                  mock.patch.object(ytm, "cfg_insert_mode", return_value="end"), mock.patch.object(ytm, "relay_host_cfg", return_value={"code": "x"})):
            p.start()
            self.addCleanup(p.stop)
        ytm.RELAY_OUT.clear()
        self.r, self.base, self.code = make()
        self.host = ytm_relay.HostLink(self.base, self.code, SECRET)
        self.addCleanup(self.r.stop)
        self.addCleanup(self.host.close)
        self.g, self.j = join(self.base, self.code, "caleb", host=self.host)
        self.addCleanup(self.g.close)
        # the host's own songs, and an autoplay song
        ytm.load([{"id": A, "url": ytm.watch_url(A), "title": "Host song", "artist": "H"}], "replace", src="search")
        ytm.load([{"id": B, "url": ytm.watch_url(B), "title": "Radio song", "artist": "R", "radio": True}], "append", src="radio")
        ytm.save_json(ytm.RELAY_STATUS, {"settings": {"add": True, "review": False}, "members": [{"id": self.g.id, "name": "caleb"}]})

    def pump_frames(self, secs=1.0):
        end = time.time() + secs
        while time.time() < end:
            f = self.host.next_frame(0.2)
            if f:
                ytm.relay_handle(self.host, f)

    def publish(self):
        q = ytm.jam_queue_now()
        self.host.publish({"vid": A, "title": "Host song", "pos": 3, "dur": 100, "state": "playing", "idx": 0, "t": int(time.time() * 1000)}, q)

    def guest_queue(self, want):
        end = time.time() + 5
        while time.time() < end:
            f = self.g.next_frame(0.3)
            if f and f.get("t") == "state" and not f.get("light") and len(f.get("queue") or []) == want:
                return {x["id"]: x["by"] for x in f["queue"]}
        self.fail("the guest never received a queue of %d" % want)

    def test_direct_add_carries_the_guest_name_to_the_page(self):
        self.g.add(C, "Guest song", "G")
        self.pump_frames()
        self.publish()
        self.assertEqual(self.guest_queue(3), {A: "lappy", B: "radio", C: "caleb"})

    def test_approved_add_and_ai_suggestion_carry_the_name(self):
        ytm.save_json(ytm.RELAY_STATUS, {"settings": {"add": True, "review": True}, "members": [{"id": self.g.id, "name": "caleb"}]})
        self.g.add(C, "Guest song", "G")
        self.pump_frames()
        ytm.save_json(ytm.RELAY_CMD, {"op": "approve_add", "n": 0})
        ytm.relay_apply_cmd(self.host)
        # an AI suggestion that waits as one entry with several songs, asked by the same guest
        ytm.save_json(ytm.RELAY_ASKS, [{"kind": "suggest", "id": D, "title": "Suggested", "artist": "", "by": "caleb", "tracks": [{"id": D, "title": "AI song", "artist": "X"}]}])
        ytm.save_json(ytm.RELAY_CMD, {"op": "approve_add", "n": 0})
        ytm.relay_apply_cmd(self.host)
        self.publish()
        self.assertEqual(self.guest_queue(4), {A: "lappy", B: "radio", C: "caleb", D: "caleb"})

    def test_radio_mode_request_after_the_playing_song_is_attributed(self):
        ytm.radio_file_set(True, "S")
        ytm.save_json(ytm.RELAY_STATUS, {"settings": {"add": True, "review": True, "radio": True, "auto": True}, "members": [{"id": self.g.id, "name": "caleb"}]})
        self.g.add(C, "Requested", "G")
        with mock.patch.object(ytm, "relay_rule", side_effect=lambda k, d=True: k == "radio" or d):
            self.pump_frames()
        self.publish()
        q = self.guest_queue(3)
        self.assertEqual(q[C], "caleb")
        self.assertEqual([e["filename"][-11:] for e in self.mpv.pl], [A, C, B])      # plays next, ahead of the radio song

    def test_the_name_survives_a_host_transfer(self):
        """The new host followed the old room as a guest: its own queue was loaded from the room's frames, which carry by."""
        self.g.add(C, "Guest song", "G")
        self.pump_frames()
        self.publish()
        frame = None
        end = time.time() + 5
        while time.time() < end:
            f = self.g.next_frame(0.3)
            if f and f.get("t") == "state" and not f.get("light") and len(f.get("queue") or []) == 3:
                frame = f
                break
        self.assertIsNotNone(frame)
        heir = FakeMpv()
        queue = [{"id": x["id"], "title": x.get("title") or "", "by": x.get("by") or ""} for x in frame["queue"]]       # what the guest bridge builds
        with mock.patch.object(ytm, "ipc", heir):
            ytm.start_session(queue, 0, 0.0)
            with mock.patch.object(ytm, "jam_host_name", return_value="server"):
                out = {x["id"]: x["by"] for x in ytm.jam_queue_now()}
        self.assertEqual(out, {A: "lappy", B: "radio", C: "caleb"})

    def test_the_page_never_shows_a_blank_for_host_or_radio_songs(self):
        for f in (ROOT / "ytm_jam_page.html", ROOT / "jam-relay" / "src" / "page.js"):
            s = f.read_text()
            self.assertIn('it.by === "radio" ? "radio (autoplay)"', s)


if __name__ == "__main__":
    unittest.main()
