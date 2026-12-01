"""
Liquidity-Pulse - Icon generator

Draws the app icon (a pulse line on a dark rounded tile) with the standard library only
and writes:

  assets/liquidity_pulse.ico   - multi-size Windows icon for the desktop shortcut
  web/favicon.png              - the dashboard tab / app window icon

    python tools/make_icon.py
"""

import math
import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

BG_TOP = (14, 22, 38)
BG_BOTTOM = (8, 12, 22)
LINE = (45, 212, 191)        # teal
GLOW = (45, 212, 191)

# Pulse path in unit coordinates (0..1), left to right.
PULSE = [(0.10, 0.56), (0.30, 0.56), (0.38, 0.44), (0.46, 0.74), (0.56, 0.20),
         (0.65, 0.66), (0.72, 0.52), (0.90, 0.52)]


def _seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    cx, cy = ax + t * dx, ay + t * dy
    return math.hypot(px - cx, py - cy)


def render(size: int) -> bytes:
    """RGBA pixels, row-major."""
    ss = 4                                   # supersampling per axis
    radius = 0.22                            # tile corner radius
    stroke = max(0.045, 1.6 / size)          # half-width of the line
    glow = stroke * 3.2
    pts = [(x, y) for x, y in PULSE]
    out = bytearray()
    for j in range(size):
        for i in range(size):
            acc = [0.0, 0.0, 0.0, 0.0]
            for sj in range(ss):
                for si in range(ss):
                    x = (i + (si + 0.5) / ss) / size
                    y = (j + (sj + 0.5) / ss) / size
                    # rounded square mask
                    qx = max(abs(x - 0.5) - (0.5 - radius), 0.0)
                    qy = max(abs(y - 0.5) - (0.5 - radius), 0.0)
                    if math.hypot(qx, qy) > radius:
                        continue
                    r = BG_TOP[0] + (BG_BOTTOM[0] - BG_TOP[0]) * y
                    g = BG_TOP[1] + (BG_BOTTOM[1] - BG_TOP[1]) * y
                    b = BG_TOP[2] + (BG_BOTTOM[2] - BG_TOP[2]) * y
                    d = min(_seg_dist(x, y, *pts[k], *pts[k + 1]) for k in range(len(pts) - 1))
                    if d < glow:
                        a = (1 - d / glow) ** 2 * 0.35
                        r, g, b = (r + (GLOW[0] - r) * a, g + (GLOW[1] - g) * a,
                                   b + (GLOW[2] - b) * a)
                    if d < stroke:
                        r, g, b = LINE
                    acc[0] += r; acc[1] += g; acc[2] += b; acc[3] += 255
            n = ss * ss
            alpha = acc[3] / n
            if alpha:
                cov = acc[3] / 255
                out += bytes((int(acc[0] / cov), int(acc[1] / cov), int(acc[2] / cov), int(alpha)))
            else:
                out += b"\x00\x00\x00\x00"
    return bytes(out)


def png(size: int, rgba: bytes) -> bytes:
    raw = b"".join(b"\x00" + rgba[y * size * 4:(y + 1) * size * 4] for y in range(size))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def ico(images) -> bytes:
    """ICO container holding PNG-compressed images (supported since Windows Vista)."""
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries, blobs = b"", b""
    for size, data in images:
        dim = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        blobs += data
        offset += len(data)
    return header + entries + blobs


def main() -> None:
    sizes = [16, 24, 32, 48, 64, 128, 256]
    images = [(s, png(s, render(s))) for s in sizes]
    assets = ROOT / "assets"
    assets.mkdir(exist_ok=True)
    (assets / "liquidity_pulse.ico").write_bytes(ico(images))
    (ROOT / "web" / "favicon.png").write_bytes(dict(images)[64])
    print(f"wrote {assets / 'liquidity_pulse.ico'} and web/favicon.png")


if __name__ == "__main__":
    main()
