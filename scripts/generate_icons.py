from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _make_png_aa(width: int, height: int, sample_fn, samples: int = 3) -> bytes:
    """3x3 超采样抗锯齿 PNG 渲染器，确保 iOS 桌面图标边缘平滑锐利。"""
    raw_rows = bytearray()
    inv_s2 = 1.0 / (samples * samples)
    offsets = [(i + 0.5) / samples for i in range(samples)]

    for y in range(height):
        raw_rows.append(0)
        for x in range(width):
            sr = sg = sb = sa = 0.0
            for oy in offsets:
                ny = (y + oy) / height
                for ox in offsets:
                    nx = (x + ox) / width
                    r, g, b, a = sample_fn(nx, ny)
                    sr += r
                    sg += g
                    sb += b
                    sa += a
            raw_rows.extend(
                (
                    int(sr * inv_s2 + 0.5),
                    int(sg * inv_s2 + 0.5),
                    int(sb * inv_s2 + 0.5),
                    int(sa * inv_s2 + 0.5),
                )
            )

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=9)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _dist_seg(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx, vy = bx - ax, by - ay
    wx, wy = px - ax, py - ay
    c1 = vx * wx + vy * wy
    if c1 <= 0:
        return math.hypot(px - ax, py - ay)
    c2 = vx * vx + vy * vy
    if c2 <= c1:
        return math.hypot(px - bx, py - by)
    t = c1 / c2
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


def _icon_sample(nx: float, ny: float) -> tuple[int, int, int, int]:
    # 暖曜石底色 + 右上角琥珀暖光晕 (#1C1917 -> #2C2520)
    glow = max(0.0, 1.0 - math.hypot(nx - 0.82, ny - 0.14) * 1.35)
    t = 0.55 * ny + 0.45 * nx
    bg_r = int(28 * (1 - t) + 42 * t + 52 * (glow ** 1.8))
    bg_g = int(25 * (1 - t) + 35 * t + 26 * (glow ** 1.8))
    bg_b = int(23 * (1 - t) + 31 * t + 12 * (glow ** 1.8))

    # 中心暖琥珀金圆章 (r = 0.23, center = (0.5, 0.42))
    coin_d = math.hypot(nx - 0.5, ny - 0.41)
    if coin_d <= 0.225:
        # 白色 ¥ 矢量线段
        d_v1 = _dist_seg(nx, ny, 0.425, 0.315, 0.50, 0.405)
        d_v2 = _dist_seg(nx, ny, 0.575, 0.315, 0.50, 0.405)
        d_stem = _dist_seg(nx, ny, 0.50, 0.395, 0.50, 0.515)
        d_b1 = _dist_seg(nx, ny, 0.435, 0.432, 0.565, 0.432)
        d_b2 = _dist_seg(nx, ny, 0.435, 0.474, 0.565, 0.474)
        if min(d_v1, d_v2, d_stem, d_b1, d_b2) <= 0.021:
            return (255, 250, 244, 255)
        ct = (ny - 0.18) / 0.46
        cr = int(232 * (1 - ct) + 204 * ct)
        cg = int(130 * (1 - ct) + 92 * ct)
        cb = int(62 * (1 - ct) + 24 * ct)
        return (cr, cg, cb, 255)

    # 底部两条圆角账本摘要线
    if _dist_seg(nx, ny, 0.31, 0.72, 0.69, 0.72) <= 0.024:
        return (246, 244, 239, 215)
    if _dist_seg(nx, ny, 0.37, 0.81, 0.63, 0.81) <= 0.022:
        return (246, 244, 239, 130)

    return (min(255, bg_r), min(255, bg_g), min(255, bg_b), 255)


def main() -> None:
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    (WEB_DIR / "apple-touch-icon.png").write_bytes(_make_png_aa(180, 180, _icon_sample, samples=3))
    (WEB_DIR / "icon-192.png").write_bytes(_make_png_aa(192, 192, _icon_sample, samples=3))
    (WEB_DIR / "icon-512.png").write_bytes(_make_png_aa(512, 512, _icon_sample, samples=2))
    print("Generated anti-aliased iOS & PWA PNG icons in", WEB_DIR)


if __name__ == "__main__":
    main()
