"""ytm_qr: the QR matrix against a reference encoder (when one is importable, e.g. the python-qrcode package in some venv),
plus structural checks that always run."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ytm_qr  # noqa: E402

REF_SITE = Path("/home/jaron/odysseus-phone-sipchat/.venv/lib/python3.12/site-packages")   # test-only reference location
try:
    import qrcode  # noqa: F401
    HAVE_REF = True
except ImportError:
    if (REF_SITE / "qrcode").is_dir():
        sys.path.append(str(REF_SITE))
        import qrcode  # noqa: F401
        HAVE_REF = True
    else:
        HAVE_REF = False


class StructureTests(unittest.TestCase):
    def test_size_and_finder_patterns(self):
        m = ytm_qr.encode("https://relay.example/r/ABCDEFGH")
        size = len(m)
        self.assertEqual(size, 17 + 4 * ytm_qr.choose_version(len("https://relay.example/r/ABCDEFGH".encode())))
        for x, y in ((0, 0), (size - 7, 0), (0, size - 7)):           # the three finder patterns: a dark ring, a light ring, a dark centre
            self.assertTrue(all(m[y][x + i] for i in range(7)))
            self.assertTrue(m[y + 3][x + 3])
            self.assertFalse(m[y + 1][x + 1])

    def test_dark_module_and_timing(self):
        m = ytm_qr.encode("hello")
        size = len(m)
        self.assertTrue(m[size - 8][8])
        self.assertEqual([m[6][i] for i in range(8, size - 8)], [(i % 2 == 0) for i in range(8, size - 8)])

    def test_length_limit(self):
        self.assertEqual(ytm_qr.choose_version(106), 6)
        with self.assertRaises(ValueError):
            ytm_qr.choose_version(107)

    def test_render_has_quiet_zone_and_no_ragged_lines(self):
        m = ytm_qr.encode("https://relay.example/r/ABCDEFGH")
        text = ytm_qr.render(m, border=2).split("\n")
        self.assertGreater(len(text), len(m) // 2)
        self.assertEqual(text[0].strip(), "")                  # the quiet zone is blank
        widths = {len(line) for line in text}
        self.assertEqual(len(widths), 1, "lines of a QR code are all the same width")

    def test_deterministic(self):
        self.assertEqual(ytm_qr.encode("same"), ytm_qr.encode("same"))


class JoinLinkQrTests(unittest.TestCase):
    """The CLI and the Jam panel draw the public join link through ytm.relay_qr_text."""
    def test_join_link_qr_is_drawn_and_decodes_to_the_link(self):
        from unittest import mock
        import ytm
        with mock.patch.object(ytm, "relay_base", return_value="https://relay.example/"), mock.patch.object(ytm, "relay_host_cfg", return_value=None):
            text = ytm.relay_qr_text("ABCDEFGH")
            matrix = ytm_qr.encode("https://relay.example/r/ABCDEFGH")
        lines = text.split("\n")
        self.assertEqual(len(lines), (len(matrix) + 4 + 1) // 2)
        self.assertEqual(len({len(line) for line in lines}), 1)
        self.assertEqual(text, ytm_qr.render(matrix, border=2))


@unittest.skipUnless(HAVE_REF, "needs a reference QR encoder (python-qrcode) to compare with")
class AgainstReference(unittest.TestCase):
    def test_matrices_equal_the_reference(self):
        samples = ["hi", "https://relay.example/r/ABCDEFGH", "https://music.example.com/r/8erzksmh", "x" * 30,
                   "https://relay.example.org/r/ABCDEFGHJKMN?name=friday&v=1", "y" * 60, "z" * 100, "a" * 106, "Ünïcödé ok"]
        for t in samples:
            v = ytm_qr.choose_version(len(t.encode()))
            ref = qrcode.QRCode(version=v, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=1, border=0)
            ref.add_data(t)
            ref.make(fit=False)
            rm = [[bool(c) for c in row] for row in ref.get_matrix()]
            self.assertEqual(ytm_qr.encode(t), rm, t[:30])


if __name__ == "__main__":
    unittest.main()
