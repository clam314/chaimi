from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

CORNER_RADIUS = 0.24  # 24% 圆角：在 16px 浏览器标签栏清晰可见，在 192/512px 保持温润圆矩比例


def _make_png_aa(width: int, height: int, sample_fn, samples: int = 4) -> bytes:
    """预乘 Alpha 超采样抗锯齿 PNG 渲染器，确保透明圆角在深浅色标签栏下都无黑边毛刺。"""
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
                    if a:
                        sr += r * a
                        sg += g * a
                        sb += b * a
                        sa += a
            if sa <= 0.0:
                raw_rows.extend((0, 0, 0, 0))
            else:
                raw_rows.extend(
                    (
                        min(255, int(sr / sa + 0.5)),
                        min(255, int(sg / sa + 0.5)),
                        min(255, int(sb / sa + 0.5)),
                        min(255, int(sa * inv_s2 + 0.5)),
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


def _rounded_box_sdf(nx: float, ny: float, radius: float) -> float:
    """圆角矩形有符号距离场：< 0 在内部，> 0 在圆角外（透明区）。"""
    half = 0.5 - radius
    qx = max(abs(nx - 0.5) - half, 0.0)
    qy = max(abs(ny - 0.5) - half, 0.0)
    in_d = min(max(abs(nx - 0.5) - half, abs(ny - 0.5) - half), 0.0)
    return math.hypot(qx, qy) + in_d - radius


def _blend(bg: tuple[float, float, float], fg: tuple[int, int, int], alpha: float) -> tuple[int, int, int, int]:
    return (
        min(255, int(bg[0] * (1.0 - alpha) + fg[0] * alpha + 0.5)),
        min(255, int(bg[1] * (1.0 - alpha) + fg[1] * alpha + 0.5)),
        min(255, int(bg[2] * (1.0 - alpha) + fg[2] * alpha + 0.5)),
        255,
    )


def _make_sampler(*, rounded: bool):
    def sample(nx: float, ny: float) -> tuple[int, int, int, int]:
        sdf = -1.0
        if rounded:
            sdf = _rounded_box_sdf(nx, ny, CORNER_RADIUS)
            if sdf > 0.0:
                return (0, 0, 0, 0)

        # 暖曜石底色 + 右上角琥珀暖光晕 (#1C1917 -> #2C2520)
        glow = max(0.0, 1.0 - math.hypot(nx - 0.82, ny - 0.14) * 1.35)
        t = 0.55 * ny + 0.45 * nx
        bg = (
            min(255.0, 28.0 * (1 - t) + 42.0 * t + 52.0 * (glow**1.8)),
            min(255.0, 25.0 * (1 - t) + 35.0 * t + 26.0 * (glow**1.8)),
            min(255.0, 23.0 * (1 - t) + 31.0 * t + 12.0 * (glow**1.8)),
        )

        # 圆角边缘内侧微弱高光描边，保证深色浏览器标签栏下圆角轮廓依然清晰
        if rounded and -0.016 <= sdf <= 0.0:
            rim = (1.0 - abs(sdf) / 0.016) * 0.14
            bg = (
                bg[0] * (1.0 - rim) + 255.0 * rim,
                bg[1] * (1.0 - rim) + 245.0 * rim,
                bg[2] * (1.0 - rim) + 235.0 * rim,
            )

        # 中心暖琥珀金圆章 (r = 0.225, center = (0.5, 0.41))
        coin_d = math.hypot(nx - 0.5, ny - 0.41)
        if coin_d <= 0.225:
            d_v1 = _dist_seg(nx, ny, 0.425, 0.315, 0.50, 0.405)
            d_v2 = _dist_seg(nx, ny, 0.575, 0.315, 0.50, 0.405)
            d_stem = _dist_seg(nx, ny, 0.50, 0.395, 0.50, 0.515)
            d_b1 = _dist_seg(nx, ny, 0.435, 0.432, 0.565, 0.432)
            d_b2 = _dist_seg(nx, ny, 0.435, 0.474, 0.565, 0.474)
            if min(d_v1, d_v2, d_stem, d_b1, d_b2) <= 0.021:
                return (255, 250, 244, 255)
            ct = max(0.0, min(1.0, (ny - 0.18) / 0.46))
            cr = int(232 * (1 - ct) + 204 * ct + 0.5)
            cg = int(130 * (1 - ct) + 92 * ct + 0.5)
            cb = int(62 * (1 - ct) + 24 * ct + 0.5)
            return (cr, cg, cb, 255)

        # 底部两条圆角账本摘要线（不透明合成到底色上，不穿透背景）
        if _dist_seg(nx, ny, 0.31, 0.72, 0.69, 0.72) <= 0.024:
            return _blend(bg, (246, 244, 239), 0.85)
        if _dist_seg(nx, ny, 0.37, 0.81, 0.63, 0.81) <= 0.022:
            return _blend(bg, (246, 244, 239), 0.52)

        return (int(bg[0] + 0.5), int(bg[1] + 0.5), int(bg[2] + 0.5), 255)

    return sample


FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="64" y2="64" gradientUnits="userSpaceOnUse">
      <stop offset="0" stop-color="#1C1917" />
      <stop offset="1" stop-color="#2C2520" />
    </linearGradient>
    <radialGradient id="glow" cx="52" cy="9" r="36" gradientUnits="userSpaceOnUse">
      <stop offset="0" stop-color="#E07A38" stop-opacity="0.28" />
      <stop offset="1" stop-color="#E07A38" stop-opacity="0" />
    </radialGradient>
    <linearGradient id="coin" x1="32" y1="11.5" x2="32" y2="40.8" gradientUnits="userSpaceOnUse">
      <stop offset="0" stop-color="#E8823E" />
      <stop offset="1" stop-color="#CC5C18" />
    </linearGradient>
  </defs>
  <rect width="64" height="64" rx="15.4" fill="url(#bg)" />
  <rect width="64" height="64" rx="15.4" fill="url(#glow)" />
  <rect x="0.5" y="0.5" width="63" height="63" rx="14.9" stroke="#FFF5EB" stroke-opacity="0.14" />
  <circle cx="32" cy="26.2" r="14.4" fill="url(#coin)" />
  <path d="M27.2 20.2 32 25.9l4.8-5.7M32 25.3V33M27.8 27.6h8.4M27.8 30.3h8.4" stroke="#FFFAF4" stroke-width="2.7" stroke-linecap="round" stroke-linejoin="round" />
  <line x1="19.8" y1="46.1" x2="44.2" y2="46.1" stroke="#F6F4EF" stroke-opacity="0.85" stroke-width="3.1" stroke-linecap="round" />
  <line x1="23.7" y1="51.8" x2="40.3" y2="51.8" stroke="#F6F4EF" stroke-opacity="0.52" stroke-width="2.8" stroke-linecap="round" />
</svg>
"""


def main() -> None:
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    # iOS 主屏幕图标按 Apple 规范保持满铺不透明，由系统统一裁切超椭圆，避免四角出现黑边
    (WEB_DIR / "apple-touch-icon.png").write_bytes(_make_png_aa(180, 180, _make_sampler(rounded=False), samples=4))
    # 网页标签栏、书签、桌面 PWA 与 README 使用自带平滑透明圆角的图标
    rounded_sampler = _make_sampler(rounded=True)
    (WEB_DIR / "icon-192.png").write_bytes(_make_png_aa(192, 192, rounded_sampler, samples=4))
    (WEB_DIR / "icon-512.png").write_bytes(_make_png_aa(512, 512, rounded_sampler, samples=3))
    (WEB_DIR / "favicon.svg").write_text(FAVICON_SVG, encoding="utf-8")
    print("Generated anti-aliased rounded web icons & SVG favicon in", WEB_DIR)


if __name__ == "__main__":
    main()
