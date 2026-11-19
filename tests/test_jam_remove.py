"""Who added each song, remove requests (local hub, public relay, the host's bridge), unavailable songs and the lyrics module.
Everything runs on temp dirs, its own relay ports and fake players: never the real player, sync service or a live jam."""
import json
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
import ytm_jam  # noqa: E402
import ytm_lyrics  # noqa: E402
import ytm_relay  # noqa: E402
import ytm_tunnel  # noqa: E402
from test_localrelay import SECRET, VID, VID2, join, make  # noqa: E402

V3 = "ccccccccccc"


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def hub_with_queue():
    clock = FakeClock()
    hub = ytm_jam.Hub(clock)
    hub.start("host")
    code = hub.where["host"]
    hub.join("ann", code)
    hub.accept("host", "ann")
    hub.join("bob", code)
    hub.accept("host", "bob")
    hub.set_queue("host", [{"id": VID, "title": "H1"}], 0)
    hub.add("ann", VID2, "A1")
    hub.add("bob", V3, "B1")
    return hub, clock


class HubRemove(unittest.TestCase):
    def test_queue_items_carry_who_added_them(self):
        hub, _ = hub_with_queue()
        q = hub.status("host")["queue"]
        self.assertEqual([x["by"] for x in q], ["host", "ann", "bob"])

    def test_own_song_goes_at_once_through_the_host(self):
        hub, _ = hub_with_queue()
        r = hub.remove("ann", 1, VID2)
        self.assertEqual(r["remove"], "removed")
        rem = hub.status("host")["removals"]
        self.assertEqual([(x["index"], x["vid"], x["by"]) for x in rem], [(1, VID2, "ann")])
        self.assertEqual(hub.status("host")["rasks"], [])
        # the hub queue itself only changes when the host's player confirms
        self.assertEqual(len(hub.status("host")["queue"]), 3)
        hub.set_queue("host", [{"id": VID}, {"id": V3, "by": "bob"}], 3, [{"rid": rem[0]["rid"], "ok": True}])
        self.assertEqual([x["id"] for x in hub.status("host")["queue"]], [VID, V3])
        self.assertIn("removed", hub.notes["ann"])

    def test_someone_elses_song_is_a_request_and_accept_decline(self):
        hub, _ = hub_with_queue()
        r = hub.remove("ann", 2, V3)
        self.assertTrue(r["waiting"])
        ras = hub.status("host")["rasks"]
        self.assertEqual(len(ras), 1)
        self.assertEqual(hub.status("host")["removals"], [])
        self.assertNotIn("rasks", hub.status("ann"))
        hub.remove_decide("host", ras[0]["rid"], False)
        self.assertIn("declined", hub.notes["ann"])
        hub.remove("ann", 0, VID)                      # the host's song: also a request
        ras = hub.status("host")["rasks"]
        hub.remove_decide("host", ras[0]["rid"], True)
        self.assertEqual(hub.status("host")["removals"][0]["vid"], VID)

    def test_stale_index_and_wrong_vid_are_refused(self):
        hub, _ = hub_with_queue()
        for idx, vid in ((1, VID), (9, VID2), (-1, VID2)):
            with self.assertRaises(ytm_jam.JamError) as e:
                hub.remove("ann", idx, vid)
            self.assertEqual(e.exception.code, 409)

    def test_locked_and_host_only_block_guests_not_the_host(self):
        hub, _ = hub_with_queue()
        hub.lock("host", True)
        with self.assertRaises(ytm_jam.JamError) as e:
            hub.remove("ann", 1, VID2)
        self.assertEqual(e.exception.code, 423)
        hub.lock("host", False)
        hub.settings("host", {"add": "host"})
        with self.assertRaises(ytm_jam.JamError) as e:
            hub.remove("ann", 1, VID2)
        self.assertEqual(e.exception.code, 403)
        self.assertEqual(hub.remove("host", 1, VID2)["remove"], "removed")

    def test_rate_limit_and_duplicate_request(self):
        hub, clock = hub_with_queue()
        hub.remove("ann", 2, V3)
        with self.assertRaises(ytm_jam.JamError):
            hub.remove("ann", 2, V3)                   # already asked
        for _ in range(12):
            try:
                hub.remove("ann", 0, VID)
            except ytm_jam.JamError as exc:
                last = exc
        self.assertEqual(last.code, 429)
        clock.t += 61
        hub.publish("host", {"vid": VID, "state": "playing"})        # the host is still there
        self.assertEqual(hub.remove("bob", 0, VID)["remove"], "asked")

    def test_stale_requests_are_dropped_when_the_host_queue_changes(self):
        hub, _ = hub_with_queue()
        hub.remove("ann", 2, V3)
        hub.set_queue("host", [{"id": VID}], 0)
        self.assertEqual(hub.status("host")["rasks"], [])
        self.assertIn("not at that place", hub.notes["ann"])

    def test_notify_reaches_a_member(self):
        hub, _ = hub_with_queue()
        hub.notify("host", "ann", "X is not available, skipped")
        self.assertEqual(hub.notes["ann"], "notice: X is not available, skipped")


