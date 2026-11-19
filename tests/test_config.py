"""Config path resolution, `ytm config`, `ytm ai`, `ytm sync` against a temporary HOME and APPDATA (python3 -m unittest discover tests)."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm  # noqa: E402


def run(*args, env=None, inp=None):
    e = dict(os.environ, **(env or {}))
    r = subprocess.run([sys.executable, str(ROOT / "ytm.py"), *args], capture_output=True, text=True, env=e, input=inp, timeout=60)
    return r.returncode, r.stdout, r.stderr


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.d = Path(self.td.name)
        self.addCleanup(self.td.cleanup)
        self.env = {"HOME": str(self.d), "APPDATA": str(self.d / "Roaming"), "LOCALAPPDATA": str(self.d / "Local"), "YTM_HOME": str(self.d / "data"),
                    "XDG_RUNTIME_DIR": str(self.d / "run"), "YTM_AUTH_DIR": str(self.d / "cfg")}
        for k in ("YTM_CONFIG", "ODYSSEUS_URL", "ODYSSEUS_TOKEN"):
            self.env.setdefault(k, "")
        self.env.pop("YTM_CONFIG")
        (self.d / "run").mkdir()

    def ytm(self, *a, **kw):
        env = dict(self.env)
        env.update(kw.pop("extra", {}))
        return run(*a, env=env, **kw)


class PathTests(Base):
    def test_migrate_merges_legacy_once(self):
        old, new = self.d / "old", self.d / "new"
        old.mkdir()
        new.mkdir()
        (old / "config.json").write_text(json.dumps({"autoplay": False, "ai": {"url": "http://old.example", "model": "m1"}}))
        (new / "config.json").write_text(json.dumps({"ai": {"model": "m2"}}))
        (old / "sync.json").write_text('{"url": "http://x.example", "token": "tttttttttt"}')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            done = ytm.migrate_legacy(new, old)
        self.assertIn("merged config.json", done)
        self.assertIn("copied sync.json", done)
        merged = json.loads((new / "config.json").read_text())
        self.assertEqual(merged, {"autoplay": False, "ai": {"url": "http://old.example", "model": "m2"}})   # the new location wins
        self.assertTrue((old / "config.json.migrated").is_file())
        self.assertFalse((old / "config.json").exists())
        self.assertTrue((new / "sync.json").is_file())
        self.assertIn("settings now live in", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as e2:
            self.assertEqual(ytm.migrate_legacy(new, old), [])     # second run: nothing to do, no notice
        self.assertEqual(e2.getvalue(), "")

    def test_config_path_order(self):
        rc, out, _ = self.ytm("config", "path")
        self.assertEqual(out.strip(), str(self.d / "cfg" / "config.json"))
        rc, out, _ = self.ytm("config", "path", extra={"YTM_CONFIG": str(self.d / "x.json")})
        self.assertEqual(out.strip(), str(self.d / "x.json"))
        rc, out, _ = self.ytm("config", "path", "--all", extra={"YTM_CONFIG": str(self.d / "x.json")})
        self.assertIn("used for writing", out)
        self.assertIn("sync.json", out)


class ConfigCli(Base):
    def test_show_set_get_unset(self):
        rc, out, _ = self.ytm("config")
        self.assertEqual(rc, 0)
        self.assertIn("autoplay", out)
        self.assertIn("jam.relay", out)
        rc, out, err = self.ytm("config", "set", "autoplay", "off")
        self.assertEqual((rc, out.strip()), (0, "autoplay: off"))
        self.assertEqual(self.ytm("config", "get", "autoplay")[1].strip(), "off")
        self.assertEqual(self.ytm("autoplay")[1].split(":")[0], "autoplay")          # the old toggle reads the same file
        self.assertIn("off", self.ytm("autoplay")[1])
        rc, out, _ = self.ytm("config", "unset", "autoplay")
        self.assertIn("back to default", out)
        self.assertEqual(self.ytm("config", "get", "autoplay")[1].strip(), "on")

    def test_typed_values_and_validation(self):
        self.assertEqual(self.ytm("config", "set", "art_brightness", "1.4")[0], 0)
        rc, _, err = self.ytm("config", "set", "art_brightness", "9")
        self.assertEqual(rc, 1)
        self.assertIn("between", err)
        rc, _, err = self.ytm("config", "set", "autoplay", "maybe")
        self.assertIn("on or off", err)
        rc, _, err = self.ytm("config", "set", "ai.url", "not-a-url")
        self.assertIn("http", err)
        self.assertNotIn("Traceback", err)
        cfg = json.loads((self.d / "cfg" / "config.json").read_text())
        self.assertEqual(cfg, {"art_brightness": 1.4})

    def test_unknown_key_suggests(self):
        rc, _, err = self.ytm("config", "set", "autoplya", "on")
        self.assertEqual(rc, 1)
        self.assertIn("did you mean: autoplay", err)

    def test_dotted_keys_nest_and_prune(self):
        self.ytm("config", "set", "ai.model", "auto")
        self.ytm("config", "set", "ai.url", "https://gw.example/v1")
        cfg = json.loads((self.d / "cfg" / "config.json").read_text())
        self.assertEqual(cfg, {"ai": {"model": "auto", "url": "https://gw.example/v1"}})
        self.ytm("config", "unset", "ai.model")
        self.ytm("config", "unset", "ai.url")
        self.assertEqual(json.loads((self.d / "cfg" / "config.json").read_text()), {})

    def test_sync_keys_live_in_sync_json_and_secrets_are_masked(self):
        self.ytm("config", "set", "device.name", "pc")
        self.ytm("config", "set", "sync.url", "http://100.1.2.3:8996")
        self.ytm("config", "set", "sync.token", "supersecrettokenvalue")
        raw = json.loads((self.d / "cfg" / "sync.json").read_text())
        self.assertEqual(raw["device"], "pc")
        rc, out, _ = self.ytm("config")
        self.assertNotIn("supersecrettokenvalue", out)
        self.assertIn("(set, 21 characters)", out)
        self.assertNotIn("supersecrettokenvalue", self.ytm("config", "get", "sync.token")[1])
        if os.name != "nt":
            self.assertEqual((self.d / "cfg" / "sync.json").stat().st_mode & 0o777, 0o600)

    def test_json_output_and_pipe_form(self):
        rows = json.loads(self.ytm("config", "--json")[1])
        self.assertIn("jam.vote", [r["key"] for r in rows])
        first = self.ytm("config")[1].splitlines()[0].split("\t")      # not a tty here: tab separated
        self.assertEqual(len(first), 3)

    def test_edit_needs_a_terminal(self):
        rc, _, err = self.ytm("config", "edit")
        self.assertEqual(rc, 1)
        self.assertIn("terminal", err)


class AiCli(Base):
    def test_status_off_and_setup_from_env(self):
        self.assertEqual(self.ytm("ai", "status")[0], 1)
        envf = self.d / "tok.env"
        envf.write_text("export ODYSSEUS_URL=http://127.0.0.1:9\nexport ODYSSEUS_TOKEN=sekret-token-123456\n")
        rc, out, err = self.ytm("ai", "setup", "--from-env", "--env-file", str(envf))
        self.assertEqual(rc, 1)                          # nothing listens on port 9: the test request fails with a one-line error
        self.assertIn("ai test failed", err)
        self.assertNotIn("sekret-token-123456", out + err)
        self.assertNotIn("Traceback", err)
        cfg = json.loads((self.d / "cfg" / "config.json").read_text())
        self.assertNotIn("sekret", json.dumps(cfg))
        tf = Path(cfg["ai"]["token_file"])
        self.assertEqual(tf.read_text().strip(), "sekret-token-123456")
        if os.name != "nt":
            self.assertEqual(tf.stat().st_mode & 0o777, 0o600)
        rc, out, _ = self.ytm("ai", "status")
        self.assertIn("token: (set, 19 characters)", out)
        self.assertNotIn("sekret", out)
        rc, out, _ = self.ytm("ai", "off")
        self.assertIn("ai: off", out)
        self.assertFalse(tf.exists())
        self.assertEqual(self.ytm("ai", "status")[0], 1)

    def test_setup_non_interactive_needs_flags(self):
        rc, _, err = self.ytm("ai", "setup", "--url", "http://127.0.0.1:9", inp="")
        self.assertEqual(rc, 1)
        self.assertIn("--token-file", err)

    def test_ask_message_points_to_setup(self):
        rc, _, err = self.ytm("ask", "calm piano")
        self.assertIn("ytm ai setup", err)

    def test_setup_with_a_working_gateway(self):
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            seen = []

            def do_POST(self):
                H.seen.append(self.headers.get("Authorization"))
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        tok = self.d / "t.txt"
        tok.write_text("abc-token-xyz\n")
        os.chmod(tok, 0o600)
        rc, out, err = self.ytm("ai", "setup", "--url", f"http://127.0.0.1:{srv.server_address[1]}", "--token-file", str(tok), "--model", "auto")
        self.assertEqual(rc, 0, err)
        self.assertIn("ai test: ok", out)
        self.assertEqual(H.seen, ["Bearer abc-token-xyz"])


class SyncCli(Base):
    def test_setup_status_off(self):
        self.assertEqual(self.ytm("sync", "status")[0], 1)
        tf = self.d / "s.tok"
        tf.write_text("a-long-sync-token\n")
        rc, out, err = self.ytm("sync", "setup", "--url", "http://127.0.0.1:9", "--device", "pc", "--token-file", str(tf))
        self.assertEqual(rc, 1)                                   # nothing there to reach, but the file is saved
        self.assertIn("sync test failed", err)
        raw = json.loads((self.d / "cfg" / "sync.json").read_text())
        self.assertEqual((raw["device"], raw["token"]), ("pc", "a-long-sync-token"))
        rc, out, _ = self.ytm("sync", "status")
        self.assertIn("device: pc", out)
        self.assertNotIn("a-long-sync-token", out)
        self.assertIn("sync: off", self.ytm("sync", "off")[1])


if __name__ == "__main__":
    unittest.main()
