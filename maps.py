"""Draw a small locator map (PNG) for one incident: coastline, nearby ports, a marker,
a nautical-mile scale bar and a regional inset. Coastline: Natural Earth 1:10m (map/land.json)."""
import io
import json
import math
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

LAND_FILE = Path(__file__).resolve().parent / "map" / "land.json"
STYLE_VERSION = "3"  # bump to redraw every map after a style change

W, H = 560, 300   # display size in CSS pixels
OUT = 2           # saved at 2x for sharp screens
SS = 2            # extra supersampling for smooth edges
K = OUT * SS
SPAN_LON = 2.4    # degrees of longitude across the main map
INSET = (40.0, 10.0, 64.0, 31.0)  # lon_min, lat_min, lon_max, lat_max of the regional inset

SEA, LAND, COAST = (214, 228, 236), (247, 247, 244), (150, 170, 184)
GRID, INK, MUTED = (196, 212, 222), (34, 48, 60), (88, 104, 116)
RED, WHITE = (190, 30, 30), (255, 255, 255)

PORTS = [  # name, lat, lon. Strait of Hormuz entries checked against Wikipedia, Dec 2026 (Qeshm, Limah unverified)
    ("Bandar Abbas", 27.196, 56.288), ("Khasab", 26.183, 56.250), ("Bukha", 26.143, 56.153),
    ("Qeshm", 26.95, 56.27), ("Jask", 25.653, 57.782), ("Limah", 25.94, 56.42), ("Dibba", 25.619, 56.273),
    ("Khor Fakkan", 25.333, 56.350), ("Fujairah", 25.122, 56.334), ("Ras al Khaimah", 25.789, 55.943),
    ("Dubai", 25.27, 55.30), ("Abu Dhabi", 24.45, 54.38), ("Sohar", 24.342, 56.730), ("Muscat", 23.59, 58.41),
    ("Bandar Lengeh", 26.559, 54.885), ("Kish", 26.53, 53.98),
    ("Doha", 25.29, 51.53), ("Manama", 26.23, 50.59), ("Ras Tanura", 26.64, 50.16), ("Dammam", 26.43, 50.10),
    ("Bushehr", 28.97, 50.84), ("Kuwait City", 29.37, 47.98), ("Umm Qasr", 30.03, 47.95),
    ("Chabahar", 25.29, 60.64), ("Gwadar", 25.12, 62.32), ("Karachi", 24.86, 67.01), ("Duqm", 19.66, 57.70),
    ("Salalah", 17.02, 54.09), ("Mukalla", 14.54, 49.12), ("Balhaf", 14.006, 48.179), ("Aden", 12.79, 45.03),
    ("Al Mukha", 13.32, 43.25), ("Hodeidah", 14.80, 42.95), ("Djibouti", 11.59, 43.15), ("Berbera", 10.44, 45.01),
    ("Bosaso", 11.28, 49.18), ("Hadibu", 12.65, 54.02), ("Jeddah", 21.49, 39.19), ("Port Sudan", 19.62, 37.22),
    ("Eyl", 7.98, 49.82), ("Mogadishu", 2.04, 45.34), ("Mumbai", 18.94, 72.84),
]


@lru_cache(maxsize=1)
def land():
    data = json.loads(LAND_FILE.read_text())
    out = []
    for poly in data["polys"]:
        rings = [list(zip(r[0::2], r[1::2])) for r in poly]
        xs, ys = [p[0] for p in rings[0]], [p[1] for p in rings[0]]
        out.append(((min(xs), min(ys), max(xs), max(ys)), rings))
    return out


@lru_cache(maxsize=8)
def font(px):
    return ImageFont.load_default(size=px)


def draw_land(d, proj, view, fill, outline=None, width=0):
    x0, y0, x1, y1 = view
    for (bx0, by0, bx1, by1), rings in land():
        if bx1 < x0 or bx0 > x1 or by1 < y0 or by0 > y1:
            continue
        for i, ring in enumerate(rings):
            pts = [proj(lon, lat) for lon, lat in ring]
            if len(pts) >= 3:
                d.polygon(pts, fill=fill if i == 0 else SEA, outline=outline, width=width)


def nice_nm(target):
    for v in (1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500):
        if v >= target:
            return v
    return 1000


def dm(v, pos, neg, width):
    a = abs(v)
    deg, mins = int(a), round((a - int(a)) * 60)
    if mins == 60:
        deg, mins = deg + 1, 0
    return f"{deg:0{width}d}°{mins:02d}'{pos if v >= 0 else neg}"


def pick_span(lat, lon):
    """Zoom out from SPAN_LON until at least one port sits comfortably inside the view."""
    cosl = math.cos(math.radians(lat))
    for span in (SPAN_LON, 4.0, 6.0, 9.0, 14.0):
        half_lon = span / 2 * 0.8
        half_lat = span * cosl * H / W / 2 * 0.8
        if any(abs(plat - lat) < half_lat and abs(plon - lon) < half_lon for _, plat, plon in PORTS):
            return span
    return 14.0


