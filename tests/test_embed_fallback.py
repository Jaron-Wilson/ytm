"""Browser guests get an embeddable twin when the real upload cannot be embedded: duration window, preference order, embeddable only, cache."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm  # noqa: E402
import ytm_tunnel  # noqa: E402

REAL = "rrrrrrrrrrr"


def c(i, title, dur, channel="Some Channel"):
    return {"id": i * 11, "title": title, "duration": dur, "channel": channel}


class Pick(unittest.TestCase):
    def ok_all(self, _):
        return True

    def test_preference_official_then_lyric_then_audio(self):
        cands = [c("c", "Song (Audio)", 200), c("b", "Song (Lyric Video)", 200), c("a", "Song (Official Music Video)", 200)]
        self.assertEqual(ytm.pick_alternative(cands, REAL, "Song", 200, self.ok_all), ("a" * 11, "official video"))
        self.assertEqual(ytm.pick_alternative(cands[:2], REAL, "Song", 200, self.ok_all), ("b" * 11, "lyric video"))
        self.assertEqual(ytm.pick_alternative(cands[:1], REAL, "Song", 200, self.ok_all), ("c" * 11, "audio upload"))

    def test_topic_channel_counts_as_audio(self):
        self.assertEqual(ytm.pick_alternative([c("t", "Song", 200, "Artist - Topic")], REAL, "Song", 200, self.ok_all)[1], "audio upload")

    def test_duration_window(self):
        self.assertIsNone(ytm.pick_alternative([c("a", "Song (Official Video)", 204)], REAL, "Song", 200, self.ok_all))
        self.assertTrue(ytm.pick_alternative([c("a", "Song (Official Video)", 203)], REAL, "Song", 200, self.ok_all))
        self.assertIsNone(ytm.pick_alternative([c("a", "Song (Official Video)", 409)], REAL, "Song", 400, self.ok_all))
        self.assertTrue(ytm.pick_alternative([c("a", "Song (Official Video)", 407)], REAL, "Song", 400, self.ok_all))     # long: 8 s
        self.assertIsNone(ytm.pick_alternative([c("a", "Song (Official Video)", 200)], REAL, "Song", 0, self.ok_all))        # unknown length: no guess

    def test_only_embeddable_and_closest_wins(self):
        cands = [c("a", "Song (Official Video)", 200), c("b", "Song (Official Video)", 201), c("d", "Song (Lyric Video)", 200)]
        ok = lambda i: i != "a" * 11 and i != "b" * 11          # noqa: E731 - both official ones are blocked too
        self.assertEqual(ytm.pick_alternative(cands, REAL, "Song", 200, ok), ("d" * 11, "lyric video"))
        self.assertEqual(ytm.pick_alternative(cands, REAL, "Song", 200, lambda i: i != "a" * 11)[0], "b" * 11)
        self.assertIsNone(ytm.pick_alternative(cands, REAL, "Song", 200, lambda i: None))      # could not check: not used
        self.assertEqual(ytm.pick_alternative(cands, REAL, "Song", 200, lambda i: None, allow_unknown=True)[0], "a" * 11)   # after a guest's error

    def test_wrong_kinds_and_the_original_are_ignored(self):
        cands = [c("a", "Song (Live at Wembley)", 200), c("b", "Song cover", 200), c("e", "Song remix", 200), {"id": REAL, "title": "Song (Official Video)", "duration": 200}]
        self.assertIsNone(ytm.pick_alternative(cands, REAL, "Song", 200, self.ok_all))
        self.assertTrue(ytm.pick_alternative([c("a", "Song (Live at Wembley)", 200, "x - Topic")], REAL, "Song (Live at Wembley)", 200, self.ok_all))


class Resolve(unittest.TestCase):
    def setUp(self):
        ytm.EMBED_OK.clear()
        self.logs = []
        p = mock.patch.object(ytm, "dlog", lambda m: self.logs.append(m))
        p.start()
        self.addCleanup(p.stop)

    def test_embeddable_original_needs_no_twin(self):
        search = mock.Mock()
        self.assertEqual(ytm.embed_resolve(REAL, "Song", "A", 200, search=search, ok=lambda i: True), "")
        search.assert_not_called()

    def test_unknown_check_is_left_alone(self):
        self.assertEqual(ytm.embed_resolve(REAL, "Song", "A", 200, search=mock.Mock(), ok=lambda i: None), "")

    def test_substitution_is_logged_and_second_query_is_tried(self):
        calls = []

        def search(q):
            calls.append(q)
            return [c("a", "Song (Official Music Video)", 200)] if "official video" in q else []
        out = ytm.embed_resolve(REAL, "Song", "Artist", 200, search=search, ok=lambda i: i != REAL)
        self.assertEqual(out, "a" * 11)
        self.assertEqual(calls, ["Song Artist", "Song Artist official video"])
        self.assertTrue(any("browser guests get" in m for m in self.logs))

    def test_no_twin_is_logged_and_empty(self):
        out = ytm.embed_resolve(REAL, "Song", "Artist", 200, search=lambda q: [], ok=lambda i: i != REAL)
        self.assertEqual(out, "")
        self.assertTrue(any("no embeddable twin" in m for m in self.logs))

    def test_length_is_asked_when_unknown(self):
        out = ytm.embed_resolve(REAL, "Song", "A", 0, search=lambda q: [c("a", "Song (Official Video)", 200)], ok=lambda i: i != REAL, length=lambda v: 201)
        self.assertEqual(out, "a" * 11)


class Cache(unittest.TestCase):
    def run_ytdlp(self, out):
        return mock.Mock(stdout=out, returncode=0)

    def test_hint_is_asked_once_per_id(self):
        ytm.EMBED_OK.clear()
        with mock.patch("subprocess.run", return_value=self.run_ytdlp("True\n")) as run:
            self.assertTrue(ytm.embeddable("zzzzzzzzzzz"))
            self.assertTrue(ytm.embeddable("zzzzzzzzzzz"))
        self.assertEqual(run.call_count, 1)

    def test_false_and_unknown(self):
        ytm.EMBED_OK.clear()
        with mock.patch("subprocess.run", return_value=self.run_ytdlp("False\n")):
            self.assertIs(ytm.embeddable("xxxxxxxxxxx"), False)
        with mock.patch("subprocess.run", return_value=self.run_ytdlp("NA\n")):
            self.assertIsNone(ytm.embeddable("yyyyyyyyyyy"))
        self.assertNotIn("yyyyyyyyyyy", ytm.EMBED_OK)

    def test_want_queues_current_and_next_two_once(self):
        ytm.EMBED_ALT.clear(); ytm.EMBED_PENDING.clear(); ytm.EMBED_QUEUE.clear()
        q = [{"id": ch * 11, "title": ch, "artist": "x"} for ch in "abcde"]
        loc = {"queue": q, "index": 1, "vid": "b" * 11, "dur": 123.0}
        ytm.embed_want(loc)
        ytm.embed_want(loc)
        self.assertEqual([x[0] for x in ytm.EMBED_QUEUE], ["b" * 11, "c" * 11, "d" * 11])
        self.assertEqual(ytm.EMBED_QUEUE[0][3], 123.0)
        ytm.EMBED_QUEUE.clear(); ytm.EMBED_PENDING.clear()


class GuestReportsFailure(unittest.TestCase):
    """The page's own player raised 101/150: the guest frame reaches the host only, the host finds a twin and republishes it."""

    def setUp(self):
        for d in (ytm.EMBED_ALT, ytm.EMBED_OK, ytm.EMBED_TRIES):
            d.clear()
        ytm.EMBED_PENDING.clear()
        ytm.EMBED_QUEUE.clear()
        ytm.EMBED_CTX.update(queue=[{"id": "r" * 11, "title": "Song", "artist": "Artist"}], vid="r" * 11, dur=200.0)
        self.tmp = __import__("tempfile").mkdtemp()
        self.saved = ytm.RUN
        ytm.RUN = Path(self.tmp)
        self.addCleanup(lambda: setattr(ytm, "RUN", self.saved))
        p = mock.patch.object(ytm, "dlog")
        p.start()
        self.addCleanup(p.stop)

    def drain(self, search):
        out = []
        while ytm.EMBED_QUEUE:
            vid, title, artist, dur, force = ytm.EMBED_QUEUE.pop(0)
            alt = ytm.embed_resolve(vid, title, artist, dur, force=force, search=search, ok=lambda i: ytm.EMBED_OK.get(i, i != vid))
            ytm.EMBED_ALT[vid] = alt or ("none" if force else "")
            if force:
                ytm.embed_cache_save()
            ytm.EMBED_PENDING.discard(vid)
            out.append((vid, ytm.EMBED_ALT[vid]))
        return out

    def test_failure_finds_twin_without_the_precheck(self):
        ytm.embed_failed("r" * 11)
        got = self.drain(lambda q: [c("a", "Song (Official Music Video)", 201)])
        self.assertEqual(got, [("r" * 11, "a" * 11)])

    def test_no_twin_publishes_none_and_asks_no_more(self):
        ytm.embed_failed("r" * 11)
        self.assertEqual(self.drain(lambda q: []), [("r" * 11, "none")])
        ytm.embed_want({"queue": ytm.EMBED_CTX["queue"], "index": 0, "vid": "r" * 11, "dur": 200})
        self.assertEqual(list(ytm.EMBED_QUEUE), [])          # "none" is an answer: not looked up again

    def test_answer_is_kept_across_jams(self):
        ytm.embed_failed("r" * 11)
        self.drain(lambda q: [c("a", "Song (Official Music Video)", 200)])
        ytm.EMBED_ALT.clear()
        ytm.embed_cache_load()
        self.assertEqual(ytm.EMBED_ALT, {"r" * 11: "a" * 11})

    def test_a_twin_that_fails_too_gets_another_twin(self):
        ytm.embed_failed("r" * 11)
        self.drain(lambda q: [c("a", "Song (Official Music Video)", 200), c("b", "Song (Lyric Video)", 200)])
        self.assertEqual(ytm.EMBED_ALT["r" * 11], "a" * 11)
        ytm.embed_failed("a" * 11)
        got = self.drain(lambda q: [c("a", "Song (Official Music Video)", 200), c("b", "Song (Lyric Video)", 200)])
        self.assertEqual(got, [("r" * 11, "b" * 11)])     # ytm marked the twin bad; the original is not asked again as a candidate

    def test_bad_id_and_repeats_are_ignored(self):
        ytm.embed_failed("<script>")
        self.assertEqual(list(ytm.EMBED_QUEUE), [])
        for _ in range(6):
            ytm.embed_failed("r" * 11)
            ytm.EMBED_QUEUE.clear(); ytm.EMBED_PENDING.clear()
        self.assertEqual(ytm.EMBED_TRIES["r" * 11], 3)

    def test_bridge_routes_the_frame(self):
        with mock.patch.object(ytm, "embed_failed") as ef:
            ytm.relay_handle(mock.Mock(), {"t": "embed_failed", "vid": "r" * 11, "from": "g1"})
        ef.assert_called_once_with("r" * 11)


