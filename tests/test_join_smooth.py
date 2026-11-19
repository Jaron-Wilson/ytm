"""Joining without audible catch-up: the follower in `ytm jam join` and the guest page both make exactly one seek while joining,
with a slow player (300 ms to load, 20 ms per call); afterwards only speed nudges."""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

NODE_HARNESS = r"""
const fs = require("fs");
const html = fs.readFileSync(process.argv[1], "utf8");
const a = html.indexOf("function computeOffset"), b = html.indexOf("(function () {", a);
const f = new Function(html.slice(a, b) + "; return {joinStep, driftAction, targetPos};")();
const LAT = 300;
let t = 0, seeks = 0, wrongAudible = 0, pauses = 0;
const host = { pos: 40, t: 0, state: "playing", dur: 300 };
const P = { ps: -1, cur: 0, rate: 1, muted: true, vol: 100, ready_at: Infinity, want: "play", loading: false, seeking_until: 0 };
const step = (ms) => { for (let i = 0; i < ms; i++) { t++; if (P.ps === 1) P.cur += P.rate / 1000; tickState(); } };
function tickState() {
  if (P.loading && t >= P.ready_at) { P.loading = false; P.ps = 1; }
  if (P.seekDone && t >= P.seekDone) { P.seekDone = 0; P.ps = P.want === "play" ? 1 : 2; }
  if (P.ps === 1 && !P.muted && P.vol > 0 && Math.abs(P.cur - f.targetPos(host, t)) > 1.5) wrongAudible++;
}
const player = {
  mute() { P.muted = true; }, unMute() { P.muted = false; }, setVolume(v) { P.vol = v; },
  loadVideoById(o) { P.cur = o.startSeconds; P.ps = 3; P.loading = true; P.ready_at = t + LAT; },
  pauseVideo() { pauses++; P.want = "pause"; if (P.ps === 1) P.ps = 2; },       // not used by a normal join: iOS only allows play from a tap
  playVideo() { P.want = "play"; if (P.ps === 2) P.ps = 1; },
  seekTo(p) { seeks++; P.cur = p; P.ps = 3; P.seekDone = t + LAT; },
  setPlaybackRate(r) { P.rate = r; },
};
let s = { phase: "idle", since: 0, lead: 0.3, locked: false };
let lastSeekT = -9999;
for (let tick = 0; tick < 80; tick++) {                      // 20 s of 250 ms ticks
  step(250);
  const target = f.targetPos(host, t);
  if (s.phase === "run" && (t - lastSeekT < 1500 || P.ps !== 1)) continue;
  const r = f.joinStep(s, { now: t, ps: P.ps, cur: P.cur, target, hostPaused: false });
  s = { phase: r.phase, since: r.since, lead: r.lead, locked: r.locked };
  for (const x of r.acts) {
    if (x.a === "load") player.loadVideoById({ startSeconds: x.pos });
    else if (x.a === "pause") player.pauseVideo();
    else if (x.a === "seek") { player.seekTo(x.pos); lastSeekT = t; }
    else if (x.a === "play") player.playVideo();
    else if (x.a === "fade" || x.a === "unmute") { player.unMute(); player.setVolume(100); }
    else if (x.a === "rate") player.setPlaybackRate(x.rate);
  }
}
const err = Math.abs(P.cur - f.targetPos(host, t));
console.log(JSON.stringify({ seeks, pauses, phase: s.phase, locked: s.locked, err, wrongAudible }));
"""


class JoinSmooth(unittest.TestCase):
    def test_follower_joins_with_exactly_one_seek(self):
        for load in ("0.3", "1.5", "3"):
            out = subprocess.run([sys.executable, str(ROOT / "tests" / "sim_join.py")], capture_output=True, text=True, timeout=60,
                                 env={"LOAD_S": load, "PATH": "/usr/bin:/bin"}).stdout.strip().splitlines()[-1]
            self.assertEqual(out, "1", f"load time {load} s")

    def test_guest_page_joins_with_exactly_one_seek_and_locks(self):
        import json
        import shutil
        if not shutil.which("node"):
            self.skipTest("node not installed")
        r = subprocess.run(["node", "-e", NODE_HARNESS, str(ROOT / "ytm_jam_page.html")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(res["seeks"], 1, res)
        self.assertEqual(res["pauses"], 0, res)            # play only starts from a tap, so a join never pauses and resumes
        self.assertEqual(res["phase"], "run")
        self.assertTrue(res["locked"], res)
        self.assertLess(res["err"], 0.5, res)
        self.assertEqual(res["wrongAudible"], 0, res)

    def test_page_drift_thresholds(self):
        html = (ROOT / "ytm_jam_page.html").read_text()
        self.assertIn("if (a < 2) return { kind: \"rate\"", html)
        self.assertIn("syncing...", html)
        self.assertIn("in sync", html)


if __name__ == "__main__":
    unittest.main()
