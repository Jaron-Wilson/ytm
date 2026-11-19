#!/usr/bin/env python3
"""A QR code encoder in pure Python (stdlib only), for the public jam's join link.

Byte mode, error correction level M, versions 1 to 6 (up to 106 bytes: a join link is far shorter). Masks are chosen by the
standard penalty rules. render() draws the code with half-block characters for a terminal (two rows per text line).
Tests check the matrix against a reference encoder (tests/test_qr.py).
"""
from __future__ import annotations

# ---- Reed-Solomon over GF(256), polynomial 0x11D ----
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(n: int) -> list[int]:
    g = [1]
    for i in range(n):
        out = [0] * (len(g) + 1)
        for j, c in enumerate(g):
            out[j] ^= c
            out[j + 1] ^= _mul(c, _EXP[i])
        g = out
    return g


def _rs_encode(data: list[int], n: int) -> list[int]:
    gen = _rs_generator(n)
    rem = list(data) + [0] * n
    for i in range(len(data)):
        c = rem[i]
        if c:
            for j in range(1, len(gen)):
                rem[i + j] ^= _mul(gen[j], c)
    return rem[len(data):]


# ---- version tables (byte mode, level M): data codewords, EC codewords per block, blocks as (count, data per block) ----
_M = {
    1: (16, 10, [(1, 16)]),
    2: (28, 16, [(1, 28)]),
    3: (44, 26, [(1, 44)]),
    4: (64, 18, [(2, 32)]),
    5: (86, 24, [(2, 43)]),
    6: (108, 16, [(4, 27)]),
}
_BYTE_CAP_M = {1: 14, 2: 26, 3: 42, 4: 62, 5: 84, 6: 106}
_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34]}
_REMAINDER = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7}


def choose_version(n: int) -> int:
    for v in sorted(_BYTE_CAP_M):
        if n <= _BYTE_CAP_M[v]:
            return v
    raise ValueError("the text is too long for this QR encoder (106 bytes at most)")


def _codewords(data: bytes, v: int) -> list[int]:
    total_data, ec_len, blocks = _M[v]
    bits: list[int] = []

    def put(value: int, n: int) -> None:
        for k in range(n - 1, -1, -1):
            bits.append((value >> k) & 1)
    put(0b0100, 4)                                   # byte mode
    put(len(data), 8)                                # character count (8 bits up to version 9)
    for b in data:
        put(b, 8)
    cap = total_data * 8
    put(0, min(4, cap - len(bits)))                  # terminator
    while len(bits) % 8:
        bits.append(0)
    cw = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = [0xEC, 0x11]
    k = 0
    while len(cw) < total_data:
        cw.append(pad[k % 2])
        k += 1
    # split into blocks, add EC, interleave
    data_blocks, ec_blocks, pos = [], [], 0
    for count, dlen in blocks:
        for _ in range(count):
            d = cw[pos:pos + dlen]
            pos += dlen
            data_blocks.append(d)
            ec_blocks.append(_rs_encode(d, ec_len))
    out = []
    for i in range(max(len(b) for b in data_blocks)):
        for b in data_blocks:
            if i < len(b):
                out.append(b[i])
    for i in range(ec_len):
        for b in ec_blocks:
            out.append(b[i])
    return out


def _is_function_map(v: int) -> list[list[bool]]:
    size = 17 + 4 * v
    fn = [[False] * size for _ in range(size)]
    for i in range(size):                           # timing
        fn[6][i] = fn[i][6] = True
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):   # finders with separators and format areas
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    fn[y][x] = True
    for i in range(9):
        fn[8][i] = fn[i][8] = True
    for i in range(size - 8, size):
        fn[8][i] = fn[i][8] = True
    pos = _ALIGN[v]
    for i in pos:
        for j in pos:
            if (i == pos[0] and j == pos[0]) or (i == pos[0] and j == pos[-1]) or (i == pos[-1] and j == pos[0]):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    fn[j + dy][i + dx] = True
    return fn