class RelayForwardsToHostOnly(unittest.TestCase):
    def test_guest_frame_reaches_host_and_is_rate_limited(self):
        sys.path.insert(0, str(ROOT / "tests"))
        import time
        import ytm_relay
        from test_localrelay import SECRET, make
        r, base, code = make(settings={"approval": False})
        self.addCleanup(r.stop)
        host = ytm_relay.HostLink(base, code, SECRET)
        g, o = ytm_relay.GuestLink(base, code), ytm_relay.GuestLink(base, code)
        self.addCleanup(host.close); self.addCleanup(g.close); self.addCleanup(o.close)
        g.hello("Ann"); o.hello("Bob")
        g.wait_joined(5); o.wait_joined(5)
        g.ws.send_json({"t": "embed_failed", "vid": "r" * 11})
        g.ws.send_json({"t": "embed_failed", "vid": "r" * 11})        # the same guest and song again: dropped
        g.ws.send_json({"t": "embed_failed", "vid": "bad id"})
        got, end = [], time.time() + 3
        while time.time() < end:
            f = host.next_frame(0.2)
            if f and f.get("t") == "embed_failed":
                got.append(f["vid"])
        self.assertEqual(got, ["r" * 11])
        seen = [f for f in (o.next_frame(0.2) for _ in range(10)) if f and f.get("t") == "embed_failed"]
        self.assertEqual(seen, [])


