from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _make_png(width: int, height: int, pixel_fn) -> bytes:
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        for x in range(width):
            r, g, b, a = pixel_fn(x, y, width, height)
            raw_rows.extend((r, g, b, a))

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=9)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _icon_pixel(x: int, y: int, w: int, h: int) -> tuple[int, int, int, int]:
    nx = (x + 0.5) / w
    ny = (y + 0.5) / h

    # Warm emerald gradient background (#0F766E -> #064E3B)
    t = 0.6 * ny + 0.4 * nx
    bg_r = int(16 * (1 - t) + 7 * t)
    bg_g = int(130 * (1 - t) + 84 * t)
    bg_b = int(112 * (1 - t) + 68 * t)

    # Rounded card inner motif (cream ledger card + warm gold coin accent)
    cx, cy = abs(nx - 0.5), abs(ny - 0.5)
    # Ledger card bounds [0.22..0.78, 0.18..0.82] with rounded corner r=0.08
    in_card = False
    card_hw, card_hh, rad = 0.27, 0.31, 0.07
    dx = max(cx - (card_hw - rad), 0.0)
    dy = max(cy - (card_hh - rad), 0.0)
    dist = math.hypot(dx, dy)
    if dist <= rad:
        in_card = True

    if in_card:
        # Gold coin badge near top center of card
        coin_d = math.hypot(nx - 0.5, ny - 0.37)
        if coin_d <= 0.115:
            # ¥ symbol cutout inside gold circle
            in_y_top = abs(ny - 0.345) < 0.045 and abs( abs(nx - 0.5) - (0.375 - ny) * 0.75 ) < 0.014 and ny < 0.375
            in_y_stem = abs(nx - 0.5) < 0.013 and 0.365 <= ny <= 0.435
            in_y_bar1 = abs(ny - 0.388) < 0.010 and abs(nx - 0.5) < 0.042
            in_y_bar2 = abs(ny - 0.412) < 0.010 and abs(nx - 0.5) < 0.042
            if in_y_top or in_y_stem or in_y_bar1 or in_y_bar2:
                return (255, 251, 235, 255)
            return (245, 158, 11, 255)

        # Two clean ledger lines below coin
        if 0.55 <= ny <= 0.585 and abs(nx - 0.5) <= 0.16:
            return (15, 118, 110, 210)
        if 0.64 <= ny <= 0.675 and -0.16 <= (nx - 0.5) <= 0.08:
            return (15, 118, 110, 145)

        return (250, 250, 247, 255)

    return (bg_r, bg_g, bg_b, 255)


def main() -> None:
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    (WEB_DIR / "apple-touch-icon.png").write_bytes(_make_png(180, 180, _icon_pixel))
    (WEB_DIR / "icon-192.png").write_bytes(_make_png(192, 192, _icon_pixel))
    (WEB_DIR / "icon-512.png").write_bytes(_make_png(512, 512, _icon_pixel))
    print("Generated iOS & PWA PNG icons in", WEB_DIR)


if __name__ == "__main__":
    main()
