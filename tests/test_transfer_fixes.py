"""Host transfer fixes: browsers follow a jam to a slow-to-resolve new address, the old host steps down even when its room is already gone,
a machine without audio output declines the hand-over, and a missing audio output stops playback fast. Temp dirs and own ports only."""
import json
import shutil
import socket
import subprocess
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
import ytm_tunnel  # noqa: E402
from test_localrelay import SECRET, join, make  # noqa: E402


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class RoomMove(unittest.TestCase):
    def test_old_room_stays_up_and_answers_moved_to_late_arrivals(self):
        with mock.patch.object(ytm_tunnel, "MOVED_GRACE_S", 2.5):
            r, base, code = make()
            host = ytm_relay.HostLink(base, code, SECRET)
            self.addCleanup(r.stop)
            self.addCleanup(host.close)
            g, j = join(base, code, "ann", host=host)
            self.addCleanup(g.close)
            host.send({"t": "move", "url": "https://new-host.trycloudflare.com/r/abcdefgh2345", "tokens": {g.id: "tick" + "x" * 8}})
            first = None
            for _ in range(20):
                f = g.next_frame(0.3)
                if f and f.get("t") == "moved":
                    first = f
                    break
            self.assertEqual((first["url"], first["xt"]), ("https://new-host.trycloudflare.com/r/abcdefgh2345", "tick" + "x" * 8))
            time.sleep(1.0)                                      # the old room used to end after 3 s; now it is still up
            self.assertFalse(r.ended.is_set())
            # a guest reconnecting with its token is told again, with its own ticket
            again = ytm_relay.GuestLink(base, code)
            self.addCleanup(again.close)
            again.hello("ann", token=j["token"])
            seen = None
            for _ in range(10):
                f = again.next_frame(0.3)
                if f and f.get("t") == "moved":
                    seen = f
                    break
            self.assertEqual(seen["xt"], "tick" + "x" * 8)
            # a stranger gets the address but no ticket
            stranger = ytm_relay.GuestLink(base, code)
            self.addCleanup(stranger.close)
            stranger.hello("bob")
            s2 = None
            for _ in range(10):
                f = stranger.next_frame(0.3)
                if f and f.get("t") == "moved":
                    s2 = f
                    break
            self.assertEqual(s2["xt"], "")
            end = time.time() + 4
            while not r.ended.is_set() and time.time() < end:
                time.sleep(0.2)
            self.assertTrue(r.ended.is_set())                    # and the room does end after the grace

    def test_csp_lets_the_page_ask_the_new_address(self):
        import http.client
        r, base, code = make()
        self.addCleanup(r.stop)
        c = http.client.HTTPConnection("127.0.0.1", r.port, timeout=5)
        c.request("GET", f"/r/{code}")
        resp = c.getresponse()
        self.assertIn("https://*.trycloudflare.com", resp.getheader("Content-Security-Policy"))
        resp.read()
        c.close()


