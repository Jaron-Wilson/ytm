"""Rate limits are per visitor behind a proxy header, a 429 carries Retry-After and the guest bridge honours it, and a stale guest state does not block a join."""
import socket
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
from test_localrelay import SECRET, http_req, make  # noqa: E402


def ws_get(port, code, ip_header=None):
    """A bare websocket handshake as a guest; returns the status line and headers."""
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    h = [f"GET /api/rooms/{code}/ws?role=guest HTTP/1.1", f"Host: 127.0.0.1:{port}", "Upgrade: websocket", "Connection: Upgrade",
         "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==", "Sec-WebSocket-Version: 13"]
    h += ip_header or []
    s.sendall(("\r\n".join(h) + "\r\n\r\n").encode())
    data = s.recv(2048).decode("latin-1")
    s.close()
    return data


class PerVisitorBuckets(unittest.TestCase):
    def setUp(self):
        self.r, self.base, self.code = make()
        self.addCleanup(self.r.stop)

    def test_one_busy_visitor_does_not_lock_out_another(self):
        a = ["Cf-Connecting-Ip: 203.0.113.7"]
        statuses = [ws_get(self.r.port, self.code, a).split(" ", 2)[1] for _ in range(40)]
        self.assertIn("429", statuses)
        self.assertNotIn("429", statuses[:15])
        self.assertIn("101", statuses[:3])
        other = ws_get(self.r.port, self.code, ["Cf-Connecting-Ip: 198.51.100.9"])
        self.assertIn(" 101 ", other.split("\r\n")[0])

    def test_429_has_retry_after(self):
        a = ["X-Forwarded-For: 203.0.113.50, 10.0.0.1"]           # the fallback header works too
        out = ""
        for _ in range(40):
            out = ws_get(self.r.port, self.code, a)
            if " 429 " in out.split("\r\n")[0]:
                break
        self.assertIn(" 429 ", out.split("\r\n")[0])
        self.assertIn("retry-after: 60", out.lower())

    def test_header_is_only_trusted_from_loopback(self):
        h = ytm_tunnel._Handler.__new__(ytm_tunnel._Handler)
        h.client_address = ("192.0.2.1", 1)
        h.headers = {"Cf-Connecting-Ip": "203.0.113.7"}
        h.headers = type("H", (), {"get": lambda self, k, d=None: {"Cf-Connecting-Ip": "203.0.113.7"}.get(k, d)})()
        self.assertEqual(h.client_ip(), "192.0.2.1")
        h.client_address = ("127.0.0.1", 1)
        self.assertEqual(h.client_ip(), "203.0.113.7")


class ClientBackoff(unittest.TestCase):
    def test_relay_busy_carries_retry_after(self):
        r, base, code = make()
        self.addCleanup(r.stop)
        for _ in range(40):
            try:
                ytm_relay.GuestLink(base, code).close()
            except ytm_relay.RelayBusy as exc:
                self.assertGreaterEqual(exc.retry_after, 60)
                return
        self.fail("never rate limited")


class StaleGuest(unittest.TestCase):
    def test_stale_state_is_cleared_on_join(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            saved = {k: getattr(ytm, k) for k in ("SYNC_FILE", "RUN", "RELAY_GUEST_STATUS", "relay_host_cfg", "daemon_alive", "ensure_daemon")}
            self.addCleanup(lambda: [setattr(ytm, k, v) for k, v in saved.items()])
            ytm.SYNC_FILE, ytm.RUN = d / "sync.json", d
            ytm.RELAY_GUEST_STATUS = d / "g.json"
            ytm.relay_host_cfg = lambda: None
            ytm.daemon_alive = lambda: False
            ytm.ensure_daemon = lambda: (_ for _ in ()).throw(ytm.YtmError("stop here"))
            ytm.relay_guest_set({"url": "https://x.trycloudflare.com", "code": "oldroom123456", "name": "srv"})
            with self.assertRaises(ytm.YtmError) as cm:
                ytm.cmd_jam_join_link("https://y.trycloudflare.com/r/newroom123456")
            self.assertNotIn("already in a public jam", str(cm.exception))
            self.assertEqual((ytm.relay_guest_cfg() or {}).get("code"), None)

    def test_live_state_still_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            saved = {k: getattr(ytm, k) for k in ("SYNC_FILE", "RUN", "RELAY_GUEST_STATUS", "relay_host_cfg", "daemon_alive")}
            self.addCleanup(lambda: [setattr(ytm, k, v) for k, v in saved.items()])
            ytm.SYNC_FILE, ytm.RUN = d / "sync.json", d
            ytm.RELAY_GUEST_STATUS = d / "g.json"
            ytm.relay_host_cfg = lambda: None
            ytm.daemon_alive = lambda: True
            ytm.relay_guest_set({"url": "https://x.trycloudflare.com", "code": "oldroom123456", "name": "srv"})
            ytm.save_json(ytm.RELAY_GUEST_STATUS, {"state": "joined", "updated": time.time()})
            with self.assertRaises(ytm.YtmError) as cm:
                ytm.cmd_jam_join_link("https://y.trycloudflare.com/r/newroom123456")
            self.assertIn("already in a public jam", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
