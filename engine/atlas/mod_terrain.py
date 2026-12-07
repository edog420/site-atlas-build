"""3D terrain: an elevation grid around the site plus an aerial to drape over it.

Elevation comes from the AWS open Terrain Tiles (Terrarium encoding), which carry USGS 3DEP elevation in the US.
The report draws it as a 3D model the reader can turn.
"""
from __future__ import annotations

import io
import math
import os

from .core import compress_image, fetch, merc, unmerc
from .maps import BASES, export
from .mod_site import R, S, site_rings

TILE = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
ORIGIN = 20037508.342789244
N = 112  # grid cells per side


def _tile_xy(mx, my, z):
    n = 2 ** z
    return (mx + ORIGIN) / (2 * ORIGIN) * n, (ORIGIN - my) / (2 * ORIGIN) * n


def terrain(ctx):
    from PIL import Image
    c = ctx["site"]["center"]
    rings = site_rings(ctx)
    cx, cy = merc(c["lon"], c["lat"])
    k = 1 / math.cos(math.radians(c["lat"]))  # mercator meters per ground meter
    half = 800 * k  # at least 0.5 mi each way
    if rings:
        xs, ys = zip(*[merc(x, y) for r in rings for x, y in r])
        half = max(half, (max(xs) - min(xs)) * 0.9, (max(ys) - min(ys)) * 0.9)
    bb = [cx - half, cy - half, cx + half, cy + half]
    ground_m = 2 * half / k
    z = 15 if ground_m < 3000 else 14 if ground_m < 7000 else 13
    tx0, ty0 = _tile_xy(bb[0], bb[3], z)
    tx1, ty1 = _tile_xy(bb[2], bb[1], z)
    X0, Y0, X1, Y1 = int(tx0), int(ty0), int(tx1), int(ty1)
    W, H = (X1 - X0 + 1) * 256, (Y1 - Y0 + 1) * 256
    mos = Image.new("RGB", (W, H))
    for ty in range(Y0, Y1 + 1):
        for tx in range(X0, X1 + 1):
            b = fetch(TILE.format(z=z, x=tx, y=ty), binary=True, timeout=40, retries=2, ttl=180 * 86400)
            mos.paste(Image.open(io.BytesIO(b)).convert("RGB"), ((tx - X0) * 256, (ty - Y0) * 256))
    px = mos.load()

    def elev(fx, fy):  # bilinear, in meters
        x0, y0 = int(fx), int(fy)
        x1, y1 = min(x0 + 1, W - 1), min(y0 + 1, H - 1)
        ax, ay = fx - x0, fy - y0
        def v(x, y):
            r, g, b = px[x, y]
            return r * 256 + g + b / 256 - 32768
        return (v(x0, y0) * (1 - ax) + v(x1, y0) * ax) * (1 - ay) + (v(x0, y1) * (1 - ax) + v(x1, y1) * ax) * ay

    grid = []
    for j in range(N + 1):
        for i in range(N + 1):
            mx = bb[0] + (bb[2] - bb[0]) * i / N
            my = bb[3] - (bb[3] - bb[1]) * j / N
            fx, fy = _tile_xy(mx, my, z)
            grid.append(elev((fx - X0) * 256, (fy - Y0) * 256) * 3.28084)
    lo, hi = min(grid), max(grid)
    if hi - lo < 0.5 or lo < -500:
        return R("unavailable", note="Elevation tiles had no usable data here.")
    # aerial drape
    img = export(BASES["imagery"], bb, size=(1400, 1400))
    out = ctx["maps"].dir
    image = None
    if img:
        b, ext = compress_image(img, quality=80)
        image = f"maps/terrain-0.{ext}"
        with open(os.path.join(out, f"terrain-0.{ext}"), "wb") as f:
            f.write(b)
    norm = lambda lon, lat: [round((merc(lon, lat)[0] - bb[0]) / (bb[2] - bb[0]), 4), round((bb[3] - merc(lon, lat)[1]) / (bb[3] - bb[1]), 4)]
    data = {
        "n": N, "min_ft": round(lo, 1), "max_ft": round(hi, 1), "relief_ft": round(hi - lo),
        "size_ft": round(ground_m * 3.28084), "z": [round((v - lo) * 10) for v in grid],  # tenths of a foot above min
        "image": image, "parcel": [[norm(x, y) for x, y in r] for r in rings] if rings else [],
        "center": norm(c["lon"], c["lat"]), "zoom": z,
    }
    return R(data=data, sources=[S("AWS Terrain Tiles from USGS 3DEP elevation", "https://registry.opendata.aws/terrain-tiles/"),
                                 S("Esri World Imagery", BASES["imagery"])])