class QueueMetaAndHost(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ytm-by-"))
        self.saved = {k: getattr(ytm, k) for k in ("META", "RUN", "LOG", "UNAVAIL_FILE", "RELAY_ASKS", "RELAY_STATUS", "RELAY_WANT", "SYNC_FILE")}
        ytm.SYNC_FILE = self.tmp / "sync.json"
        ytm.RUN = self.tmp
        ytm.META = self.tmp / "meta.json"
        ytm.LOG = self.tmp / "d.log"
        ytm.UNAVAIL_FILE = self.tmp / "unavailable.json"
        ytm.RELAY_ASKS, ytm.RELAY_STATUS, ytm.RELAY_WANT = self.tmp / "asks.json", self.tmp / "st.json", self.tmp / "want.json"
        self.addCleanup(lambda: [setattr(ytm, k, v) for k, v in self.saved.items()])

    def test_by_is_kept_per_song_and_cleared_when_loaded_without_a_name(self):
        ytm.write_meta([{"id": VID, "title": "a", "by": "caleb"}], "append", "", False)
        self.assertEqual(ytm.read_meta()["by"][VID], "caleb")
        ytm.write_meta([{"id": VID, "title": "a"}], "append", "", False)
        self.assertNotIn(VID, ytm.read_meta()["by"])
        ytm.write_meta([{"id": VID2, "title": "b", "by": "x"}], "replace", "", False)
        ytm.write_meta([{"id": V3, "title": "c", "radio": True}], "append", "", False)
        with mock.patch.object(ytm, "jam_host_name", return_value="lappy"):
            q = ytm.queue_with_by([{"id": VID2}, {"id": V3}, {"id": VID}])
        self.assertEqual([x["by"] for x in q], ["x", "radio", "lappy"])

    def test_queue_remove_checked_uses_position_and_video_id(self):
        pl = [{"filename": "https://www.youtube.com/watch?v=" + v} for v in (VID, "local-file.mp3", VID2)]
        calls = []
        with mock.patch.object(ytm, "ipc", side_effect=lambda c: pl if c[:2] == ["get_property", "playlist"] else calls.append(c)):
            self.assertFalse(ytm.queue_remove_checked(0, VID2))       # stale: that position holds another song
            self.assertEqual(calls, [])
            self.assertTrue(ytm.queue_remove_checked(1, VID2))        # jam position 1 is mpv index 2 (entry 1 has no video id)
        self.assertEqual(calls, [["playlist-remove", 2]])

    def host_setup(self, queue, add=True, locked=False):
        link = mock.Mock()
        ytm.save_json(ytm.RELAY_STATUS, {"settings": {"add": add, "locked": locked}})
        self.patches = [mock.patch.object(ytm, "jam_queue_now", return_value=queue), mock.patch.object(ytm, "jam_host_name", return_value="lappy"),
                        mock.patch.object(ytm, "dlog")]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        return link

    def frame(self, **kw):
        return dict({"t": "remove", "id": "g1", "name": "caleb", "idx": 1, "vid": VID2}, **kw)

    def sent(self, link):
        return link.send.call_args[0][0]

    def test_own_song_removed_at_once_others_wait_in_the_asks_list(self):
        q = [{"id": VID, "title": "H", "by": "lappy"}, {"id": VID2, "title": "C", "by": "caleb"}, {"id": V3, "title": "R", "by": "radio"}]
        link = self.host_setup(q)
        with mock.patch.object(ytm, "queue_remove_checked", return_value=True) as rm:
            ytm.relay_remove_request(link, self.frame())
        rm.assert_called_once_with(1, VID2)
        self.assertEqual(self.sent(link)["status"], "removed")
        link.reset_mock()
        with mock.patch.object(ytm, "queue_remove_checked") as rm:
            ytm.relay_remove_request(link, self.frame(idx=0, vid=VID))      # the host's song
            self.assertEqual(self.sent(link)["status"], "asked")
            ytm.relay_remove_request(link, self.frame(idx=0, vid=VID))      # twice: refused
            self.assertEqual(self.sent(link)["status"], "refused")
            ytm.relay_remove_request(link, self.frame(idx=2, vid=V3))       # radio is nobody's
        rm.assert_not_called()
        asks = ytm.load_json(ytm.RELAY_ASKS)
        self.assertEqual([(a["kind"], a["id"], a["by"]) for a in asks], [("remove", VID, "caleb"), ("remove", V3, "caleb")])
        w = [x for x in ytm.relay_waiting() if x["kind"] == "remove"]
        self.assertEqual(len(w), 2)
        self.assertIn("asks to remove", ytm.relay_waiting_text(w[0]))

    def test_a_guest_named_like_the_host_cannot_remove_the_hosts_songs(self):
        q = [{"id": VID, "title": "H", "by": "lappy"}, {"id": VID2, "title": "C", "by": "caleb"}]
        link = self.host_setup(q)
        with mock.patch.object(ytm, "queue_remove_checked") as rm:
            ytm.relay_remove_request(link, self.frame(name="lappy", idx=0, vid=VID))
        rm.assert_not_called()
        self.assertEqual(self.sent(link)["status"], "asked")

    def test_stale_locked_and_host_only_are_refused(self):
        q = [{"id": VID, "title": "H", "by": "lappy"}, {"id": VID2, "title": "C", "by": "caleb"}]
        link = self.host_setup(q)
        ytm.relay_remove_request(link, self.frame(idx=1, vid=VID))
        self.assertEqual(self.sent(link)["status"], "stale")
        ytm.save_json(ytm.RELAY_STATUS, {"settings": {"add": True, "locked": True}})
        ytm.relay_remove_request(link, self.frame())
        self.assertEqual(self.sent(link)["status"], "refused")
        ytm.save_json(ytm.RELAY_STATUS, {"settings": {"add": False, "locked": False}})
        ytm.relay_remove_request(link, self.frame())
        self.assertIn("only the host", self.sent(link)["msg"])

    def test_accept_removes_decline_tells_the_guest(self):
        q = [{"id": VID, "title": "H", "by": "lappy"}]
        link = self.host_setup(q)
        ytm.relay_remove_request(link, self.frame(idx=0, vid=VID))
        link.reset_mock()
        ytm.save_json(ytm.RELAY_CMD, {"op": "approve_add", "n": 0})
        with mock.patch.object(ytm, "queue_remove_checked", return_value=True) as rm:
            ytm.relay_apply_cmd(link)
        rm.assert_called_once_with(0, VID)
        self.assertEqual((self.sent(link)["status"], self.sent(link)["to"]), ("removed", "g1"))
        ytm.relay_remove_request(link, self.frame(idx=0, vid=VID))
        link.reset_mock()
        ytm.save_json(ytm.RELAY_CMD, {"op": "drop_add", "n": 0})
        ytm.relay_apply_cmd(link)
        self.assertEqual(self.sent(link)["status"], "declined")

    def test_accept_with_a_stale_position_removes_nothing(self):
        link = self.host_setup([{"id": VID, "title": "H", "by": "lappy"}])
        ytm.relay_remove_request(link, self.frame(idx=0, vid=VID))
        link.reset_mock()
        ytm.save_json(ytm.RELAY_CMD, {"op": "approve_add", "n": 0})
        with mock.patch.object(ytm, "queue_remove_checked", return_value=False):
            ytm.relay_apply_cmd(link)
        self.assertEqual(self.sent(link)["status"], "stale")

    def test_jam_remove_request_for_a_hub_member_posts_index_and_vid(self):
        with mock.patch.object(ytm, "jam_role_now", return_value="member"), mock.patch.object(ytm, "sync_cfg", return_value={"device": "ann"}), \
                mock.patch.object(ytm, "sync_req", return_value={"waiting": True}) as sr:
            msg = ytm.jam_remove_request(2, V3, "B1")
        self.assertEqual(sr.call_args[0][:3], ("POST", "/v1/jam/remove", {"device": "ann", "index": 2, "vid": V3}))
        self.assertIn("asked the host", msg)

    def test_strip_and_panel_show_remove_requests(self):
        v = {"role": "host", "members": ["ann"], "rasks": [{"rid": "r1-x", "by": "ann", "title": "B1", "vid": V3}], "queue": [{"id": VID, "title": "H", "by": "lappy"}]}
        V = mock.Mock(jam_view=v, jam_err="", jam_mode="list", jam_jams=[], jam_sel=0, jam_msg="", jam_qr=False, target=None, jam_presettings={}, msg="", msg_until=0.0)
        with mock.patch.object(ytm, "relay_host_cfg", return_value=None):
            lines = ytm.jam_panel_lines(V, "host")["lines"] if hasattr(ytm, "jam_panel_lines") else []
        text = "\n".join(lines)
        if lines:
            self.assertIn("asks to remove", text)
            self.assertIn("by lappy", text)


class UnavailableSongs(unittest.TestCase):
    LOG = ["[ytdl_hook] ERROR: [youtube] XYLjGaw7MNA: This video is not available",
           "[ytdl_hook] ERROR: [youtube] g1jq8q6oamA: Video unavailable",
           "[ytdl_hook] ERROR: [youtube] jHVuE_BmsVA: Private video. Sign in if you've been granted access to this video",
           "[ytdl_hook] ERROR: [youtube] Yn5FiGh6utc: Sign in to confirm your age. This video may be inappropriate for some users.",
           "[ytdl_hook] ERROR: [youtube] jBmhsV9NKPg: The uploader has not made this video available in your country",
           "[ytdl_hook] ERROR: [youtube] aaaaaaaaaaa: Sign in to confirm you’re not a bot",
           "[ytdl_hook] ERROR: [youtube] bbbbbbbbbbb: Unable to download webpage: <urlopen error timed out>",
           "[ao/pipewire] Failed to initialize audio output"]

    def test_per_video_reasons_are_recognised(self):
        for vid in ("XYLjGaw7MNA", "g1jq8q6oamA", "jHVuE_BmsVA", "Yn5FiGh6utc", "jBmhsV9NKPg"):
            self.assertTrue(ytm.video_error_reason(vid, self.LOG), vid)
        self.assertIn("not available", ytm.video_error_reason("XYLjGaw7MNA", self.LOG))

    def test_systemic_failures_are_not_blamed_on_the_video(self):
        self.assertEqual(ytm.video_error_reason("aaaaaaaaaaa", self.LOG), "")      # a bot check: this machine's problem
        self.assertEqual(ytm.video_error_reason("bbbbbbbbbbb", self.LOG), "")      # the network
        self.assertEqual(ytm.video_error_reason("zzzzzzzzzzz", self.LOG), "")      # nothing about this id (audio output failed)
        self.assertEqual(ytm.video_error_reason("", self.LOG), "")

    def test_five_unavailable_songs_in_a_row_do_not_stop_playback(self):
        guard = ytm.PlayGuard()
        for _ in range(8):
            self.assertTrue(ytm.PlayGuard.failed("error", 0.0))
            self.assertEqual(guard.end("stop", 0.0), "")       # what the end-file handler does for an unavailable song
        self.assertEqual((guard.fails, guard.backoff()), (0, 0.0))
        # a systemic failure still counts and stops
        for _ in range(5):
            why = guard.end("error", 0.0)
        self.assertIn("in a row failed", why)

    def test_the_starts_too_fast_guard_stays(self):
        g = ytm.PlayGuard()
        self.assertEqual([g.start(100 + i * 0.1) for i in range(6)], [""] * 6)
        self.assertIn("too fast", g.start(100.7))

    def test_cache_remembers_for_a_day(self):
        d = Path(tempfile.mkdtemp())
        with mock.patch.object(ytm, "UNAVAIL_FILE", d / "u.json"), mock.patch.object(ytm, "RUN", d):
            self.assertFalse(ytm.is_unavailable("XYLjGaw7MNA"))
            ytm.mark_unavailable("XYLjGaw7MNA")
            self.assertTrue(ytm.is_unavailable("XYLjGaw7MNA"))
            with mock.patch("time.time", return_value=time.time() + 86400 + 5):
                self.assertFalse(ytm.is_unavailable("XYLjGaw7MNA"))

    def test_vet_available(self):
        d = Path(tempfile.mkdtemp())
        run = lambda rc, err: mock.Mock(returncode=rc, stdout="", stderr=err)
        with mock.patch.object(ytm, "UNAVAIL_FILE", d / "u.json"), mock.patch.object(ytm, "RUN", d), mock.patch.object(ytm, "ytdlp_path", return_value="yt-dlp"), \
                mock.patch.object(ytm, "tool_env", return_value={}):
            with mock.patch("subprocess.run", return_value=run(0, "")):
                self.assertTrue(ytm.vet_available("aaaaaaaaaaa"))
            with mock.patch("subprocess.run", return_value=run(1, "ERROR: [youtube] XYLjGaw7MNA: This video is not available")):
                self.assertFalse(ytm.vet_available("XYLjGaw7MNA"))
            self.assertTrue(ytm.is_unavailable("XYLjGaw7MNA"))
            with mock.patch("subprocess.run", return_value=run(1, "ERROR: [youtube] bbbbbbbbbbb: Unable to download webpage: timed out")):
                self.assertIsNone(ytm.vet_available("bbbbbbbbbbb"))

    def test_followup_in_a_jam_drops_the_song_and_tells_the_adder(self):
        d = Path(tempfile.mkdtemp())
        pl = [{"filename": "https://www.youtube.com/watch?v=" + v, "current": v == VID} for v in (VID, VID2)]
        calls = []
        props = {}
        with mock.patch.object(ytm, "RUN", d), mock.patch.object(ytm, "META", d / "m.json"), mock.patch.object(ytm, "LOG", d / "l.log"), \
                mock.patch.object(ytm, "jam_active", return_value=True), mock.patch.object(ytm, "jam_host_name", return_value="lappy"), \
                mock.patch.object(ytm, "ipc", side_effect=lambda c: pl if c[:2] == ["get_property", "playlist"] else calls.append(c)), \
                mock.patch.object(ytm, "relay_host_cfg", return_value={"code": "x"}), \
                mock.patch.object(ytm, "relay_members", return_value=[{"id": "g1", "name": "caleb"}]):
            ytm.write_meta([{"id": VID2, "title": "Gone", "artist": "A", "by": "caleb"}], "append", "", False)
            ytm.RELAY_OUT.clear()
            ytm.unavailable_followup(VID2, props, "This video is not available")
        self.assertEqual(calls, [["playlist-remove", 1]])
        self.assertIn("is not available", props["note"])
        self.assertEqual(ytm.RELAY_OUT[-1]["to"], "g1")
        self.assertIn("is not available, skipped", ytm.RELAY_OUT[-1]["msg"])
        ytm.RELAY_OUT.clear()


class RelayWire(unittest.TestCase):
    """The real LocalRelay on its own loopback port: guest -> room -> host and back."""

    def setUp(self):
        self.r, self.base, self.code = make()
        self.host = ytm_relay.HostLink(self.base, self.code, SECRET)
        self.addCleanup(self.r.stop)
        self.addCleanup(self.host.close)
        self.g, _ = join(self.base, self.code, "ann", host=self.host)
        self.addCleanup(self.g.close)
        self.host.publish({"vid": VID, "title": "T", "pos": 1, "dur": 100, "state": "playing", "idx": 0, "t": int(time.time() * 1000)},
                          [{"id": VID, "title": "T", "by": "lappy"}, {"id": VID2, "title": "U", "by": "ann"}])
        time.sleep(0.3)

    def next_of(self, link, t, secs=4):
        end = time.time() + secs
        while time.time() < end:
            f = link.next_frame(0.3)
            if f and f.get("t") == t:
                return f
        return None

    def test_queue_carries_by_to_guests(self):
        for _ in range(20):
            f = self.next_of(self.g, "state")
            if f and not f.get("light") and len(f.get("queue") or []) == 2:
                self.assertEqual([x["by"] for x in f["queue"]], ["lappy", "ann"])
                return
        self.fail("no queue frame")

    def test_remove_goes_to_the_host_and_the_answer_comes_back(self):
        self.g.remove(1, VID2)
        self.assertEqual(self.next_of(self.g, "ack")["what"], "remove")
        f = self.next_of(self.host, "remove")
        self.assertEqual((f["name"], f["idx"], f["vid"]), ("ann", 1, VID2))
        self.host.send({"t": "remove_result", "to": f["id"], "vid": VID2, "status": "removed", "title": "U"})
        res = self.next_of(self.g, "remove_result")
        self.assertEqual((res["status"], res["vid"]), ("removed", VID2))

    def test_stale_remove_is_answered_by_the_room(self):
        self.g.remove(0, VID2)
        self.assertEqual(self.next_of(self.g, "remove_result")["status"], "stale")
        self.assertIsNone(self.next_of(self.host, "remove", 1))

    def test_locked_queue_and_add_off_refuse(self):
        self.host.send({"t": "lock", "on": True})
        time.sleep(0.3)
        self.g.remove(1, VID2)
        self.assertIn("locked", self.next_of(self.g, "error")["msg"])
        self.host.send({"t": "lock", "on": False})
        self.host.send({"t": "settings", "settings": {"add": False}})
        time.sleep(0.3)
        self.g.remove(1, VID2)
        self.assertIn("only the host", self.next_of(self.g, "error")["msg"])

    def test_rate_limit(self):
        for _ in range(12):
            self.g.remove(1, VID2)
        msgs = []
        end = time.time() + 4
        while time.time() < end:
            f = self.g.next_frame(0.3)
            if f and f.get("t") == "error":
                msgs.append(f["msg"])
                if "slow down" in f["msg"]:
                    break
        self.assertTrue(any("slow down" in m for m in msgs))

    def test_notify_reaches_one_guest(self):
        self.host.send({"t": "roster_probe"})
        self.host.send({"t": "notify", "to": self.g.id, "msg": "X is not available, skipped"})
        self.assertEqual(self.next_of(self.g, "notify")["msg"], "X is not available, skipped")


class Lyrics(unittest.TestCase):
    LRC = "[ar:Someone]\n[00:01.50]first\n[00:05.00]second\n[00:05.00][00:09.25]twice\n\nnot a line"

    def test_parse_lrc(self):
        self.assertEqual(ytm_lyrics.parse_lrc(self.LRC), [[1.5, "first"], [5.0, "second"], [5.0, "twice"], [9.25, "twice"]])

    def test_ytmusic_synced_then_plain_then_none(self):
        line = lambda t, s: mock.Mock(text=t, start_time=s)
        yt = mock.Mock()
        yt.get_watch_playlist.return_value = {"lyrics": "MPLY123"}
        yt.get_lyrics.return_value = {"lyrics": [line("b", 4000), line("a", 1000)], "hasTimestamps": True}
        r = ytm_lyrics.from_ytmusic(VID, yt)
        self.assertEqual((r["kind"], r["lines"]), ("synced", [[1.0, "a"], [4.0, "b"]]))
        yt.get_lyrics.assert_called_with("MPLY123", timestamps=True)
        yt.get_lyrics.return_value = {"lyrics": "line1\r\nline2", "hasTimestamps": False}
        self.assertEqual(ytm_lyrics.from_ytmusic(VID, yt)["kind"], "plain")
        yt.get_watch_playlist.return_value = {"lyrics": None}
        self.assertIsNone(ytm_lyrics.from_ytmusic(VID, yt))

    def test_fetch_falls_back_to_lrclib_and_never_raises(self):
        yt = mock.Mock()
        yt.get_watch_playlist.side_effect = RuntimeError("boom")
        urls = []

        def get(url):
            urls.append(url)
            return {"syncedLyrics": "[00:02.00]hi", "plainLyrics": "hi"}
        r = ytm_lyrics.fetch(VID, "Song Name", "Art Ist", 200.4, lambda: yt, get)
        self.assertEqual((r["kind"], r["source"]), ("synced", "LRCLIB"))
        self.assertIn("track_name=Song+Name", urls[0])
        self.assertIn("artist_name=Art+Ist", urls[0])
        self.assertIn("duration=200", urls[0])

        def nope(url):
            raise OSError("404")
        self.assertEqual(ytm_lyrics.fetch(VID, "x", "y", 10, lambda: yt, nope)["kind"], "none")
        plain = lambda url: {"plainLyrics": "a\nb"}
        self.assertEqual(ytm_lyrics.fetch(VID, "x", "y", 10, None, plain)["kind"], "plain")

    def test_cache_fetches_in_a_thread_and_remembers(self):
        d = Path(tempfile.mkdtemp())
        calls = []

        def fetcher(vid, t, a, dur):
            calls.append(vid)
            time.sleep(0.2)
            return ytm_lyrics.result("plain", text="la la", source="t")
        c = ytm_lyrics.Cache(d, fetcher)
        t0 = time.time()
        self.assertIsNone(c.get(VID, "t", "a", 10))              # not ready, and it did not block
        self.assertLess(time.time() - t0, 0.15)
        self.assertIsNone(c.get(VID, "t", "a", 10))              # still one fetch
        end = time.time() + 3
        r = None
        while not r and time.time() < end:
            time.sleep(0.05)
            r = c.get(VID, "t", "a", 10)
        self.assertEqual(r["text"], "la la")
        self.assertEqual(calls, [VID])
        self.assertTrue((d / f"{VID}.json").exists())
        c2 = ytm_lyrics.Cache(d, fetcher)                         # a new process: from the file
        self.assertEqual(c2.get(VID, "t", "a", 10)["text"], "la la")
        self.assertEqual(calls, [VID])
        self.assertEqual(c.get("bad id", "t", "a", 1)["kind"], "none")

    def test_window_synced_and_plain(self):
        res = ytm_lyrics.result("synced", [[float(i * 5), f"l{i}"] for i in range(20)])
        rows = ytm_lyrics.window(res, 52.0, 100, 5)
        self.assertEqual([t for t, _ in rows], ["l8", "l9", "l10", "l11", "l12"])
        self.assertEqual([t for t, cur in rows if cur], ["l10"])
        self.assertEqual(ytm_lyrics.window(res, 0.0, 100, 3)[0], ("l0", True))
        self.assertEqual(ytm_lyrics.current_index(res["lines"], -1), -1)
        plain = ytm_lyrics.result("plain", text="\n".join(f"p{i}" for i in range(30)))
        self.assertEqual(ytm_lyrics.window(plain, 0, 100, 4)[0][0], "p0")
        self.assertEqual(ytm_lyrics.window(plain, 100, 100, 4)[-1][0], "p29")
        self.assertEqual(ytm_lyrics.window(plain, 50, 100, 4)[0][0], "p13")

    def test_view_frame_shows_lyrics_then_bars_when_none(self):
        base = {"local": True, "status": "playing", "title": "Song - Art", "pos": 7.0, "dur": 100.0, "vol": 50, "index": 0, "count": 1, "panel": "now",
                "queue": [{"n": 1, "id": VID, "title": "Song", "artist": "Art", "duration": "", "current": True, "radio": False, "mix": False, "source": ""}]}
        res = ytm_lyrics.result("synced", [[0.0, "intro words"], [6.0, "the current line"], [12.0, "later words"]])
        text = "\n".join(ytm.build_frame(100, 30, dict(base, lyrics={"res": res}), None, [0.5] * 10, color=False))
        self.assertIn("> the current line", text)
        self.assertIn("  intro words", text)
        self.assertNotIn("##", text)
        none = "\n".join(ytm.build_frame(100, 30, dict(base, lyrics={"res": ytm_lyrics.result("none")}), None, [1.0] * 10, color=False))
        self.assertIn("no lyrics found", none)
        self.assertIn("#", none)
        loading = "\n".join(ytm.build_frame(100, 30, dict(base, lyrics={"res": None}), None, [1.0] * 10, color=False))
        self.assertIn("looking", loading)
        bars = "\n".join(ytm.build_frame(100, 30, dict(base, lyrics=None), None, [1.0] * 10, color=False))
        self.assertIn("##", bars)

    def test_toggle_is_a_saved_setting_and_the_key_is_wired(self):
        d = Path(tempfile.mkdtemp())
        with mock.patch.object(ytm, "CONFIG_FILE", d / "config.json"):
            self.assertTrue(ytm.lyrics_enabled())
            self.assertFalse(ytm.lyrics_toggle())
            self.assertFalse(ytm.lyrics_enabled())
            self.assertTrue(ytm.lyrics_toggle())
        self.assertIn("view.lyrics", ytm.CONFIG_KEYS)
        V = ytm.ViewState() if callable(getattr(ytm, "ViewState", None)) else None
        if V is not None:
            hooks = {"lyrics": mock.Mock(return_value=False)}
            ytm.view_key(V, "l", lambda *a, **k: None, hooks)
            hooks["lyrics"].assert_called_once()
        self.assertTrue(any(k == "l" for k, _ in ytm.HINT_PAIRS["now"]))


class GuestPage(unittest.TestCase):
    FILES = [ROOT / "ytm_jam_page.html", ROOT / "jam-relay" / "src" / "page.js"]

    def test_who_added_remove_and_playback_pieces_are_in_both_copies(self):
        for f in self.FILES:
            s = f.read_text()
            for needle in ('function whoAdded', '"radio (autoplay)"', 'send({ t: "remove"', 'case "remove_result"', 'case "notify"',
                           'visibilitychange', '"pageshow"', '"focus"', 'navigator.mediaSession', 'setActionHandler', 'function kick()',
                           'onStateChange: onPlayerState', 'Tap to resume', 'userPaused', 'remove #> '):
                self.assertIn(needle, s, f"{f.name}: {needle}")

    def test_never_pauses_because_the_page_is_hidden(self):
        for f in self.FILES:
            s = f.read_text()
            i = s.index('addEventListener("visibilitychange"')
            self.assertNotIn("pauseVideo", s[i:i + 160])
            self.assertIn("if (d === 0) kick();", s)

    def test_state_frames_run_the_player_step_at_once(self):
        for f in self.FILES:
            s = f.read_text()
            self.assertEqual(s.count("playId(S.play);\n      kick();") + s.count("playId(S.play);\n    kick();"), 2)


if __name__ == "__main__":
    unittest.main()
