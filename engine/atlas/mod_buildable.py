"""Where to build: the part of the parcel a builder can actually put units on.

Starts from the parcel and takes out, cell by cell on a 1.5 to 5 m grid:
  - a setback strip along every property line,
  - the FEMA 100-year floodplain and floodway, plus a buffer,
  - streams, ponds, lakes and mapped wetlands, plus a buffer,
  - transmission and mapped power lines, plus a buffer,
  - ground steeper than the slope a builder will pad (lidar elevation, USGS 3DEP),
then drops slivers too narrow or too small to hold a building. What is left is grouped into pads, ranked, and each pad
gets a unit count for the report's product. The map colors every cell by the reason it was taken out.

The rules are screening defaults (30 ft from everything, 15% slope), set in RULES and overridable per report with
`atlas run ... --buildable "setback=40,buffer=50,slope=20"`. The site plan and the ordinance set the real numbers.
"""
from __future__ import annotations

import io
import json
import math
import os
from collections import deque

from .core import arc_paths, arc_query, fetch, merc, overpass, qs, simplify, unmerc
from .maps import BASES, H, W, frame_for_rings
from .mod_site import NFHL, NHD, NWI, R, S, TLINES, add_parcel, site_rings

DEP_EXPORT = "https://elevation.nationalmap.gov/arcgis/rest/services/3DEPElevation/ImageServer/exportImage"
FT = 0.3048
SQM_AC = 4046.8564

RULES = {
    "setback_ft": 30,      # off every property line
    "buffer_ft": 30,       # off streams, ponds, wetlands, power lines and the floodplain edge
    "max_slope_pct": 15,   # steepest ground a builder pads without heavy grading
    "steep_pct": 25,       # beyond this, effectively unbuildable
    "min_width_ft": 40,    # narrower strips can't hold a building
    "min_pad_acres": 0.25, # smaller pockets are left as open space
}
RULE_KEYS = {"setback": "setback_ft", "buffer": "buffer_ft", "slope": "max_slope_pct", "steep": "steep_pct", "width": "min_width_ft", "pad": "min_pad_acres"}

# Reason codes, in the order a cell is charged to them (a cell in the setback that is also in the floodplain counts once, as setback)
OK, SETBACK, FLOOD, WATER, POWER, STEEP, SLOPE, SMALL = 1, 2, 3, 4, 5, 6, 7, 8
REASONS = {
    SETBACK: ("Property line setback", "bld-setback", (229, 229, 234, 120)),
    FLOOD: ("100-year floodplain and buffer", "bld-flood", (10, 132, 255, 150)),
    WATER: ("Stream, pond or wetland and buffer", "bld-water", (100, 210, 255, 160)),
    POWER: ("Power line and buffer", "bld-power", (191, 90, 242, 160)),
    STEEP: ("Slope over {steep}%", "bld-steep", (255, 69, 58, 150)),
    SLOPE: ("Slope {slope} to {steep}%", "bld-slope", (255, 159, 10, 140)),
    SMALL: ("Too narrow or small to build", "bld-small", (48, 209, 88, 60)),
    OK: ("Buildable", "bld-ok", (48, 209, 88, 165)),
}
SFHA = {"A", "AE", "AH", "AO", "A99", "AR", "V", "VE"}


def parse_rules(spec: str | dict | None) -> dict:
    """'setback=40,buffer=50,slope=20' (or a dict) on top of the defaults."""
    out = dict(RULES)
    if isinstance(spec, dict):
        items = spec.items()
    else:
        items = (p.split("=", 1) for p in str(spec or "").split(",") if "=" in p)
    for k, v in items:
        k = RULE_KEYS.get(k.strip(), k.strip())
        if k in out:
            try:
                out[k] = float(v)
            except (TypeError, ValueError):
                pass
    return out


# ---------------------------------------------------------------- raster helpers (numpy only)

def _shift(a, dy, dx):
    import numpy as np
    out = np.zeros_like(a)
    h, w = a.shape
    ys, yd = (slice(0, h - dy), slice(dy, h)) if dy >= 0 else (slice(-dy, h), slice(0, h + dy))
    xs, xd = (slice(0, w - dx), slice(dx, w)) if dx >= 0 else (slice(-dx, w), slice(0, w + dx))
    out[yd, xd] = a[ys, xs]
    return out


