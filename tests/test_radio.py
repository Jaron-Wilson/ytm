"""Radio mode for jams: a station the host runs, guests only request songs. Hub, public room, host bridge, page. Temp dirs, own ports."""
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
import ytm_relay  # noqa: E402
from test_localrelay import SECRET, VID, VID2, join, make  # noqa: E402
from test_jam_remove import V3, FakeClock  # noqa: E402


def hub_radio():
    hub = ytm_jam.Hub(FakeClock())
    hub.start("host")
    code = hub.where["host"]
    for n in ("ann", "bob"):
        hub.join(n, code)
        hub.accept("host", n)
    hub.settings("host", {"add": "everyone", "insert": "end"})
    hub.set_queue("host", [{"id": VID, "title": "H1"}], 0)
    return hub


class HubRadio(unittest.TestCase):
    def test_on_forces_requests_and_off_restores_the_earlier_rules(self):
        hub = hub_radio()
        s = hub.settings("host", {"radio": True, "station": "Late night"})["settings"]
        self.assertEqual((s["radio"], s["station"], s["add"], s["insert"]), (True, "Late night", "approval", "next"))
        s = hub.settings("host", {"add": "everyone"})["settings"]            # cannot be changed while the station runs
        self.assertEqual(s["add"], "approval")
        s = hub.settings("host", {"radio": False})["settings"]
        self.assertEqual((s["radio"], s["station"], s["add"], s["insert"]), (False, "", "everyone", "end"))

    def test_guest_adds_are_requests_and_the_answer_comes_back_as_a_notice(self):
        hub = hub_radio()
        hub.settings("host", {"radio": True})
        r = hub.add("ann", VID2, "A1")
        self.assertTrue(r["waiting"])
        hub.approve("host", "ann", True)
        self.assertEqual([q["by"] for q in hub.status("host")["queue"]], ["host", "ann"])
        self.assertIn("accepted", hub.notes["ann"])
        self.assertIn("plays next", hub.notes["ann"])
        hub.add("bob", V3, "B1")
        hub.approve("host", "bob", False)
        self.assertIn("declined", hub.notes["bob"])

    def test_guests_cannot_remove_others_songs_but_can_take_back_their_own(self):
        hub = hub_radio()
        hub.settings("host", {"radio": True})
        hub.add("ann", VID2, "A1")
        hub.approve("host", "ann", True)
        with self.assertRaises(ytm_jam.JamError) as e:
            hub.remove("bob", 1, VID2)
        self.assertEqual(e.exception.code, 403)
        with self.assertRaises(ytm_jam.JamError):
            hub.remove("bob", 0, VID)
        self.assertEqual(hub.remove("ann", 1, VID2)["remove"], "removed")

    def test_auto_accept_one_queued_request_per_guest(self):
        hub = hub_radio()
        hub.settings("host", {"radio": True, "auto": True})
        hub.add("ann", VID2, "A1")
        self.assertEqual([q["by"] for q in hub.status("host")["queue"]], ["host", "ann"])
        with self.assertRaises(ytm_jam.JamError) as e:
            hub.add("ann", V3, "A2")
        self.assertEqual(e.exception.code, 409)
        hub.add("bob", V3, "B1")
        self.assertEqual(len(hub.status("host")["queue"]), 3)
        # once the host has moved past the song, the guest may request again
        hub.publish("host", {"vid": VID2, "state": "playing", "index": 1})
        hub.publish("host", {"vid": V3, "state": "playing", "index": 2})
        hub.add("ann", "ddddddddddd", "A3")
        self.assertEqual(hub.status("host")["queue"][-1]["by"], "ann")