class SlowNewHost(unittest.TestCase):
    def test_link_answers_waits_for_a_slow_address(self):
        calls = []

        def get(url):
            calls.append(url)
            return len(calls) >= 4                               # the name does not resolve for the first three tries
        slept = []
        self.assertTrue(ytm.relay_link_answers("https://x.trycloudflare.com/r/abc", 45, get=get, sleep=slept.append))
        self.assertEqual((len(calls), len(slept)), (4, 3))
        self.assertFalse(ytm.relay_link_answers("https://x", 0.0, get=lambda u: False, sleep=lambda s: None))

    def test_link_answers_over_real_http(self):
        r, base, code = make()
        self.addCleanup(r.stop)
        self.assertTrue(ytm.relay_link_answers(f"{base}/r/{code}", 5))
        self.assertFalse(ytm.relay_link_answers(f"http://127.0.0.1:{closed_port()}/r/{code}", 0.0))

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ytm-xfer-"))
        names = ("RUN", "LOG", "SYNC_FILE", "RELAY_XFER", "RELAY_STATUS", "RELAY_ASKS", "RELAY_WANT", "RADIO_MODE_FILE", "RADIO_PREV_FILE")
        self.saved = {k: getattr(ytm, k) for k in names}
        ytm.RUN, ytm.LOG, ytm.SYNC_FILE = self.tmp, self.tmp / "d.log", self.tmp / "sync.json"
        ytm.RELAY_XFER, ytm.RELAY_STATUS, ytm.RELAY_ASKS, ytm.RELAY_WANT = self.tmp / "x.json", self.tmp / "s.json", self.tmp / "a.json", self.tmp / "w.json"
        ytm.RADIO_MODE_FILE, ytm.RADIO_PREV_FILE = self.tmp / "r.json", self.tmp / "p.json"
        self.addCleanup(lambda: [setattr(ytm, k, v) for k, v in self.saved.items()])
        self.addCleanup(shutil.rmtree, self.tmp, True)
        ytm.RELAY_OUT.clear()
        ytm.XFER.update(to="g1", name="laptop", tokens={"__host__": "T" * 12}, until=0.0, state="accepted")
        p = mock.patch.object(ytm, "dlog")
        p.start()
        self.addCleanup(p.stop)

    def host_cfg(self, port=None, pid=4242):
        ytm.SYNC_FILE.write_text(json.dumps({"url": "http://127.0.0.1:9", "token": "t" * 32, "device": "server",
                                             "relay_host": {"url": f"http://127.0.0.1:{port or closed_port()}", "code": "abcdefgh2345", "secret": "s" * 20,
                                                            "tunnel_pid": pid}}))

    def test_move_waits_until_the_new_link_answers(self):
        self.host_cfg()
        with mock.patch.object(ytm, "relay_link_answers", return_value=True), mock.patch.object(ytm, "relay_xfer_finish") as fin:
            ytm.relay_xfer_move("https://new.trycloudflare.com", "zzzzzzzz2345", "T" * 12)
        self.assertEqual(ytm.RELAY_OUT[0]["t"], "move")
        self.assertEqual(ytm.RELAY_OUT[0]["url"], "https://new.trycloudflare.com/r/zzzzzzzz2345")
        self.assertEqual(ytm.XFER["state"], "moved")
        fin.assert_called_once()

    def test_a_new_link_that_never_answers_leaves_the_old_host_in_charge(self):
        with mock.patch.object(ytm, "relay_link_answers", return_value=False), mock.patch.object(ytm, "relay_xfer_finish") as fin:
            ytm.relay_xfer_move("https://new.trycloudflare.com", "zzzzzzzz2345", "T" * 12)
        self.assertEqual([x["t"] for x in ytm.RELAY_OUT], ["relay"])                # a cancel to the heir, no move
        self.assertEqual(ytm.RELAY_OUT[0]["msg"], {"t": "cancel"})
        st = ytm.load_json(ytm.RELAY_XFER)
        self.assertEqual(st["state"], "failed")
        self.assertIn("still the host", st["error"])
        fin.assert_not_called()

    def test_relay_end_tolerates_a_room_that_is_already_gone(self):
        self.host_cfg()
        ytm.save_json(ytm.RELAY_STATUS, {"pending": []})
        with mock.patch.object(ytm, "tunnel_kill") as kill, mock.patch.object(ytm, "_pid_alive", return_value=True), mock.patch("time.sleep"):
            ytm.relay_end()                                                      # the port is closed: ConnectionRefused inside
        self.assertIsNone(ytm.relay_host_cfg())
        self.assertFalse(ytm.RELAY_STATUS.exists())
        kill.assert_called_once_with(4242)

    def test_host_link_to_a_gone_room_is_a_relay_error_not_a_crash(self):
        with self.assertRaises(ytm_relay.RelayError):
            ytm_relay.HostLink(f"http://127.0.0.1:{closed_port()}", "abcdefgh2345", "s" * 20, timeout=2)
        with self.assertRaises(ytm_relay.RelayError):
            ytm_relay.GuestLink(f"http://127.0.0.1:{closed_port()}", "abcdefgh2345", timeout=2)

    def test_step_down_when_the_room_is_already_closed_reaches_done(self):
        self.host_cfg()
        guest = {}
        with mock.patch.object(ytm, "relay_guest_set", side_effect=lambda v: guest.update(v or {})), mock.patch("time.sleep"), \
                mock.patch.object(ytm, "_pid_alive", return_value=True), mock.patch.object(ytm.threading, "Timer") as timer:
            ytm.relay_xfer_finish("https://new.trycloudflare.com", "zzzzzzzz2345", "T" * 12)
        st = ytm.load_json(ytm.RELAY_XFER)
        self.assertEqual(st["state"], "done")
        self.assertEqual((guest["url"], guest["code"], guest["xt"], guest["name"]), ("https://new.trycloudflare.com", "zzzzzzzz2345", "T" * 12, "server"))
        self.assertIsNone(ytm.relay_host_cfg())                                  # the stale relay_host is gone: `ytm jam` no longer says hosting
        self.assertEqual(ytm.XFER["state"], "")
        timer.assert_called_once()                                               # the tunnel's safety kill is scheduled
        self.assertEqual(timer.call_args[0][1:], (ytm.tunnel_kill, [4242]))

    def test_step_down_always_ends_in_failed_when_it_breaks(self):
        self.host_cfg()
        with mock.patch.object(ytm, "relay_step_down", side_effect=RuntimeError("boom")), mock.patch("time.sleep"):
            ytm.relay_xfer_finish("https://new.trycloudflare.com", "zzzzzzzz2345", "T" * 12)
        st = ytm.load_json(ytm.RELAY_XFER)
        self.assertEqual(st["state"], "failed")
        self.assertIn("RuntimeError", st["error"])
        self.assertEqual(ytm.XFER["state"], "")

    def test_ready_starts_the_confirm_in_a_thread(self):
        with mock.patch.object(ytm.threading, "Thread") as th:
            ytm.relay_xfer_from_guest(mock.Mock(), {"id": "g1", "msg": {"t": "ready", "url": "https://new.trycloudflare.com/r/zzzzzzzz2345"}})
        self.assertEqual(ytm.XFER["state"], "confirming")
        self.assertIs(th.call_args[1]["target"], ytm.relay_xfer_move)