def dilate(a, r: float):
    """Grow a boolean mask by a disk of radius r cells."""
    import numpy as np
    if r <= 0:
        return a.copy()
    ri = int(math.ceil(r))
    out = a.copy()
    for dy in range(-ri, ri + 1):
        for dx in range(-ri, ri + 1):
            if (dy or dx) and dy * dy + dx * dx <= r * r:
                out |= _shift(a, dy, dx)
    return out.astype(np.bool_)


def erode(a, r: float):
    return ~dilate(~a, r)


def components(a):
    """Label 4-connected regions of a boolean mask: (labels array, sizes list); label 0 is background."""
    import numpy as np
    h, w = a.shape
    lab = np.zeros((h, w), dtype=np.int32)
    sizes = [0]
    flat = a.ravel()
    labf = lab.ravel()
    n = 0
    for start in np.flatnonzero(flat):
        if labf[start]:
            continue
        n += 1
        labf[start] = n
        q, cnt = deque([start]), 0
        while q:
            i = q.popleft()
            cnt += 1
            y, x = divmod(i, w)
            for j, okk in ((i - 1, x > 0), (i + 1, x < w - 1), (i - w, y > 0), (i + w, y < h - 1)):
                if okk and flat[j] and not labf[j]:
                    labf[j] = n
                    q.append(j)
        sizes.append(cnt)
    return lab, sizes


class Grid:
    """A square-celled grid over a Web Mercator box, for burning lon/lat shapes into masks."""

    def __init__(self, bbox, cell_m: float):
        self.x0, self.y0, self.x1, self.y1 = bbox
        self.cell = cell_m
        self.nx = max(8, int(round((self.x1 - self.x0) / cell_m)))
        self.ny = max(8, int(round((self.y1 - self.y0) / cell_m)))

    def px(self, lon, lat):
        x, y = merc(lon, lat)
        return (x - self.x0) / self.cell, (self.y1 - y) / self.cell

    def _img(self):
        from PIL import Image
        return Image.new("L", (self.nx, self.ny), 0)

    @staticmethod
    def _arr(img):
        import numpy as np
        return np.array(img, dtype=np.uint8) > 0

    def polygons(self, ring_sets):
        """ring_sets: one list of rings per feature (Esri order: outer rings clockwise, holes counter-clockwise)."""
        from PIL import ImageDraw
        import numpy as np
        out = np.zeros((self.ny, self.nx), dtype=np.bool_)
        for rings in ring_sets:
            img = self._img()
            dr = ImageDraw.Draw(img)
            outers = [r for r in rings if len(r) >= 3 and _signed(r) <= 0]
            holes = [r for r in rings if len(r) >= 3 and _signed(r) > 0]
            if not outers:  # some sources wind the other way: then every ring is an outer ring
                outers, holes = [r for r in rings if len(r) >= 3], []
            for r in outers:
                dr.polygon([self.px(*p) for p in r], fill=1)
            for r in holes:
                dr.polygon([self.px(*p) for p in r], fill=0)
            out |= self._arr(img)
        return out

    def lines(self, paths):
        from PIL import ImageDraw
        img = self._img()
        dr = ImageDraw.Draw(img)
        for p in paths:
            pts = [self.px(*q) for q in p]
            if len(pts) >= 2:
                dr.line(pts, fill=1, width=1)
            elif pts:
                dr.point(pts[0], fill=1)
        return self._arr(img)


def _signed(r):
    """Shoelace sum in lon/lat: negative for clockwise rings."""
    return sum(r[i][0] * r[(i + 1) % len(r)][1] - r[(i + 1) % len(r)][0] * r[i][1] for i in range(len(r))) / 2


# ---------------------------------------------------------------- sources

def _dem(g: Grid):
    """Lidar elevation (meters) on the grid from the USGS 3DEP image service, or None."""
    import numpy as np
    from PIL import Image
    nx, ny, step = g.nx, g.ny, 1
    while max(nx, ny) > 3800:  # the service caps an export near 4000 px
        step += 1
        nx, ny = math.ceil(g.nx / step), math.ceil(g.ny / step)
    p = {"bbox": f"{g.x0:.2f},{g.y0:.2f},{g.x1:.2f},{g.y1:.2f}", "bboxSR": 3857, "imageSR": 3857, "size": f"{nx},{ny}",
         "format": "tiff", "pixelType": "F32", "interpolation": "RSP_BilinearInterpolation", "compression": "None", "f": "image"}
    try:
        b = fetch(f"{DEP_EXPORT}?{qs(p)}", binary=True, timeout=120, retries=1, ttl=90 * 86400)
        a = np.array(Image.open(io.BytesIO(b)), dtype=np.float32)
    except Exception:
        return None
    if step > 1:
        a = np.repeat(np.repeat(a, step, 0), step, 1)[:g.ny, :g.nx]
    if a.shape != (g.ny, g.nx):
        return None
    a[(a < -1000) | (a > 9000)] = np.nan
    return None if np.isnan(a).all() else a