def _draw_function(v: int, matrix: list[list[bool]], fn: list[list[bool]]) -> None:
    size = len(matrix)
    for i in range(size):
        matrix[6][i] = matrix[i][6] = (i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    d = max(abs(dx), abs(dy))
                    matrix[y][x] = d not in (2, 4)
    pos = _ALIGN[v]
    for i in pos:
        for j in pos:
            if (i == pos[0] and j == pos[0]) or (i == pos[0] and j == pos[-1]) or (i == pos[-1] and j == pos[0]):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    matrix[j + dy][i + dx] = max(abs(dx), abs(dy)) != 1


def _place(matrix: list[list[bool]], fn: list[list[bool]], bits: list[int]) -> None:
    size = len(matrix)
    i = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for c in (col, col - 1):
                if not fn[row][c]:
                    matrix[row][c] = bool(bits[i]) if i < len(bits) else False
                    i += 1
        upward = not upward
        col -= 2


def _format_bits(mask: int) -> int:
    data = (0b00 << 3) | mask                       # level M is 00
    bch = data
    for _ in range(10):
        bch = (bch << 1) ^ ((bch >> 9) * 0x537)
    return ((data << 10) | bch) ^ 0x5412


def _draw_format(matrix: list[list[bool]], mask: int) -> None:
    size = len(matrix)
    bits = _format_bits(mask)

    def bit(i: int) -> bool:
        return bool((bits >> i) & 1)
    for i in range(0, 6):
        matrix[i][8] = bit(i)
    matrix[7][8] = bit(6)
    matrix[8][8] = bit(7)
    matrix[8][7] = bit(8)
    for i in range(9, 15):
        matrix[8][14 - i] = bit(i)
    for i in range(0, 8):
        matrix[8][size - 1 - i] = bit(i)
    for i in range(8, 15):
        matrix[size - 15 + i][8] = bit(i)
    matrix[size - 8][8] = True                       # the dark module


_MASKS = [
    lambda i, j: (i + j) % 2 == 0,
    lambda i, j: i % 2 == 0,
    lambda i, j: j % 3 == 0,
    lambda i, j: (i + j) % 3 == 0,
    lambda i, j: (i // 2 + j // 3) % 2 == 0,
    lambda i, j: (i * j) % 2 + (i * j) % 3 == 0,
    lambda i, j: ((i * j) % 2 + (i * j) % 3) % 2 == 0,
    lambda i, j: ((i + j) % 2 + (i * j) % 3) % 2 == 0,
]


def _apply_mask(matrix, fn, m: int):
    size = len(matrix)
    out = [row[:] for row in matrix]
    f = _MASKS[m]
    for i in range(size):
        for j in range(size):
            if not fn[i][j] and f(i, j):
                out[i][j] = not out[i][j]
    return out


def _penalty(m) -> int:
    size = len(m)
    score = 0
    rows = [list(r) for r in m]
    cols = [[m[i][j] for i in range(size)] for j in range(size)]
    for lines in (rows, cols):                         # rule 1: runs of five or more
        for line in lines:
            run, prev = 1, line[0]
            for c in line[1:]:
                if c == prev:
                    run += 1
                else:
                    if run >= 5:
                        score += 3 + (run - 5)
                    run, prev = 1, c
            if run >= 5:
                score += 3 + (run - 5)
    for i in range(size - 1):                          # rule 2: 2x2 blocks
        for j in range(size - 1):
            c = m[i][j]
            if c == m[i][j + 1] == m[i + 1][j] == m[i + 1][j + 1]:
                score += 3
    pat1, pat2 = [True, False, True, True, True, False, True, False, False, False, False], [False] * 4 + [True, False, True, True, True, False, True]
    for lines in (rows, cols):                         # rule 3: finder-like patterns
        for line in lines:
            for k in range(len(line) - 10):
                seg = line[k:k + 11]
                if seg == pat1 or seg == pat2:
                    score += 40
    dark = sum(sum(1 for c in r if c) for r in m)     # rule 4: balance of dark and light
    k = abs(dark * 100 // (size * size) - 50) // 5
    score += 10 * k
    return score


def encode(text: str) -> list[list[bool]]:
    """The QR matrix (True = dark) for `text`."""
    data = text.encode("utf-8")
    v = choose_version(len(data))
    size = 17 + 4 * v
    fn = _is_function_map(v)
    cw = _codewords(data, v)
    bits = []
    for c in cw:
        bits += [(c >> k) & 1 for k in range(7, -1, -1)]
    bits += [0] * _REMAINDER[v]
    base = [[False] * size for _ in range(size)]
    _draw_function(v, base, fn)
    _place(base, fn, bits)
    # the mask is chosen on the matrix before the format bits are drawn (that is how the standard's reference does it)
    best_m, best_score = 0, None
    for m in range(8):
        sc = _penalty(_apply_mask(base, fn, m))
        if best_score is None or sc < best_score:
            best_m, best_score = m, sc
    out = _apply_mask(base, fn, best_m)
    _draw_format(out, best_m)
    return out


def render(matrix, border: int = 2) -> str:
    """Text for a terminal: two matrix rows per line with half-block characters, quiet zone `border` modules."""
    size = len(matrix)
    full = [[False] * (size + 2 * border) for _ in range(border)]
    rows = full[:]
    for r in matrix:
        rows.append([False] * border + list(r) + [False] * border)
    rows += [[False] * (size + 2 * border) for _ in range(border)]
    lines = []
    for y in range(0, len(rows), 2):
        top = rows[y]
        bot = rows[y + 1] if y + 1 < len(rows) else [False] * len(top)
        line = []
        for x in range(len(top)):
            t, b = top[x], bot[x]
            line.append("█" if t and b else "▀" if t else "▄" if b else " ")
        lines.append("".join(line))
    return "\n".join(lines)