class NoAudioTarget(unittest.TestCase):
    def test_a_machine_without_audio_output_declines_with_a_clear_reason(self):
        with mock.patch.object(ytm, "has_audio_output", return_value=False), mock.patch.object(ytm, "sync_cfg", return_value={"device": "server"}):
            ok, why = ytm.xfer_target_check()
        self.assertFalse(ok)
        self.assertEqual(why, "server cannot play sound here: no audio output")
        with mock.patch.object(ytm, "has_audio_output", return_value=True), mock.patch.object(ytm, "sync_cfg", return_value={"device": "laptop"}):
            self.assertEqual(ytm.xfer_target_check(), (True, ""))
            with mock.patch.dict(ytm.AO_FAIL, {"at": time.time()}):
                ok, why = ytm.xfer_target_check()
            self.assertFalse(ok)
            self.assertIn("could not start audio output", why)
            with mock.patch.dict(ytm.AO_FAIL, {"at": time.time() - 7200}):
                self.assertTrue(ytm.xfer_target_check()[0])

    def test_the_decline_reason_reaches_the_old_host(self):
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(ytm, "RELAY_XFER", tmp / "x.json"):
            ytm.XFER.update(to="g1", name="server", tokens={}, state="offered")
            ytm.relay_xfer_from_guest(mock.Mock(), {"id": "g1", "msg": {"t": "decline", "reason": "server cannot play sound here: no audio output"}})
            st = ytm.load_json(ytm.RELAY_XFER)
        ytm.XFER["state"] = ""
        self.assertEqual((st["state"], st["reason"]), ("declined", "server cannot play sound here: no audio output"))
        shutil.rmtree(tmp, True)

    def test_the_guest_thread_declines_before_showing_the_offer(self):
        src = (ROOT / "ytm.py").read_text()
        i = src.index('if msg.get("t") == "offer":')
        self.assertIn("xfer_target_check()", src[i:i + 300])
        self.assertIn('"reason": why', src[i:i + 700])


