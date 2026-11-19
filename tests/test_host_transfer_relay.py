"""Host transfer at the relay: two rooms (old and new, separate relays), one ytm guest and one browser guest. The old host offers the
jam to the ytm guest only, the room tells every member where it moved with a one-time ticket, and the tickets let them into the new
room without a request (once, and only for a limited time)."""
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm_relay  # noqa: E402
import ytm_tunnel  # noqa: E402

SECRET = "s3cret-" + "x" * 30


def frames(link, kind, secs=5.0):
    end = time.time() + secs
    while time.time() < end:
        f = link.next_frame(0.2)
        if f and f.get("t") == kind:
            return f
    return None


class Transfer(unittest.TestCase):
    def setUp(self):
        self.old = ytm_tunnel.LocalRelay(ytm_tunnel.new_code(), SECRET, {"approval": False})
        self.old.start()
        self.base_old = f"http://127.0.0.1:{self.old.port}"
        self.host = ytm_relay.HostLink(self.base_old, self.old.code, SECRET)
        self.ytm_guest = ytm_relay.GuestLink(self.base_old, self.old.code)
        self.ytm_guest.hello("pc", client="ytm")
        self.web = ytm_relay.GuestLink(self.base_old, self.old.code)
        self.web.hello("Browser")
        self.assertEqual(self.ytm_guest.wait_joined(5)["t"], "joined")
        self.assertEqual(self.web.wait_joined(5)["t"], "joined")
        self.news = []

        def done():
            for x in (self.host, self.ytm_guest, self.web):
                x.close()
            self.old.stop()
            for n in self.news:
                n.stop()
        self.addCleanup(done)

    def members(self):
        end = time.time() + 5
        while time.time() < end:
            f = self.host.next_frame(0.2)
            if f and f.get("t") == "roster" and len(f.get("members") or []) == 2:
                return {m["name"]: m for m in f["members"]}
        return {}

    def test_only_ytm_guests_can_be_offered_the_jam(self):
        m = self.members()
        self.assertTrue(m["pc"]["ytm"] and not m["Browser"]["ytm"])
        self.host.send({"t": "relay", "to": m["Browser"]["id"], "msg": {"t": "offer", "from": "laptop"}})
        self.assertIsNotNone(frames(self.host, "relay_failed"))
        self.host.send({"t": "relay", "to": m["pc"]["id"], "msg": {"t": "offer", "from": "laptop"}})
        got = frames(self.ytm_guest, "from_host")
        self.assertEqual(got["msg"], {"t": "offer", "from": "laptop"})
        self.host.send({"t": "relay", "to": m["pc"]["id"], "msg": {"t": "evil"}})        # only offer and cancel pass
        self.assertIsNotNone(frames(self.host, "relay_failed"))

    def test_heir_answers_and_everyone_is_moved_with_a_ticket(self):
        m = self.members()
        self.ytm_guest.ws.send_json({"t": "to_host", "msg": {"t": "accept"}})
        fg = frames(self.host, "from_guest")
        self.assertEqual((fg["id"], fg["msg"]["t"]), (m["pc"]["id"], "accept"))
        self.web.ws.send_json({"t": "to_host", "msg": {"t": "accept"}})                   # a browser guest cannot answer
        self.assertIsNone(frames(self.host, "from_guest", 1.0))
        tickets = {m["pc"]["id"]: "T" * 16, m["Browser"]["id"]: "B" * 16}
        new = ytm_tunnel.LocalRelay(ytm_tunnel.new_code(), "another-" + "y" * 30, {"approval": True},
                                    preapproved={"T" * 16: "pc", "B" * 16: "Browser"})
        new.start()
        self.news.append(new)
        url = f"http://127.0.0.1:{new.port}/r/{new.code}"
        from unittest import mock
        grace = mock.patch.object(ytm_tunnel, "MOVED_GRACE_S", 2.0)       # the old room stays up a minute after a move; shortened here
        grace.start()
        self.addCleanup(grace.stop)
        self.host.send({"t": "move", "url": url, "tokens": tickets})
        mv_pc, mv_web = frames(self.ytm_guest, "moved"), frames(self.web, "moved")
        self.assertEqual((mv_pc["url"], mv_pc["xt"]), (url, "T" * 16))
        self.assertEqual((mv_web["url"], mv_web["xt"]), (url, "B" * 16))
        # the new room has approval on, yet the ticket lets them in at once, once
        for name, tok in (("pc", "T" * 16), ("Browser", "B" * 16)):
            g = ytm_relay.GuestLink(f"http://127.0.0.1:{new.port}", new.code)
            g.hello(name, xt=tok)
            self.assertEqual(g.wait_joined(5)["t"], "joined", name)
            g.close()
            again = ytm_relay.GuestLink(f"http://127.0.0.1:{new.port}", new.code)
            again.hello(name, xt=tok)                      # used: now it has to ask like anybody
            self.assertEqual(again.wait_joined(1.5)["t"], "timeout")
            again.close()
        # the old room ends after its grace period
        end = time.time() + 6
        while time.time() < end and not self.old.ended.is_set():
            time.sleep(0.2)
        self.assertTrue(self.old.ended.is_set())

    def test_tickets_expire(self):
        new = ytm_tunnel.LocalRelay(ytm_tunnel.new_code(), "another-" + "y" * 30, {"approval": True}, preapproved={"E" * 16: "pc"})
        new.start()
        self.news.append(new)
        new.xfer = {k: (v[0], time.time() - 1) for k, v in new.xfer.items()}
        g = ytm_relay.GuestLink(f"http://127.0.0.1:{new.port}", new.code)
        g.hello("pc", xt="E" * 16)
        self.assertEqual(g.wait_joined(1.5)["t"], "timeout")
        g.close()


if __name__ == "__main__":
    unittest.main()
