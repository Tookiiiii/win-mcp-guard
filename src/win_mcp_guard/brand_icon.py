from __future__ import annotations

import functools
import io
import math
from PIL import Image, ImageDraw


def render_four_point_star_image(
    size: int = 256,
    *,
    top_rgb: tuple[int, int, int] = (6, 182, 212),      # Cyan 500 (#06B6D4)
    mid_rgb: tuple[int, int, int] = (34, 211, 238),     # Cyan 400 (#22D3EE)
    bot_rgb: tuple[int, int, int] = (45, 212, 191),     # Teal 400 (#2DD4BF)
    glow_rgb: tuple[int, int, int] | None = (165, 243, 252),  # Subtle inner highlight
) -> Image.Image:
    """Render an antialiased, supersampled cyan 4-point star icon (Gemini/AGY aesthetic)."""
    scale = 2 if size >= 128 else 4
    hi = size * scale
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    px = img.load()
    assert px is not None

    cx = (hi - 1) / 2.0
    cy = (hi - 1) / 2.0
    radius = hi * 0.455
    # Astroid-like concave 4-point star exponent (~0.56 matches Gemini's sleek curved star)
    exp = 0.56
    feather = 1.6 / radius

    for y in range(hi):
        ny = abs((y - cy) / radius)
        ny_e = ny ** exp
        t_y = y / max(1, hi - 1)
        for x in range(hi):
            nx = abs((x - cx) / radius)
            val = (nx ** exp) + ny_e
            if val > 1.0 + feather:
                continue

            # Smooth analytical antialiasing along star contour
            if val <= 1.0 - feather:
                alpha = 255
            else:
                frac = max(0.0, min(1.0, (1.0 + feather - val) / (2.0 * feather)))
                alpha = int(round(frac * 255))
            if alpha <= 0:
                continue

            # Diagonal cyan-to-aqua gradient
            t = max(0.0, min(1.0, 0.55 * t_y + 0.45 * (x / max(1, hi - 1))))
            if t < 0.5:
                u = t * 2.0
                r = top_rgb[0] + (mid_rgb[0] - top_rgb[0]) * u
                g = top_rgb[1] + (mid_rgb[1] - top_rgb[1]) * u
                b = top_rgb[2] + (mid_rgb[2] - top_rgb[2]) * u
            else:
                u = (t - 0.5) * 2.0
                r = mid_rgb[0] + (bot_rgb[0] - mid_rgb[0]) * u
                g = mid_rgb[1] + (bot_rgb[1] - mid_rgb[1]) * u
                b = mid_rgb[2] + (bot_rgb[2] - mid_rgb[2]) * u

            # Subtle luminous center sparkle
            if glow_rgb is not None:
                dist = math.hypot(nx, ny)
                if dist < 0.42:
                    w = ((1.0 - dist / 0.42) ** 2) * 0.42
                    r = r * (1.0 - w) + glow_rgb[0] * w
                    g = g * (1.0 - w) + glow_rgb[1] * w
                    b = b * (1.0 - w) + glow_rgb[2] * w

            px[x, y] = (int(r), int(g), int(b), alpha)

    return img.resize((size, size), Image.Resampling.LANCZOS)


@functools.lru_cache(maxsize=1)
def get_brand_png_bytes() -> bytes:
    img = render_four_point_star_image(256)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


@functools.lru_cache(maxsize=1)
def get_brand_ico_bytes() -> bytes:
    img = render_four_point_star_image(256)
    buf = io.BytesIO()
    img.save(buf, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (256, 256)])
    return buf.getvalue()


def render_tray_star_icon(state: str = "ok") -> Image.Image:
    """Crisp 64x64 4-point star icon for the Windows System Tray with semantic state tint."""
    palettes = {
        "ok": ((6, 182, 212), (34, 211, 238), (45, 212, 191), (165, 243, 252)),       # Cyan star
        "readonly": ((2, 132, 199), (56, 189, 248), (125, 211, 252), (224, 242, 254)),  # Sky blue star
        "pending": ((217, 119, 6), (245, 158, 11), (251, 191, 36), (254, 243, 199)),    # Amber star
        "killed": ((185, 28, 28), (239, 68, 68), (248, 113, 113), (254, 202, 202)),     # Crimson star
    }
    top_c, mid_c, bot_c, glow_c = palettes.get(state, palettes["ok"])
    return render_four_point_star_image(64, top_rgb=top_c, mid_rgb=mid_c, bot_rgb=bot_c, glow_rgb=glow_c)


CYAN_STAR_SVG_DATA_URI = (
    "data:image/svg+xml,"
    "%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%2028%2028'%3E"
    "%3Cdefs%3E%3ClinearGradient%20id='g'%20x1='2'%20y1='2'%20x2='26'%20y2='26'%20gradientUnits='userSpaceOnUse'%3E"
    "%3Cstop%20offset='0%25'%20stop-color='%2306B6D4'/%3E"
    "%3Cstop%20offset='52%25'%20stop-color='%2322D3EE'/%3E"
    "%3Cstop%20offset='100%25'%20stop-color='%232DD4BF'/%3E"
    "%3C/linearGradient%3E%3C/defs%3E"
    "%3Cpath%20d='M14%201.8C15.2%209.4%2018.6%2012.8%2026.2%2014C18.6%2015.2%2015.2%2018.6%2014%2026.2C12.8%2018.6%209.4%2015.2%201.8%2014C9.4%2012.8%2012.8%209.4%2014%201.8Z'%20fill='url(%23g)'/%3E"
    "%3C/svg%3E"
)
