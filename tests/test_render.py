"""The renderer: frames composed into a cell grid, drawn by diff, checked with a tiny terminal emulator (python3 -m unittest discover tests)."""
import re
import sys
import time
import unittest
from unittest import mock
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


class DeviceSwitcherTests(unittest.TestCase):
    NOW = 1000.0

    def view(self):
        V = ytm.ViewState()
        dev = lambda **k: dict({"daemon_up": True, "state": "stopped", "queue": [{"id": "a" * 11, "title": "Song - Band"}], "index": 0, "position": 65.0,  # noqa: E731
                                "updated": self.NOW, "played_at": 0}, **k)
        devs = {"laptop": dev(state="paused", played_at=900), "server": dev(state="playing", played_at=950), "pc": dev(state="playing", played_at=990),
                "tablet": dev(daemon_up=False), "phone": dev(state="paused", taken_by="pc", played_at=800), "me": dev()}
        V.all = (self.NOW, devs, "me", [], time.time())
        return V

    def rows(self):
        with mock.patch.object(ytm, "daemon_alive", lambda: True), \
                mock.patch.object(ytm, "local_state", lambda: {"status": "playing", "title": "Mine - Me", "position": 5}):
            return ytm.device_rows(self.view())

    def test_order_and_default_selection(self):
        rows = self.rows()
        self.assertEqual([r["state"] for r in rows], ["playing", "playing", "playing", "paused", "taken", "offline"])
        order = [r["name"] for r in rows]
        self.assertEqual(order[0], "this machine")                                   # playing here counts as most recent
        self.assertEqual(order[1:3], ["pc", "server"])                              # most recently active first
        self.assertEqual(order[3:], ["laptop", "phone", "tablet"])                  # paused, taken, offline
        self.assertEqual(rows[ytm.default_dev_sel(rows)]["name"], "pc")             # first playing device that is not this machine

    def test_default_selection_without_playing_devices(self):
        rows = [{"me": True, "state": "stopped", "name": "this machine"}, {"me": False, "state": "paused", "name": "a"}]
        self.assertEqual(ytm.default_dev_sel(rows), 1)

    def test_drawn_selected_playing_row_in_every_size(self):
        for cols, rws in ((80, 24), (120, 40)):
            rows = self.rows()
            d = state("now", cols, rws)
            d.update(panel="devices", devices=rows, dsel=ytm.default_dev_sel(rows))
            frame = ytm.build_frame(cols, rws, d, None, [0.5] * 20, True)
            grid, _aw = ytm.compose(cols, rws, frame)
            ytm.overlays(grid, d, True)
            text = grid_text(grid)
            sel = [i for i, row in enumerate(grid) if any("\x1b[7m" in st for st, _c in row[2:cols - 2])]
            self.assertEqual(len(sel), 1, (cols, rws))
            self.assertIn("pc", text[sel[0]])
            self.assertIn("\u25b6", text[sel[0]])
            self.assertIn("1:05", text[sel[0]])
            self.assertIn("Song", text[sel[0]])
            self.assertIn("Band", text[sel[0]])
            joined = "\n".join(text)
            self.assertIn("(this machine)", joined)
            # playing rows carry a green symbol and bold text; the offline row is dim
            styled = {t: row for t, row in zip(text, grid)}
            srv = next(r for t, r in styled.items() if "server" in t)
            self.assertTrue(any("\x1b[32m" in st for st, ch in srv if ch == "\u25b6"))
            off = next(r for t, r in styled.items() if "tablet" in t)
            at = "".join(ch for _s, ch in off).index("tablet")
            self.assertIn("\x1b[2m", off[at][0])
            self.assertTrue(text.index(next(t for t in text if "server" in t)) < text.index(next(t for t in text if "laptop" in t)) < text.index(next(t for t in text if "tablet" in t)))

    def test_selection_follows_until_a_key_moves_it(self):
        V = self.view()
        hooks = {"dev_rows": lambda: self.rows(), "refresh": lambda: None}
        ytm.view_key(V, "D", lambda *a, **k: None, hooks)
        self.assertEqual(self.rows()[V.dsel]["name"], "pc")
        self.assertTrue(V.dsel_auto)
        ytm.view_key(V, "DOWN", lambda *a, **k: None, hooks)
        self.assertFalse(V.dsel_auto)


def qrows(cur, n=141):
    return [{"n": i + 1, "id": f"{i:011d}", "title": f"Song {i}", "artist": "Band", "duration": "3:00", "current": i == cur, "mix": False, "radio": False,
             "source": ""} for i in range(n)]


