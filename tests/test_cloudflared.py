"""cloudflared lookup order, platform to release-file mapping, and the download checks (network mocked)."""
import hashlib
import io
import os
import platform
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ytm_tunnel as T  # noqa: E402


class Mapping(unittest.TestCase):
    def test_assets(self):
        cases = [("Windows", "AMD64", "cloudflared-windows-amd64.exe"), ("Windows", "ARM64", "cloudflared-windows-amd64.exe"),
                 ("Windows", "x86", "cloudflared-windows-386.exe"),
                 ("Linux", "x86_64", "cloudflared-linux-amd64"), ("Linux", "aarch64", "cloudflared-linux-arm64"),
                 ("Linux", "armv7l", "cloudflared-linux-arm"), ("Linux", "armv6l", "cloudflared-linux-arm"),
                 ("Linux", "i686", "cloudflared-linux-386"),
                 ("Darwin", "x86_64", "cloudflared-darwin-amd64.tgz"), ("Darwin", "arm64", "cloudflared-darwin-arm64.tgz"),
                 ("Linux", "riscv64", None), ("FreeBSD", "amd64", None), ("Darwin", "ppc", None)]
        for system, machine, want in cases:
            self.assertEqual(T.cloudflared_asset(system, machine), want, (system, machine))

    def test_exe_name(self):
        self.assertEqual(T._exe_name("Windows"), "cloudflared.exe")
        self.assertEqual(T._exe_name("Linux"), "cloudflared")


class Lookup(unittest.TestCase):
    def test_ytm_folder_beats_path_and_path_is_the_fallback(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as pd:
            name = T._exe_name()
            sysbin = Path(pd) / name
            sysbin.write_text("x")
            sysbin.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": pd}):
                self.assertEqual(T.find_cloudflared(Path(d)), str(sysbin))      # only on PATH
                own = Path(d) / name
                own.write_text("y")
                self.assertEqual(T.find_cloudflared(Path(d)), str(own))          # the ytm copy wins
            with mock.patch.dict(os.environ, {"PATH": ""}):
                own.unlink()
                self.assertIsNone(T.find_cloudflared(Path(d)))


def fake_elf(tag=b"") -> bytes:
    return b"\x7fELF" + b"\0" * 20 + tag


class Fetch(unittest.TestCase):
    def run_fetch(self, payload, digest, folder, system="Linux", machine="x86_64", asset_name=None):
        asset = asset_name or T.cloudflared_asset(system, machine)
        rel = ('{"assets":[{"name":"%s","digest":%s,"browser_download_url":"https://x/%s"}]}' % (asset, digest, asset)).encode()
        def get(url, limit=0):
            return rel if url == T.CF_RELEASE_API else payload
        with mock.patch.object(T, "_http_get", get), mock.patch.object(T, "cloudflared_version", lambda p: "cloudflared version 1"):
            return T.fetch_cloudflared(Path(folder), say=lambda m: None, system=system, machine=machine)

    def test_good_download(self):
        with tempfile.TemporaryDirectory() as d:
            data = fake_elf()
            path = self.run_fetch(data, '"sha256:%s"' % hashlib.sha256(data).hexdigest(), d)
            self.assertEqual(Path(path).read_bytes(), data)
            self.assertTrue(os.access(path, os.X_OK))
            self.assertEqual(os.listdir(d), ["cloudflared"])

    def test_digest_mismatch_installs_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RuntimeError):
                self.run_fetch(fake_elf(), '"sha256:' + "0" * 64 + '"', d)
            self.assertEqual(os.listdir(d), [])

    def test_not_an_executable_installs_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            html = b"<html>rate limited</html>"
            with self.assertRaises(RuntimeError):
                self.run_fetch(html, '"sha256:%s"' % hashlib.sha256(html).hexdigest(), d)
            self.assertEqual(os.listdir(d), [])

    def test_windows_needs_pe(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RuntimeError):
                self.run_fetch(fake_elf(), "null", d, system="Windows", machine="AMD64")
            path = self.run_fetch(b"MZ" + b"\0" * 30, "null", d, system="Windows", machine="AMD64")
            self.assertTrue(path.endswith("cloudflared.exe"))

    def test_existing_copy_kept_when_new_one_fails(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "cloudflared").write_bytes(fake_elf(b"old"))
            with self.assertRaises(RuntimeError):
                self.run_fetch(b"junk", "null", d)
            self.assertEqual((Path(d) / "cloudflared").read_bytes(), fake_elf(b"old"))

    def test_mac_tgz_is_unpacked(self):
        buf = io.BytesIO()
        macho = b"\xcf\xfa\xed\xfe" + b"\0" * 20
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            ti = tarfile.TarInfo("cloudflared")
            ti.size = len(macho)
            tf.addfile(ti, io.BytesIO(macho))
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(platform, "system", lambda: "Linux"):
                path = self.run_fetch(buf.getvalue(), "null", d, system="Darwin", machine="arm64")
            self.assertEqual(Path(path).read_bytes(), macho)

    def test_unsupported_platform(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RuntimeError):
                T.fetch_cloudflared(Path(d), say=lambda m: None, system="Linux", machine="riscv64")


if __name__ == "__main__":
    unittest.main()
