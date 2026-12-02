#!/usr/bin/env python3
"""One-off: cut Natural Earth 1:10m land polygons down to UKMTO's area of interest.

  python3 tools/clip_land.py ne_10m_land.geojson map/land.json

Source: https://github.com/nvkelso/natural-earth-vector (public domain).
Output: {"bbox": [...], "polys": [[outer_ring, hole_ring, ...], ...]} with rings as flat
[lon, lat, lon, lat, ...] lists rounded to 0.001 degrees.
"""
import json
import sys

BBOX = (30.0, -3.0, 76.0, 36.0)  # lon_min, lat_min, lon_max, lat_max
TOL = 0.003                       # drop points closer than this (degrees) to the previous kept point


def clip(ring, bbox):
    """Sutherland-Hodgman clip of a closed ring against a rectangle."""
    x0, y0, x1, y1 = bbox
    edges = [(lambda p: p[0] >= x0, lambda a, b: (x0, a[1] + (b[1] - a[1]) * (x0 - a[0]) / (b[0] - a[0]))),
             (lambda p: p[0] <= x1, lambda a, b: (x1, a[1] + (b[1] - a[1]) * (x1 - a[0]) / (b[0] - a[0]))),
             (lambda p: p[1] >= y0, lambda a, b: (a[0] + (b[0] - a[0]) * (y0 - a[1]) / (b[1] - a[1]), y0)),
             (lambda p: p[1] <= y1, lambda a, b: (a[0] + (b[0] - a[0]) * (y1 - a[1]) / (b[1] - a[1]), y1))]
    pts = ring
    for inside, cross in edges:
        if not pts:
            break
        out, prev = [], pts[-1]
        for cur in pts:
            if inside(cur):
                if not inside(prev):
                    out.append(cross(prev, cur))
                out.append(cur)
            elif inside(prev):
                out.append(cross(prev, cur))
            prev = cur
        pts = out
    return pts


def thin(pts):
    out = []
    for x, y in pts:
        if not out or abs(x - out[-1][0]) > TOL or abs(y - out[-1][1]) > TOL:
            out.append((x, y))
    return out


def main(src, dst):
    geo = json.load(open(src))
    polys = []
    for feat in geo["features"]:
        g = feat["geometry"]
        parts = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        for part in parts:
            rings = []
            for ring in part:
                xs, ys = [p[0] for p in ring], [p[1] for p in ring]
                if max(xs) < BBOX[0] or min(xs) > BBOX[2] or max(ys) < BBOX[1] or min(ys) > BBOX[3]:
                    if not rings:
                        break  # outer ring entirely outside: skip the polygon
                    continue
                pts = thin(clip([tuple(p[:2]) for p in ring], BBOX))
                if len(pts) >= 3:
                    rings.append([round(v, 3) for p in pts for v in p])
                elif not rings:
                    break
            if rings:
                polys.append(rings)
    json.dump({"bbox": BBOX, "source": "Natural Earth 1:10m land (public domain)", "polys": polys},
              open(dst, "w"), separators=(",", ":"))
    print(f"{len(polys)} polygons, {sum(len(r) // 2 for p in polys for r in p)} points")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