class QueueFollowTests(unittest.TestCase):
    def frame(self, V, rows, cols, rws):
        d = state("queue", cols, rws)
        d.update(queue=rows, panel="queue", qsel=V.qsel, qauto=V.qauto, qhint=not V.qauto, qstart=V.qstart)
        aw, ah = ytm.art_dims(cols, rws, "queue")
        frame = ytm.build_frame(cols, rws, d, ["A" * aw] * ah if aw else None, [0.5] * 20, True)
        grid, _ = ytm.compose(cols, rws, frame)
        ytm.overlays(grid, d, True)
        V.qstart = d["qstart"]
        return grid_text(grid), grid

    def top_rows(self, text):
        i = next(i for i, t in enumerate(text) if "now playing:" in t)
        return i, [t for t in text[i + 1:] if re.search(r"\d+ Song \d+", t)]

    def test_next_song_is_at_the_top_after_every_track_change(self):
        for cols, rws in ((80, 24), (120, 40)):
            V = ytm.ViewState()
            V.panel = "queue"
            for cur in (2, 3, 4, 50, 51):
                rows = qrows(cur)
                ytm.q_follow(V, rows, 100.0 + cur)
                text, grid = self.frame(V, rows, cols, rws)
                i, listed = self.top_rows(text)
                self.assertIn(f"Song {cur}", text[i], (cols, rws, cur))              # the current track is pinned on its own line
                self.assertRegex(listed[0], rf"\b{cur + 2} Song {cur + 1}\b", (cols, rws, cur))   # then the next song is the top row
                self.assertEqual(V.qsel, cur + 1)
                cells = grid[i + 1]                                                     # and it is the selected (reverse video) row
                self.assertTrue(any("\x1b[7m" in st for st, _c in cells[:cols - 2]))
                self.assertIn(f"{cur} played above", "\n".join(text))

    def test_played_tracks_stay_and_scrolling_up_reaches_them(self):
        V = ytm.ViewState()
        V.panel = "queue"
        rows = qrows(50)
        ytm.q_follow(V, rows, 10.0)
        hooks = {"queue": lambda: rows, "refresh": lambda: None}
        seen = set()
        for _ in range(60):
            ytm.view_key(V, "UP", lambda *a, **k: None, hooks)
            text, _g = self.frame(V, rows, 80, 24)
            seen.update(int(m.group(1)) for t in text for m in [re.search(r"(\d+) Song \d+", t)] if m)
        self.assertIn(1, seen)                                                          # the very first played track was reachable
        self.assertIn(50, seen)                                                         # and so was the one just played
        self.assertFalse(V.qauto)
        self.assertIn("jump to current", "\n".join(text))
        text, _g = self.frame(V, rows, 80, 24)

    def test_manual_scroll_is_not_yanked_then_dot_recentres(self):
        V = ytm.ViewState()
        V.panel = "queue"
        rows = qrows(5)
        ytm.q_follow(V, rows, 100.0)
        hooks = {"queue": lambda: rows, "refresh": lambda: None}
        with mock.patch.object(ytm.time, "time", lambda: 200.0):
            ytm.view_key(V, "DOWN", lambda *a, **k: None, hooks)
            ytm.view_key(V, "DOWN", lambda *a, **k: None, hooks)
        sel = V.qsel
        rows2 = qrows(6)                                           # the track changes 1 s later, inside the hold time
        ytm.q_follow(V, rows2, 201.0)
        self.assertEqual(V.qsel, sel)
        self.assertFalse(V.qauto)
        rows3 = qrows(7)                                           # after the hold the view follows again
        ytm.q_follow(V, rows3, 200.0 + ytm.QUEUE_HOLD + 1)
        self.assertEqual((V.qsel, V.qauto), (8, True))
        ytm.view_key(V, "DOWN", lambda *a, **k: None, {"queue": lambda: rows3, "refresh": lambda: None})
        ytm.view_key(V, ".", lambda *a, **k: None, {"queue": lambda: rows3, "refresh": lambda: None})
        self.assertEqual((V.qsel, V.qauto), (8, True))

    def test_home_key_is_parsed(self):
        self.assertEqual(ytm.parse_keys(b"\x1b[H"), ["HOME"])
        self.assertEqual(ytm.parse_keys(b"\x1b[1~"), ["HOME"])


if __name__ == "__main__":
    unittest.main()