class RoomRadio(unittest.TestCase):
    def test_guests_see_the_station_only_when_radio_is_on(self):
        r, base, code = make()
        host = ytm_relay.HostLink(base, code, SECRET)
        self.addCleanup(r.stop)
        self.addCleanup(host.close)
        g, _ = join(base, code, "ann", host=host)
        self.addCleanup(g.close)

        def settings():
            end = time.time() + 4
            while time.time() < end:
                f = g.next_frame(0.3)
                if f and f.get("t") == "state" and not f.get("light"):
                    last = f["settings"]
                    if last.get("radio") is not None or "radio" not in last and time.time() > end - 3.5:
                        return last
            return {}
        host.send({"t": "settings", "settings": {"radio": True, "station": "Evening <b>radio</b>", "add": True, "review": True}})
        s = settings()
        self.assertTrue(s["radio"])
        self.assertEqual(s["station"], "Evening <b>radio</b>")          # plain text; the page only ever uses textContent
        host.send({"t": "settings", "settings": {"radio": False, "station": ""}})
        time.sleep(0.3)
        s = settings()
        self.assertNotIn("radio", s)
        host.send({"t": "settings", "settings": {"station": 5}})
        self.assertEqual(host.next_frame(1.0) and 1, 1)

    def test_notify_carries_a_request_status(self):
        r, base, code = make()
        host = ytm_relay.HostLink(base, code, SECRET)
        self.addCleanup(r.stop)
        self.addCleanup(host.close)
        g, _ = join(base, code, "ann", host=host)
        self.addCleanup(g.close)
        host.send({"t": "notify", "to": g.id, "msg": "X was declined", "vid": VID2, "status": "declined"})
        end = time.time() + 4
        while time.time() < end:
            f = g.next_frame(0.3)
            if f and f.get("t") == "notify":
                self.assertEqual((f["status"], f["vid"]), ("declined", VID2))
                return
        self.fail("no notify")