class PlayGuardAudio(unittest.TestCase):
    AO = "audio output initialization failed"

    def test_missing_audio_output_stops_after_two(self):
        g = ytm.PlayGuard()
        self.assertEqual(g.end("error", 0.0, self.AO), "")
        why = g.end("error", 0.0, self.AO)
        self.assertEqual(why, "no audio output on this machine")

    def test_mpv_log_wording_is_recognised_too(self):
        g = ytm.PlayGuard()
        g.end("error", 0.0, "[ao] Failed to initialize audio driver 'pipewire'")
        self.assertEqual(g.end("error", 0.0, "Could not initialize audio device"), "no audio output on this machine")

    def test_other_failures_still_take_five_and_a_real_play_resets(self):
        g = ytm.PlayGuard()
        for _ in range(4):
            self.assertEqual(g.end("error", 0.0, "HTTP error 403"), "")
        self.assertIn("in a row failed", g.end("error", 0.0, "HTTP error 403"))
        g = ytm.PlayGuard()
        g.end("error", 0.0, self.AO)
        g.end("eof", 200.0, "")                                              # it played: the count starts again
        self.assertEqual(g.end("error", 0.0, self.AO), "")

    def test_end_of_file_handler_passes_mpvs_error_text(self):
        src = (ROOT / "ytm.py").read_text()
        self.assertIn("guard.end(reason, played, f\"{msg.get('file_error') or ''} {mpv_error_tail()}\")", src)


NODE = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const a = src.indexOf("var moving = false"), b = src.indexOf("function ended(msg)", a);
const resolveAt = Number(process.argv[2]);
let now = 0, wantOpen = true, replaced = null, timers = [], shown = [], endMsg = { textContent: "", parentNode: { appendChild(x) { shown.push(x); } } };
const code = src.slice(a, b);
const f = new Function("$", "show", "el", "location", "fetch", "setTimeout", "Date", "toast", code + "; return {startMove};")(
  (id) => (id === "end-msg" ? endMsg : {}), () => {}, (tag, cls, text) => ({ style: {}, textContent: text, href: "" }),
  { replace: (u) => { replaced = [u, now]; } },
  () => (now >= resolveAt ? Promise.resolve({}) : Promise.reject(new Error("dns"))),
  (fn, ms) => { timers.push([now + ms, fn]); }, { now: () => now }, () => {});
(async () => {
  f.startMove("https://new.trycloudflare.com/r/abcdefgh2345", "tick1234");
  for (let i = 0; i < 400 && !replaced; i++) {
    now += 500;
    const due = timers.filter((t) => t[0] <= now); timers = timers.filter((t) => t[0] > now);
    due.forEach((t) => t[1]());
    await new Promise((r) => setImmediate(r));
    if (replaced) break;
    if (now > 130000) break;
  }
  console.log(JSON.stringify({ replaced, text: endMsg.textContent, links: shown.map((x) => x.href), wantOpen }));
})();
"""


class PageMovesSlowly(unittest.TestCase):
    FILES = [ROOT / "ytm_jam_page.html", ROOT / "jam-relay" / "src" / "page.js"]

    def run_node(self, f, resolve_at):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        out = subprocess.run(["node", "-e", NODE, str(f), str(resolve_at)], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_the_page_waits_for_the_new_address_then_goes_with_the_ticket(self):
        for f in self.FILES:
            r = self.run_node(f, 25000)                                      # the new address resolves after 25 s
            self.assertEqual(r["text"], "Moving to the new host...")
            self.assertIsNotNone(r["replaced"], f.name)
            self.assertEqual(r["replaced"][0], "https://new.trycloudflare.com/r/abcdefgh2345#xt=tick1234")
            self.assertGreaterEqual(r["replaced"][1], 25000)                 # not before the address answered
            self.assertEqual(r["links"], [])

    def test_after_a_minute_the_new_link_is_a_tap_target(self):
        for f in self.FILES:
            r = self.run_node(f, 10 ** 9)                                    # never resolves
            self.assertIsNone(r["replaced"])
            self.assertEqual(r["links"], ["https://new.trycloudflare.com/r/abcdefgh2345#xt=tick1234"])

    def test_both_copies_ignore_ended_while_moving(self):
        for f in self.FILES:
            s = f.read_text()
            self.assertIn("function ended(msg) {\n    if (moving) return;", s)
            self.assertNotIn("location.replace(m.url", s)


if __name__ == "__main__":
    unittest.main()
