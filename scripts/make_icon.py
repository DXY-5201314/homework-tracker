from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_png(width: int, height: int, rgba: bytes) -> bytes:
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        raw.extend(rgba[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _dist_to_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    if denom == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
    cx, cy = ax + t * dx, ay + t * dy
    return math.hypot(px - cx, py - cy)


def _rounded_rect_sdf(px: float, py: float, cx: float, cy: float, hw: float, hh: float, r: float) -> float:
    qx = abs(px - cx) - (hw - r)
    qy = abs(py - cy) - (hh - r)
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r


def _blend(dst: tuple[int, int, int, int], src: tuple[int, int, int, int], alpha: float) -> tuple[int, int, int, int]:
    a = max(0.0, min(1.0, alpha)) * (src[3] / 255.0)
    da = dst[3] / 255.0
    out_a = a + da * (1.0 - a)
    if out_a <= 1e-6:
        return (0, 0, 0, 0)
    r = int(round((src[0] * a + dst[0] * da * (1.0 - a)) / out_a))
    g = int(round((src[1] * a + dst[1] * da * (1.0 - a)) / out_a))
    b = int(round((src[2] * a + dst[2] * da * (1.0 - a)) / out_a))
    return (r, g, b, int(round(out_a * 255)))


def render_icon_png(size: int = 64) -> bytes:
    buf = bytearray(size * size * 4)
    # Scale factors relative to 64x64 design grid
    s = size / 64.0
    for y in range(size):
        for x in range(size):
            px, py = (x + 0.5) / s, (y + 0.5) / s
            px_col = (0, 0, 0, 0)

            # Outer indigo rounded square (#4F46E5 -> #6366F1 subtle vertical gradient)
            bg_d = _rounded_rect_sdf(px, py, 32.0, 32.0, 29.0, 29.0, 12.0)
            if bg_d < 1.0:
                t = max(0.0, min(1.0, py / 64.0))
                r = int(round(79 + (99 - 79) * (1.0 - t)))
                g = int(round(70 + (102 - 70) * (1.0 - t)))
                b = int(round(229 + (241 - 229) * (1.0 - t)))
                px_col = _blend(px_col, (r, g, b, 255), 1.0 - max(0.0, bg_d))

            # White clipboard / notebook body
            card_d = _rounded_rect_sdf(px, py, 32.0, 34.0, 16.5, 19.0, 4.0)
            if card_d < 1.0:
                px_col = _blend(px_col, (255, 255, 255, 255), 1.0 - max(0.0, card_d))

            # Top clipboard clasp tab
            clip_d = _rounded_rect_sdf(px, py, 32.0, 15.0, 7.5, 3.6, 2.0)
            if clip_d < 1.0:
                px_col = _blend(px_col, (224, 231, 255, 255), 1.0 - max(0.0, clip_d))

            # Indigo checklist lines inside the card
            for ly, x2 in ((26.0, 41.5), (33.5, 41.5)):
                ld = _dist_to_segment(px, py, 23.0, ly, x2, ly) - 1.6
                if ld < 1.0:
                    px_col = _blend(px_col, (165, 180, 252, 255), 1.0 - max(0.0, ld))

            # Crisp emerald checkmark at bottom-center of card
            cd1 = _dist_to_segment(px, py, 23.5, 42.5, 29.0, 47.5) - 2.2
            cd2 = _dist_to_segment(px, py, 29.0, 47.5, 41.0, 36.5) - 2.2
            cd = min(cd1, cd2)
            if cd < 1.0:
                px_col = _blend(px_col, (16, 185, 129, 255), 1.0 - max(0.0, cd))

            idx = (y * size + x) * 4
            buf[idx : idx + 4] = bytes(px_col)

    return _encode_png(size, size, bytes(buf))


def write_ico(path: Path) -> None:
    sizes = [64, 32]
    pngs = [(sz, render_icon_png(sz)) for sz in sizes]
    # ICONDIR header: reserved=0, type=1 (ICO), count
    header = struct.pack("<HHH", 0, 1, len(pngs))
    offset = 6 + 16 * len(pngs)
    entries = bytearray()
    payload = bytearray()
    for sz, data in pngs:
        w = sz if sz < 256 else 0
        h = sz if sz < 256 else 0
        entries.extend(struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(data), offset))
        payload.extend(data)
        offset += len(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + bytes(entries) + bytes(payload))


def main() -> None:
    out = Path(__file__).resolve().parents[1] / "assets" / "app.ico"
    write_ico(out)
    print(f"Generated {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
