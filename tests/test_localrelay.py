"""The local relay (ytm_tunnel.LocalRelay): protocol, caps, limits, room code, shutdown. No network beyond loopback, no cloudflared."""
import http.client
import json
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm_relay  # noqa: E402
import ytm_tunnel  # noqa: E402

VID, VID2 = "aaaaaaaaaaa", "bbbbbbbbbbb"
SECRET = "s3cret-" + "x" * 30


def make(**kw):
    code = ytm_tunnel.new_code()
    r = ytm_tunnel.LocalRelay(code, SECRET, kw.pop("settings", None), **kw)
    r.start()
    return r, f"http://127.0.0.1:{r.port}", code


def http_req(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request(method, path, body=body, headers=headers or {})
    resp = c.getresponse()
    data = resp.read()
    out = (resp.status, dict(resp.getheaders()), data)
    c.close()
    return out


def join(base, code, name="ann", host=None, accept=True, token=""):
    g = ytm_relay.GuestLink(base, code)
    g.hello(name, token=token)
    first = g.wait_joined(5) if not host or not accept else None
    if host and accept:
        req = None
        for _ in range(20):
            f = host.next_frame(0.5)
            if f and f.get("t") == "request":
                req = f
                break
        assert req, "the host never saw the join request"
        host.send({"t": "accept", "id": req["id"]})
        first = g.wait_joined(5)
    return g, first


class Protocol(unittest.TestCase):
    def setUp(self):
        self.r, self.base, self.code = make()
        self.host = ytm_relay.HostLink(self.base, self.code, SECRET)
        self.addCleanup(self.r.stop)
        self.addCleanup(self.host.close)

    def test_host_hello_and_publish_reach_a_guest(self):
        g, j = join(self.base, self.code, host=self.host)
        self.addCleanup(g.close)
        self.assertEqual(j["t"], "joined")
        self.assertEqual(len(j["token"]), 16)
        self.host.publish({"vid": VID, "title": "T", "artist": "A", "pos": 5, "dur": 100, "state": "playing", "idx": 0,
                           "t": int(time.time() * 1000)}, [{"id": VID, "title": "T", "artist": "A"}])
        seen = None
        for _ in range(20):
            f = g.next_frame(0.5)
            if f and f.get("t") == "state" and (f.get("play") or {}).get("vid") == VID and not f.get("light"):
                seen = f
                break
        self.assertIsNotNone(seen)
        self.assertEqual(seen["queue"][0]["id"], VID)
        self.assertEqual(seen["you"]["name"], "ann")

    def test_add_and_search_go_to_the_host_and_results_come_back(self):
        g, _ = join(self.base, self.code, host=self.host)
        self.addCleanup(g.close)
        g.add(VID2, "Song", "Art")
        g.search("hello", "r1")
        got = {}
        for _ in range(20):
            f = self.host.next_frame(0.5)
            if f and f.get("t") in ("add", "search"):
                got[f["t"]] = f
            if len(got) == 2:
                break
        self.assertEqual(got["add"]["vid"], VID2)
        self.assertEqual(got["search"]["q"], "hello")
        self.host.send({"t": "results", "to": got["search"]["from"], "rid": "r1",
                        "items": [{"id": VID, "title": "x", "artist": "y", "duration": 10}, {"id": "bad", "title": "no"}]})
        for _ in range(20):
            f = g.next_frame(0.5)
            if f and f.get("t") == "results":
                self.assertEqual([i["id"] for i in f["items"]], [VID])
                return
        self.fail("no results frame")

    def test_ask_reaches_the_host_as_askai_only(self):
        g, _ = join(self.base, self.code, host=self.host)
        self.addCleanup(g.close)
        g.ask("something calm")
        for _ in range(20):
            f = self.host.next_frame(0.5)
            if f and f.get("t") == "askai":
                self.assertEqual(f["text"], "something calm")
                return
        self.fail("no askai frame")

    def test_guest_cannot_publish_or_run_host_commands(self):
        g, _ = join(self.base, self.code, host=self.host)
        self.addCleanup(g.close)
        g.ws.send_json({"t": "state", "play": {"vid": VID2, "state": "playing"}, "queue": [{"id": VID2}]})
        g.ws.send_json({"t": "end"})
        g.ws.send_json({"t": "kick", "id": g.id})
        g.ws.send_json({"t": "accept", "id": "x"})
        g.ws.send_json({"t": "lock", "on": True})
        time.sleep(0.4)
        st = self.r.stats()
        self.assertFalse(st["ended"])
        self.assertEqual(self.r.play["vid"], "")
        self.assertFalse(self.r.settings["locked"])
        self.assertEqual(st["guests"], 1)

    def test_wrong_secret_is_refused(self):
        with self.assertRaises(ytm_relay.RelayError):
            ytm_relay.HostLink(self.base, self.code, "wrong")
        with self.assertRaises(ytm_relay.RelayError):
            ytm_relay.HostLink(self.base, "a" * 12, SECRET)

    def test_second_host_replaces_the_first(self):
        h2 = ytm_relay.HostLink(self.base, self.code, SECRET)
        self.addCleanup(h2.close)
        with self.assertRaises(ytm_relay.RelayClosed):
            for _ in range(10):
                self.host.next_frame(0.5)

    def test_decline_kick_and_lock(self):
        g = ytm_relay.GuestLink(self.base, self.code)
        g.hello("bob")
        req = None
        for _ in range(20):
            f = self.host.next_frame(0.5)
            if f and f.get("t") == "request":
                req = f
                break
        self.host.send({"t": "decline", "id": req["id"]})
        self.assertEqual(g.wait_joined(5)["t"], "denied")
        self.host.send({"t": "lock", "on": True})
        time.sleep(0.2)
        g2 = ytm_relay.GuestLink(self.base, self.code)
        g2.hello("cy")
        self.assertEqual(g2.wait_joined(5)["t"], "locked")

    def test_votes_skip(self):
        g, _ = join(self.base, self.code, host=self.host)
        self.addCleanup(g.close)
        g.ws.send_json({"t": "vote"})
        for _ in range(20):
            f = self.host.next_frame(0.5)
            if f and f.get("t") == "skip":
                return
        self.fail("no skip")

    def test_reconnect_by_token_skips_approval(self):
        g, j = join(self.base, self.code, host=self.host)
        g.close()
        time.sleep(0.3)
        g2, j2 = join(self.base, self.code, host=None, token=j["token"])
        self.addCleanup(g2.close)
        self.assertEqual(j2["t"], "joined")
        self.assertEqual(j2["id"], j["id"])


class Caps(unittest.TestCase):
    def test_guest_cap(self):
        r, base, code = make(settings={"approval": False, "max": 2})
        self.addCleanup(r.stop)
        host = ytm_relay.HostLink(base, code, SECRET)
        self.addCleanup(host.close)
        gs = []
        for n in ("a", "b"):
            g, j = join(base, code, name=n, host=None)
            gs.append(g)
            self.assertEqual(j["t"], "joined")
        g3, j3 = join(base, code, name="c", host=None)
        self.assertEqual(j3["t"], "full")
        for g in gs:
            g.close()

    def test_connection_cap(self):
        r, base, code = make(max_conns=3)
        self.addCleanup(r.stop)
        socks = [ytm_relay.GuestLink(base, code) for _ in range(3)]
        over = ytm_relay.GuestLink(base, code)
        f = over.next_frame(2)
        self.assertEqual((f or {}).get("t"), "full")
        for s in socks:
            s.close()

    def test_add_rate_limit(self):
        r, base, code = make(settings={"approval": False})
        self.addCleanup(r.stop)
        host = ytm_relay.HostLink(base, code, SECRET)
        self.addCleanup(host.close)
        g, _ = join(base, code, host=None)
        self.addCleanup(g.close)
        for _ in range(12):
            g.add(VID)
        errs = 0
        for _ in range(30):
            f = g.next_frame(0.3)
            if f and f.get("t") == "error" and "adds" in f.get("msg", ""):
                errs += 1
        self.assertGreaterEqual(errs, 2)

    def test_join_rate_limit_per_ip(self):
        r, base, code = make(settings={"approval": False, "max": 25})
        self.addCleanup(r.stop)
        seen = []
        gs = []
        for i in range(12):
            g = ytm_relay.GuestLink(base, code)
            g.hello(f"u{i}")
            gs.append(g)
            seen.append(g.wait_joined(3)["t"])
        self.assertIn("error", seen)
        self.assertEqual(seen[:10], ["joined"] * 10)
        for g in gs:
            g.close()

    def test_guest_socket_rate_limit(self):
        r, base, code = make()
        self.addCleanup(r.stop)
        ok = 0
        keep = []
        for _ in range(25):
            try:
                keep.append(ytm_relay.GuestLink(base, code))
                ok += 1
            except ytm_relay.RelayError:
                break
        self.assertEqual(ok, 20)
        for k in keep:
            k.close()

    def test_oversize_guest_frame_closes_the_socket(self):
        r, base, code = make(settings={"approval": False})
        self.addCleanup(r.stop)
        g, _ = join(base, code, host=None)
        g.ws.send_text(json.dumps({"t": "search", "q": "x" * 9000, "rid": "a"}))
        with self.assertRaises(ytm_relay.RelayClosed) as cm:
            for _ in range(10):
                g.next_frame(0.5)
        self.assertEqual(cm.exception.code, 1009)

    def test_names_are_cleaned_and_unique(self):
        r, base, code = make(settings={"approval": False})
        self.addCleanup(r.stop)
        a, ja = join(base, code, name="ann‮\x00x", host=None)
        b, jb = join(base, code, name="annx", host=None)
        self.assertEqual(ja["name"], "annx")
        self.assertEqual(jb["name"], "annx 2")
        a.close()
        b.close()


class Http(unittest.TestCase):
    def setUp(self):
        self.r, self.base, self.code = make()
        self.addCleanup(self.r.stop)

    def test_room_code_is_long_random_and_in_the_path(self):
        self.assertRegex(self.code, r"^[23456789abcdefghjkmnpqrstuvwxyz]{12}$")
        self.assertNotEqual(ytm_tunnel.new_code(), ytm_tunnel.new_code())
        s, h, body = http_req(self.r.port, "GET", f"/r/{self.code}", headers={"Host": "x.trycloudflare.com"})
        self.assertEqual(s, 200)
        self.assertIn(b"<title>ytm jam</title>", body)
        self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])
        self.assertIn("wss://x.trycloudflare.com", h["Content-Security-Policy"])
        s, _, _ = http_req(self.r.port, "GET", "/r/aaaaaaaaaaaa", headers={"Host": "h"})
        self.assertEqual(s, 404)

    def test_nothing_else_is_served(self):
        for path in ("/", "/ytm.py", "/etc/passwd", "/../ytm_tunnel.py", "/api/rooms", "/r/", "/api/rooms/x/state", "/%2e%2e/x"):
            s, _, body = http_req(self.r.port, "GET", path, headers={"Host": "h"})
            self.assertIn(s, (404, 429, 400), path)
            self.assertNotIn(b"import ", body)

    def test_rooms_cannot_be_created_over_http(self):
        s, _, _ = http_req(self.r.port, "POST", "/api/rooms", body=b"{}", headers={"Host": "h", "Content-Type": "application/json"})
        self.assertEqual(s, 405)
        self.assertEqual(self.r.members, {})

    def test_body_size_limit_and_methods(self):
        s, _, _ = http_req(self.r.port, "POST", f"/r/{self.code}", headers={"Host": "h", "Content-Length": "999999"})
        self.assertEqual(s, 413)
        s, _, _ = http_req(self.r.port, "PUT", f"/r/{self.code}", body=b"x", headers={"Host": "h"})
        self.assertEqual(s, 405)

    def test_probing_for_rooms_is_rate_limited(self):
        codes = [http_req(self.r.port, "GET", f"/r/{ytm_tunnel.new_code()}", headers={"Host": "h"})[0] for _ in range(35)]
        self.assertEqual(codes[0], 404)
        self.assertEqual(codes[-1], 429)

    def test_bad_host_and_foreign_origin_refused(self):
        s, _, _ = http_req(self.r.port, "GET", f"/r/{self.code}", headers={"Host": "a b<script>"})
        self.assertEqual(s, 400)
        import base64
        import os
        hdr = {"Host": "x.trycloudflare.com", "Upgrade": "websocket", "Connection": "Upgrade", "Origin": "https://evil.example",
               "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode()}
        s, _, _ = http_req(self.r.port, "GET", f"/api/rooms/{self.code}/ws?role=guest", headers=hdr)
        self.assertEqual(s, 403)

    def test_binds_loopback_only(self):
        self.assertEqual(self.r.httpd.server_address[0], "127.0.0.1")
        with self.assertRaises(ValueError):
            ytm_tunnel.LocalRelay(ytm_tunnel.new_code(), SECRET, host="0.0.0.0")

    def test_a_guest_at_a_wrong_room_is_told_it_ended(self):
        g = ytm_relay.GuestLink(self.base, "b" * 12)
        self.assertEqual((g.next_frame(2) or {}).get("t"), "ended")


class Shutdown(unittest.TestCase):
    def test_host_end_closes_everyone_and_stops_answering(self):
        r, base, code = make(settings={"approval": False})
        host = ytm_relay.HostLink(base, code, SECRET)
        g, _ = join(base, code, host=None)
        host.send({"t": "end"})
        got = None
        for _ in range(10):
            try:
                f = g.next_frame(0.5)
            except ytm_relay.RelayClosed:
                break
            if f and f.get("t") == "ended":
                got = f
        self.assertIsNotNone(got)
        self.assertTrue(r.ended.is_set())
        s, _, _ = http_req(r.port, "GET", f"/r/{code}", headers={"Host": "h"})
        self.assertEqual(s, 404)
        r.stop()
        with self.assertRaises(OSError):
            http_req(r.port, "GET", "/", headers={"Host": "h"})

    def test_idle_room_ends(self):
        r, base, code = make(idle_s=60)
        self.addCleanup(r.stop)
        r.tick(time.time() + 61)
        self.assertTrue(r.ended.is_set())

    def test_host_gone_ends_after_grace(self):
        r, base, code = make(host_grace_s=10)
        self.addCleanup(r.stop)
        host = ytm_relay.HostLink(base, code, SECRET)
        time.sleep(0.2)
        r.tick()
        self.assertFalse(r.ended.is_set())
        host.close()
        time.sleep(0.4)
        r.tick(time.time() + 5)
        self.assertFalse(r.ended.is_set())
        r.tick(time.time() + 11)
        self.assertTrue(r.ended.is_set())

    def test_host_never_arriving_ends_too(self):
        r, base, code = make(host_grace_s=10)
        self.addCleanup(r.stop)
        r.tick(time.time() + 11)
        self.assertTrue(r.ended.is_set())


class Tunnel(unittest.TestCase):
    def test_parse_url(self):
        line = "2026-11-19T10:00:00Z INF |  https://quiet-river-fish-ab.trycloudflare.com                  |"
        self.assertEqual(ytm_tunnel.parse_tunnel_url(line), "https://quiet-river-fish-ab.trycloudflare.com")
        self.assertIsNone(ytm_tunnel.parse_tunnel_url("INF Requesting new quick Tunnel on trycloudflare.com..."))

    def test_missing_cloudflared_is_reported_not_downloaded(self):
        import tempfile
        import os
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = ""
        try:
            with tempfile.TemporaryDirectory() as d:
                self.assertIsNone(ytm_tunnel.find_cloudflared(Path(d)))
                (Path(d) / "cloudflared").write_text("x")
                self.assertTrue(ytm_tunnel.find_cloudflared(Path(d)).endswith("cloudflared"))
        finally:
            os.environ["PATH"] = old
        self.assertIn("winget install Cloudflare.cloudflared", ytm_tunnel.install_hint())


if __name__ == "__main__":
    unittest.main()
