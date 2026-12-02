#!/usr/bin/env python3
"""Draw the site icon: the Strait of Hormuz in miniature (Iranian coast above, the Musandam
peninsula rising from below) with a red incident marker in the channel. Writes
docs/favicon.svg, docs/favicon-32.png and docs/apple-touch-icon.png.

  python3 tools/make_icons.py
"""
from pathlib import Path

from PIL import Image, ImageDraw

DOCS = Path(__file__).resolve().parent.parent / "docs"
NAVY, LAND, RED, WHITE = "#14202b", "#dbe5ec", "#d32f2f", "#ffffff"
# 64 x 64 design grid
NORTH = [(0, 0), (64, 0), (64, 12), (54, 15), (44, 13), (34, 17), (24, 16), (12, 21), (0, 23)]
MUSANDAM = [(32, 64), (37, 52), (41, 45), (44, 38), (49, 36), (51, 41), (55, 47), (57, 55), (60, 64)]
DOT = (26, 35)
R_RING, R_DOT = 9, 6.5


def svg():
    pts = lambda p: " ".join(f"{x},{y}" for x, y in p)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
<defs><clipPath id="c"><rect width="64" height="64" rx="14"/></clipPath></defs>
<g clip-path="url(#c)">
<rect width="64" height="64" fill="{NAVY}"/>
<polygon points="{pts(NORTH)}" fill="{LAND}"/>
<polygon points="{pts(MUSANDAM)}" fill="{LAND}"/>
</g>
<circle cx="{DOT[0]}" cy="{DOT[1]}" r="{R_RING}" fill="{WHITE}"/>
<circle cx="{DOT[0]}" cy="{DOT[1]}" r="{R_DOT}" fill="{RED}"/>
</svg>
"""


def png(size, rounded=True):
    s = 8  # supersample
    k = size * s / 64
    img = Image.new("RGBA", (size * s, size * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if rounded:
        d.rounded_rectangle((0, 0, size * s - 1, size * s - 1), radius=14 * k, fill=NAVY)
    else:
        d.rectangle((0, 0, size * s, size * s), fill=NAVY)
    land = Image.new("RGBA", img.size, (0, 0, 0, 0))
    dl = ImageDraw.Draw(land)
    for poly in (NORTH, MUSANDAM):
        dl.polygon([(x * k, y * k) for x, y in poly], fill=LAND)
    mask = Image.new("L", img.size, 0)
    if rounded:
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, size * s - 1, size * s - 1), radius=14 * k, fill=255)
    else:
        mask.paste(255, (0, 0, *img.size))
    img.paste(land, (0, 0), Image.composite(land, Image.new("RGBA", img.size), mask))
    cx, cy = DOT[0] * k, DOT[1] * k
    d.ellipse((cx - R_RING * k, cy - R_RING * k, cx + R_RING * k, cy + R_RING * k), fill=WHITE)
    d.ellipse((cx - R_DOT * k, cy - R_DOT * k, cx + R_DOT * k, cy + R_DOT * k), fill=RED)
    return img.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    DOCS.mkdir(exist_ok=True)
    (DOCS / "favicon.svg").write_text(svg())
    png(32).save(DOCS / "favicon-32.png", optimize=True)
    png(180, rounded=False).save(DOCS / "apple-touch-icon.png", optimize=True)  # iOS rounds the corners itself
    print("wrote favicon.svg, favicon-32.png, apple-touch-icon.png")
