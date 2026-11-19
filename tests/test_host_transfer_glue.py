"""The ytm side of a host transfer: the old host's offer (ytm members only, 60 s, cancellable), what it does when the new host is ready,
and what the accepting member does (its own room, the old tickets, the settings)."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm  # noqa: E402


class FakeLink:
    def __init__(self):
        self.sent = []
        self.ws = self

    def send(self, o):
        self.sent.append(o)

    send_json = send


class Glue(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(ytm, "RELAY_STATUS", self.tmp / "s.json"), mock.patch.object(ytm, "RELAY_XFER", self.tmp / "x.json"),
                        mock.patch.object(ytm, "RELAY_CMD", self.tmp / "c.json"), mock.patch.object(ytm, "sync_cfg", lambda: {"device": "laptop"})]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        ytm.XFER.update(to="", name="", tokens={}, until=0.0, state="")
        ytm.save_json(ytm.RELAY_STATUS, {"members": [{"id": "a1", "name": "pc", "ytm": True}, {"id": "b2", "name": "Browser", "ytm": False}],
                                         "settings": {"add": True, "review": True, "vote": 60}})

    def test_only_ytm_members_are_offered_the_jam(self):
        link = FakeLink()
        ytm.relay_xfer_offer(link, "Browser")
        self.assertEqual(link.sent, [])
        self.assertEqual(ytm.load_json(ytm.RELAY_XFER)["state"], "failed")
        ytm.relay_xfer_offer(link, "pc")
        msg = link.sent[0]
        self.assertEqual((msg["t"], msg["to"], msg["msg"]["t"]), ("relay", "a1", "offer"))
        self.assertEqual(msg["msg"]["settings"]["vote"], 60)
        self.assertEqual(set(msg["msg"]["tokens"]), {"a1", "b2", "__host__"})
        self.assertNotIn("tokens", json.dumps(ytm.load_json(ytm.RELAY_XFER)))       # tickets never reach a status file or a screen

    def test_ready_sends_the_move_with_the_tickets_and_declines_stop_it(self):
        link = FakeLink()
        ytm.relay_xfer_offer(link, "pc")
        tokens = dict(ytm.XFER["tokens"])
        link.sent.clear()
        ytm.relay_xfer_from_guest(link, {"id": "zzz", "msg": {"t": "accept"}})          # not the one we asked
        self.assertEqual(ytm.XFER["state"], "offered")
        ytm.relay_xfer_from_guest(link, {"id": "a1", "msg": {"t": "accept"}})
        self.assertEqual(ytm.XFER["state"], "accepted")
        with mock.patch.object(ytm.threading, "Thread") as th:
            ytm.relay_xfer_from_guest(link, {"id": "a1", "msg": {"t": "ready", "url": "https://new-one.trycloudflare.com/r/abcdefghijkl"}})
        self.assertEqual(ytm.XFER["state"], "confirming")          # the move waits until the new link answers from outside
        self.assertTrue(th.called)
        ytm.RELAY_OUT.clear()
        with mock.patch.object(ytm, "relay_link_answers", return_value=True), mock.patch.object(ytm, "relay_xfer_finish"):
            ytm.relay_xfer_move("https://new-one.trycloudflare.com", "abcdefghijkl", "x")
        self.assertEqual(ytm.RELAY_OUT[0]["t"], "move")
        self.assertEqual(ytm.RELAY_OUT[0]["tokens"], tokens)
        ytm.XFER.update(state="")
        ytm.relay_xfer_offer(link, "pc")
        ytm.relay_xfer_from_guest(link, {"id": "a1", "msg": {"t": "decline"}})
        self.assertEqual(ytm.XFER["state"], "declined")

    def test_offer_lapses_after_sixty_seconds_and_can_be_cancelled(self):
        link = FakeLink()
        ytm.relay_xfer_offer(link, "pc")
        link.sent.clear()
        ytm.XFER["until"] = time.time() - 1
        ytm.relay_xfer_tick(link)
        self.assertEqual((ytm.XFER["state"], link.sent[0]["msg"]["t"]), ("expired", "cancel"))
        ytm.XFER.update(state="")
        ytm.relay_xfer_offer(link, "pc")
        ytm.save_json(ytm.RELAY_CMD, {"op": "cancel_offer"})
        ytm.relay_apply_cmd(link)
        self.assertEqual(ytm.XFER["state"], "cancelled")

    def test_accepting_member_starts_its_own_room_with_the_old_tickets(self):
        link = FakeLink()
        offer = {"t": "offer", "from": "laptop", "tokens": {"a1": "T1", "__host__": "H1"}, "settings": {"vote": 60, "review": True, "bogus": 1}}
        started = {}

        def fake_start(vote, settings, tickets):
            started.update(vote=vote, settings=settings, tickets=tickets)
        with mock.patch.object(ytm, "tunnel_start", fake_start), mock.patch.object(ytm, "relay_host_cfg", lambda: {"code": "newcode12345"}), \
                mock.patch.object(ytm, "relay_join_link", lambda c: f"https://x.trycloudflare.com/r/{c}"), mock.patch.object(ytm, "relay_guest_set") as gs, \
                mock.patch.object(ytm, "ensure_daemon"), mock.patch.object(ytm.time, "sleep", lambda s: None):
            ytm.relay_become_host(link, offer)
        self.assertEqual(started["settings"], {"vote": 60, "review": True})          # unknown keys never pass
        self.assertEqual(set(started["tickets"]), {"T1", "H1"})
        self.assertEqual(link.sent[0]["msg"], {"t": "ready", "url": "https://x.trycloudflare.com/r/newcode12345"})
        gs.assert_called_with(None)                                                  # it leaves the old room as a guest


if __name__ == "__main__":
    unittest.main()
