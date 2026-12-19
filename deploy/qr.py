"""A QR code for the terminal. Only what `srvmonctl totp` needs: up to 106 bytes of text, version 5-L
(one error correction block, 37 x 37 modules), always mask 0."""

SIZE, DATA, CHECK = 37, 108, 26
LIMIT = 106


def _codewords(text):
    raw = text.encode("ascii")
    if len(raw) > LIMIT:
        raise ValueError("too long for this QR code")
    bits = "0100" + format(len(raw), "08b") + "".join(format(b, "08b") for b in raw) + "0000"
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    data += [(0xEC, 0x11)[i % 2] for i in range(DATA - len(data))]
    # Reed-Solomon over GF(256), polynomial 0x11D
    exp, value = [], 1
    for _ in range(255):
        exp.append(value)
        value = value << 1 ^ (0x11D if value & 128 else 0)
    log = {v: i for i, v in enumerate(exp)}

    def times(a, b):
        return exp[(log[a] + log[b]) % 255] if a and b else 0

    generator = [1]
    for i in range(CHECK):
        generator = [a ^ times(b, exp[i]) for a, b in zip(generator + [0], [0] + generator)]
    rest = data + [0] * CHECK
    for i in range(DATA):
        factor = rest[i]
        for j, g in enumerate(generator):
            rest[i + j] ^= times(g, factor)
    return data + rest[DATA:]


def matrix(text):
    """Rows of True (dark) and False."""
    grid = [[None] * SIZE for _ in range(SIZE)]

    def square(row, col, rings):            # nested squares; rings: dark or light from the centre outwards
        r = len(rings) - 1
        for y in range(-r, r + 1):
            for x in range(-r, r + 1):
                if 0 <= row + y < SIZE and 0 <= col + x < SIZE:
                    grid[row + y][col + x] = rings[max(abs(x), abs(y))]

    for row, col in ((3, 3), (3, SIZE - 4), (SIZE - 4, 3)):
        square(row, col, (True, True, False, True, False))
    square(30, 30, (True, False, True))
    for i in range(8, SIZE - 8):
        grid[6][i] = grid[i][6] = i % 2 == 0
    # Level L, mask 0: the 15 format bits from the standard, written twice.
    fmt = [c == "1" for c in "111011111000100"]
    first = [(8, i) for i in (0, 1, 2, 3, 4, 5, 7, 8)] + [(i, 8) for i in (7, 5, 4, 3, 2, 1, 0)]
    second = [(SIZE - 1 - i, 8) for i in range(7)] + [(8, SIZE - 8 + i) for i in range(8)]
    for places in (first, second):
        for (row, col), bit in zip(places, fmt):
            grid[row][col] = bit
    grid[SIZE - 8][8] = True
    bits = "".join(format(c, "08b") for c in _codewords(text))
    at, upward = 0, True
    for right in (c for c in range(SIZE - 1, 0, -2)):
        if right <= 6:
            right -= 1                      # the vertical timing line takes a column
        for row in (range(SIZE - 1, -1, -1) if upward else range(SIZE)):
            for col in (right, right - 1):
                if grid[row][col] is None:
                    bit = at < len(bits) and bits[at] == "1"
                    grid[row][col] = bit != ((row + col) % 2 == 0)
                    at += 1
        upward = not upward
    return grid


def terminal(text):
    """Lines for a terminal: black on white whatever its colours are, two rows of modules per line."""
    edge = 3
    wide = [[False] * (SIZE + 2 * edge)] * edge
    rows = wide + [[False] * edge + r + [False] * edge for r in matrix(text)] + wide
    rows += [[False] * (SIZE + 2 * edge)] * (len(rows) % 2)
    marks = {(False, False): " ", (True, False): "\u2580", (False, True): "\u2584", (True, True): "\u2588"}
    return ["\033[30;107m" + "".join(marks[pair] for pair in zip(a, b)) + "\033[0m"
            for a, b in zip(rows[::2], rows[1::2])]