def _slope_pct(dem, ground_m: float):
    """Percent slope from elevation, smoothed over about 5 m so lidar noise (ditches, curbs, brush) doesn't read as slope."""
    import numpy as np
    z = dem.copy()
    if np.isnan(z).any():
        z[np.isnan(z)] = np.nanmean(z)
    k = max(1, int(round(2.5 / ground_m)))  # box half-width in cells
    for _ in range(2):
        acc = np.zeros_like(z)
        for dy in range(-k, k + 1):
            for dx in range(-k, k + 1):
                acc += np.roll(np.roll(z, dy, 0), dx, 1)
        z = acc / (2 * k + 1) ** 2
    gy, gx = np.gradient(z, ground_m)
    s = np.hypot(gx, gy) * 100
    s[np.isnan(dem)] = np.nan
    return s


def _flood(rings):
    """Floodplain polygons (the 100-year zones and floodway) that touch the parcel, as ring sets."""
    feats = arc_query(f"{NFHL}/28", rings=rings, fields="FLD_ZONE,ZONE_SUBTY,SFHA_TF,STATIC_BFE", geometry=True, timeout=120)
    out = []
    for f in feats:
        a = f["attributes"]
        fz, sub = (a.get("FLD_ZONE") or "").upper(), (a.get("ZONE_SUBTY") or "").upper()
        if fz in SFHA or "FLOODWAY" in sub or a.get("SFHA_TF") == "T":
            out.append(arc_paths(f.get("geometry")))
    return out


def _water(env):
    streams, ponds, wet = [], [], []
    try:
        fl = arc_query(f"{NHD}/6", env=env, fields="gnis_name,fcode,lengthkm", geometry=True, count=1500, timeout=60)
    except Exception:  # USGS is often slow: one more try before giving up on streams
        fl = arc_query(f"{NHD}/6", env=env, fields="gnis_name,fcode,lengthkm", geometry=True, count=1500, timeout=90)
    for f in fl:
        if f["attributes"].get("fcode") == 33400:  # connectors are not water on the ground
            continue
        streams += arc_paths(f.get("geometry"))
    for f in arc_query(f"{NHD}/12", env=env, fields="gnis_name,ftype,areasqkm", geometry=True, count=300, timeout=60):
        ponds.append(arc_paths(f.get("geometry")))
    try:
        for f in arc_query(f"{NWI}/0", env=env, fields="WETLAND_TYPE,ATTRIBUTE,ACRES", geometry=True, count=600, timeout=60):
            t = (f["attributes"].get("WETLAND_TYPE") or "")
            if t.startswith(("Freshwater Pond", "Lake", "Riverine")) or "wetland" in t.lower() or t.startswith("Estuarine"):
                wet.append(arc_paths(f.get("geometry")))
    except Exception:
        pass
    return streams, ponds, wet


def _from_map(ctx, mid, styles):
    """Shapes another module already drew on its map ({style: [paths or ring sets]}), or None when it drew none."""
    m = (ctx["maps"].maps or {}).get(mid) or {}
    out = {s_: [] for s_ in styles}
    for f in m.get("features") or []:
        if f.get("s") in out:
            out[f["s"]].append(f["c"])
    return out if any(out.values()) else None


def _water_or_map(ctx, env):
    """Streams, ponds and wetlands: from the water module's map when it drew them (no second trip to USGS), else asked fresh."""
    got = _from_map(ctx, "water", ("stream", "waterbody", "wetland"))
    if got:
        return [p for paths in got["stream"] for p in paths], got["waterbody"], got["wetland"]
    return _water(env)