class FrameField(unittest.TestCase):
    def test_embed_field_is_validated(self):
        self.assertEqual(ytm_tunnel.sanitize_play({"vid": "abcdefghijk", "embed": "ZYXWVUTSRQP"}, 1000, 1)["embed"], "ZYXWVUTSRQP")
        self.assertEqual(ytm_tunnel.sanitize_play({"vid": "abcdefghijk", "embed": "<script>"}, 1000, 1)["embed"], "")
        self.assertEqual(ytm_tunnel.sanitize_play({"vid": "abcdefghijk"}, 1000, 1)["embed"], "")
        self.assertEqual(ytm_tunnel.sanitize_play({"vid": "abcdefghijk", "embed": "none"}, 1000, 1)["embed"], "none")


if __name__ == "__main__":
    unittest.main()


class RefererForTheEmbed(unittest.TestCase):
    """YouTube refuses embeds that arrive without a referrer (Safari is the strictest): the page sends its origin."""

    def test_page_policy_and_player_vars(self):
        import http.client
        sys.path.insert(0, str(ROOT / "tests"))
        from test_localrelay import make
        r, _base, code = make()
        self.addCleanup(r.stop)
        c = http.client.HTTPConnection("127.0.0.1", r.port, timeout=5)
        c.request("GET", f"/r/{code}")
        resp = c.getresponse()
        resp.read()
        self.assertEqual(resp.getheader("Referrer-Policy"), "strict-origin-when-cross-origin")
        for src in ((ROOT / "ytm_jam_page.html").read_text(), (ROOT / "jam-relay" / "src" / "page.js").read_text()):
            self.assertIn("widget_referrer: location.origin", src)
            self.assertIn('content="strict-origin-when-cross-origin"', src)
            self.assertIn('t: "embed_failed"', src)