class HostBridgeRadio(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ytm-radio-"))
        names = ("RUN", "LOG", "META", "RELAY_ASKS", "RELAY_STATUS", "RELAY_WANT", "RELAY_CMD", "RADIO_MODE_FILE", "RADIO_PREV_FILE", "UNAVAIL_FILE", "SYNC_FILE")
        self.saved = {k: getattr(ytm, k) for k in names}
        ytm.RUN, ytm.LOG, ytm.META = self.tmp, self.tmp / "d.log", self.tmp / "meta.json"
        ytm.RELAY_ASKS, ytm.RELAY_STATUS, ytm.RELAY_WANT, ytm.RELAY_CMD = self.tmp / "a.json", self.tmp / "s.json", self.tmp / "w.json", self.tmp / "c.json"
        ytm.RADIO_MODE_FILE, ytm.RADIO_PREV_FILE, ytm.UNAVAIL_FILE, ytm.SYNC_FILE = self.tmp / "radio.json", self.tmp / "prev.json", self.tmp / "u.json", self.tmp / "sync.json"
        self.addCleanup(lambda: [setattr(ytm, k, v) for k, v in self.saved.items()])
        ytm.RELAY_OUT.clear()
        for p in (mock.patch.object(ytm, "jam_host_name", return_value="lappy"), mock.patch.object(ytm, "dlog")):
            p.start()
            self.addCleanup(p.stop)

    def test_public_settings_on_and_off_restore_the_earlier_rules(self):
        ytm.save_json(ytm.RELAY_STATUS, {"settings": {"add": True, "review": False, "auto": False}})
        on = ytm.radio_public_settings(True, "Night")
        self.assertEqual(on, {"radio": True, "station": "Night", "add": True, "review": True})
        self.assertTrue(ytm.radio_mode_on())
        off = ytm.radio_public_settings(False)
        self.assertEqual((off["radio"], off["add"], off["review"], off["station"]), (False, True, False, ""))
        self.assertFalse(ytm.radio_mode_on())
        ytm.save_json(ytm.RELAY_STATUS, {"settings": {"add": True, "review": True, "auto": True}})
        ytm.radio_public_settings(True, "")
        self.assertEqual(ytm.radio_public_settings(False)["review"], True)       # "approval" was the rule before: it is back

    def test_autoplay_is_forced_while_a_station_runs(self):
        ytm.save_json(ytm.RELAY_STATUS, {})
        with mock.patch.object(ytm, "jam_active", return_value=True), mock.patch.object(ytm, "autoplay_enabled", return_value=False):
            self.assertFalse(ytm.session_autoplay())
            ytm.radio_file_set(True, "S")
            self.assertTrue(ytm.session_autoplay())
        with mock.patch.object(ytm, "jam_active", return_value=False), mock.patch.object(ytm, "autoplay_enabled", return_value=False):
            self.assertFalse(ytm.session_autoplay())

    def test_requests_wait_for_the_host_then_play_next_and_tell_the_guest(self):
        ytm.save_json(ytm.RELAY_STATUS, {"settings": {"add": True, "review": True, "radio": True, "station": "S"}, "members": [{"id": "g1", "name": "caleb"}]})
        ytm.radio_file_set(True, "S")
        link = mock.Mock()
        ytm.relay_handle(link, {"t": "add", "id": "g1", "name": "caleb", "vid": VID2, "title": "Req", "artist": "A"})
        w = [x for x in ytm.relay_waiting() if x["kind"] == "add"]
        self.assertEqual(len(w), 1)
        enq = []
        with mock.patch.object(ytm, "enqueue_item", side_effect=lambda item, how, by="": enq.append((item["id"], how, by))), \
                mock.patch.object(ytm, "relay_host_cfg", return_value={"code": "x"}), mock.patch.object(ytm, "cfg_insert_mode", return_value="end"):
            ytm.save_json(ytm.RELAY_CMD, {"op": "approve_add", "n": 0})
            ytm.relay_apply_cmd(link)
        self.assertEqual(enq, [(VID2, "playnext", "caleb")])                    # after the playing song, not the end
        n = ytm.RELAY_OUT[-1]
        self.assertEqual((n["t"], n["to"], n["status"], n["vid"]), ("notify", "g1", "accepted", VID2))
        # decline
        ytm.relay_handle(link, {"t": "add", "id": "g1", "name": "caleb", "vid": V3, "title": "No", "artist": ""})
        ytm.save_json(ytm.RELAY_CMD, {"op": "drop_add", "n": 0})
        with mock.patch.object(ytm, "relay_host_cfg", return_value={"code": "x"}):
            ytm.relay_apply_cmd(link)
        self.assertEqual(ytm.RELAY_OUT[-1]["status"], "declined")

    def test_auto_accept_goes_straight_in_one_per_guest(self):
        ytm.save_json(ytm.RELAY_STATUS, {"settings": {"add": True, "review": True, "radio": True, "auto": True}})
        ytm.radio_file_set(True, "S")
        q = [{"id": VID, "title": "H", "by": "lappy", "current": True}]
        enq = []
        with mock.patch.object(ytm, "spawn", lambda fn, *a: fn(*a)), mock.patch.object(ytm, "vet_available", return_value=True), \
                mock.patch.object(ytm, "jam_queue_now", side_effect=lambda: list(q)), mock.patch.object(ytm, "relay_rule", side_effect=lambda k, d=True: k == "radio" or d), \
                mock.patch.object(ytm, "enqueue_item", side_effect=lambda item, how, by="": (enq.append((item["id"], how, by)), q.append({"id": item["id"], "title": "x", "by": by}))):
            f = {"t": "add", "id": "g1", "name": "caleb", "vid": VID2, "title": "R1", "artist": ""}
            ytm.relay_handle(mock.Mock(), f)
            ytm.relay_handle(mock.Mock(), dict(f, vid=V3, title="R2"))        # a second one while the first still waits in the queue
        self.assertEqual(enq, [(VID2, "playnext", "caleb")])
        self.assertIn("already have a request", ytm.RELAY_OUT[-1]["msg"])
        self.assertEqual(ytm.load_json(ytm.RELAY_ASKS), None)                # never went to the waiting list

    def test_guests_cannot_remove_others_songs_on_the_radio(self):
        ytm.save_json(ytm.RELAY_STATUS, {"settings": {"add": True, "review": True, "radio": True}})
        q = [{"id": VID, "title": "H", "by": "lappy"}, {"id": VID2, "title": "C", "by": "caleb"}]
        link = mock.Mock()
        with mock.patch.object(ytm, "jam_queue_now", return_value=q), mock.patch.object(ytm, "queue_remove_checked", return_value=True) as rm:
            ytm.relay_remove_request(link, {"id": "g1", "name": "bob", "idx": 1, "vid": VID2})
            self.assertEqual(link.send.call_args[0][0]["status"], "refused")
            self.assertIn("radio", link.send.call_args[0][0]["msg"])
            rm.assert_not_called()
            ytm.relay_remove_request(link, {"id": "g1", "name": "caleb", "idx": 1, "vid": VID2})
            self.assertEqual(link.send.call_args[0][0]["status"], "removed")

    def test_radio_start_seeds_a_mix_and_switches_radio_on(self):
        calls = []
        with mock.patch.object(ytm, "cmd_mix", side_effect=lambda a: calls.append(a) or 0), mock.patch.object(ytm, "jam_apply_settings") as ap, \
                mock.patch.object(ytm, "daemon_alive", return_value=True), mock.patch.object(ytm, "current_track", return_value=("", 0.0)), \
                mock.patch.object(ytm, "hist_run", return_value=[(VID,)]):
            msg = ytm.radio_start(["daft", "punk"])
            self.assertEqual(calls[-1], ["daft", "punk"])
            self.assertEqual(ap.call_args[0][0], {"radio": True, "station": "daft punk radio"})
            ytm.radio_start([])                                                  # nothing playing: the last song in the history
            self.assertEqual(calls[-1], [VID])
            with mock.patch.object(ytm, "current_track", return_value=(V3, 5.0)):
                ytm.radio_start([])
            self.assertEqual(calls[-1], ["current"])
            self.assertEqual(ap.call_args[0][0], {"radio": True, "station": "lappy radio"})
        self.assertIn("Radio mode on", msg)
        with mock.patch.object(ytm, "hist_run", return_value=[]), mock.patch.object(ytm, "daemon_alive", return_value=False):
            with self.assertRaises(ytm.YtmError):
                ytm.radio_start([])

    def test_strip_panel_and_status_show_radio(self):
        v = {"role": "host", "members": [], "settings": {"radio": True, "station": "Late", "auto": True, "add": "approval", "insert": "next", "vote": 50, "locked": False, "ai": "host", "search": True},
             "queue": [], "name": "J", "code": "ABC"}
        V = mock.Mock(jam_view=v, target=None, jam_err="", jam_mode="list", jam_jams=[], jam_sel=0, jam_msg="", jam_qr=False, jam_presettings={},
                      msg="", msg_until=0.0)
        with mock.patch.object(ytm, "relay_host_cfg", return_value=None), mock.patch.object(ytm, "relay_guest_joined", return_value=False), \
                mock.patch.object(ytm, "jam_strip_enabled", return_value=True):
            sd = ytm.jam_strip_data(V)
            self.assertIn("RADIO", sd["role"])
            self.assertTrue(sd["settings"][0].startswith("RADIO: Late"))
            text = "\n".join(ytm.jam_panel_lines(V, "host")["lines"])
        self.assertIn("RADIO MODE: Late", text)
        self.assertIn("RADIO: Late", "\n".join(ytm.jam_lines(dict(v, host="h", state={}, vote=50), "h")))
        vals = ytm.jam_setting_values(V)
        self.assertTrue(vals["radio"])
        self.assertEqual(ytm.jam_settings_step(V, "7"), {"radio": False})
        self.assertEqual(ytm.jam_settings_step(V, "8"), {"auto": False})

    def test_guest_page_has_the_radio_pieces_in_both_copies(self):
        for f in (ROOT / "ytm_jam_page.html", ROOT / "jam-relay" / "src" / "page.js"):
            s = f.read_text()
            for needle in ('"Radio: "', '"Request"', 'requested by ', 'request waiting', 'radio-badge', 'RADIO: ', 'm.status === "declined"'):
                self.assertIn(needle, s, f"{f.name}: {needle}")


if __name__ == "__main__":
    unittest.main()