def _power(env, c, drawn=None):
    paths, src = [], []
    if drawn:
        paths += [p for ps in drawn["tline"] for p in ps]
        src.append("HIFLD transmission lines")
    try:
        if drawn:
            raise StopIteration
        for f in arc_query(TLINES, point=(c["lon"], c["lat"]), miles=3, fields="VOLTAGE,VOLT_CLASS,OWNER,STATUS,SUB_1,SUB_2,TYPE", geometry=True, count=60, timeout=90):
            paths += arc_paths(f.get("geometry"))
        src.append("HIFLD transmission lines")
    except StopIteration:
        pass
    except Exception:
        pass
    try:
        (w, s), (e, n) = (env[0], env[1]), (env[2], env[3])
        for el in overpass(f'[out:json][timeout:40];way["power"~"^(line|minor_line|cable)$"]({s:.6f},{w:.6f},{n:.6f},{e:.6f});out geom;', timeout=45):
            g = el.get("geometry") or []
            if len(g) >= 2 and (el.get("tags") or {}).get("location") not in ("underground", "underwater"):
                paths.append([[p["lon"], p["lat"]] for p in g])
        src.append("OpenStreetMap power lines")
    except Exception:
        pass
    return paths, src


# ---------------------------------------------------------------- the module

def _where(px, py, cx, cy, span):
    """'north', 'southeast', 'center' for a point relative to the parcel's center (pixel coordinates, y down)."""
    dx, dy = px - cx, cy - py
    if math.hypot(dx, dy) < span * 0.15:
        return "center"
    a = (math.degrees(math.atan2(dy, dx)) + 360) % 360
    return ["east", "northeast", "north", "northwest", "west", "southwest", "south", "southeast"][int((a + 22.5) // 45) % 8]


def _fits(acres: float, ptype: str, zr: dict) -> tuple[str, int | None]:
    """What one pad holds for the report's product: (label, count)."""
    from .derive import BY_TYPE, COVERAGE, PRODUCTS, SQFT_AC
    if ptype in COVERAGE:
        cov, _ = COVERAGE[ptype]
        return "Building, sq ft", int(round(acres * SQFT_AC * cov, -2))
    k = (BY_TYPE.get(ptype) or ["th"])[0]
    P = PRODUCTS[k]
    if k == "sf":
        lot = float(zr.get("min_lot_sqft") or 0) or P["lot_sqft"]
        return P["label"], math.floor(acres * P["eff"] * SQFT_AC / lot)
    return P["label"].split(",")[0], math.floor(acres * P["per_ac"])


def buildable(ctx):
    import numpy as np
    from PIL import Image
    rings = site_rings(ctx)
    if not rings:
        return R("skipped", note="No parcel outline, so there is nothing to lay out.")
    rules = parse_rules(ctx.get("buildable_rules"))
    c = ctx["site"]["center"]
    bb = frame_for_rings(rings)
    k = 1 / math.cos(math.radians(c["lat"]))  # mercator meters per ground meter
    span_m = max(bb[2] - bb[0], bb[3] - bb[1]) / k
    ground = max(1.5, span_m / 900)
    g = Grid(bb, ground * k)
    cell_ac = ground * ground / SQM_AC
    to_cells = lambda ft: ft * FT / ground
    env = [*unmerc(bb[0], bb[1]), *unmerc(bb[2], bb[3])]
    pad = 0.0008  # reach a little past the frame so features just outside still buffer in
    env_w = [env[0] - pad, env[1] - pad, env[2] + pad, env[3] + pad]

    from concurrent.futures import ThreadPoolExecutor
    # Water and power come off the maps the water and power modules already drew; the flood query is the flood module's own, so it reads from the cache
    with ThreadPoolExecutor(4) as ex:
        f_dem, f_fl = ex.submit(_dem, g), ex.submit(_flood, rings)
        f_wa = ex.submit(_water_or_map, ctx, env_w)
        f_pw = ex.submit(_power, env_w, c, _from_map(ctx, "power", ("tline",)))
    missing, sources = [], [S("Site Atlas buildable-area model on this report's parcel")]

    inside = g.polygons([rings])
    if not inside.any():
        return R("error", note="The parcel outline fell outside the analysis grid.")
    core_ = erode(inside, to_cells(rules["setback_ft"]))
    # pad the parcel edge with "outside" so the setback also comes off parcels that run to the frame edge
    core_[[0, -1], :] = False
    core_[:, [0, -1]] = False
    buf = to_cells(rules["buffer_ft"])

    reason = np.zeros(inside.shape, dtype=np.uint8)
    reason[inside] = OK
    reason[inside & ~core_] = SETBACK
    free = lambda: reason == OK

    fl_mask = None
    try:
        fl = f_fl.result()
        if fl:
            fl_mask = g.polygons(fl)
            reason[free() & dilate(fl_mask, buf)] = FLOOD
        sources.append(S("FEMA National Flood Hazard Layer", "https://msc.fema.gov/portal/home"))
    except Exception as e:
        missing.append(f"floodplain ({type(e).__name__})")
    streams = ponds = wet = []
    try:
        streams, ponds, wet = f_wa.result()
        wm = g.lines(streams) | g.polygons(ponds) | g.polygons(wet)
        reason[free() & dilate(wm, buf)] = WATER
        sources += [S("USGS National Hydrography Dataset"), S("US Fish & Wildlife National Wetlands Inventory")]
    except Exception as e:
        missing.append(f"streams and wetlands ({type(e).__name__})")
    pw_paths, pw_src = f_pw.result()
    if pw_paths:
        reason[free() & dilate(g.lines(pw_paths), buf)] = POWER
    if pw_src:
        sources += [S(s) for s in pw_src]
    else:
        missing.append("power lines")
    dem = f_dem.result()
    slope = None
    if dem is not None:
        slope = _slope_pct(dem, ground)
        sl = np.nan_to_num(slope, nan=0)
        reason[free() & (sl > rules["steep_pct"])] = STEEP
        reason[free() & (sl > rules["max_slope_pct"])] = SLOPE
        sources.append(S("USGS 3DEP lidar elevation", "https://www.usgs.gov/3d-elevation-program"))
    else:
        missing.append("slope (the USGS elevation service did not answer)")

    # Drop strips narrower than a building and pockets smaller than a pad
    ok = reason == OK
    opened = dilate(erode(ok, to_cells(rules["min_width_ft"]) / 2), to_cells(rules["min_width_ft"]) / 2) & ok
    lab, sizes = components(opened)
    min_cells = rules["min_pad_acres"] / cell_ac
    keep = [i for i in range(1, len(sizes)) if sizes[i] >= min_cells]
    good = np.isin(lab, keep) if keep else np.zeros_like(ok)
    reason[ok & ~good] = SMALL

    # ---- tallies
    gross_cells = int(inside.sum())
    gross = gross_cells * cell_ac
    parcel_ac = ctx["site"].get("acres_gis") or ctx["site"].get("acres_recorded") or gross
    scale = (parcel_ac / gross) if gross else 1  # report acres on the parcel's own acreage, not the grid's rounding
    tally = {r: int((reason == r).sum()) * cell_ac * scale for r in (OK, SETBACK, FLOOD, WATER, POWER, STEEP, SLOPE, SMALL)}
    net = tally[OK]
    label = lambda r: REASONS[r][0].format(slope=f"{rules['max_slope_pct']:g}", steep=f"{rules['steep_pct']:g}")

    # ---- pads
    ys, xs = np.nonzero(inside)
    pcx, pcy, pspan = xs.mean(), ys.mean(), max(xs.max() - xs.min(), ys.max() - ys.min())
    ptype = ctx.get("type") or "multifamily"
    zr = (ctx.get("research") or {}).get("zoning_rules") or {}
    pads = []
    for i in keep:
        m = lab == i
        py_, px_ = np.nonzero(m)
        my, mx = py_.mean(), px_.mean()
        j = int(np.argmin((py_ - my) ** 2 + (px_ - mx) ** 2))  # the pad's own cell nearest its middle, so the label sits on it
        lon, lat = unmerc(g.x0 + (px_[j] + .5) * g.cell, g.y1 - (py_[j] + .5) * g.cell)
        acres = sizes[i] * cell_ac * scale
        ms_ = float(np.nanmean(slope[m])) if slope is not None else None
        el = dem[m] * 3.28084 if dem is not None else None
        what, n = _fits(acres, ptype, zr)
        pads.append({"acres": round(acres, 2), "slope_pct": round(ms_, 1) if ms_ is not None else None,
                     "elev_ft": [round(float(np.nanmin(el))), round(float(np.nanmax(el)))] if el is not None else None,
                     "where": _where(mx, my, pcx, pcy, pspan), "lon": round(lon, 6), "lat": round(lat, 6), "fits": n, "fits_what": what})
    # best first: size, with flatter ground breaking near-ties
    for p in pads:
        p["score"] = round(p["acres"] * (1.15 - min(1.0, (p["slope_pct"] or 0) / max(1, rules["max_slope_pct"])) * 0.3), 3)
    pads.sort(key=lambda p: -p["score"])
    for n, p in enumerate(pads):
        p["name"] = f"Pad {chr(65 + n)}" if n < 26 else f"Pad {n + 1}"

    # ---- map: aerial, the colored analysis, pads, and the lines that drove the buffers
    ms = ctx["maps"]
    m = ms.new("buildable", "Where to build", bb, "imagery")
    if not m["layers"]:
        ms.maps.pop("buildable")
        m = ms.new("buildable", "Where to build", bb, "light")
    rgba = np.zeros((*reason.shape, 4), dtype=np.uint8)
    for r, (_, _, col) in REASONS.items():
        rgba[reason == r] = col
    im = Image.fromarray(rgba, "RGBA").resize((W, H), Image.NEAREST)
    fn = "buildable-overlay.png"
    im.save(os.path.join(ms.dir, fn))
    m["layers"].append({"name": "Buildable analysis", "file": f"maps/{fn}", "opacity": 1, "on": True, "base": False, "blend": None})
    ms.raster("buildable", "Roads and labels", BASES["transport"], opacity=0.7)
    inview = lambda path: any(env[0] <= x <= env[2] and env[1] <= y <= env[3] for x, y in path)
    for p in streams:
        if inview(p):
            ms.add("buildable", "line", [simplify(p, 0.000008)], style="stream")
    for p in pw_paths:
        if inview(p):
            ms.add("buildable", "line", [simplify(p, 0.000008)], style="tline")
    add_parcel(ms, "buildable", ctx)
    for p in pads[:12]:
        ms.add("buildable", "point", [p["lon"], p["lat"]], style="pad", label=f'{p["name"]}, {p["acres"]:.1f} ac',
               props={k2: v for k2, v in {"Acres": f'{p["acres"]:.2f}', "Average slope": f'{p["slope_pct"]:g}%' if p["slope_pct"] is not None else None,
                                          "Elevation": f'{p["elev_ft"][0]:,} to {p["elev_ft"][1]:,} ft' if p["elev_ft"] else None,
                                          p["fits_what"]: f'{p["fits"]:,}' if p["fits"] is not None else None}.items() if v})
    for r in (OK, SLOPE, STEEP, FLOOD, WATER, POWER, SETBACK, SMALL):
        if tally[r] > 0.005:
            ms.legend("buildable", label(r), REASONS[r][1])

    # ---- the section
    share = net / parcel_ac * 100 if parcel_ac else 0
    rows = [[label(r), f"{tally[r]:,.2f}", f"{tally[r] / parcel_ac * 100:.0f}%"] for r in (SETBACK, FLOOD, WATER, POWER, STEEP, SLOPE, SMALL) if tally[r] > 0.005]
    best = pads[0] if pads else None
    tot_fit = sum(p["fits"] or 0 for p in pads)
    if not pads:
        headline = f"No pad of {rules['min_pad_acres']:g} acres or more clears the setbacks, buffers and slope limit"
    elif len(pads) == 1:
        headline = f"{net:,.1f} of {parcel_ac:,.1f} acres is buildable, in one pad on the {best['where']} of the site" if best["where"] != "center" else \
            f"{net:,.1f} of {parcel_ac:,.1f} acres is buildable, in one pad in the middle of the site"
    else:
        headline = (f"{net:,.1f} of {parcel_ac:,.1f} acres is buildable, in {len(pads)} pads; the best is {best['name']}, "
                    f"{best['acres']:.1f} acres " + ("in the middle" if best["where"] == "center" else f"on the {best['where']} side"))
    top_reason = max(rows, key=lambda r: float(r[1].replace(",", "")))[0].lower() if rows else None
    lede = (f"Every 1 to 5 meter cell of the parcel is tested: {rules['setback_ft']:g} ft off the property lines, {rules['buffer_ft']:g} ft off streams, ponds, wetlands, "
            f"power lines and the 100-year floodplain, and no ground steeper than {rules['max_slope_pct']:g}%. Strips under {rules['min_width_ft']:g} ft wide and pockets under "
            f"{rules['min_pad_acres']:g} acres are dropped. Green is where a builder would put units"
            + (f"; the most land comes off for {top_reason}." if top_reason else "."))
    metrics = [{"label": "Buildable acres", "value": f"{net:,.1f}" if net >= 10 else f"{net:,.2f}", "tone": "good" if share >= 60 else "watch" if share >= 30 else "bad"},
               {"label": "Share of the parcel", "value": f"{share:.0f}%"},
               {"label": "Pads", "value": str(len(pads))}]
    if pads and pads[0]["fits"] is not None:
        metrics.append({"label": f"{pads[0]['fits_what']} that fit" if "sq ft" not in pads[0]["fits_what"] else "Building that fits, sq ft", "value": f"{tot_fit:,}"})
    pad_rows = [[p["name"], f'{p["acres"]:,.2f}', f'{p["slope_pct"]:g}%' if p["slope_pct"] is not None else "–",
                 f'{p["elev_ft"][0]:,}–{p["elev_ft"][1]:,}' if p["elev_ft"] else "–", p["where"].capitalize() if p["where"] != "center" else "Middle",
                 f'{p["fits"]:,}' if p["fits"] is not None else "–"] for p in pads[:12]]
    tables = []
    if pad_rows:
        tables.append({"title": "Buildable pads, best first", "columns": ["Pad", "Acres", "Average slope", "Elevation, ft", "Where", pads[0]["fits_what"]],
                       "numeric": [1, 2, 5], "rows": pad_rows})
    tables.append({"title": "What comes off the parcel", "columns": ["Constraint", "Acres", "Share"], "numeric": [1, 2],
                   "rows": rows + [["Buildable", f"{net:,.2f}", f"{share:.0f}%"]]})
    points = []
    if best:
        points.append(f"Start with {best['name']}: {best['acres']:.1f} acres at about {best['slope_pct']:g}% average slope"
                      + (f", room for about {best['fits']:,} {best['fits_what'].lower()}" if best["fits"] and "sq ft" not in best["fits_what"] else "") + ".")
    if tally[SLOPE] > 0.25:
        points.append(f"{tally[SLOPE]:,.1f} acres sit at {rules['max_slope_pct']:g} to {rules['steep_pct']:g}% slope. A builder can grade some of it with retaining walls, at a cost; it is left out here.")
    if pw_paths and tally[POWER] > 0.01:
        points.append(f"A power line crosses or edges the site. Transmission easements usually run 50 to 150 ft wide, wider than the {rules['buffer_ft']:g} ft used here: check the recorded easement.")
    if tally[WATER] > 0.01:
        points.append(f"Streams and wetlands carry a {rules['buffer_ft']:g} ft buffer here; state and local stream rules can require 50 to 100 ft, and a wetland delineation sets the real line.")
    if fl_mask is not None and tally[FLOOD] > 0.01:
        points.append("Building in the 100-year floodplain is left out entirely. A floodplain permit with fill above the base flood elevation can sometimes recover the fringe, never the floodway.")
    points.append("Roads, stormwater ponds and open space still come out of the green area; the unit counts use typical densities on the buildable land, before the site plan.")
    note = ("Not measured: " + ", ".join(missing) + ".") if missing else None
    data = {"rules": rules, "parcel_acres": round(parcel_ac, 2), "net_acres": round(net, 2), "share_pct": round(share, 1),
            "removed": {REASONS[r][1][4:]: round(tally[r], 2) for r in (SETBACK, FLOOD, WATER, POWER, STEEP, SLOPE, SMALL)},
            "pads": [{k2: v for k2, v in p.items() if k2 != "score"} for p in pads], "cell_m": round(ground, 2), "missing": missing,
            "view": {"headline": headline, "lede": lede, "metrics": metrics[:4], "charts": [], "tables": tables, "points": points}}
    return R("partial" if missing else "done", data=data, sources=sources, note=note)


if __name__ == "__main__":  # quick look on a saved report: python3 -m atlas.mod_buildable reports/<id> [rules]
    import sys
    from .maps import MapSet
    d = sys.argv[1]
    rep = json.load(open(os.path.join(d, "report.json")))
    ms = MapSet(d)
    r = buildable({"site": rep["site"], "maps": ms, "type": rep["meta"].get("project_type"), "research": rep.get("research"),
                   "buildable_rules": sys.argv[2] if len(sys.argv) > 2 else None})
    print(json.dumps({k: v for k, v in r["data"].items() if k != "view"}, indent=1)[:3000])
    print(r["data"].get("view", {}).get("headline"), r.get("note"))
