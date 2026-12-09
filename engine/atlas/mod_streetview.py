"""Street view: Google Street View photos from the road in front of the site, plus a 360° strip the report turns.

How it works:
  1. Roads near the parcel come from Census TIGER (every public road). The road named in the site address comes first,
     then the closest. For each, the point on the road nearest the parcel is the place to stand.
  2. The Street View Static API's metadata call (free) finds the nearest official Google panorama there.
  3. Four photos, 90° each, are taken from that panorama: the first faces the middle of the part of the site you can see
     from the road, then right, behind and left. They are stitched into one 360° cylinder for the report's viewer.
  4. Every photo is checked by eye, in code: not blank, not the grey "no imagery" tile, not all sky or black, the four
     views different from one another, and the stitched seams continuous. A panorama that fails moves on to the next road.

Needs GOOGLE_MAPS_API_KEY (Street View Static API enabled) in the private keys file. Without it the section still gives
a link that opens live Street View at the road in front of the site. The key never lands in report.json.
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import urllib.parse

from .core import arc_query, bbox_of, fetch, grid_in, key
from .mod_site import R, S, site_rings

TIGER = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Transportation/MapServer"
SV = "https://maps.googleapis.com/maps/api/streetview"
FACE = 640  # the Static API's largest free size; fov 90 makes each face exactly a quarter turn
NAMES = ["Facing the site", "Looking right", "Looking back across the road", "Looking left"]
ABBR = {"road": "rd", "street": "st", "drive": "dr", "avenue": "ave", "highway": "hwy", "lane": "ln", "court": "ct", "boulevard": "blvd",
        "parkway": "pkwy", "circle": "cir", "place": "pl", "trail": "trl", "terrace": "ter", "north": "n", "south": "s", "east": "e", "west": "w"}


# ---------------------------------------------------------------- geometry (local meters around the site)

class Local:
    def __init__(self, lon0, lat0):
        self.lon0, self.lat0 = lon0, lat0
        self.kx = 111320 * math.cos(math.radians(lat0))
        self.ky = 110540

    def xy(self, lon, lat):
        return (lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky

    def ll(self, x, y):
        return self.lon0 + x / self.kx, self.lat0 + y / self.ky


def _near_on_seg(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return ax + t * dx, ay + t * dy


def _near_on_lines(px, py, lines):
    best = None
    for ln in lines:
        for (ax, ay), (bx, by) in zip(ln, ln[1:]):
            qx, qy = _near_on_seg(px, py, ax, ay, bx, by)
            d = math.hypot(qx - px, qy - py)
            if best is None or d < best[0]:
                best = (d, qx, qy)
    return best


def bearing(lon1, lat1, lon2, lat2) -> float:
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def compass(h: float) -> str:
    return ["north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest"][int(((h % 360) + 22.5) // 45) % 8]


def _street_key(name: str) -> str:
    w = [ABBR.get(t, t) for t in re.findall(r"[a-z0-9]+", (name or "").lower())]
    return " ".join(w)


def _address_street(ctx) -> str:
    parcels = ctx["site"].get("parcels") or []
    a = (parcels[0].get("address") if parcels else "") or ctx["site"].get("label", "").split(",")[0]
    return _street_key(re.sub(r"^\s*\d+[a-z]?\s+", "", a or "", flags=re.I))


def road_points(ctx, max_m: float = 160) -> list[dict]:
    """Places to stand: the nearest point of each road near the parcel, the address street first."""
    rings = site_rings(ctx)
    c = ctx["site"]["center"]
    L = Local(c["lon"], c["lat"])
    if not rings:
        rings = [[[c["lon"] + dx, c["lat"] + dy] for dx, dy in ((-1e-4, -1e-4), (1e-4, -1e-4), (1e-4, 1e-4), (-1e-4, 1e-4), (-1e-4, -1e-4))]]
    b = bbox_of(rings)
    pad = 0.0025
    env = [b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad]
    ring_xy = [[L.xy(x, y) for x, y in r] for r in rings]
    want = _address_street(ctx)
    found: list[dict] = []
    for lid in (2, 6, 8):  # primary, secondary, local roads
        try:
            feats = arc_query(f"{TIGER}/{lid}", env=env, geometry=True, fields="NAME,MTFCC", ttl=60 * 86400)
        except Exception:
            continue
        for f in feats:
            lines = [[L.xy(x, y) for x, y in p] for p in (f.get("geometry") or {}).get("paths", [])]
            if not lines:
                continue
            # the road point nearest the parcel's edge: test each road vertex and each ring vertex both ways
            best = None
            for ln in lines:
                for px, py in ln:
                    q = _near_on_lines(px, py, ring_xy)
                    if q and (best is None or q[0] < best[0]):
                        best = (q[0], px, py)
            for r in ring_xy:
                for px, py in r[::max(1, len(r) // 200)]:
                    q = _near_on_lines(px, py, lines)
                    if q and (best is None or q[0] < best[0]):
                        best = (q[0], q[1], q[2])
            if not best or best[0] > max_m:
                continue
            lon, lat = L.ll(best[1], best[2])
            name = (f.get("attributes") or {}).get("NAME") or ""
            found.append({"road": name, "lon": round(lon, 6), "lat": round(lat, 6), "dist_m": round(best[0]), "primary": lid != 8,
                          "address_street": bool(want) and _street_key(name) == want})
    # one entry per place (TIGER lists a road under each of its names), the address street first, then the closest
    found.sort(key=lambda r: (not r["address_street"], r["dist_m"], not r["primary"]))
    out: list[dict] = []
    for r in found:
        if any(abs(r["lon"] - o["lon"]) < 2e-4 and abs(r["lat"] - o["lat"]) < 2e-4 for o in out):
            continue
        out.append(r)
    return out[:5]


def aim_point(ctx, lon, lat) -> tuple[float, float]:
    """The middle of the part of the parcel within 200 m of where you stand (what you can see from the road)."""
    rings = site_rings(ctx)
    if not rings:
        c = ctx["site"]["center"]
        return c["lon"], c["lat"]
    L = Local(lon, lat)
    pts = grid_in(rings, 24)
    near = [p for p in pts if math.hypot(*L.xy(*p)) <= 200] or sorted(pts, key=lambda p: math.hypot(*L.xy(*p)))[:12]
    return sum(p[0] for p in near) / len(near), sum(p[1] for p in near) / len(near)


def live_url(*, pano=None, lon=None, lat=None, heading=0.0) -> str:
    q = {"api": "1", "map_action": "pano", "heading": round(heading), "pitch": "0", "fov": "90"}
    if pano:
        q["pano"] = pano
    else:
        q["viewpoint"] = f"{lat},{lon}"
    return "https://www.google.com/maps/@?" + urllib.parse.urlencode(q)


# ---------------------------------------------------------------- the visual check

def _arr(b: bytes):
    import numpy as np
    from PIL import Image
    return np.asarray(Image.open(io.BytesIO(b)).convert("RGB"), dtype=np.float32)


def check_photo(a) -> list[str]:
    """Problems a person would see at a glance. Empty list = looks like a real street photo."""
    import numpy as np
    bad = []
    lum = a.mean(axis=2)
    if a.shape[0] < 200 or a.shape[1] < 200:
        bad.append("too small")
    if lum.std() < 14:
        bad.append("flat, nearly one colour (blank or the grey no-imagery tile)")
    if (lum < 18).mean() > 0.5:
        bad.append("mostly black")
    if (lum > 245).mean() > 0.6:
        bad.append("mostly white (washed out)")
    grey = (np.abs(a[..., 0] - a[..., 1]) < 3) & (np.abs(a[..., 1] - a[..., 2]) < 3) & (np.abs(lum - 228) < 8)
    if grey.mean() > 0.5:
        bad.append("Google's grey 'no imagery' tile")
    # real scenes have detail: edges in at least a fifth of the frame
    gx = np.abs(np.diff(lum, axis=1))
    if (gx > 12).mean() < 0.03:
        bad.append("no detail (blurred or empty)")
    return bad


def stitch(faces, f: float | None = None) -> tuple[bytes, dict]:
    """Four faces 90° apart (any size; f = focal length in pixels, default a 90°-wide face) -> one cylindrical 360° strip (JPEG) and seam measurements."""
    import numpy as np
    from PIL import Image
    fh_, fw = faces[0].shape[:2]
    f = f or fw / 2  # focal length in pixels; fw / 2 is a face exactly 90° wide
    Wd = int(round(2 * math.pi * f))
    Hh = int(2 * min(fh_ / 2, f) * math.cos(math.pi / 4)) - 2  # rows every column can fill
    u = np.arange(Wd) + 0.5
    theta = u / f  # 0 = left edge of face 0 (heading - 45°)
    k = np.minimum((theta // (math.pi / 2)).astype(int), 3)
    phi = theta - k * (math.pi / 2) - math.pi / 4
    x = f * np.tan(phi) + fw / 2
    yc = np.arange(Hh) - Hh / 2 + 0.5
    out = np.zeros((Hh, Wd, 3), np.float32)
    for i in range(4):
        cols = np.where(k == i)[0]
        if not len(cols):
            continue
        X = np.clip(x[cols], 0, fw - 1.001)
        Y = np.clip(yc[:, None] / np.cos(phi[cols])[None, :] + fh_ / 2, 0, fh_ - 1.001)
        x0, y0 = np.floor(X).astype(int), np.floor(Y).astype(int)
        ax, ay = (X - x0)[None, :, None], (Y - y0)[..., None]
        F = faces[i]
        v = (F[y0, x0[None, :]] * (1 - ax) + F[y0, x0[None, :] + 1] * ax) * (1 - ay) + (F[y0 + 1, x0[None, :]] * (1 - ax) + F[y0 + 1, x0[None, :] + 1] * ax) * ay
        out[:, cols] = v
    # seams: the jump across each face boundary against the usual column-to-column change
    lum = out.mean(axis=2)
    step = np.abs(np.diff(lum, axis=1)).mean(axis=0)
    typical = float(np.median(step)) or 1.0
    seams = []
    for i in range(4):
        c = int(round(i * Wd / 4)) % Wd
        jump = float(np.abs(lum[:, c] - lum[:, c - 1]).mean())
        seams.append(round(jump / typical, 2))
    buf = io.BytesIO()
    Image.fromarray(out.clip(0, 255).astype("uint8")).save(buf, "JPEG", quality=84, optimize=True, progressive=True)
    return buf.getvalue(), {"seam_ratio": seams, "typical_step": round(typical, 2), "width": Wd, "height": Hh, "focal": round(f, 1)}


def fit_stitch(arrs) -> tuple[bytes, dict]:
    """Stitch with the focal length that joins the seams best. Google Maps' fov is vertical in a browser and horizontal in the
    Static API, so try both and fine-tune around the better one: the seams themselves say which is right."""
    fh_, fw = arrs[0].shape[:2]
    score = lambda m: sum(m["seam_ratio"])
    best = min((stitch(arrs, f) for f in {fw / 2, fh_ / 2}), key=lambda r: score(r[1]))
    f0 = best[1]["focal"]
    for f in (f0 - 8, f0 - 4, f0 + 4, f0 + 8):
        r = stitch(arrs, f)
        if score(r[1]) < score(best[1]):
            best = r
    return best


def qa_faces(arrs) -> dict:
    import numpy as np
    checks = []
    for i, a in enumerate(arrs):
        bad = check_photo(a)
        checks.append({"what": NAMES[i], "ok": not bad, "issues": bad})
    diffs = [float(np.abs(arrs[i] - arrs[(i + 1) % 4]).mean()) for i in range(4)]
    distinct = min(diffs) > 6
    checks.append({"what": "Four different views", "ok": distinct, "issues": [] if distinct else ["two views are the same picture"]})
    return {"checks": checks, "ok": all(c["ok"] for c in checks)}


# ---------------------------------------------------------------- module

def _meta(k, *, lon=None, lat=None, pano=None, radius=50):
    q = {"source": "outdoor", "radius": radius, "key": k}
    if pano:
        q["pano"] = pano
    else:
        q["location"] = f"{lat},{lon}"
    return json.loads(fetch(f"{SV}/metadata?" + urllib.parse.urlencode(q), ttl=30 * 86400, timeout=30, retries=1))


def _face(k, pano, heading) -> bytes:
    q = {"size": f"{FACE}x{FACE}", "pano": pano, "heading": round(heading % 360, 1), "fov": 90, "pitch": 0, "return_error_code": "true", "key": k}
    return fetch(f"{SV}?" + urllib.parse.urlencode(q), binary=True, ttl=90 * 86400, timeout=40, retries=2)


def streetview(ctx):
    pts = road_points(ctx)
    k = key("GOOGLE_MAPS_API_KEY")
    first = pts[0] if pts else None
    if first:
        alon, alat = aim_point(ctx, first["lon"], first["lat"])
        fallback = live_url(lon=first["lon"], lat=first["lat"], heading=bearing(first["lon"], first["lat"], alon, alat))
    else:
        c = ctx["site"]["center"]
        fallback = live_url(lon=c["lon"], lat=c["lat"])
    base = {"live_url": fallback, "roads": pts}
    srcs = [S("Census TIGER roads", f"{TIGER}")]
    if not pts:
        return R("unavailable", data=base, sources=srcs, note="No public road within 160 m of the parcel.")
    if not k:
        return R("partial", data=base, sources=srcs, note="Street View photos need GOOGLE_MAPS_API_KEY (Street View Static API) in the private keys file. "
                 "The live Street View link works without it.")
    tried = []
    for p in pts:
        try:
            m = _meta(k, lon=p["lon"], lat=p["lat"])
        except Exception as e:
            tried.append({"road": p["road"], "result": f"metadata failed ({type(e).__name__})"})
            continue
        st = m.get("status")
        if st in ("REQUEST_DENIED", "OVER_QUERY_LIMIT", "INVALID_REQUEST"):
            return R("error", data=base, sources=srcs, note=f"Street View API said {st}: {m.get('error_message', '')[:160]}".strip())
        if st != "OK" or not m.get("pano_id"):
            tried.append({"road": p["road"], "result": "no Google imagery within 50 m"})
            continue
        plon, plat = m["location"]["lng"], m["location"]["lat"]
        alon, alat = aim_point(ctx, plon, plat)
        h = bearing(plon, plat, alon, alat)
        try:
            raw = [_face(k, m["pano_id"], h + i * 90) for i in range(4)]
        except Exception as e:
            tried.append({"road": p["road"], "result": f"photos failed ({type(e).__name__})"})
            continue
        r = finish(ctx["maps"].dir, raw, pano=m["pano_id"], lon=m["location"]["lng"], lat=m["location"]["lat"], heading=h, road=p["road"],
                   captured=m.get("date") or "", copyright_=m.get("copyright") or "© Google", aim=(alon, alat), roads=pts, tried=tried, how="Street View Static API")
        if r["status"] == "done":
            return r
        tried.append({"road": p["road"], "result": r["note"]})
    return R("unavailable", data={**base, "tried": tried}, sources=srcs, note="No Google Street View imagery passed the check on the roads by the site.")


def finish(maps_dir, raw, *, pano, lon, lat, heading, road, captured, copyright_, aim, roads, tried, how) -> dict:
    """Check four face photos by eye, stitch them, save them under maps/ and return the section."""
    arrs = [_arr(b) for b in raw]
    if len({a.shape for a in arrs}) != 1:
        return R("error", note="the four photos are different sizes")
    qa = qa_faces(arrs)
    strip, seams = fit_stitch(arrs)
    seam_ok = max(seams["seam_ratio"]) < 4
    qa["checks"].append({"what": "Seamless 360° strip", "ok": seam_ok, "issues": [] if seam_ok else [f"seam jumps {seams['seam_ratio']}"]})
    qa["ok"] = all(c["ok"] for c in qa["checks"])
    if not qa["ok"]:
        return R("error", data={"qa": qa}, note="failed the visual check: " + "; ".join(i for c in qa["checks"] for i in c["issues"]))
    from PIL import Image
    files = []
    for i, a in enumerate(arrs):
        fn = f"streetview-{i}.jpg"
        buf = io.BytesIO()
        Image.fromarray(a.astype("uint8")).save(buf, "JPEG", quality=86, optimize=True, progressive=True)
        with open(os.path.join(maps_dir, fn), "wb") as fh:
            fh.write(buf.getvalue())
        files.append({"file": f"maps/{fn}", "label": NAMES[i], "heading": round((heading + i * 90) % 360), "facing": compass(heading + i * 90)})
    with open(os.path.join(maps_dir, "streetview-360.jpg"), "wb") as fh:
        fh.write(strip)
    dist = round(math.hypot(*Local(lon, lat).xy(*aim)))
    url = live_url(pano=pano, heading=heading)
    data = {
        "pano_id": pano, "lon": round(lon, 6), "lat": round(lat, 6), "road": road, "heading": round(heading), "facing": compass(heading),
        "captured": captured, "copyright": copyright_, "aim_m": dist, "photos": files, "how": how,
        "pano360": {"file": "maps/streetview-360.jpg", **seams, "start_heading": round((heading - 45) % 360, 2)},
        "live_url": url, "qa": qa, "tried": tried, "roads": roads,
    }
    return R(data=data, sources=[S(f"Google Street View, captured {captured}" if captured else "Google Street View", url), S("Census TIGER roads", TIGER)])


# ---------------------------------------------------------------- capture through the Claude app's browser (no key)
#
# Google shows Street View to a person's browser but not to a cloud server, so without an API key Claude captures it in the
# Claude app's built-in browser on the owner's computer, the same way it reads RPR:
#   atlas streetview plan <dir>                      -> where to stand and the URL to open first
#   (open it, read the pano id and position from the address bar, capture date from the page)
#   atlas streetview faces <dir> --pano ID --at LAT,LON   -> the four URLs to screenshot (90° each, UI hidden)
#   atlas streetview import <dir> --pano ID --at LAT,LON --road "..." --captured "Feb 2026" f0 f1 f2 f3

def _ctx_for(d):
    from .maps import MapSet
    rep = json.load(open(os.path.join(d, "report.json")))
    site = dict(rep["site"])
    site.setdefault("parcels", (rep.get("sections", {}).get("overview", {}).get("data") or {}).get("parcels") or [])
    ms = MapSet(d)
    return rep, {"site": site, "maps": ms}


def cli_plan(d):
    _, ctx = _ctx_for(d)
    pts = road_points(ctx)
    for p in pts:
        a = aim_point(ctx, p["lon"], p["lat"])
        p["open"] = live_url(lon=p["lon"], lat=p["lat"], heading=bearing(p["lon"], p["lat"], *a))
    print(json.dumps({"stand_at": pts}, indent=1))


def cli_faces(d, pano, at):
    _, ctx = _ctx_for(d)
    lat, lon = (float(v) for v in at.split(","))
    a = aim_point(ctx, lon, lat)
    h = bearing(lon, lat, *a)
    print(json.dumps({"heading": round(h), "faces": [live_url(pano=pano, heading=(round(h) + i * 90) % 360) for i in range(4)]}, indent=1))


def cli_import(d, pano, at, road, captured, files):
    from .check import run_checks
    from .core import now_iso, save_json
    from .reliability import annotate
    rep, ctx = _ctx_for(d)
    lat, lon = (float(v) for v in at.split(","))
    a = aim_point(ctx, lon, lat)
    h = round(bearing(lon, lat, *a))  # the faces were taken at this heading (cli_faces rounds the same way)
    raw = [open(f, "rb").read() for f in files]
    r = finish(ctx["maps"].dir, raw, pano=pano, lon=lon, lat=lat, heading=h, road=road, captured=captured, copyright_="© Google",
               aim=a, roads=road_points(ctx), tried=[], how="Captured in the Claude app's browser")
    for c in (r.get("data") or {}).get("qa", {}).get("checks", []):
        print(f"  {'ok  ' if c['ok'] else 'FAIL'} {c['what']}" + (f": {'; '.join(c['issues'])}" if c["issues"] else ""))
    if r["status"] != "done":
        print(f"street view: {r['note']}")
        return 4
    rep["sections"]["streetview"] = r
    rep.setdefault("catalog", {})["streetview"] = {"group": "Site", "title": "Street view"}
    rep["meta"]["updated"] = now_iso()
    annotate(rep)
    rep["checks"] = run_checks(rep)
    save_json(os.path.join(d, "report.json"), rep, separators=(",", ":"))
    print(f"street view: saved 4 photos and the 360° strip, seams {r['data']['pano360']['seam_ratio']}")
    return 0
