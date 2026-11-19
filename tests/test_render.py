"""The renderer: frames composed into a cell grid, drawn by diff, checked with a tiny terminal emulator (python3 -m unittest discover tests)."""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ytm  # noqa: E402

SIZES = [(80, 24), (120, 40), (200, 60), (60, 20), (64, 16), (40, 12)]
LONG = "日本語のとても長いタイトル\U0001F600 - " + "x" * 120


class Screen:
    """Applies the escape codes ytm emits (cursor addressing, clear, colours) to a grid of characters."""

    def __init__(self, rows, cols):
        self.rows, self.cols = rows, cols
        self.g = [[" "] * cols for _ in range(rows)]

    def apply(self, data):
        i, r, c = 0, 0, 0
        while i < len(data):
            ch = data[i]
            if ch == "\x1b":
                m = re.match(r"\x1b\[(\d+);(\d+)H", data[i:])
                if m:
                    r, c = int(m.group(1)) - 1, int(m.group(2)) - 1
                    i += m.end()
                    continue
                if data.startswith("\x1b[2J", i):
                    self.g = [[" "] * self.cols for _ in range(self.rows)]
                    i += 4
                    continue
                m = re.match(r"\x1b\[[0-9;?]*[A-Za-z]", data[i:])
                i += m.end() if m else 1
                continue
            w = ytm.cw(ch)
            if w and 0 <= r < self.rows and 0 <= c < self.cols:
                self.g[r][c] = ch
                if w == 2 and c + 1 < self.cols:
                    self.g[r][c + 1] = ""
            c += w
            i += 1

    def rows_text(self):
        return ["".join(x) for x in self.g]


def grid_text(grid):
    return ["".join(ch for _s, ch in row) for row in grid]


def state(kind, cols, rows):
    d = {"local": True, "status": "playing", "title": LONG, "pos": 125, "dur": 1234, "vol": 80, "index": 2, "count": 141, "next": LONG,
         "queue": [{"n": i + 1, "id": f"{i:011d}", "title": LONG if i % 7 == 0 else f"Song {i}", "artist": "Band", "duration": "3:00", "current": i == 2,
                    "mix": i % 3 == 0, "radio": i % 5 == 0, "source": ""} for i in range(141)],
         "panel": "now", "shuffle": True, "synthetic": False}
    if kind == "queue":
        d.update(panel="queue", qsel=60)
    elif kind == "help":
        d.update(help=True)
    elif kind == "helpscroll":
        d.update(help=True, hscroll=5)
    elif kind == "search":
        d.update(panel="search", input="café 日本", results=[{"id": "x" * 11, "title": LONG, "artist": "A", "duration": "3:00"}] * 30, rsel=4)
    elif kind == "devices":
        d.update(panel="devices", devices=[{"line": f"device{i}: playing {LONG}"} for i in range(40)], dsel=3)
    elif kind == "taken":
        d.update(status="paused", kind="taken", by="laptop")
    return d


def render(kind, cols, rows, color=True):
    d = state(kind, cols, rows)
    aw, ah = ytm.art_dims(cols, rows, d["panel"])
    art = ["A" * aw for _ in range(ah)] if aw else None
    frame = ytm.build_frame(cols, rows, d, art, [0.5] * 20, color)
    grid, got_aw = ytm.compose(cols, rows, frame)
    ytm.overlays(grid, d, color)
    return grid, got_aw, aw, ah, d