def render(lat, lon):
    """PNG bytes of a map centred on (lat, lon)."""
    w, h = W * K, H * K
    img = Image.new("RGB", (w, h), SEA)
    d = ImageDraw.Draw(img)
    cosl = math.cos(math.radians(lat))
    span = pick_span(lat, lon)
    kp = w / (span * cosl)  # pixels per degree of latitude

    def proj(lo, la):
        return (lo - lon) * cosl * kp + w / 2, h / 2 - (la - lat) * kp

    half_lon, half_lat = w / 2 / (cosl * kp), h / 2 / kp
    view = (lon - half_lon - .5, lat - half_lat - .5, lon + half_lon + .5, lat + half_lat + .5)

    # graticule every 30 minutes, labelled on the left and bottom edges
    f_grid = font(10 * K)
    step = 0.5 if span <= 3 else 1.0 if span <= 7 else 2.0
    la = math.floor((lat - half_lat) / step) * step
    while la <= lat + half_lat:
        y = proj(lon, la)[1]
        d.line([(0, y), (w, y)], fill=GRID, width=K)
        la += step
    lo = math.floor((lon - half_lon) / step) * step
    while lo <= lon + half_lon:
        x = proj(lo, lat)[0]
        d.line([(x, 0), (x, h)], fill=GRID, width=K)
        lo += step

    draw_land(d, proj, view, LAND, COAST, 2 * SS)

    la = math.floor((lat - half_lat) / step) * step
    while la <= lat + half_lat:
        y = proj(lon, la)[1]
        if 14 * K < y < h - 24 * K:
            d.text((4 * K, y - 11 * K), dm(la, "N", "S", 2), fill=MUTED, font=f_grid)
        la += step
    lo = math.floor((lon - half_lon) / step) * step
    while lo <= lon + half_lon:
        x = proj(lo, lat)[0]
        if 60 * K < x < w - 150 * K:
            d.text((x + 3 * K, h - 13 * K), dm(lo, "E", "W", 3), fill=MUTED, font=f_grid)
        lo += step

    # ports, skipping labels that would collide with each other or the marker
    f_port = font(13 * K)
    mx, my = proj(lon, lat)
    taken = [(mx - 26 * K, my - 26 * K, mx + 26 * K, my + 26 * K),
             (w - 118 * K, 0, w, 88 * K)]  # keep clear of the inset
    for name, plat, plon in PORTS:
        px, py = proj(plon, plat)
        if not (6 * K < px < w - 6 * K and 6 * K < py < h - 20 * K):
            continue
        tw = d.textlength(name, font=f_port)
        for bx in (px + 6 * K, px - 6 * K - tw):
            box = (bx - 2 * K, py - 8 * K, bx + tw + 2 * K, py + 8 * K)
            if box[0] > 0 and box[2] < w and not any(box[0] < t[2] and box[2] > t[0] and box[1] < t[3] and box[3] > t[1]
                                                     for t in taken):
                r = 2.5 * K
                d.ellipse((px - r, py - r, px + r, py + r), fill=INK)
                d.text((bx, py - 8 * K), name, fill=INK, font=f_port)
                taken.append(box)
                break

    # incident marker
    for r, col in ((24 * K, (190, 30, 30, 40)), (15 * K, (190, 30, 30, 70))):
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ImageDraw.Draw(overlay).ellipse((mx - r, my - r, mx + r, my + r), fill=col)
        img.paste(overlay, (0, 0), overlay)
    d = ImageDraw.Draw(img)
    r = 7 * K
    d.ellipse((mx - r - 2 * K, my - r - 2 * K, mx + r + 2 * K, my + r + 2 * K), fill=WHITE)
    d.ellipse((mx - r, my - r, mx + r, my + r), fill=RED)

    # scale bar in nautical miles (1 NM = 1 minute of latitude)
    px_per_nm = kp / 60
    nm = nice_nm(90 * K / px_per_nm)
    bar = nm * px_per_nm
    x0, y0 = 14 * K, h - 26 * K
    d.rectangle((x0 - 8 * K, y0 - 18 * K, x0 + bar + 8 * K, y0 + 7 * K), fill=(255, 255, 255))
    d.line([(x0, y0), (x0 + bar, y0)], fill=INK, width=2 * K)
    for x in (x0, x0 + bar / 2, x0 + bar):
        d.line([(x, y0 - 4 * K), (x, y0 + 2 * K)], fill=INK, width=2 * K)
    d.text((x0, y0 - 16 * K), f"{nm} NM", fill=INK, font=font(10 * K))

    # regional inset, top right
    iw, ih = 108 * K, 78 * K
    ix, iy = w - iw - 8 * K, 8 * K
    inset = Image.new("RGB", (iw, ih), SEA)
    di = ImageDraw.Draw(inset)
    ilon0, ilat0, ilon1, ilat1 = INSET
    sx, sy = iw / (ilon1 - ilon0), ih / (ilat1 - ilat0)
    draw_land(di, lambda lo_, la_: ((lo_ - ilon0) * sx, (ilat1 - la_) * sy), INSET, (236, 238, 232))
    bx0, by0 = (view[0] + .5 - ilon0) * sx, (ilat1 - view[3] + .5) * sy
    bx1, by1 = (view[2] - .5 - ilon0) * sx, (ilat1 - view[1] - .5) * sy
    if bx1 - bx0 < 6 * K:
        cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
        bx0, bx1, by0, by1 = cx - 3 * K, cx + 3 * K, cy - 3 * K, cy + 3 * K
    di.rectangle((bx0, by0, bx1, by1), outline=RED, width=2 * K)
    d.rectangle((ix - 2 * K, iy - 2 * K, ix + iw + 2 * K - 1, iy + ih + 2 * K - 1), fill=WHITE)
    img.paste(inset, (ix, iy))

    d.text((w - 78 * K, h - 13 * K), "Natural Earth", fill=MUTED, font=font(8 * K))

    img = img.resize((W * OUT, H * OUT), Image.LANCZOS)
    buf = io.BytesIO()
    img.quantize(colors=128, method=Image.Quantize.MEDIANCUT).save(buf, "PNG", optimize=True)
    return buf.getvalue()
