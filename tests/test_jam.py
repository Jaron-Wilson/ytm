"""Jam: hub rules, follower drift, clock offset, and the HTTP routes against a local ytm-sync on another port.

The HTTP tests start their own ytm_sync.py in a temp directory with its own token on 127.0.0.1; they never
read or write the real sync settings or service."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm  # noqa: E402
import ytm_jam  # noqa: E402
from ytm_jam import Hub, JamError  # noqa: E402

VID = "dQw4w9WgXcQ"
VID2 = "aaaaaaaaaaa"


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class Rules(unittest.TestCase):
    def test_drift_bands(self):
        self.assertEqual(ytm_jam.drift_action(10.1, 10.0), ("steady", 1.0))
        k, v = ytm_jam.drift_action(10.5, 10.0)
        self.assertEqual((k, v), ("speed", 0.95))           # ahead: slow down
        k, v = ytm_jam.drift_action(9.5, 10.0)
        self.assertEqual((k, v), ("speed", 1.05))           # behind: speed up
        self.assertEqual(ytm_jam.drift_action(12.5, 10.0), ("seek", 10.0))   # more than 2 s: seek
        self.assertEqual(ytm_jam.drift_action(7.9, 10.0), ("seek", 10.0))
        self.assertEqual(ytm_jam.drift_action(8.0, 10.0), ("speed", 1.05))   # exactly 2 s is not over 2 s
        self.assertEqual(ytm_jam.drift_action(11.5, 10.0), ("speed", 0.95))  # 1.5 s: still only a nudge

    def test_votes_needed(self):
        self.assertEqual(ytm_jam.votes_needed(3, 0), 0)      # 0 = anyone may skip at once
        self.assertEqual(ytm_jam.votes_needed(0, 50), 0)     # alone: nobody to vote
        self.assertEqual(ytm_jam.votes_needed(1, 50), 1)
        self.assertEqual(ytm_jam.votes_needed(2, 50), 2)     # more than half of 2 is both
        self.assertEqual(ytm_jam.votes_needed(3, 50), 2)
        self.assertEqual(ytm_jam.votes_needed(4, 50), 3)
        self.assertEqual(ytm_jam.votes_needed(2, 100), 2)    # never more than the members

    def test_expected_position_and_offset(self):
        st = {"state": "playing", "pos": 30.0, "t": 100.0}
        self.assertAlmostEqual(ytm_jam.expected_pos(st, 102.5), 32.5)
        self.assertEqual(ytm_jam.expected_pos({"state": "paused", "pos": 30.0, "t": 100.0}, 200.0), 30.0)
        self.assertAlmostEqual(ytm_jam.clock_offset(10.0, 10.2, 1005.1), 995.0)   # hub 1005.1 at local midpoint 10.1

    def test_codes(self):
        c = ytm_jam.new_code(set())
        self.assertEqual(len(c), 6)
        self.assertFalse(set(c) & set("01IOL"))
        self.assertEqual(ytm_jam.norm_code(" abc-def "), "ABCDEF")


class HubRules(unittest.TestCase):
    def setUp(self):
        self.clk = FakeClock()
        self.hub = Hub(clock=self.clk)

    def start_with_members(self, *names, vote=50):
        code = self.hub.start("server", vote)["code"]
        for n in names:
            self.hub.join(n, code)
            self.hub.accept("server", n)
        return code

    def publish(self, vid=VID, pos=0.0, state="playing", index=0, title="T"):
        return self.hub.publish("server", {"vid": vid, "title": title, "index": index, "pos": pos, "state": state, "duration": 200})

    def test_start_join_accept_and_views(self):
        code = self.hub.start("server")["code"]
        self.assertEqual(self.hub.status("server")["role"], "host")
        j = self.hub.join("laptop", code)
        self.assertEqual(j["role"], "pending")
        self.assertEqual(self.hub.status("server")["pending"], ["laptop"])
        self.assertEqual(self.hub.status("laptop")["role"], "pending")
        self.hub.accept("server", "laptop")
        v = self.hub.status("laptop")
        self.assertEqual((v["role"], v["host"], v["code"]), ("member", "server", code))
        self.assertEqual(self.hub.status("server")["members"], ["laptop"])

    def test_join_unknown_code_and_non_host_cannot_accept(self):
        with self.assertRaises(JamError) as e:
            self.hub.join("pc", "NOPE00")
        self.assertEqual(e.exception.code, 404)
        code = self.hub.start("server")["code"]
        self.hub.join("pc", code)
        with self.assertRaises(JamError):
            self.hub.accept("laptop", "pc")         # not the host
        with self.assertRaises(JamError):
            self.hub.accept("server", "laptop")     # never asked

    def test_decline_gives_a_note_once(self):
        code = self.hub.start("server")["code"]
        self.hub.join("pc", code)
        self.hub.decline("server", "pc")
        v = self.hub.poll("pc", 0, 0)
        self.assertEqual(v["role"], "none")
        self.assertIn("declined", v["note"])
        self.assertNotIn("note", self.hub.poll("pc", 0, 0))

    def test_kick_and_leave(self):
        code = self.start_with_members("laptop", "pc")
        self.hub.kick("server", "pc")
        self.assertEqual(self.hub.status("pc")["role"], "none")
        self.hub.leave("laptop")
        self.assertEqual(self.hub.status("laptop")["role"], "none")
        self.assertEqual(self.hub.status("server")["members"], [])
        self.assertIn(code, self.hub.jams)

    def test_host_leaving_ends_the_jam_for_members(self):
        code = self.start_with_members("laptop")
        self.hub.end("server")
        self.assertNotIn(code, self.hub.jams)
        v = self.hub.status("laptop")
        self.assertEqual(v["role"], "none")
        self.assertIn("ended", v["note"])

    def test_lock_blocks_members_not_host(self):
        self.start_with_members("laptop")
        self.hub.lock("server", True)
        with self.assertRaises(JamError) as e:
            self.hub.add("laptop", VID, "Song")
        self.assertEqual(e.exception.code, 423)
        self.hub.add("server", VID, "Host song")
        self.hub.lock("server", False)
        self.hub.add("laptop", VID2, "Member song")
        q = self.hub.status("laptop")["queue"]
        self.assertEqual([x["by"] for x in q], ["server", "laptop"])

    def test_add_needs_membership_and_a_video_id(self):
        with self.assertRaises(JamError) as e:
            self.hub.add("stranger", VID, "x")
        self.assertEqual(e.exception.code, 403)
        self.start_with_members("laptop")
        with self.assertRaises(JamError):
            self.hub.add("laptop", "not an id", "x")

    def test_skip_host_is_immediate_members_vote(self):
        self.start_with_members("laptop", "pc")          # 2 members, vote 50 -> both must vote
        self.publish(vid=VID)
        r = self.hub.skip("laptop")
        self.assertFalse(r["skipped"])
        self.assertEqual((r["votes"], r["needed"]), (1, 2))
        self.assertEqual(self.hub.status("laptop")["skip_seq"], 0)
        r = self.hub.skip("pc")
        self.assertTrue(r["skipped"])
        self.assertEqual(self.hub.status("laptop")["skip_seq"], 1)
        self.assertTrue(self.hub.skip("server")["skipped"])
        self.assertEqual(self.hub.status("laptop")["skip_seq"], 2)

    def test_view_carries_the_open_vote_for_the_panel_and_strip(self):
        self.start_with_members("laptop", "pc")
        self.publish(vid=VID)
        self.assertEqual(self.hub.status("pc")["skip_votes"], 0)
        self.hub.skip("laptop")
        v = self.hub.status("server")
        self.assertEqual((v["skip_votes"], v["skip_needed"]), (1, 2))
        self.hub.skip("pc")                                   # it fired: no vote is open any more
        self.assertEqual(self.hub.status("server")["skip_votes"], 0)

    def test_vote_can_be_withdrawn_and_resets_with_the_track(self):
        self.start_with_members("laptop", "pc")           # two members, both must vote
        self.publish(vid=VID)
        r = self.hub.skip("laptop")
        self.assertEqual((r["skipped"], r["votes"], r["withdrawn"]), (False, 1, False))
        self.assertTrue(self.hub.status("laptop")["skip_mine"])
        r = self.hub.skip("laptop")                        # pressing again takes it back
        self.assertEqual((r["skipped"], r["votes"], r["withdrawn"]), (False, 0, True))
        self.assertFalse(self.hub.status("laptop")["skip_mine"])
        self.hub.skip("laptop")
        r = self.hub.skip("laptop", withdraw=True)         # the explicit unskip
        self.assertEqual((r["votes"], r["withdrawn"]), (0, True))
        r = self.hub.skip("laptop", withdraw=True)         # nothing left to withdraw
        self.assertEqual((r["votes"], r["withdrawn"]), (0, False))
        self.hub.skip("pc")
        self.assertEqual(self.hub.status("server")["skip_votes"], 1)
        self.publish(vid="ccccccccccc")                    # the track changed: votes are gone
        self.assertEqual(self.hub.status("server")["skip_votes"], 0)

    def test_skip_is_free_when_vote_is_zero(self):
        self.start_with_members("laptop", "pc", vote=0)
        self.publish(vid=VID)
        self.assertTrue(self.hub.skip("pc")["skipped"])

    def test_votes_reset_on_a_new_track(self):
        self.start_with_members("laptop", "pc")
        self.publish(vid=VID)
        self.hub.skip("laptop")
        self.publish(vid=VID2, index=1)
        r = self.hub.skip("pc")
        self.assertFalse(r["skipped"])                   # the earlier vote was for the old track
        self.assertEqual(r["votes"], 1)

    def test_publish_rules(self):
        self.start_with_members("laptop")
        with self.assertRaises(JamError):
            self.hub.publish("laptop", {"vid": VID, "state": "playing"})   # members do not publish
        rev = self.hub.rev
        self.publish(vid=VID, pos=10.0)
        self.assertGreater(self.hub.rev, rev)            # new track: members wake
        rev = self.hub.rev
        self.clk.t += 2
        self.publish(vid=VID, pos=12.0)                  # steady playback: stored, nobody woken
        self.assertEqual(self.hub.rev, rev)
        self.clk.t += 2
        self.publish(vid=VID, pos=60.0)                  # a jump of a minute: a seek, wake them
        self.assertGreater(self.hub.rev, rev)
        v = self.hub.status("laptop")
        self.assertEqual(v["state"]["vid"], VID)
        self.assertAlmostEqual(ytm_jam.expected_pos(v["state"], self.clk.t), 60.0)

    def test_set_queue_keeps_adds_made_during_the_change(self):
        self.start_with_members("laptop")
        self.hub.set_queue("server", [{"id": VID, "title": "A"}, {"id": VID2, "title": "B"}], 0)
        seen = len(self.hub.status("server")["queue"])     # host has seen 2
        self.hub.add("laptop", "cccccccccc1", "C")         # a member adds while the host is changing its queue
        self.hub.set_queue("server", [{"id": VID2, "title": "B"}], seen)
        ids = [q["id"] for q in self.hub.status("server")["queue"]]
        self.assertEqual(ids, [VID2, "cccccccccc1"])

    def test_host_silent_ends_jam_and_member_timeout_removes(self):
        code = self.start_with_members("laptop", "pc")
        self.clk.t += ytm_jam.SEEN_TTL + 1
        self.hub.poll("server", 0, 0)                    # host still polling: keeps the jam
        self.assertEqual(self.hub.status("server")["members"], [])   # members silent: removed
        self.assertIn(code, self.hub.jams)
        self.clk.t += ytm_jam.HOST_TTL + 1
        self.assertEqual(self.hub.status("laptop")["role"], "none")
        self.assertNotIn(code, self.hub.jams)

    def test_listing(self):
        self.start_with_members("laptop")
        self.publish(vid=VID, title="Song")
        rows = self.hub.listing()
        self.assertEqual(rows[0]["host"], "server")
        self.assertEqual((rows[0]["members"], rows[0]["title"], rows[0]["state"]), (1, "Song", "playing"))

    def test_poll_wakes_on_change_and_times_out(self):
        self.hub = Hub()                                  # real clock for the waiting
        code = self.hub.start("server")["code"]
        since = self.hub.rev
        t = threading.Timer(0.3, lambda: self.hub.join("pc", code))
        t.start()
        t0 = time.time()
        v = self.hub.poll("server", since, 5)
        t.join()
        self.assertLess(time.time() - t0, 3)
        self.assertEqual(v["pending"], ["pc"])
        t0 = time.time()
        self.hub.poll("laptop", self.hub.rev, 0.5)        # nothing changes: answers after the wait
        self.assertGreaterEqual(time.time() - t0, 0.4)


class JamSettings(unittest.TestCase):
    def setUp(self):
        self.hub = Hub(clock=FakeClock())
        self.code = self.hub.start("server", 50)["code"]
        for n in ("laptop", "pc"):
            self.hub.join(n, self.code)
            self.hub.accept("server", n)

    def test_defaults_and_host_only_changes(self):
        v = self.hub.status("laptop")
        self.assertEqual(v["settings"]["add"], "everyone")
        self.assertEqual(v["settings"]["insert"], "end")
        self.assertEqual(v["settings"]["ai"], "host")
        self.assertTrue(v["settings"]["search"])
        with self.assertRaises(JamError) as e:
            self.hub.settings("laptop", {"add": "host"})
        self.assertEqual(e.exception.code, 403)
        self.hub.settings("server", {"add": "host", "insert": "next", "vote": 0, "ai": "guest", "search": False})
        v = self.hub.status("pc")["settings"]
        self.assertEqual((v["add"], v["insert"], v["vote"], v["ai"], v["search"]), ("host", "next", 0, "guest", False))

    def test_bad_values_are_refused(self):
        for body in ({"add": "anyone"}, {"insert": "top"}, {"ai": "token"}, {"vote": 101}, {"vote": "x"}):
            with self.assertRaises(JamError, msg=str(body)) as e:
                self.hub.settings("server", body)
            self.assertEqual(e.exception.code, 400)

    def test_add_permissions(self):
        self.hub.settings("server", {"add": "host"})
        with self.assertRaises(JamError) as e:
            self.hub.add("laptop", VID, "x")
        self.assertEqual(e.exception.code, 403)
        self.hub.add("server", VID, "host song")
        self.assertEqual(len(self.hub.status("laptop")["queue"]), 1)

    def test_approval_mode_waits_then_approve_or_refuse(self):
        self.hub.settings("server", {"add": "approval"})
        v = self.hub.add("laptop", VID, "asked")
        self.assertTrue(v["waiting"])
        self.assertEqual(self.hub.status("server")["queue"], [])
        self.assertEqual([a["by"] for a in self.hub.status("server")["asks"]], ["laptop"])
        self.hub.approve("server", "laptop", True)
        self.assertEqual([q["id"] for q in self.hub.status("server")["queue"]], [VID])
        self.hub.add("pc", VID2, "to refuse")
        self.hub.approve("server", "pc", False)
        self.assertEqual(len(self.hub.status("server")["queue"]), 1)
        with self.assertRaises(JamError):
            self.hub.approve("server", "pc", True)

    def test_insert_next_goes_after_the_playing_track(self):
        self.hub.set_queue("server", [{"id": VID, "title": "A"}, {"id": VID2, "title": "B"}], 0)
        self.hub.publish("server", {"vid": VID, "index": 0, "pos": 0, "state": "playing", "title": "A"})
        self.hub.settings("server", {"insert": "next"})
        self.hub.add("laptop", "cccccccccc1", "C")
        self.assertEqual([q["id"] for q in self.hub.status("laptop")["queue"]], [VID, "cccccccccc1", VID2])

    def test_rename_is_host_only_and_shows_in_views(self):
        with self.assertRaises(JamError):
            self.hub.rename("laptop", "mine")
        self.assertEqual(self.hub.status("laptop")["name"], "server's jam")
        self.hub.rename("server", "  Friday   drive  ")
        self.assertEqual(self.hub.status("laptop")["name"], "Friday drive")

    def test_lock_still_works_through_settings(self):
        self.hub.settings("server", {"locked": True})
        with self.assertRaises(JamError) as e:
            self.hub.add("laptop", VID, "x")
        self.assertEqual(e.exception.code, 423)


class LinkTests(unittest.TestCase):
    """The connection state machine with a scripted clock: drops, backoff, silence and recovery."""

    def test_drop_backoff_and_back(self):
        clk = FakeClock(100.0)
        link = ytm_jam.JamLink(clock=clk)
        self.assertEqual(link.fail("refused"), 1.0)
        self.assertEqual(link.state, "down")
        clk.t += 1
        self.assertEqual(link.fail("refused"), 2.0)          # backoff doubles
        for _ in range(6):
            link.fail("refused")
        self.assertEqual(link.fail("refused"), 10.0)         # capped
        clk.t += 20
        self.assertEqual(link.ok(), "back")
        self.assertEqual(link.state, "ok")
        self.assertEqual(link.ok(), "")                      # no second "back"
        whats = [e["what"] for e in link.events]
        self.assertTrue(whats[0].startswith("connection dropped: refused"))
        self.assertTrue(whats[-1].startswith("connection back after"))
        self.assertEqual(link.fails, 0)

    def test_silence_counts_as_a_drop(self):
        clk = FakeClock(0.0)
        link = ytm_jam.JamLink(clock=clk)
        clk.t = 9.0
        self.assertFalse(link.check())
        clk.t = 10.5
        self.assertTrue(link.check())
        self.assertEqual(link.state, "down")
        self.assertIn("no reply for 10 s", link.events[-1]["what"])
        self.assertFalse(link.check())                       # already down: not counted again

    def test_history_is_kept_short(self):
        clk = FakeClock(0.0)
        link = ytm_jam.JamLink(clock=clk)
        for _ in range(40):
            link.fail("x")
            link.ok()
        self.assertLessEqual(len(link.events), ytm_jam.JamLink.KEEP)


class DropTests(unittest.TestCase):
    """A fake sync service that drops the connection on purpose: the client sees errors, then answers again."""

    def test_client_sees_drops_and_recovers(self):
        import http.server
        import threading as th
        drops = {"left": 2}

        class Flaky(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                if drops["left"] > 0:
                    drops["left"] -= 1
                    self.close_connection = True
                    self.connection.close()          # drop without a reply
                    return
                body = b'{"role": "none", "rev": 1, "now": 0}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Flaky)
        th.Thread(target=srv.serve_forever, daemon=True).start()
        cfg = {"url": f"http://127.0.0.1:{srv.server_address[1]}", "token": "t" * 32, "device": "pc"}
        clk = FakeClock(0.0)
        link = ytm_jam.JamLink(clock=clk)
        try:
            for _ in range(2):
                with self.assertRaises(ytm.YtmError):
                    ytm.sync_req("GET", "/v1/jam/poll?device=pc&since=0&wait=0", None, 3, cfg)
                link.fail("dropped")
            clk.t = 5.0
            view = ytm.sync_req("GET", "/v1/jam/poll?device=pc&since=0&wait=0", None, 3, cfg)
            self.assertEqual(view["role"], "none")
            self.assertEqual(link.ok(), "back")
            self.assertEqual(link.snapshot()["state"], "ok")
        finally:
            srv.shutdown()
            srv.server_close()


class DaemonHelpers(unittest.TestCase):
    """The follower's queue merge rules are the hub's; these check the pure bits the daemon uses."""

    def test_clean_queue_drops_bad_ids(self):
        q = ytm_jam.clean_queue([{"id": VID, "title": "x"}, {"id": "bad"}, "junk"], "pc")
        self.assertEqual(q, [{"id": VID, "title": "x", "by": "pc"}])


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class HttpRoutes(unittest.TestCase):
    """A private ytm-sync on 127.0.0.1 with a temp config, data file and token."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cls.token = "t" * 32
        (d / "sync.json").write_text(json.dumps({"token": cls.token}))
        cls.port = free_port()
        env = dict(os.environ, YTM_SYNC_DATA=str(d / "sync-data.json"))
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "ytm_sync.py"), "--bind", "127.0.0.1", "--port", str(cls.port),
                                     "--config", str(d / "sync.json")], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.cfg = {"url": f"http://127.0.0.1:{cls.port}", "token": cls.token, "device": "server"}
        for _ in range(100):
            try:
                ytm.sync_req("GET", "/v1/jam/list", None, 1, cls.cfg)
                break
            except ytm.YtmError:
                time.sleep(0.1)
        else:
            raise RuntimeError("test sync service did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(5)
        cls.tmp.cleanup()

    def req(self, dev, method, path, body=None, timeout=6):
        """The caller's device goes in the POST body or the query string, as the jam routes expect."""
        if method == "POST":
            body = dict(body or {}, device=dev)
        elif "device=" not in path:
            path += ("&" if "?" in path else "?") + "device=" + dev
        return ytm.sync_req(method, path, body, timeout, dict(self.cfg, device=dev))

    def test_full_flow_over_http(self):
        code = self.req("server", "POST", "/v1/jam/start", {"vote": 50})["code"]
        self.assertEqual(self.req("laptop", "POST", "/v1/jam/join", {"code": code.lower()})["role"], "pending")
        self.assertEqual(self.req("server", "GET", "/v1/jam/status")["pending"], ["laptop"])
        self.req("server", "POST", "/v1/jam/accept", {"member": "laptop"})
        self.req("server", "POST", "/v1/jam/publish", {"vid": VID, "title": "T", "index": 0, "pos": 5.0, "state": "playing", "duration": 200})
        v = self.req("laptop", "GET", f"/v1/jam/poll?since=0&wait=0")
        self.assertEqual(v["role"], "member")
        self.assertEqual(v["state"]["vid"], VID)
        self.assertIn("now", v)
        self.req("laptop", "POST", "/v1/jam/add", {"vid": VID2, "title": "Next"})
        self.assertEqual(len(self.req("server", "GET", "/v1/jam/poll?since=0&wait=0")["queue"]), 1)
        self.assertEqual(self.req("server", "POST", "/v1/jam/leave")["role"], "none")   # the host leaving ends it
        self.assertEqual(self.req("laptop", "GET", "/v1/jam/status")["role"], "none")

    def test_errors_are_readable_and_the_token_is_checked(self):
        with self.assertRaises(ytm.YtmError) as e:
            self.req("laptop", "POST", "/v1/jam/join", {"code": "ZZZZZZ"})
        self.assertIn("no open jam", str(e.exception))
        self.assertNotIn(self.token, str(e.exception))
        bad = dict(self.cfg, token="x" * 32)
        with self.assertRaises(ytm.YtmError):
            ytm.sync_req("GET", "/v1/jam/list", None, 3, bad)
        with self.assertRaises(ytm.YtmError) as e:
            self.req("server", "GET", "/v1/jam/status?device=bad%21")

    def test_jam_lines_for_views(self):
        lines = ytm.jam_lines({"role": "none"}, "server")
        self.assertIn("ytm jam start", lines[0])
        lines = ytm.jam_lines({"role": "member", "code": "ABC234", "host": "server", "members": ["pc"], "state": {"title": "Song", "state": "playing", "pos": 65, "duration": 200},
                               "queue": [], "vote": 50}, "pc")
        self.assertIn("hosted by server", lines[0])
        self.assertIn("1:05/3:20", lines[1])


if __name__ == "__main__":
    unittest.main()


class TwoClients(unittest.TestCase):
    """Two fake clients: a host (publishes its playback to a real in-process hub) and a listener (its own fake player).
    Each check here was a reported bug in the viewer, and each is checked from the outside."""

    def setUp(self):
        import ytm as ytm_mod
        self.ytm = ytm_mod
        self.saved = (ytm_mod.ipc, ytm_mod.jam_local, dict(ytm_mod.JAM), ytm_mod.jam_get_view)
        # never read the real sync settings or run files (a live public jam there would change what the panel shows)
        import shutil
        import tempfile
        self.iso = Path(tempfile.mkdtemp(prefix="ytm-twoclients-"))
        self.addCleanup(shutil.rmtree, self.iso, True)
        self.iso_saved = {k: getattr(ytm_mod, k) for k in ("SYNC_FILE", "RUN", "RELAY_STATUS", "RELAY_GUEST_STATUS", "RELAY_ASKS", "RELAY_WANT")}
        ytm_mod.SYNC_FILE, ytm_mod.RUN = self.iso / "sync.json", self.iso
        ytm_mod.RELAY_STATUS, ytm_mod.RELAY_GUEST_STATUS = self.iso / "rs.json", self.iso / "rg.json"
        ytm_mod.RELAY_ASKS, ytm_mod.RELAY_WANT = self.iso / "ra.json", self.iso / "rw.json"

    def tearDown(self):
        ytm_mod = self.ytm
        for k, v in self.iso_saved.items():
            setattr(ytm_mod, k, v)
        ytm_mod.ipc, ytm_mod.jam_local, ytm_mod.jam_get_view = self.saved[0], self.saved[1], self.saved[3]
        ytm_mod.JAM.clear()
        ytm_mod.JAM.update(self.saved[2])

    def test_listener_is_seeked_back_to_the_hosts_position(self):
        hub = Hub()
        code = hub.start("pc")["code"]
        hub.join("laptop", code)
        hub.accept("pc", "laptop")
        hub.set_queue("pc", [{"id": VID, "title": "Moon"}], 0)
        hub.publish("pc", {"vid": VID, "title": "Moon", "index": 0, "pos": 87.0, "state": "playing", "duration": 200})
        view = hub.poll("laptop", 0, 0)
        fake = {"pos": 112.0, "seeks": []}          # the listener is 25 s ahead of the host

        def ipc(cmd, *a, **k):
            if cmd[0] == "get_property" and cmd[1] == "time-pos":
                return fake["pos"]
            if cmd[0] == "get_property" and cmd[1] == "pause":
                return False
            if cmd[0] == "seek":
                fake["seeks"].append(cmd)
                fake["pos"] = cmd[1]
            return None
        speeds = []

        def ipc2(cmd, *a, **k):
            if cmd[0] == "set_property" and cmd[1] == "speed":
                speeds.append(cmd[2])
            return ipc(cmd, *a, **k)
        self.ytm.ipc = ipc2
        self.ytm.jam_local = lambda props: {"queue": [{"id": VID, "title": "Moon"}], "index": 0, "state": "playing", "pos": 112,
                                            "dur": 200, "title": "", "vid": VID}
        self.ytm.JAM["offset"] = 0.0
        self.ytm.jam_follow(view, {})
        self.assertEqual(len(fake["seeks"]), 1)
        self.assertLess(abs(fake["pos"] - 87.0), 1.0)
        self.assertEqual(speeds, [1.0])                      # a seek never sets the speed to the position

    def test_small_drift_is_nudged_not_seeked(self):
        hub = Hub()
        code = hub.start("pc")["code"]
        hub.join("laptop", code)
        hub.accept("pc", "laptop")
        hub.set_queue("pc", [{"id": VID, "title": "Moon"}], 0)
        hub.publish("pc", {"vid": VID, "title": "Moon", "index": 0, "pos": 87.0, "state": "playing", "duration": 200})
        view = hub.poll("laptop", 0, 0)
        fake = {"pos": 87.5, "speed": 1.0, "seeks": 0}

        def ipc(cmd, *a, **k):
            if cmd[0] == "get_property" and cmd[1] == "time-pos":
                return fake["pos"]
            if cmd[0] == "get_property" and cmd[1] == "pause":
                return False
            if cmd[0] == "seek":
                fake["seeks"] += 1
            if cmd[0] == "set_property" and cmd[1] == "speed":
                fake["speed"] = cmd[2]
            return None
        self.ytm.ipc = ipc
        self.ytm.jam_local = lambda props: {"queue": [{"id": VID, "title": "Moon"}], "index": 0, "state": "playing", "pos": 87.5,
                                            "dur": 200, "title": "", "vid": VID}
        self.ytm.JAM["offset"] = 0.0
        self.ytm.jam_follow(view, {})
        self.assertEqual(fake["seeks"], 0)
        self.assertLess(fake["speed"], 1.0)                  # ahead by half a second: slowed a little

    def test_accepted_request_clears_the_asked_message(self):
        V = self.ytm.ViewState()
        V.jam_msg = "Asked to join JHCUTP. The host presses Y to accept."
        member_view = {"role": "member", "code": "JHCUTP", "host": "pc", "members": ["laptop"], "queue": [], "state": {}, "settings": {}}
        self.ytm.jam_get_view = lambda: ("laptop", member_view)
        self.ytm.jam_fetch(V)
        self.assertEqual(V.jam_msg, "")

    def test_lock_and_add_mode_are_separate_and_consistent(self):
        V = self.ytm.ViewState()
        V.jam_me = "pc"
        V.jam_view = {"role": "host", "code": "JHCUTP", "name": "", "members": ["laptop"], "pending": [], "queue": [], "state": {},
                      "locked": True, "settings": {"add": "everyone", "insert": "end", "ai": "host", "search": True, "vote": 50, "locked": True}}
        text = "\n".join(self.ytm.jam_panel_lines(V, "pc")["lines"])
        self.assertIn("Who may add: everyone", text)
        self.assertIn("Lock: on", text)
        self.assertNotIn("locked by the host", text)
        V.jam_view["locked"] = False
        V.jam_view["settings"]["locked"] = False
        text = "\n".join(self.ytm.jam_panel_lines(V, "pc")["lines"])
        self.assertIn("Lock: off", text)

    def test_panel_lines_are_wrapped_to_the_narrow_box(self):
        out = self.ytm.jam_wrap(["word " * 40], 0)
        self.assertTrue(all(len(x) <= 60 for x in out["lines"]))
        self.assertEqual(out["sel"], 0)
        self.assertIn("word", out["lines"][-1])