class RenderTests(unittest.TestCase):
    KINDS = ["now", "queue", "help", "helpscroll", "search", "devices", "taken"]

    def test_every_row_is_exactly_cols_cells_and_last_column_blank(self):
        for cols, rows in SIZES:
            for kind in self.KINDS:
                for color in (True, False):
                    grid, *_ = render(kind, cols, rows, color)
                    self.assertEqual(len(grid), rows, (kind, cols, rows))
                    for r, row in enumerate(grid):
                        self.assertEqual(len(row), cols, (kind, cols, rows, r))
                        self.assertEqual(row[cols - 1][1], " ", (kind, cols, rows, r))       # nothing in the last column

    def test_art_region_holds_only_art_and_gap_is_blank(self):
        for cols, rows in SIZES:
            for kind in ("now", "queue", "taken"):
                grid, got_aw, aw, ah, d = render(kind, cols, rows)
                if not aw or d["panel"] != "now" and not (cols >= 90 and rows >= 24):
                    continue
                self.assertEqual(got_aw, aw)
                text = grid_text(grid)
                for r in range(ah):
                    self.assertEqual(text[r][:aw], "A" * aw, (kind, cols, rows, r))
                    self.assertEqual(text[r][aw:aw + 3], "   ", (kind, cols, rows, r))
                for r in range(ah, rows):
                    self.assertNotIn("A" * 3, text[r][:aw] if text[r][:aw].strip() else "", (kind, cols, rows, r))

    def test_overlays_stay_on_screen_and_have_borders(self):
        for cols, rows in SIZES:
            for kind in ("help", "helpscroll"):
                grid, *_ = render(kind, cols, rows)
                text = grid_text(grid)
                joined = "\n".join(text)
                self.assertIn("ytm keys", joined, (cols, rows))
                self.assertIn("Esc or ? to close", joined, (cols, rows))
                self.assertTrue(any(ln.strip().startswith(("╭", "+")) or "╭" in ln for ln in text))
                self.assertTrue(all(len(ln) <= cols + 40 for ln in text))
            grid, *_ = render("search", cols, rows)
            self.assertIn("search", "\n".join(grid_text(grid)))

    def test_help_has_sections_and_keycaps(self):
        for cols in (120, 80):
            lines = ytm.help_content(min(cols - 2, 112) - 4, True)
            text = "\n".join(re.sub(r"\x1b\[[0-9;]*m", "", ln) for ln in lines)
            for section in ("Everywhere", "Now playing", "Queue", "Search", "Devices", "Taken"):
                self.assertIn(section, text)
            for cap in ("[Space]", "[Tab]", "[Enter]", "[m]", "[M]", "[s]", "[r]", "[Ctrl+L]"):
                self.assertIn(cap, text, cap)
            if cols >= 110:
                self.assertLess(len(lines), 30)          # two columns side by side: shorter than the stacked list

    def test_hint_line_fits_and_ends_with_help(self):
        for panel in ("now", "queue", "search", "devices"):
            for cols in (20, 40, 60, 80, 120):
                line = ytm.hint_line(panel, cols, (), True)
                plain = re.sub(r"\x1b\[[0-9;]*m", "", line)
                self.assertLessEqual(ytm.swidth(plain), cols - 1, (panel, cols))
                self.assertTrue(plain.rstrip().endswith("help") or cols < 30, (panel, cols, plain))

    def test_diff_painting_never_leaves_old_text(self):
        for cols, rows in SIZES:
            screen = Screen(rows, cols)
            prev, prev_key = None, None
            for kind in ("now", "help", "now", "queue", "search", "devices", "queue", "helpscroll", "taken", "now"):
                grid, got_aw, aw, ah, d = render(kind, cols, rows)
                key = (kind in ("help", "helpscroll"), d["panel"], d.get("input") is not None, got_aw)
                if key != prev_key:
                    prev, prev_key = None, key
                    screen.apply("\x1b[2J")
                screen.apply(ytm.paint_grid(prev, grid, cols))
                prev = grid
                want = [t[:cols - 1] for t in grid_text(grid)]
                have = [t[:cols - 1] for t in screen.rows_text()]
                # compare only where the grid has a visible character; wide-character continuation cells are empty strings
                for r in range(rows):
                    self.assertEqual("".join(want[r]).rstrip(), "".join(have[r]).rstrip(), (kind, cols, rows, r))

    def test_resize_clear_removes_everything(self):
        screen = Screen(24, 80)
        grid, *_ = render("help", 80, 24)
        screen.apply(ytm.paint_grid(None, grid, 80))
        screen.apply("\x1b[2J")
        self.assertEqual(sum(len(t.strip()) for t in screen.rows_text()), 0)


if __name__ == "__main__":
    unittest.main()
