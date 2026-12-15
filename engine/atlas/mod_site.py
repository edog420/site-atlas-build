"""Site modules: the land itself and the rules on it."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
import math
import re
import time
from collections import Counter

from .core import (arc_paths, arc_query, sale_price, bbox_of, centroid as cen, dist_to_paths_mi, dist_to_rings_mi, envelope, get_json, grid_in, hav_mi,
                   overpass, pmap, point_in_rings, ring_area_acres, simplify, unmerc)
from .maps import BASES, frame, frame_for_rings
from . import zoning_cache

NFHL = "https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer"
NHD = "https://hydro.nationalmap.gov/arcgis/rest/services/nhd/MapServer"
NWI = "https://fwspublicservices.wim.usgs.gov/wetlandsmapservice/rest/services/Wetlands/MapServer"
CONTOURS = "https://carto.nationalmap.gov/arcgis/rest/services/contours/MapServer"
HUD = "https://services.arcgis.com/VTyQ9soqVukalItT/arcgis/rest/services"


def R(status="done", data=None, sources=None, note=None):
    return {"status": status, "data": data or {}, "sources": sources or [], "note": note}


def S(name, url=None, as_of=None):
    return {"name": name, "url": url, "asOf": as_of}


def site_rings(ctx):
    return ctx["site"]["rings"] or []


def add_parcel(ms, mid, ctx, style="parcel"):
    for r in site_rings(ctx):
        ms.add(mid, "polygon", [r], style=style)
    ms.legend(mid, "Site", style)


# ---------------------------------------------------------------- overview

def overview(ctx):
    site, ms = ctx["site"], ctx["maps"]
    rings = site_rings(ctx)
    c = site["center"]
    bb = frame_for_rings(rings) if rings else frame(c["lon"], c["lat"], 0.25)
    aerial = ctx["reg"].get("aerial_image")
    m = ms.new("site", "Site", bb, "imagery", base_url=aerial) if aerial else ms.new("site", "Site", bb, "imagery")
    if aerial and not m["layers"]:
        ms.maps.pop("site"); ms.new("site", "Site", bb, "imagery")
    ms.raster("site", "Roads and labels", BASES["transport"], opacity=0.9)
    add_parcel(ms, "site", ctx)
    # Context frame: 2 miles
    ms.new("vicinity", "Vicinity", frame(c["lon"], c["lat"], 1.6), "streets")
    ms.add("vicinity", "point", [c["lon"], c["lat"]], style="site-pin", label="Site")
    for r in rings:
        ms.add("vicinity", "polygon", [r], style="parcel")
    parcels = [{k: v for k, v in p.items() if k != "rings"} for p in site["parcels"]]
    tot_land = sum(float(p.get("land_value") or 0) for p in parcels)
    tot_val = sum(float(p.get("total_value") or 0) for p in parcels)
    acres = site.get("acres_recorded") or site.get("acres_gis")
    data = {
        "parcels": parcels,
        "acres": acres, "acres_gis": site.get("acres_gis"),
        "land_value": tot_land or None, "total_value": tot_val or None,
        "value_per_acre": round(tot_val / acres) if tot_val and acres else None,
        "census": site.get("census"),
    }
    src = parcels[0].get("source") if parcels else "Parcels"
    src_url = (parcels[0].get("source_url") if parcels else None) or ctx["st"].get("parcels", {}).get("url")
    down = next((p.get("unavailable") for p in parcels if p.get("unavailable")), None)
    if down:  # the county's parcel server failed: say so, so a missing owner and outline read as an outage, not as "no parcel here"
        return R("partial", data=data, sources=[S(src, src_url), S("Esri World Imagery"), S("US Census TIGERweb")],
                 note=f"The parcel source ({', '.join(down)}) did not respond when this report ran, so the owner, outline and values are missing. "
                      "Re-run the report later to fill them in.")
    return R(data=data, sources=[S(src, src_url), S("Esri World Imagery"), S("US Census TIGERweb")])


# ---------------------------------------------------------------- jurisdiction

def jurisdiction(ctx):
    c, reg = ctx["site"]["center"], ctx["reg"]
    out, src = {}, []
    mun = reg.get("municipal")
    if mun:
        try:
            f = arc_query(mun["url"], point=(c["lon"], c["lat"]), fields="*")
            out["municipality"] = (f[0]["attributes"].get(mun.get("field", "CITY")) if f else None) or "Unincorporated"
            src.append(S("County municipal boundaries", mun["url"]))
        except Exception:
            pass
    if "municipality" not in out:
        pl = (ctx["site"]["census"].get("place") or {}).get("name")
        out["municipality"] = pl or "Unincorporated"
    fd = reg.get("fire_district")
    if fd:
        try:
            f = arc_query(fd["url"], point=(c["lon"], c["lat"]))
            if f:
                a = f[0]["attributes"]
                out["fire_district"] = next((str(v) for k, v in a.items() if isinstance(v, str) and k.upper() not in ("GLOBALID",)), None)
        except Exception:
            pass
    out["county"] = ctx["site"]["county"] + " County"
    out["state"] = ctx["site"]["state"]
    return R(data=out, sources=src or [S("US Census TIGERweb places")])


# ---------------------------------------------------------------- topography

DEP_SAMPLES = "https://elevation.nationalmap.gov/arcgis/rest/services/3DEPElevation/ImageServer/getSamples"


def _elev_many(pts):
    """Elevation in feet for many points: one 3DEP getSamples call per 300 points (seconds), else EPQS one by one (minutes)."""
    import json as _j
    from .core import fetch, qs as _qs
    out = [None] * len(pts)
    try:
        for i in range(0, len(pts), 300):
            chunk = pts[i:i + 300]
            body = _qs({"geometry": _j.dumps({"points": [[round(x, 6), round(y, 6)] for x, y in chunk], "spatialReference": {"wkid": 4326}}),
                        "geometryType": "esriGeometryMultipoint", "returnFirstValueOnly": "true",
                        "interpolation": "RSP_BilinearInterpolation", "f": "json"}).encode()
            j = _j.loads(fetch(DEP_SAMPLES, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=90, retries=1, ttl=90 * 86400))
            for smp in j.get("samples") or []:
                try:
                    v = float(smp["value"])
                    if v > -1000:
                        out[i + int(smp["locationId"])] = round(v * 3.28084, 1)
                except (TypeError, ValueError, KeyError):
                    pass
    except Exception:
        pass
    miss = [k for k, v in enumerate(out) if v is None]
    if miss and len(miss) <= len(pts):
        for k, v in zip(miss, pmap(_epqs, [pts[k] for k in miss], 10)):
            out[k] = v
    return out


def _epqs(pt):
    try:
        j = get_json(f"https://epqs.nationalmap.gov/v1/json?x={pt[0]:.6f}&y={pt[1]:.6f}&units=Feet&wkid=4326&includeDate=false",
                     timeout=30, retries=2, ttl=90 * 86400)
        v = float(j.get("value"))
        return v if v > -1000 else None
    except Exception:
        return None


def topography(ctx):
    rings, ms, reg = site_rings(ctx), ctx["maps"], ctx["reg"]
    c = ctx["site"]["center"]
    if not rings:
        rings = [[[c["lon"] - 0.001, c["lat"] - 0.001], [c["lon"] + 0.001, c["lat"] - 0.001], [c["lon"] + 0.001, c["lat"] + 0.001], [c["lon"] - 0.001, c["lat"] + 0.001]]]
    pts = grid_in(rings, 9)
    elev = _elev_many(pts)
    samples = [(p, e) for p, e in zip(pts, elev) if e is not None]
    if not samples:
        return R("unavailable", note="Elevation service did not answer.")
    zs = [e for _, e in samples]
    # Slope between neighbouring samples
    slopes = []
    for i, (p, e) in enumerate(samples):
        for q, f in samples[i + 1:]:
            d_ft = hav_mi(p[1], p[0], q[1], q[0]) * 5280
            if 0 < d_ft < 260:
                slopes.append(abs(e - f) / d_ft * 100)
    slopes.sort()
    gentle = round(100 * sum(1 for s in slopes if s <= 15) / len(slopes)) if slopes else None
    lo = min(samples, key=lambda s: s[1]); hi = max(samples, key=lambda s: s[1])
    bb = frame_for_rings(rings)
    ms.new("topo", "Topography", bb, "topo")
    hs = reg.get("hillshade_image")
    if hs:
        ms.raster("topo", "Lidar hillshade", hs, opacity=0.55, blend="multiply")
    else:
        ms.raster("topo", "Hillshade", BASES["hillshade"], opacity=0.45, blend="multiply")
    contours_src = "USGS 3DEP contours"
    cr = reg.get("contours")
    drew = False
    if cr:
        try:
            env = [*unmerc(bb[0], bb[1]), *unmerc(bb[2], bb[3])]
            feats = arc_query(cr["url"], env=env, geometry=True, fields=cr.get("field", "*"), count=4000, timeout=90)
            for f in feats:
                z = f["attributes"].get(cr.get("field", "")) if cr.get("field") else None
                major = z is not None and float(z) % (cr.get("interval_ft", 5) * 5) == 0  # every fifth line is an index contour
                for p in arc_paths(f.get("geometry")):
                    ms.add("topo", "line", [simplify(p, 0.000008)], style="contour-major" if major else "contour", label=f"{int(z)}′" if major and z is not None else None,
                           props={"z": float(z)} if z is not None else None)
            drew = bool(feats)
            contours_src = f"{ctx['site']['county']} County lidar contours ({cr.get('interval_ft', 5)} ft)"
        except Exception:
            drew = False
    if not drew:
        ms.raster("topo", "Contours", CONTOURS, opacity=0.9)
    add_parcel(ms, "topo", ctx)
    ms.add("topo", "point", list(hi[0]), style="spot-high", label=f"{hi[1]:,.0f} ft")
    ms.add("topo", "point", list(lo[0]), style="spot-low", label=f"{lo[1]:,.0f} ft")
    ms.legend("topo", "High point", "spot-high"); ms.legend("topo", "Low point", "spot-low")
    if reg.get("slope_image"):
        ms.new("slope", "Slope", bb, "light")
        ms.raster("slope", "Percent slope", reg["slope_image"], opacity=0.8)
        add_parcel(ms, "slope", ctx)
    # Cross-section along the long axis (W-E or S-N) through the center
    x0, y0, x1, y1 = bbox_of(rings)
    horiz = (x1 - x0) * math.cos(math.radians(c["lat"])) >= (y1 - y0)
    line = [(x0 + (x1 - x0) * i / 24, c["lat"]) if horiz else (c["lon"], y0 + (y1 - y0) * i / 24) for i in range(25)]
    prof = _elev_many(line)
    profile = [{"d": round(hav_mi(line[0][1], line[0][0], p[1], p[0]) * 5280), "z": round(z, 1)} for p, z in zip(line, prof) if z is not None]
    data = {
        "min_ft": round(min(zs)), "max_ft": round(max(zs)), "relief_ft": round(max(zs) - min(zs)),
        "mean_ft": round(sum(zs) / len(zs)), "samples": len(zs),
        "slope_median_pct": round(slopes[len(slopes) // 2], 1) if slopes else None,
        "slope_p90_pct": round(slopes[int(len(slopes) * .9)], 1) if slopes else None,
        "gentle_share_pct": gentle,
        "steep_share_pct": round(100 * sum(1 for s in slopes if s > 25) / len(slopes)) if slopes else None,
        "buildable_acres_est": round((ctx["site"].get("acres_gis") or ctx["site"].get("acres_recorded") or 0) * (gentle or 0) / 100, 1) if gentle is not None else None,
        "profile": profile, "profile_axis": "west to east" if horiz else "south to north",
        "high": {"lon": hi[0][0], "lat": hi[0][1], "ft": round(hi[1])}, "low": {"lon": lo[0][0], "lat": lo[0][1], "ft": round(lo[1])},
    }
    return R(data=data, sources=[S("USGS 3DEP 1 m elevation (EPQS)", "https://epqs.nationalmap.gov"), S(contours_src), S("USGS National Map topo")])


# ---------------------------------------------------------------- flood

ZONE_NAMES = {
    "A": "100-year flood, no base elevation", "AE": "100-year flood, base elevation set", "AO": "100-year shallow flooding",
    "AH": "100-year ponding", "VE": "Coastal high hazard", "X": "Outside the 100-year flood", "D": "Undetermined risk",
}


def flood_zone_at(x: float, y: float, feats: list) -> str:
    """The flood zone at a point. Where zones overlap (panel edges, map revisions) the stricter one governs:
    floodway, then the 100-year zone, then the 500-year zone, else minimal risk."""
    best = (0, "X (minimal)")
    for f in feats:
        if not point_in_rings(x, y, arc_paths(f.get("geometry"))):
            continue
        a = f["attributes"]
        fz, sub = a.get("FLD_ZONE") or "X", (a.get("ZONE_SUBTY") or "").upper()
        if "FLOODWAY" in sub:
            z = (3, f"{fz} floodway")
        elif fz != "X":
            z = (2, fz)
        elif "0.2" in sub:
            z = (1, "X (500-year)")
        else:
            continue
        if z[0] > best[0]:
            best = z
    return best[1]


def flood(ctx):
    rings, ms = site_rings(ctx), ctx["maps"]
    c = ctx["site"]["center"]
    # FEMA answers slowly (5-12 s a call): start the lookups that don't depend on each other now, so the calls below hit the cache
    PPx = "https://hazards.fema.gov/arcgis/rest/services/PrelimPending"
    _pre = ThreadPoolExecutor(3)
    _pre.submit(arc_query, f"{NFHL}/3", point=(c["lon"], c["lat"]), fields="FIRM_PAN,EFF_DATE,PANEL_TYP")
    for _u in (f"{PPx}/Pending_NFHL/MapServer/0", f"{PPx}/Prelim_NFHL/MapServer/0"):
        _pre.submit(arc_query, _u, point=(c["lon"], c["lat"]), fields="*", timeout=40, ttl=7 * 86400)
    _pre.shutdown(wait=False)
    feats, src_name, layer, err = None, "FEMA National Flood Hazard Layer", f"{NFHL}/28", None
    for attempt in range(3):
        try:
            feats = arc_query(layer, rings=rings, fields="FLD_ZONE,ZONE_SUBTY,SFHA_TF,STATIC_BFE", geometry=True, timeout=120) if rings \
                else arc_query(layer, point=(c["lon"], c["lat"]), fields="FLD_ZONE,ZONE_SUBTY,SFHA_TF,STATIC_BFE", geometry=True, timeout=120)
            break
        except Exception as e:
            err = e
            time.sleep(3 * (attempt + 1))
    if feats is None and ctx["reg"].get("flood_layer"):
        try:
            layer = ctx["reg"]["flood_layer"]
            feats = arc_query(layer, rings=rings, fields="*", geometry=True, timeout=120) if rings \
                else arc_query(layer, point=(c["lon"], c["lat"]), fields="*", geometry=True, timeout=120)
            src_name = f"{ctx['site']['county']} County copy of FEMA flood zones"
        except Exception as e:
            err = e
    if feats is None:
        return R("error", note=f"FEMA flood service did not answer ({err}). Run again, or check msc.fema.gov.")
    pts = grid_in(rings, 14) if rings else [(c["lon"], c["lat"])]
    tally = Counter(flood_zone_at(x, y, feats) for x, y in pts)
    n = len(pts)
    shares = [{"zone": k, "pct": round(v * 100 / n, 1)} for k, v in tally.most_common()]
    sfha = round(sum(s["pct"] for s in shares if not s["zone"].startswith("X")), 1)
    bfe = sorted({f["attributes"].get("STATIC_BFE") for f in feats if (f["attributes"].get("STATIC_BFE") or -9999) > -9999})
    panel = {}
    try:
        p = arc_query(f"{NFHL}/3", point=(c["lon"], c["lat"]), fields="FIRM_PAN,EFF_DATE,PANEL_TYP")
        if p:
            # panels from two counties can overlap at a line (Knox site returned a stale Blount panel first):
            # prefer the site's county, then the newest effective date
            fips = str(ctx["site"].get("county_fips") or "")
            p.sort(key=lambda f: (not str(f["attributes"].get("FIRM_PAN") or "").startswith(fips) if fips else False,
                                  -(f["attributes"].get("EFF_DATE") or 0) if isinstance(f["attributes"].get("EFF_DATE"), (int, float)) else 0))
            a = p[0]["attributes"]
            eff = a.get("EFF_DATE")
            panel = {"panel": a.get("FIRM_PAN"), "effective": time.strftime("%Y-%m-%d", time.gmtime(eff / 1000)) if isinstance(eff, (int, float)) else eff}
    except Exception:
        pass
    # New maps on the way? FEMA publishes preliminary (proposed) and pending (adopted, not yet effective) studies separately.
    upcoming = None
    PP = "https://hazards.fema.gov/arcgis/rest/services/PrelimPending"
    try:
        for stage, url, fld in (("pending", f"{PP}/Pending_NFHL/MapServer/0", "EFF_DATE"), ("preliminary", f"{PP}/Prelim_NFHL/MapServer/0", "PRELM_ISSUE_DATE")):
            hit = arc_query(url, point=(c["lon"], c["lat"]), fields="*", timeout=40, ttl=7 * 86400)
            if hit:
                a = hit[0]["attributes"]
                d = a.get(fld)
                upcoming = {"stage": stage, "date": time.strftime("%Y-%m-%d", time.gmtime(d / 1000)) if isinstance(d, (int, float)) else d, "study": a.get("DFIRM_ID")}
                break
        if upcoming is None:
            upcoming = {"stage": "none"}
    except Exception:
        upcoming = None  # could not check
    bb = frame_for_rings(rings, pad=0.9, min_miles=0.3) if rings else frame(c["lon"], c["lat"], 0.5)
    ms.new("flood", "Flood zones", bb, "imagery")
    ms.raster("flood", "Roads", BASES["transport"], opacity=0.7)
    if not ms.raster("flood", "FEMA flood zones", NFHL, layers="show:28", opacity=0.75):
        # vector fallback
        try:
            e0 = unmerc(bb[0], bb[1]); e1 = unmerc(bb[2], bb[3])
            for f in arc_query(f"{NFHL}/28", env=[*e0, *e1], fields="FLD_ZONE,ZONE_SUBTY", geometry=True, timeout=90):
                a = f["attributes"]
                if a["FLD_ZONE"] == "X" and "0.2" not in (a.get("ZONE_SUBTY") or ""):
                    continue
                st = "flood-way" if "FLOODWAY" in (a.get("ZONE_SUBTY") or "").upper() else "flood-500" if a["FLD_ZONE"] == "X" else "flood-100"
                ms.add("flood", "polygon", [simplify(r, 0.00001) for r in arc_paths(f.get("geometry"))], style=st,
                       props={"n": "Floodway" if st == "flood-way" else "500-year flood zone" if st == "flood-500" else f"Zone {a['FLD_ZONE']} (100-year)"})
        except Exception:
            pass
    ms.legend("flood", "100-year (Zone A, AE)", "flood-100"); ms.legend("flood", "Floodway", "flood-way"); ms.legend("flood", "500-year", "flood-500")
    # Base flood elevation lines (NFHL layer 16): most AE zones carry the elevation on these lines, not on the zone
    bfe_lines = []
    if sfha > 0 or any(s["zone"] in ("A", "AE", "AH", "AO") for s in shares):
        try:
            e0 = unmerc(bb[0], bb[1]); e1 = unmerc(bb[2], bb[3])
            edge = rings[0][:: max(1, len(rings[0]) // 16)] if rings else [(c["lon"], c["lat"])]
            for f in arc_query(f"{NFHL}/16", env=[*e0, *e1], fields="ELEV,LEN_UNIT,V_DATUM", geometry=True, timeout=90):
                el = f["attributes"].get("ELEV")
                ps = arc_paths(f.get("geometry"))
                if el is None or el <= -9999 or not ps:
                    continue
                d_ft = min(dist_to_paths_mi(x, y, ps) for x, y in edge) * 5280
                datum = f["attributes"].get("V_DATUM") or ""
                bfe_lines.append({"ft": el, "dist_ft": round(d_ft), "datum": datum})
                ms.add("flood", "line", [simplify(p, 0.00001) for p in ps], style="bfe", label=f"Base flood elevation {el:,.0f} ft",
                       props={"Elevation": f"{el:,.1f} ft", "Datum": datum or None, "From site": f"{d_ft:,.0f} ft"})
            if bfe_lines:
                ms.legend("flood", "Base flood elevation line", "bfe")
        except Exception:
            pass
    near = sorted({round(b["ft"], 1) for b in bfe_lines if b["dist_ft"] <= 600})
    if not bfe and near:
        bfe = near
    add_parcel(ms, "flood", ctx)
    data = {"shares": shares, "sfha_pct": sfha, "in_sfha": sfha > 0, "bfe_ft": bfe, "firm": panel, "upcoming_maps": upcoming,
            "bfe_lines": sorted(bfe_lines, key=lambda b: b["dist_ft"])[:6],
            "zone_names": {k: v for k, v in ZONE_NAMES.items()}}
    return R(data=data, sources=[S(src_name, "https://msc.fema.gov/portal/home", panel.get("effective"))])


# ---------------------------------------------------------------- water, streams, wetlands

def water(ctx):
    rings, ms = site_rings(ctx), ctx["maps"]
    c = ctx["site"]["center"]
    out, src = {}, [S("USGS National Hydrography Dataset"), S("US Fish & Wildlife National Wetlands Inventory")]
    # The federal services are slow (USGS can take 45 s for an empty answer): ask everything at once, wait at most ~2.5 min
    from concurrent.futures import ThreadPoolExecutor, wait
    bb = frame_for_rings(rings, pad=1.6, min_miles=0.6) if rings else frame(c["lon"], c["lat"], 0.6)
    env = [*unmerc(bb[0], bb[1]), *unmerc(bb[2], bb[3])]
    pool = ThreadPoolExecutor(6)
    q_streams = pool.submit(arc_query, f"{NHD}/6", point=(c["lon"], c["lat"]), miles=1.0, fields="gnis_name,ftype,fcode,lengthkm", geometry=True, timeout=90)
    q_wb = pool.submit(arc_query, f"{NHD}/12", point=(c["lon"], c["lat"]), miles=1.5, fields="gnis_name,ftype,areasqkm", count=20, timeout=90)
    q_wl = pool.submit(arc_query, f"{NWI}/0", rings=rings, fields="WETLAND_TYPE,ATTRIBUTE,ACRES", geometry=False, timeout=90) if rings \
        else pool.submit(arc_query, f"{NWI}/0", point=(c["lon"], c["lat"]), miles=0.1, fields="WETLAND_TYPE,ATTRIBUTE,ACRES")
    asks = {"wetland": (f"{NWI}/0", "WETLAND_TYPE,ATTRIBUTE,ACRES", 600), "waterbody": (f"{NHD}/12", "gnis_name,ftype,areasqkm", 300),
            "stream": (f"{NHD}/6", "gnis_name,fcode,lengthkm", 1500)}
    futs = {k: pool.submit(arc_query, u, env=env, fields=fl, geometry=True, count=n, timeout=60) for k, (u, fl, n) in asks.items()}
    wait([q_streams, q_wb, q_wl, *futs.values()], timeout=150)
    pool.shutdown(wait=False, cancel_futures=True)
    def res(f):
        if not f.done():
            raise TimeoutError("no answer in time")
        return f.result()
    try:
        fl = res(q_streams)
        items = []
        for f in fl:
            paths = arc_paths(f.get("geometry"))
            d = dist_to_paths_mi(c["lon"], c["lat"], paths)
            if rings:
                d = min(d, min(dist_to_paths_mi(x, y, paths) for x, y in rings[0][::max(1, len(rings[0]) // 12)]))
            items.append({"name": f["attributes"].get("gnis_name") or "Unnamed stream", "miles": round(d, 2),
                          "crosses": any(point_in_rings(p[0], p[1], rings) for path in paths for p in path[::3]) if rings else False})
        items.sort(key=lambda i: i["miles"])
        named = {}
        for i in items:
            k = named.setdefault(i["name"], dict(i))
            k["crosses"] = k["crosses"] or i["crosses"]  # any segment of that stream crossing counts
        out["streams"] = list(named.values())[:6]
        out["stream_on_site"] = any(i["crosses"] for i in items)
        out["nearest_stream_ft"] = round(items[0]["miles"] * 5280) if items else None
    except Exception as e:
        out["streams_error"] = str(e)
    try:
        wb = res(q_wb)
        out["waterbodies"] = [w for w in ({"name": f["attributes"].get("gnis_name") or "Pond", "acres": round((f["attributes"].get("areasqkm") or 0) * 247.1, 1)} for f in wb)
                              if w["acres"] >= 0.1][:8]
    except Exception:
        pass
    try:
        wl = res(q_wl)
        out["wetlands_on_site"] = [{"type": f["attributes"].get("WETLAND_TYPE"), "code": f["attributes"].get("ATTRIBUTE")} for f in wl]
    except Exception:
        out["wetlands_on_site"] = None
    ms.new("water", "Water and streams", bb, "light")
    # Draw the water as shapes, so each stream, pond and wetland can be clicked. Fall back to the agencies' pictures.
    drawn = {"wetland": 0, "waterbody": 0, "stream": 0}
    px, py = (env[2] - env[0]) * 0.05, (env[3] - env[1]) * 0.05
    box = (env[0] - px, env[1] - py, env[2] + px, env[3] + py)
    clip = lambda rr: [r for r in (clip_ring(simplify(r, 0.000015), box) for r in rr) if len(r) >= 3]
    got = {k: (f.result() if f.done() and not f.exception() else []) for k, f in futs.items()}
    for f in got["wetland"]:
        rr = clip((f.get("geometry") or {}).get("rings") or [])
        if rr:
            a = f["attributes"]
            ms.add("water", "polygon", rr, style="wetland", label=a.get("WETLAND_TYPE") or "Wetland",
                   props=attr_props({"Type": a.get("WETLAND_TYPE"), "Code": a.get("ATTRIBUTE"), "Acres": round(a["ACRES"], 2) if a.get("ACRES") else None}))
            drawn["wetland"] += 1
    for f in got["waterbody"]:
        rr = clip((f.get("geometry") or {}).get("rings") or [])
        if rr:
            a = f["attributes"]
            ms.add("water", "polygon", rr, style="waterbody", label=a.get("gnis_name") or "Pond or lake",
                   props=attr_props({"Name": a.get("gnis_name"), "Acres": round((a.get("areasqkm") or 0) * 247.1, 1) or None}))
            drawn["waterbody"] += 1
    for f in got["stream"]:
        ps = arc_paths(f.get("geometry"))
        if ps:
            a = f["attributes"]
            kind = {46003: "Intermittent stream", 46006: "Perennial stream", 46007: "Ephemeral stream", 55800: "River centerline", 33600: "Canal or ditch", 33400: "Connector"}.get(a.get("fcode"), "Stream")
            ms.add("water", "line", [simplify(p, 0.000015) for p in ps], style="stream", label=a.get("gnis_name") or kind,
                   props=attr_props({"Name": a.get("gnis_name"), "Type": kind if kind != "Stream" else None, "Length": f'{a["lengthkm"] * 0.621371:.2f} mi' if a.get("lengthkm") else None}))
            drawn["stream"] += 1
    if not drawn["wetland"]:
        ms.raster("water", "Wetlands", NWI, opacity=0.65)
    if not drawn["stream"] and not drawn["waterbody"]:
        ms.raster("water", "Streams and water bodies", NHD, layers="show:6,9,12", opacity=1)
    add_parcel(ms, "water", ctx)
    ms.legend("water", "Stream or river", "stream")
    if drawn["waterbody"]:
        ms.legend("water", "Pond or lake", "waterbody")
    ms.legend("water", "Wetland", "wetland")
    return R(data=out, sources=src)


def clip_ring(ring: list, box: tuple) -> list:
    """Sutherland-Hodgman: cut a polygon ring to a lon/lat box so shapes that run for miles stay small."""
    x0, y0, x1, y1 = box
    for edge in range(4):
        out, n = [], len(ring)
        if not n:
            break
        inside = [lambda p: p[0] >= x0, lambda p: p[0] <= x1, lambda p: p[1] >= y0, lambda p: p[1] <= y1][edge]
        def cut(a, b):
            if edge < 2:
                xc = x0 if edge == 0 else x1
                t = (xc - a[0]) / ((b[0] - a[0]) or 1e-12)
                return [xc, a[1] + t * (b[1] - a[1])]
            yc = y0 if edge == 2 else y1
            t = (yc - a[1]) / ((b[1] - a[1]) or 1e-12)
            return [a[0] + t * (b[0] - a[0]), yc]
        for i in range(n):
            a, b = ring[i - 1], ring[i]
            if inside(b):
                if not inside(a):
                    out.append(cut(a, b))
                out.append(b)
            elif inside(a):
                out.append(cut(a, b))
        ring = out
    return [[round(x, 6), round(y, 6)] for x, y in ring]


_SKIP_ATTR = re.compile(r"objectid|^fid$|shape|globalid|guid|^gis|created|edited|last_?ed|^st_|_id$|^id$|legacy|enabled|active|owned|datum|prj|project|^lifecycle|subtype|ancillary|update|upelev|downelev|symbol|rotation|^x$|^y$", re.I)
_BLANK = {"unknown", "unk", "n/a", "na", "none", "null", "<null>", "-1", "0", "other"}
_NAMES = {"facilityid": "ID", "installdate": "Installed", "install_date": "Installed", "yearinstalled": "Installed", "diameter": "Diameter (in)",
          "pipesize": "Diameter (in)", "pipe_size": "Diameter (in)", "size": "Size", "material": "Material", "pipematerial": "Material",
          "wallmat": "Wall", "mhtype": "Type", "manufactur": "Maker", "manufacturer": "Maker", "manufyear": "Year made", "outlets": "Outlets",
          "staticpres": "Static pressure (psi)", "hydrantnum": "Number", "watertype": "Carries", "datasource": "Mapped from",
          "creekcross": "Crosses a creek", "depth": "Depth (ft)", "invertelev": "Invert elevation (ft)", "rimelev": "Rim elevation (ft)",
          "verticallocation": "Location", "operator": "Operator", "ref": "Number", "colour": "Color", "flow_capacity": "Flow (gpm)"}
_FIRST = ("name", "type", "diameter", "pipesize", "size", "material", "installdate", "manufyear", "staticpres", "outlets", "mhtype", "wallmat", "depth")


def attr_props(attrs: dict, limit: int = 7) -> dict:
    """The few fields worth showing when someone clicks a map feature: no ids or blanks, plain names, dates as dates."""
    items = []
    for k, v in (attrs or {}).items():
        if v is None or _SKIP_ATTR.search(k) or str(v).strip().lower() in _BLANK:
            continue
        if isinstance(v, (int, float)) and v > 1e11 and re.search(r"date|time|install|year", k, re.I):
            v = time.strftime("%Y", time.gmtime(v / 1000)) if "year" in k.lower() else time.strftime("%Y-%m-%d", time.gmtime(v / 1000))
        if isinstance(v, str) and re.fullmatch(r"\d{4}-01-01", v):
            v = v[:4]
        if isinstance(v, float):
            v = round(v, 2)
        kl = k.lower()
        nice = _NAMES.get(kl) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", k).replace("_", " ").strip().capitalize()
        rank = next((i for i, f in enumerate(_FIRST) if kl.startswith(f)), len(_FIRST))
        items.append((rank, nice, v))
    out = {}
    for _, nice, v in sorted(items, key=lambda t: t[0]):
        if nice not in out:
            out[nice] = v
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- soils (USDA)

def soils(ctx):
    rings = site_rings(ctx)
    c = ctx["site"]["center"]
    if rings:
        wkt = "POLYGON((" + ",".join(f"{x} {y}" for x, y in rings[0]) + "))"
    else:
        wkt = f"POINT({c['lon']} {c['lat']})"
    sql = f"""
    SELECT mu.mukey, mu.musym, mu.muname, c.comppct_r, c.compname, c.hydgrp, c.drainagecl, c.slope_r,
      (SELECT TOP 1 interphrc FROM cointerp i WHERE i.cokey=c.cokey AND i.mrulename='ENG - Septic Tank Absorption Fields' AND i.ruledepth=0) AS septic,
      (SELECT TOP 1 interphrc FROM cointerp i WHERE i.cokey=c.cokey AND i.mrulename='ENG - Dwellings With Basements' AND i.ruledepth=0) AS basements,
      (SELECT TOP 1 interphrc FROM cointerp i WHERE i.cokey=c.cokey AND i.mrulename='ENG - Small Commercial Buildings' AND i.ruledepth=0) AS commercial
    FROM mapunit mu INNER JOIN component c ON c.mukey=mu.mukey AND c.majcompflag='Yes'
    WHERE mu.mukey IN (SELECT DISTINCT mukey FROM SDA_Get_Mukey_from_intersection_with_WktWgs84('{wkt}'))
    """
    try:
        j = get_json("https://sdmdataaccess.sc.egov.usda.gov/Tabular/post.rest", data=json.dumps({"query": sql, "format": "JSON+COLUMNNAME"}).encode(),
                     headers={"Content-Type": "application/json"}, timeout=90, ttl=30 * 86400)
    except Exception as e:
        return R("error", note=f"USDA soils did not answer ({e}).")
    rows = j.get("Table") or []
    if len(rows) < 2:
        return R("unavailable", note="No soil survey data here.")
    data = [dict(zip(rows[0], r)) for r in rows[1:]]
    # area share per map unit from a grid
    units = {}
    for d in data:
        u = units.setdefault(d["mukey"], {"symbol": d["musym"], "name": d["muname"], "components": []})
        u["components"].append({k: d[k] for k in ("compname", "comppct_r", "hydgrp", "drainagecl", "slope_r", "septic", "basements", "commercial")})
    try:
        pts = grid_in(rings, 10) if rings else [(c["lon"], c["lat"])]
        sample = pts[:: max(1, len(pts) // 25)]
        def mk(p):
            q = f"SELECT mukey FROM SDA_Get_Mukey_from_intersection_with_WktWgs84('POINT({p[0]} {p[1]})')"
            r = get_json("https://sdmdataaccess.sc.egov.usda.gov/Tabular/post.rest", data=json.dumps({"query": q, "format": "JSON"}).encode(),
                         headers={"Content-Type": "application/json"}, timeout=60, ttl=30 * 86400)
            return (r.get("Table") or [[None]])[0][0]
        keys = pmap(mk, sample, 8)
        cnt = Counter(k for k in keys if k)
        for k, u in units.items():
            u["pct"] = round(cnt.get(k, 0) * 100 / max(1, len(keys)))
    except Exception:
        pass
    ul = sorted(units.values(), key=lambda u: -(u.get("pct") or 0))
    return R(data={"units": ul}, sources=[S("USDA NRCS Soil Survey (SSURGO)", "https://websoilsurvey.nrcs.usda.gov")])


# ---------------------------------------------------------------- hazards and environment

def hazards(ctx):
    c = ctx["site"]["center"]
    out, src = {}, []
    try:
        f = arc_query("https://services.arcgis.com/XG15cJAlne2vxtgt/arcgis/rest/services/National_Risk_Index_Census_Tracts/FeatureServer/0",
                      point=(c["lon"], c["lat"]), fields="*", ttl=30 * 86400)
        if f:
            a = f[0]["attributes"]
            hz = {"AVLN": "Avalanche", "CFLD": "Coastal flood", "CWAV": "Cold wave", "DRGT": "Drought", "ERQK": "Earthquake", "HAIL": "Hail",
                  "HWAV": "Heat wave", "HRCN": "Hurricane", "ISTM": "Ice storm", "LNDS": "Landslide", "LTNG": "Lightning", "RFLD": "River flood",
                  "SWND": "Strong wind", "TRND": "Tornado", "TSUN": "Tsunami", "VLCN": "Volcano", "WFIR": "Wildfire", "WNTW": "Winter weather"}
            per = []
            for k, name in hz.items():
                s = a.get(f"{k}_RISKS")
                r = a.get(f"{k}_RISKR")
                if s is not None and s > 0:
                    per.append({"hazard": name, "score": round(s, 1), "rating": r})
            per.sort(key=lambda x: -x["score"])
            out["nri"] = {"score": round(a.get("RISK_SCORE") or 0, 1), "rating": a.get("RISK_RATNG"), "resilience": a.get("RESL_RATNG"),
                          "social_vulnerability": a.get("SOVI_RATNG"), "top": per[:6]}
            src.append(S("FEMA National Risk Index (census tract)", "https://hazards.fema.gov/nri"))
    except Exception as e:
        out["nri_error"] = str(e)
    ls = ctx["st"].get("landslides")
    if ls:
        try:
            f = arc_query(ls["url"], point=(c["lon"], c["lat"]), miles=1.0, fields="*", geometry=True, count=200)
            pts = []
            for x in f:
                g = x.get("geometry") or {}
                if "x" in g:
                    pts.append(round(hav_mi(c["lat"], c["lon"], g["y"], g["x"]), 2))
            out["landslides_1mi"] = len(f)
            out["nearest_landslide_mi"] = min(pts) if pts else None
            src.append(S(ls["source"] + " landslide inventory", ls["url"]))
        except Exception:
            pass
    return R(data=out, sources=src)


def environment(ctx):
    c = ctx["site"]["center"]
    try:
        f = arc_query("https://services.arcgis.com/cJ9YHowT8TU7DUyn/arcgis/rest/services/FRS_INTERESTS/FeatureServer/0",
                      point=(c["lon"], c["lat"]), miles=1.0, fields="PRIMARY_NAME,PGM_SYS_ACRNM,INTEREST_TYPE,ACTIVE_STATUS,LATITUDE83,LONGITUDE83,FAC_URL",
                      count=500, timeout=90)
    except Exception as e:
        return R("error", note=f"EPA facility registry did not answer ({e}).")
    # Only programs that bear on a site's environmental risk. State inventories (NC-FITS), drinking-water systems and the like are counted, not listed.
    flag = {"SEMS": "Superfund (EPA cleanup)", "ACRES": "Brownfield", "RCRAINFO": "Hazardous waste (RCRA)", "TRIS": "Toxics release (TRI)",
            "NPDES": "Water discharge permit (NPDES)", "AIR": "Air permit", "ICIS": "Enforcement case (ICIS)", "UST": "Underground storage tank",
            "LUST": "Leaking underground tank"}
    sites = {}
    for x in f:
        a = x["attributes"]
        key = a.get("PRIMARY_NAME")
        d = hav_mi(c["lat"], c["lon"], a.get("LATITUDE83") or c["lat"], a.get("LONGITUDE83") or c["lon"])
        s = sites.setdefault(key, {"name": key, "miles": round(d, 2), "programs": set(), "url": a.get("FAC_URL")})
        s["miles"] = min(s["miles"], round(d, 2))  # one facility, many program records: keep its closest location
        prog = a.get("PGM_SYS_ACRNM") or ""
        if prog in flag:
            s["programs"].add(flag[prog])
    every = sorted(sites.values(), key=lambda s: s["miles"])
    lst = [s for s in every if s["programs"]]
    for s in lst:
        s["programs"] = sorted(s["programs"])
    worry = ("Superfund", "Brownfield", "Hazardous waste", "Toxics release", "Leaking")
    concern = [s for s in lst if any(p.startswith(worry) for p in s["programs"])]
    for s in every:
        s["programs"] = sorted(s["programs"]) if isinstance(s["programs"], set) else s["programs"]
    return R(data={"count_1mi": len(lst), "other_listings_1mi": len(every) - len(lst), "of_concern": concern[:10], "all": lst[:25]},
             sources=[S("EPA Facility Registry Service", "https://www.epa.gov/frs")])


# ---------------------------------------------------------------- zoning

ZFAM = {"z-mixed": "Mixed use", "z-res": "Residential", "z-mf": "Multifamily residential", "z-com": "Commercial", "z-ind": "Industrial",
        "z-inst": "Office or institutional", "z-ag": "Agricultural or rural", "z-pud": "Planned development"}


def _zfam(code: str) -> str | None:
    c = (code or "").upper().strip()
    if c in ("UNZONED", "NONE", "NZ", "UNZ"):
        return "Unzoned"
    if re.match(r"^(PD|PUD|FRD|PRD|PDD|PMUD|TND)\b", c):
        return "Planned development"
    return ZFAM.get(_palette(code))


def _palette(code: str) -> str:
    c = (code or "").upper()
    if any(k in c for k in ("MU", "MIX")):
        return "z-mixed"
    if c.startswith(("R", "SF", "RS", "RM")) or "RES" in c:
        return "z-mf" if any(k in c for k in ("MF", "RM", "R-3", "R3", "R4", "HD")) else "z-res"
    if c.startswith(("C", "B", "GB", "NB", "CB", "HB", "COM")):
        return "z-com"
    if c.startswith(("I", "M", "LI", "HI", "IND")):
        return "z-ind"
    if c.startswith(("O", "INST", "PUB")):
        return "z-inst"
    if c.startswith(("A", "AG", "RA", "OS", "CON")):
        return "z-ag"
    return "z-other"


def _not_district(code) -> bool:
    """A county layer's placeholder for land a town zones ("Salisbury City", "ETJ", "Town of X"), not a district code."""
    return bool(re.fullmatch(r"(?i)\s*((city|town|village) of .+|.+ (city|town|village|limits|municipal)|incorporated|municipal|in city|etj|n/?a)\s*", str(code)))


def zoning(ctx):
    reg, ms = ctx["reg"], ctx["maps"]
    c = ctx["site"]["center"]
    rings = site_rings(ctx)
    hits, src = [], []
    down = []
    place = re.sub(r"\s+(city|town|village|CDP)$", "", str(((ctx["site"].get("census") or {}).get("place") or {}).get("name") or ""), flags=re.I).strip().lower()
    saved = {}  # layers answered from the saved copy: url -> its date

    def zq(z, **kw):
        """The live layer, or its saved copy (zoning_cache) when the live one does not answer."""
        if z["url"] not in saved:
            try:
                return arc_query(z["url"], where=z.get("where", "1=1"), **kw)
            except Exception:
                if not zoning_cache.fetched(z["url"]):
                    raise
                saved[z["url"]] = zoning_cache.fetched(z["url"])
        return zoning_cache.query(z["url"], point=kw.get("point"), rings=kw.get("rings"), env=kw.get("env"), miles=kw.get("miles"), count=kw.get("count"))

    def via_copy(z, hit):
        if z["url"] in saved:
            d = saved[z["url"]]
            hit["as_of"] = d
            hit["caveat"] = " ".join(x for x in [hit.get("caveat"), f"{z['name']}'s map server did not answer, so this comes from a saved copy of its zoning map dated {d}. Confirm with the planning department."] if x)
        return hit

    for z in reg.get("zoning", []):
        try:
            f = zq(z, point=(c["lon"], c["lat"]), fields="*")
        except Exception:
            down.append(z["name"])
            continue
        if not f:
            continue
        a = f[0]["attributes"]
        fld = z.get("field") or next((k for k in a if k.upper() in ("ZONING", "ZONE", "ZONE_CODE", "CLASSIFICA", "DISTRICT", "DISTRICTS", "ZONINGCODE")), None)
        code = a.get(fld) if fld else None
        if not code or _not_district(code) or (place and str(code).strip().lower() == place):  # "Bristol": the town zones it
            continue
        # how much of the site does it cover?
        share = None
        if rings:
            try:
                ff = zq(z, rings=rings, fields=fld, geometry=True)
                pts = grid_in(rings, 10)
                cnt = Counter()
                for x, y in pts:
                    for g in ff:
                        if point_in_rings(x, y, arc_paths(g.get("geometry"))):
                            cnt[g["attributes"].get(fld)] += 1; break
                share = [{"code": k, "pct": round(v * 100 / len(pts))} for k, v in cnt.most_common()]
            except Exception:
                pass
        hits.append(via_copy(z, {"jurisdiction": str(a.get(z.get("name_field", "")) or "").strip() or z["name"], "code": str(code).strip(), "split": share, "ordinance": a.get(z.get("link_field", "")) or z.get("code"), "layer": z["url"],
                     "caveat": z.get("caveat"), "as_of": z.get("as_of"),
                     **{k: z[k] for k in ("ordinance_pdf", "ordinance_title", "ordinance_pages") if z.get(k)}}))
        src.append(S(f"{z['name']} zoning" + (" (saved copy)" if z["url"] in saved else ""), z["url"], saved.get(z["url"]) or z.get("as_of")))
        break  # first jurisdiction that covers the point governs
    if not hits and not rings:  # no parcel outline and the address point fell between districts (usually in the street)
        best = None
        for z in reg.get("zoning", []):
            if z.get("parcel_based"):  # one polygon per parcel: the nearest one is a neighbour's record, not this site's district
                continue
            try:
                ff = zq(z, point=(c["lon"], c["lat"]), miles=120 / 5280, fields="*", geometry=True, count=20)
            except Exception:
                continue
            for g in ff:
                a = g["attributes"]
                fld = z.get("field") or next((k for k in a if k.upper() in ("ZONING", "ZONE", "ZONE_CODE", "CLASSIFICA", "DISTRICT", "DISTRICTS", "ZONINGCODE")), None)
                code = str(a.get(fld) or "").strip() if fld else ""
                if not code or _not_district(code):
                    continue
                d = dist_to_rings_mi(c["lon"], c["lat"], arc_paths(g.get("geometry"))) * 5280
                if best is None or d < best[0]:
                    best = (d, z, code)
        if best:
            d, z, code = best
            hits.append(via_copy(z, {"jurisdiction": z["name"], "code": code, "split": None, "ordinance": z.get("code"), "layer": z["url"], "as_of": z.get("as_of"),
                         "near_ft": round(d), "caveat": f"No parcel outline was found, and the address point sits {round(d)} ft outside the nearest district "
                         "(usually in the street). This is the closest district; confirm it against the parcel."}))
            src.append(S(f"{z['name']} zoning" + (" (saved copy)" if z["url"] in saved else ""), z["url"], saved.get(z["url"]) or z.get("as_of")))
    overlays = []
    for o in reg.get("overlays", []):
        try:
            f = arc_query(o["url"], point=(c["lon"], c["lat"]), miles=o.get("miles"), fields="*", count=o.get("max"))
            for x in f:
                a = x["attributes"]
                if o.get("label"):
                    label = re.sub(r"\{(\w+)\}", lambda m: str(a.get(m.group(1)) or "").strip(), o["label"]).strip(" ,:")
                else:
                    label = next((str(v) for k, v in a.items() if isinstance(v, str) and v.strip() and not str(v).replace("_", "").isdigit()
                                  and k.upper() not in ("GLOBALID", "SHAPE", "EDIT_BY", "CREATED_BY", "LAST_EDITED_USER")), o["name"])
                overlays.append({"name": o["name"], "value": label})
            src.append(S(o["name"], o["url"]))
        except Exception:
            pass
    # Map: zoning polygons around the site, coloured by family and labelled
    bb = frame_for_rings(rings, pad=2.2, min_miles=0.7) if rings else frame(c["lon"], c["lat"], 0.7)
    ms.new("zoning", "Zoning", bb, "light")
    e0, e1 = unmerc(bb[0], bb[1]), unmerc(bb[2], bb[3])
    drawn = 0
    layer_urls = [h["layer"] for h in hits] or [z["url"] for z in reg.get("zoning", [])][:2]
    for z in reg.get("zoning", []):
        if hits and z["url"] not in layer_urls and drawn > 0:
            continue
        try:
            ff = zq(z, env=[*e0, *e1], fields="*", geometry=True, count=1500, timeout=90)
        except Exception:
            continue
        for g in ff:
            a = g["attributes"]
            fld = z.get("field") or next((k for k in a if k.upper() in ("ZONING", "ZONE", "ZONE_CODE", "CLASSIFICA", "DISTRICT", "DISTRICTS", "ZONINGCODE")), None)
            code = str(a.get(fld) or "").strip()
            if not code:
                continue
            rr = [simplify(r, 0.000012) for r in arc_paths(g.get("geometry"))]
            desc = next((str(v).strip() for k, v in a.items() if isinstance(v, str) and v.strip() and k != fld and str(v).strip().upper() != code.upper()
                         and re.search(r"DESC|ZONE_?NAME|ZONING_?NAME|LONG|DIST_?NAME|ZONEDESC|ZN_DESC|LABEL", k.upper()) and len(str(v)) < 90), None)
            ms.add("zoning", "polygon", rr, style=_palette(code), label=code,
                   props={k: v for k, v in {"District": desc.title() if desc and desc.isupper() else desc, "Family": _zfam(code), "j": z["name"]}.items() if v})
            ms.legend("zoning", code, _palette(code))
            drawn += 1
    ms.raster("zoning", "Road names", BASES["light_ref"], opacity=1)
    add_parcel(ms, "zoning", ctx)
    if not hits and down:
        return R("partial", data={"overlays": overlays, "needs_research": True, "unavailable": down},
                 note=f"The zoning map{'s' if len(down) > 1 else ''} ({', '.join(down)}) did not respond when this report ran. "
                      "Re-run the zoning section later; meanwhile Claude looks up the district in the research step.", sources=src)
    if not hits:
        town = (ctx["site"].get("census") or {}).get("place") or {}
        tn_ = str(town.get("name") or "").strip()
        if tn_ and not re.search(r"\bCDP\b", tn_):  # an incorporated town or city, not a census-designated place
            gov = re.sub(r"\s+(city|town|village)$", "", tn_, flags=re.I)
            kind = "Town" if re.search(r"\btown$", tn_, re.I) else "City"
            return R("partial", data={"overlays": overlays, "needs_research": True, "governed_by": f"{kind} of {gov}"},
                     note=f"The site is inside the {kind} of {gov}, so {gov}'s own zoning applies; no open copy of its zoning map was found. "
                          "Claude looks up the district in the research step.", sources=src)
        return R("partial", data={"overlays": overlays, "needs_research": True},
                 note=" ".join(x for x in ("No open zoning layer covers this spot." if reg.get("zoning") else "No open zoning layer is registered for this spot.",
                                           reg.get("zoning_note"), "Claude looks it up in the research step.") if x), sources=src)
    return R(data={"district": hits[0], "overlays": overlays}, sources=src)


# ---------------------------------------------------------------- utilities

def utilities(ctx):
    reg, ms = ctx["reg"], ctx["maps"]
    c = ctx["site"]["center"]
    rings = site_rings(ctx)
    out = {"lines": [], "points": [], "service_area": [], "notes": reg.get("utility_notes")}
    src = []
    edge = rings[0][:: max(1, len(rings[0]) // 16)] if rings else [(c["lon"], c["lat"])]

    def d_paths(paths):
        return min(dist_to_paths_mi(x, y, paths) for x, y in edge) * 5280

    def d_pt(x, y):
        return (dist_to_rings_mi(x, y, rings) if rings else hav_mi(c["lat"], c["lon"], y, x)) * 5280

    city = None
    if reg.get("municipal") and any(L.get("outside_cities_only") for k in ("sewer_lines", "water_lines", "manholes") for L in reg.get(k, [])):
        try:
            mf = arc_query(reg["municipal"]["url"], point=(c["lon"], c["lat"]), fields=reg["municipal"].get("field", "*"))
            city = str(mf[0]["attributes"].get(reg["municipal"].get("field")) or "").strip() or None if mf else None
        except Exception:
            city = None
    found = []  # (kind, layer, features)
    for kind in ("sewer_lines", "water_lines", "manholes", "hydrants"):
        for L in reg.get(kind, []):
            if city and L.get("outside_cities_only"):
                out["skipped_in_city"] = city  # a county system's lines say nothing about the city's own mains
                continue
            feats = []
            for miles in (0.6, 1.6):
                try:
                    feats = arc_query(L["url"], point=(c["lon"], c["lat"]), miles=miles, fields="*", where=L.get("where", "1=1"),
                                      geometry=True, count=4000, timeout=120)
                except Exception:
                    feats = []
                    break
                if feats:
                    break
            found.append((kind, L, feats))
            src.append(S(L["name"], L["url"]))
    nearest_ft = []
    for kind, L, feats in found:
        if kind.endswith("lines"):
            best = None
            for g in feats:
                d = d_paths(arc_paths(g.get("geometry")))
                if best is None or d < best[0]:
                    best = (d, g["attributes"].get(L.get("size_field", ""), None))
            out["lines"].append({"name": L["name"], "kind": "sewer" if kind == "sewer_lines" else "water", "count": len(feats),
                                 "nearest_ft": round(best[0]) if best else None, "size_in": (str(best[1]).strip().rstrip("\"' ").strip() or None) if best and best[1] is not None else None})
            if best:
                nearest_ft.append(best[0])
        else:
            ds = [d_pt(g["geometry"]["x"], g["geometry"]["y"]) for g in feats if "x" in (g.get("geometry") or {})]
            out["points"].append({"name": L["name"], "kind": kind, "count": len(feats), "nearest_ft": round(min(ds)) if ds else None})
            if ds:
                nearest_ft.append(min(ds))
    # Frame wide enough to show the closest mains
    line_ft = [l["nearest_ft"] for l in out["lines"] if l["nearest_ft"] is not None]
    key_ft = min(line_ft) if line_ft else (min(nearest_ft) if nearest_ft else None)
    reach_mi = min(1.6, max(0.35, key_ft / 5280 * 1.25 if key_ft else 0.35))
    bb = frame_for_rings(rings, pad=1.2, min_miles=reach_mi) if rings else frame(c["lon"], c["lat"], reach_mi)
    ms.new("utilities", "Utilities", bb, "imagery")
    ms.raster("utilities", "Roads", BASES["transport"], opacity=0.8)
    e0, e1 = unmerc(bb[0], bb[1]), unmerc(bb[2], bb[3])
    inside = lambda x, y: e0[0] <= x <= e1[0] and e0[1] <= y <= e1[1]
    for kind, L, feats in found:
        style = L.get("style") or {"sewer_lines": "sewer", "water_lines": "water-line", "manholes": "manhole", "hydrants": "hydrant"}[kind]
        if kind == "sewer_lines" and ("force" in L["name"].lower() or "pressur" in L["name"].lower()):
            style = "sewer-force"
        n = 0
        for g in feats:
            gg = g.get("geometry") or {}
            if "x" in gg:
                if inside(gg["x"], gg["y"]):
                    ms.add("utilities", "point", [gg["x"], gg["y"]], style=style, props=attr_props(g.get("attributes"))); n += 1
            else:
                ps = [p for p in arc_paths(gg) if any(inside(x, y) for x, y in p)]
                if ps:
                    ms.add("utilities", "line", [simplify(p, 0.000005) for p in ps], style=style, props=attr_props(g.get("attributes"))); n += 1
        if n:
            ms.legend("utilities", L["name"], style)
    for L in reg.get("service_area", []):
        try:
            f = arc_query(L["url"], point=(c["lon"], c["lat"]))
            out["service_area"].append({"name": L["name"], "inside": bool(f)})
        except Exception:
            pass
    if not reg.get("hydrants"):
        try:
            els = overpass(f'[out:json][timeout:40];node["emergency"="fire_hydrant"]({e0[1]},{e0[0]},{e1[1]},{e1[0]});out;')
            for e in els:
                ms.add("utilities", "point", [e["lon"], e["lat"]], style="hydrant",
                       props=attr_props({k.replace("fire_hydrant:", "").replace(":", " "): v for k, v in (e.get("tags") or {}).items() if k != "emergency"}))
            if els:
                ms.legend("utilities", "Fire hydrant (OpenStreetMap)", "hydrant")
                out["points"].append({"name": "Fire hydrants (OpenStreetMap)", "kind": "hydrants", "count": len(els),
                                      "nearest_ft": round(min(d_pt(e["lon"], e["lat"]) for e in els))})
                src.append(S("OpenStreetMap"))
        except Exception:
            pass
    add_parcel(ms, "utilities", ctx, "parcel-light")
    try:  # which public water system covers this spot (EPA national service area boundaries), any state
        ws = arc_query(CWS_AREAS, point=(c["lon"], c["lat"]), miles=None, count=10, ttl=30 * 86400, timeout=60,
                       fields="PWSID,PWS_Name,Population_Served_Count,Service_Connections_Count,Data_Provider_Type,Model_Method,Detailed_Facility_Report")
        near = [] if ws else arc_query(CWS_AREAS, point=(c["lon"], c["lat"]), miles=2, count=5, ttl=30 * 86400, timeout=60,
                                       fields="PWSID,PWS_Name,Population_Served_Count,Service_Connections_Count,Data_Provider_Type,Model_Method,Detailed_Facility_Report")
        def _ws(a, inside):
            nm = re.sub(r"\s*\([A-Za-z]{0,2}\d+\)$", "", a.get("PWS_Name") or "").strip()
            m = re.match(r"^(.*?),?\s+(TOWN|CITY|VILLAGE|COUNTY) OF$", nm, re.I)  # "Seneca, City Of" and "Seneca City Of"
            nm = f"{m.group(2)} of {m.group(1)}" if m else nm
            nm = re.sub(r"\b(Of|And|The)\b", lambda x: x.group(0).lower(), nm.title())
            nm = re.sub(r"\b(Kub|Bgwc|Llc|Usa|Ud|Wsa|Psd)\b", lambda x: x.group(0).upper(), nm)
            return {"name": nm[0].upper() + nm[1:], "pwsid": a.get("PWSID"),
                    "inside": inside, "people_served": a.get("Population_Served_Count"), "connections": a.get("Service_Connections_Count"),
                    "boundary": "Modeled by EPA" if a.get("Model_Method") else "From the state or utility",
                    "record": (a.get("Detailed_Facility_Report") or "").replace("http://", "https://") or None}
        out["water_systems"] = sorted([_ws(f["attributes"], True) for f in ws], key=lambda w: (w["boundary"] != "From the state or utility", -(w["people_served"] or 0))) \
            + sorted([_ws(f["attributes"], False) for f in near], key=lambda w: -(w["people_served"] or 0))
        if out["water_systems"]:
            src.append(S("EPA Community Water System Service Area Boundaries", CWS_AREAS))
    except Exception as e:
        out["water_systems_error"] = str(e)
    have_lines = any(l["count"] for l in out["lines"])
    if out.get("skipped_in_city"):
        out["notes"] = " ".join(x for x in (f"The site is inside {out['skipped_in_city'].title()}, which runs its own sewer; the county's lines are not shown.", out.get("notes")) if x)
    inside_ws = [w for w in out.get("water_systems") or [] if w["inside"]]
    note = None
    if not have_lines:
        note = "Line data is not public here. Claude confirms the provider and nearest mains in research."
        if inside_ws:
            note = (f"The site is inside {inside_ws[0]['name']}'s water service area ({inside_ws[0]['boundary'][0].lower() + inside_ws[0]['boundary'][1:]}). "
                    "Line locations are not public here; Claude confirms the nearest mains and sewer in research.")
    return R("done" if have_lines else "partial", data=out, sources=src, note=note)


CWS_AREAS = "https://services.arcgis.com/cJ9YHowT8TU7DUyn/arcgis/rest/services/Water_System_Boundaries/FeatureServer/0"


# ---------------------------------------------------------------- incentive zones

INCENTIVE_MEANS = {
    "oz": "Capital gains invested here through an Opportunity Fund can be deferred, and gains on the new investment can be tax-free after 10 years.",
    "qct": "Low-income housing tax credit projects here can claim up to 30% more eligible basis.",
    "dda": "High-cost area: low-income housing tax credit projects here can claim up to 30% more eligible basis.",
}


def incentives(ctx):
    c, ms = ctx["site"]["center"], ctx["maps"]
    layers = [
        ("oz", "Opportunity Zone", f"{HUD}/Opportunity_Zones/FeatureServer/13", "oz"),
        # HUD keeps the year-old service names; their items are titled and described as the 2027 designations (checked 2026-12-07)
        ("qct", "Qualified Census Tract (2027)", f"{HUD}/QUALIFIED_CENSUS_TRACTS_2026/FeatureServer/0", "qct"),
        ("dda", "Hard-to-Build Area, HUD DDA (2027)", f"{HUD}/Difficult_Development_Areas_2026/FeatureServer/0", "dda"),
    ]
    out, src = {}, []
    bb = frame(c["lon"], c["lat"], 6)
    e0, e1 = unmerc(bb[0], bb[1]), unmerc(bb[2], bb[3])
    ms.new("incentives", "Incentive zones", bb, "light")
    for key, name, url, style in layers:
        try:
            meta = get_json(url + "?f=json", ttl=7 * 86400)
            if meta.get("error"):
                base = url.rsplit("/", 1)[0]
                svc = get_json(base + "?f=json", ttl=7 * 86400)
                url = f"{base}/{svc['layers'][0]['id']}"
            f = arc_query(url, point=(c["lon"], c["lat"]), fields="*")
            out[key] = {"inside": bool(f), "label": name, "attrs": {k: v for k, v in (f[0]["attributes"] if f else {}).items()
                                                                     if k.upper() in ("GEOID", "TRACT", "NAME", "DDA_NAME", "ZCTA5", "STATE", "COUNTY", "CBSA")}}
            ff = arc_query(url, env=[*e0, *e1], fields="*", geometry=True, count=400, timeout=90)
            for g in ff:
                ga = g.get("attributes") or {}
                pick = lambda *ks: next((ga[k] for k in ga if k.upper() in ks and ga[k] not in (None, "", " ")), None)
                pr = {"n": name, "What it means": INCENTIVE_MEANS[key]}
                tract = pick("GEOID", "GEOID10", "GEOID20", "TRACT", "TRACTCE")
                if tract:
                    pr["Census tract"] = str(tract)
                area = pick("DDA_NAME", "NAME", "CBSA_NAME", "ZCTA5")
                if area and str(area) != str(tract):
                    pr["Area"] = str(area)
                ms.add("incentives", "polygon", [simplify(r, 0.0001) for r in arc_paths(g.get("geometry"))], style=style, props=pr)
            ms.legend("incentives", name, style)
            src.append(S(name if "HUD" in name else f"HUD {name}", url))
        except Exception as e:
            out[key] = {"inside": None, "label": name, "error": str(e)}
    ms.raster("incentives", "Labels", BASES["light_ref"])
    ms.add("incentives", "point", [c["lon"], c["lat"]], style="site-pin", label="Site")
    return R(data=out, sources=src)


# ---------------------------------------------------------------- recorded sales (county)

def sales(ctx):
    reg = ctx["reg"]
    sr = reg.get("sales")
    c = ctx["site"]["center"]
    if not sr and reg.get("comps_sales"):
        return _sales_from_comps(ctx)
    if not sr:
        return R("partial", data={"needs_research": True}, note=reg.get("sales_note") or "No open sales layer is registered for this county. Claude finds land comps in research.")
    try:
        where = (sr.get("where") or "1=1").replace("{since_year}", str(int(time.strftime("%Y")) - round(sr.get("months", 36) / 12)))
        if sr.get("months") and not sr.get("where"):  # parcel layers that carry the last deed (SC): only recent, priced sales
            since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - sr["months"] * 30.4 * 86400))
            where = f"{sr['date']} >= DATE '{since}'" + ("" if sr.get("price_encoding") else f" AND {sr['price']} >= {sr.get('min_price', 20000)}")
        f = arc_query(sr["url"], point=(c["lon"], c["lat"]), miles=5.0, fields="*", geometry=True, count=2000, timeout=120, where=where)
    except Exception as e:
        return R("error", note=str(e))
    rows = []
    for x in f:
        a = x["attributes"]
        try:
            price = sale_price(a.get(sr["price"]), sr) or 0
            ac = float(a.get(sr.get("acres", ""), None) or 0)
        except (TypeError, ValueError):
            continue
        if price < 20000:
            continue
        g = x.get("geometry") or {}
        ring = arc_paths(g) if "x" not in g else None
        if ring:
            lon, lat = cen(ring)
        elif isinstance(g.get("x"), (int, float)) and isinstance(g.get("y"), (int, float)):
            lon, lat = g["x"], g["y"]  # sale points (Rutherford): no parcel shape, acreage from the deed
        else:
            continue
        if isinstance(sr["date"], list):  # year and month in separate fields (Cabarrus NC: SaleYear, SaleMonth)
            y, mo = (a.get(k) for k in sr["date"][:2])
            date = f"{int(y):04d}-{int(mo):02d}-01" if isinstance(y, (int, float)) and isinstance(mo, (int, float)) and y > 1900 and 1 <= mo <= 12 else ""
        else:
            d = a.get(sr["date"])
            date = time.strftime("%Y-%m-%d", time.gmtime(d / 1000)) if isinstance(d, (int, float)) else (str(d)[:10] if d else "")
        mdy = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})$", date)
        if mdy:  # text dates (Jefferson TN CAMA): 12/31/2024
            date = f"{mdy[3]}-{int(mdy[1]):02d}-{int(mdy[2]):02d}"
        if date and date > time.strftime("%Y-%m-%d"):
            continue  # keyed-in deed dates in the future (Pickens SC: 2032, 5555) are typos, not sales
        if sr.get("months") and date and date < time.strftime("%Y-%m-%d", time.gmtime(time.time() - sr["months"] * 30.4 * 86400)):
            continue  # text-dated layers can't filter by date on the server
        def _n(v):
            try:
                return float(str(v).replace(",", "")) if v not in (None, "", " ") else None
            except ValueError:
                return None
        yb = _n(a.get(sr.get("year_built", ""))) or None  # 0 = not recorded (TN CAMA), so the improved flag still decides
        ad = sr.get("address", "")
        addr = " ".join(str(a.get(k) or "").strip() for k in ad if str(a.get(k) or "").strip()) if isinstance(ad, list) else str(a.get(ad) or "").strip()
        tn = re.match(r"([A-Za-z].*?)\s+(\d+[A-Z]?)$", addr)
        if tn and not re.search(r"\b(HWY|HIGHWAY|US|SR|ROUTE|RT|I|STATE|COUNTY|CO)$", tn[1].upper()):  # TN assessor order: "WATERS RD 325" -> "325 WATERS RD"
            addr = f"{tn[2]} {tn[1]}"
        if not ac and ring:
            ac = sum(ring_area_acres(r) for r in ring[:1])
        if yb is None and sr.get("improved_if") and (_n(a.get(sr["improved_if"])) or 0) > 0:
            yb = 1  # improved, year not published: kept out of the land set
        if yb is None and sr.get("improved_type") and str(a.get(sr.get("type", "")) or "").strip().lower() == sr["improved_type"].lower():
            yb = 1
        rows.append({"price": price, "date": date, "acres": round(ac, 2) if ac else None, "address": addr.title() if addr.isupper() else addr,
                     "type": a.get(sr.get("type", "")), "year_built": int(yb) if yb and yb > 1700 else None, "improved": bool(yb), "sqft": _n(a.get(sr.get("size", ""))) or None,
                     "miles": round(hav_mi(c["lat"], c["lon"], lat, lon), 2), "lon": round(lon, 6), "lat": round(lat, 6)})
    return _sales_summary(ctx, rows, sr["url"])


def _sales_from_comps(ctx):
    """Counties whose deed layer is set up for comps only (e.g. NC excise stamps): the same recorded sales, 3 years, 5 miles."""
    from . import comps
    c = ctx["site"]["center"]
    reg = ctx["reg"]
    try:
        raw, _src = comps.sales_for_county(ctx["site"]["state"], ctx["site"]["county"], {"lon": c["lon"], "lat": c["lat"]}, 5.0, 36)
    except Exception as e:
        return R("error", note=str(e))
    rows = []
    for r in raw:
        if not r.get("price") or r["price"] < 20000 or r.get("qual_flag") or r.get("instrument", "").upper() in comps.BAD_INSTRUMENTS:
            continue  # flagged (non-arm's-length) and quitclaim deeds left out
        improved = r.get("vacant") is False or bool(r.get("year_built"))
        rows.append({"price": r["price"], "date": r["date"].isoformat(), "acres": round(r["acres"], 2) if r.get("acres") else None, "address": r.get("address"),
                     "type": None, "year_built": r.get("year_built"), "improved": improved, "sqft": r.get("sqft"),
                     "miles": r["miles"], "lon": r["lon"], "lat": r["lat"], "price_source": r.get("price_source") or None})
    if not rows:
        return R("partial", data={"needs_research": True}, note="No recorded sales found within 5 miles in the county deed layer. Claude finds land comps in research.")
    out = _sales_summary(ctx, rows, reg["comps_sales"]["url"])
    if reg["comps_sales"].get("note"):
        out["note"] = ((out.get("note") or "") + " " + reg["comps_sales"]["note"]).strip()
    return out


def _sales_summary(ctx, rows, url):
    c, ms = ctx["site"]["center"], ctx["maps"]
    rows.sort(key=lambda r: r["date"], reverse=True)
    # a county layer that stopped updating (Coffee TN: last sale January 2025) still answers; say how old it is
    newest = rows[0]["date"][:10] if rows and rows[0].get("date") else None
    stale = None
    if newest and re.match(r"\d{4}-\d{2}", newest):
        age = (int(time.strftime("%Y")) - int(newest[:4])) * 12 + int(time.strftime("%m")) - int(newest[5:7])
        stale = age if age >= 9 else None
    land = [r for r in rows if not r.get("improved") and (r.get("acres") or 0) >= 1]
    for r in land:
        r["per_acre"] = round(r["price"] / r["acres"]) if r.get("acres") else None
    homes = [r for r in rows if r.get("year_built") and r.get("sqft")]
    for r in homes:
        r["per_sqft"] = round(r["price"] / r["sqft"]) if r.get("sqft") else None
    new_homes = [r for r in homes if (r.get("year_built") or 0) >= int(time.strftime("%Y")) - 5]
    built = [] if homes else [r for r in rows if r.get("improved")]  # improved sales without published size (Rutherford)
    def med(v):
        v = sorted(x for x in v if x)
        return v[len(v) // 2] if v else None
    site_ac = ctx["site"].get("acres_recorded") or ctx["site"].get("acres_gis") or 0
    floor = max(3.0, site_ac * 0.3)
    large = [r for r in land if (r.get("acres") or 0) >= floor]
    ms = ctx["maps"]
    ms.new("sales", "Recorded sales", frame(c["lon"], c["lat"], 5.5), "light")
    for r in homes[:120]:
        ms.add("sales", "point", [r["lon"], r["lat"]], style="sale-home", label=f'${r["price"]:,.0f}, {r["sqft"]:,.0f} sq ft, sold {r["date"][:7]}',
               props={k: r[k] for k in ("address", "date", "price", "sqft", "year_built", "miles") if r.get(k) not in (None, "")})
    for r in land[:60]:
        ms.add("sales", "point", [r["lon"], r["lat"]], style="sale-land", label=f'{r["acres"]} acres at ${r["per_acre"]:,.0f} an acre, sold {r["date"][:7]}',
               props={k: r[k] for k in ("address", "date", "price", "acres", "per_acre", "miles") if r.get(k) not in (None, "")})
    ms.raster("sales", "Labels", BASES["light_ref"])
    add_parcel(ms, "sales", ctx)
    ms.add("sales", "point", [c["lon"], c["lat"]], style="site-pin", label="Site")
    ms.legend("sales", "Land sale", "sale-land"); ms.legend("sales", "Home sale", "sale-home")
    return R(data={"land": land[:15], "land_large": large[:12], "large_floor_acres": round(floor, 1), "homes_recent": homes[:15], "new_homes": new_homes[:15],
                   "land_median_per_acre": med(r.get("per_acre") for r in land),
                   "land_large_median_per_acre": med(r.get("per_acre") for r in large) if len(large) >= 3 else None,
                   "home_median": med(r["price"] for r in homes[:60]), "home_median_per_sqft": med(r.get("per_sqft") for r in homes[:60]),
                   "new_home_median": med(r["price"] for r in new_homes), "count": len(rows),
                   "improved_recent": built[:15], "improved_median": med(r["price"] for r in built[:60]),
                   "newest_sale": newest, "stale_months": stale},
             sources=[S(f"{ctx['site']['county']} County recorded sales", url, newest)],
             note=(f"The county's open sales layer runs only through {time.strftime('%B %Y', time.strptime(newest[:7], '%Y-%m'))}, so newer sales "
                   "are missing; check recent deeds before leaning on these prices.") if stale else None)


# ---------------------------------------------------------------- water supply watershed (NC DWR)

WSWS = "https://services2.arcgis.com/kCu40SDxsCGcuUWO/arcgis/rest/services/dwq_wsws_20141126/FeatureServer/0"
SWC = "https://services2.arcgis.com/kCu40SDxsCGcuUWO/arcgis/rest/services/SurfaceWaterClassifications/FeatureServer/0"
WS_RULE = {  # NC 15A NCAC 02B .0624 model ordinance, low-density option (the common local default)
    "WS-I": "Land around the intake is undeveloped by rule.",
    "WS-II": "Low density: 1 home per 2 acres or 12% built-upon (critical area 1 per 2 ac / 6%).",
    "WS-III": "Low density: 1 home per acre or 24% built-upon (critical area 1 per 2 ac / 12%).",
    "WS-IV": "Low density: 2 homes per acre or 24% built-upon (36% without curb and gutter).",
    "WS-V": "No density limit; general stormwater rules only.",
}


ATTAINS = "https://gispub.epa.gov/arcgis/rest/services/OW/ATTAINS_Assessment/MapServer"


def _impaired(lon: float, lat: float, miles: float = 1.0) -> list[dict]:
    """State-assessed waters within reach that fail a use (EPA ATTAINS, the 303(d) record). Downstream of
    an impaired water, stormwater and sediment permits get stricter, and a TMDL can cap new discharges."""
    out = {}
    for lyr in (1, 2, 0):  # lines, areas, then monitoring points (SC reports mostly points)
        try:
            feats = arc_query(f"{ATTAINS}/{lyr}", point=(lon, lat), miles=miles, where="isimpaired = 'Y'", fields="*", geometry=True, count=40, ttl=30 * 86400, timeout=45)
        except Exception:
            continue
        for f in feats:
            a = f["attributes"]
            g = f.get("geometry") or {}
            pts = [[g["x"], g["y"]]] if "x" in g else g.get("points")
            if pts:  # monitoring stations come back as multipoints
                d = min(hav_mi(lat, lon, y, x) for x, y in pts)
            else:
                paths = arc_paths(g)
                d = dist_to_paths_mi(lon, lat, paths) if lyr == 1 else (0 if any(point_in_rings(lon, lat, [r]) for r in paths) else dist_to_rings_mi(lon, lat, paths)) if paths else None
            causes = sorted(k.replace("_", " ") for k, v in a.items() if v == "Cause")
            key = a.get("assessmentunitidentifier")
            if key and (key not in out or (d or 9) < (out[key]["miles"] or 9)):
                out[key] = {"name": (a.get("assessmentunitname") or key).title() if not re.fullmatch(r"[A-Z]{0,3}-?\d+[A-Z]?", a.get("assessmentunitname") or "") else f"Station {a.get('assessmentunitname')}",
                            "causes": causes, "tmdl": a.get("hastmdl") == "Y", "on_303d": a.get("on303dlist") == "Y", "category": a.get("ircategory"),
                            "cycle": a.get("reportingcycle"), "miles": round(d, 2) if d is not None else None, "link": a.get("waterbodyreportlink")}
    best = {}
    for w in sorted(out.values(), key=lambda x: x["miles"] if x["miles"] is not None else 9):
        best.setdefault(w["name"], w)  # one row per water body: segments of the same creek repeat
    return list(best.values())[:6]


def watershed(ctx):
    """Is the site in a water supply watershed (which caps density), how are nearby streams classified, and which nearby waters are impaired."""
    c, ms, rings = ctx["site"]["center"], ctx["maps"], site_rings(ctx)
    if ctx["site"].get("state") != "NC":
        imp = _impaired(c["lon"], c["lat"])
        return R(data={"inside": None, "streams": [], "impaired": imp},
                 sources=[S("EPA ATTAINS assessed waters (state 303(d) and integrated report)", ATTAINS)],
                 note=None if imp else "No impaired waters within a mile in the state's latest assessment.")
    out, src = {}, [S("NC DWR Water Supply Watersheds", WSWS, "2014"), S("NC DWR Surface Water Classifications", SWC)]
    pt = (c["lon"], c["lat"])
    feats = arc_query(WSWS, env=envelope(pt[0], pt[1], 4), fields="class,STREAM_NAM,PCA_TYPE,WSWS_PCA", geometry=True, count=50, timeout=90)
    areas = []
    for f in feats:
        a, rr = f["attributes"], arc_paths(f.get("geometry"))
        inside = point_in_rings(pt[0], pt[1], rr) or any(point_in_rings(x, y, rr) for x, y in (grid_in(rings, 5) if rings else []))
        cls = (a.get("class") or "").strip()
        areas.append({"class": cls, "stream": a.get("STREAM_NAM"), "area": "Critical area" if a.get("PCA_TYPE") == "C" else "Protected area",
                      "inside": inside, "miles": 0 if inside else round(dist_to_rings_mi(pt[0], pt[1], rr), 2), "rule": WS_RULE.get(cls), "_rings": rr})
    areas.sort(key=lambda a: a["miles"])
    hit = [a for a in areas if a["inside"]]
    out["inside"] = bool(hit)
    out["in"] = [{k: v for k, v in a.items() if k != "_rings"} for a in hit]
    out["nearest"] = [{k: v for k, v in a.items() if k != "_rings"} for a in areas if not a["inside"]][:3]
    try:
        st = arc_query(SWC, point=pt, miles=0.75, fields="BIMS_Name,BIMS_Class,BIMS_Descr,Pri_Class,Sup_Class", geometry=True, count=30)
        seen = {}
        for f in st:
            a = f["attributes"]
            paths = arc_paths(f.get("geometry"))
            xs = [x for pth in paths for x, _ in pth]
            if xs and max(xs) - min(xs) > 1.5:  # bad source record spanning the state (e.g. "Marsh Swamp" with a stray part in Asheville)
                continue
            d = round(dist_to_paths_mi(pt[0], pt[1], paths), 2)
            n = a.get("BIMS_Name") or "Stream"
            if n not in seen or d < seen[n]["miles"]:
                seen[n] = {"name": n, "class": a.get("BIMS_Class"), "miles": d, "reach": a.get("BIMS_Descr")}
        out["streams"] = sorted(seen.values(), key=lambda s: s["miles"])[:5]
        out["trout_or_hqw"] = any(any(t in (s["class"] or "") for t in ("Tr", "HQW", "ORW")) for s in out["streams"])
    except Exception as e:
        out["streams_error"] = str(e)
    out["impaired"] = _impaired(pt[0], pt[1])
    src.append(S("EPA ATTAINS assessed waters", ATTAINS))
    bb = frame(pt[0], pt[1], 2.5)
    ms.new("watershed", "Water supply watershed", bb, "light")
    for a in areas:
        ms.add("watershed", "polygon", [simplify(r, 0.0001) for r in a["_rings"]], style="wsws-c" if a["area"] == "Critical area" else "wsws-p",
               props={k: v for k, v in {"n": f"{a.get('stream') or 'Water supply'} watershed".strip(), "Class": a.get("class"), "Area": a.get("area"),
                                         "Rule": a.get("rule")}.items() if v})
    ms.raster("watershed", "Labels", BASES["light_ref"])
    add_parcel(ms, "watershed", ctx)
    ms.add("watershed", "point", [pt[0], pt[1]], style="site-pin", label="Site")
    ms.legend("watershed", "Critical area", "wsws-c"); ms.legend("watershed", "Protected area", "wsws-p")
    return R(data=out, sources=src, note=None if areas else "No water supply watershed within 4 miles")


# ---------------------------------------------------------------- electric service and transmission (HIFLD)

ELEC = "https://services3.arcgis.com/OYP7N6mAJJCyH6hd/arcgis/rest/services/Electric_Retail_Service_Territories_HIFLD/FeatureServer/0"
TLINES = "https://services2.arcgis.com/LYMgRMwHfrWWEg3s/arcgis/rest/services/HIFLD_US_Electric_Power_Transmission_Lines/FeatureServer/0"


# Counties where HIFLD draws both Duke companies over the same ground. The retail split follows the old
# Carolina Power & Light (now Duke Energy Progress) western region around Asheville; Duke Energy Carolinas
# serves the foothills and the far west. County-level only: the address still needs confirming with Duke.
DUKE_SPLIT = {
    "37021": ("Duke Energy Progress", "Buncombe County is in Duke Energy Progress's Asheville-area region."),
    "37089": ("Duke Energy Progress", "Henderson County is in Duke Energy Progress's Asheville-area region."),
    "37115": ("Duke Energy Progress", "Madison County is in Duke Energy Progress's Asheville-area region."),
    "37087": ("Duke Energy Progress", "Most of Haywood County's Duke customers are in the Progress (Asheville-area) region."),
    "37149": ("Duke Energy Carolinas", "Polk County is in Duke Energy Carolinas's territory."),
    "37161": ("Duke Energy Carolinas", "Rutherford County is in Duke Energy Carolinas's territory."),
    "37111": ("Duke Energy Carolinas", "McDowell County is in Duke Energy Carolinas's territory."),
    "37099": ("Duke Energy Carolinas", "Jackson County's Duke customers are in the Carolinas territory (former Nantahala Power)."),
    "37113": ("Duke Energy Carolinas", "Macon County's Duke customers are in the Carolinas territory (former Nantahala Power)."),
    "37173": ("Duke Energy Carolinas", "Swain County's Duke customers are in the Carolinas territory (former Nantahala Power)."),
}


def _likely_provider(ctx, provs):
    """When the federal territory map lists both Duke companies, say which one most likely serves the site, and why."""
    names = [p["name"] for p in provs]
    if not (any(n.startswith("Duke Energy Progress") for n in names) and any(n.startswith("Duke Energy Carolinas") for n in names)):
        return
    hit = DUKE_SPLIT.get(str(ctx["site"].get("county_fips") or ""))
    if not hit:
        return
    for p in provs:
        if p["name"].startswith(hit[0]):
            p["likely"], p["why"] = True, hit[1]
    provs.sort(key=lambda p: not p.get("likely"))


def power(ctx):
    """Which electric utilities serve the area, and how close the high-voltage lines are."""
    c, ms, rings = ctx["site"]["center"], ctx["maps"], site_rings(ctx)
    pt = (c["lon"], c["lat"])
    out, src = {}, [S("HIFLD Electric Retail Service Territories", ELEC), S("HIFLD Electric Power Transmission Lines", TLINES)]
    prov = arc_query(ELEC, point=pt, fields="NAME,TYPE,HOLDING_CO,CUSTOMERS,YEAR", count=10)
    out["providers"] = [{"name": (p["attributes"]["NAME"] or "").title().replace("Llc", "LLC").replace(" - (Nc)", "").replace("Emc", "EMC"),
                         "type": (p["attributes"].get("TYPE") or "").title(), "customers": p["attributes"].get("CUSTOMERS"),
                         "year": p["attributes"].get("YEAR")} for p in prov]
    _likely_provider(ctx, out["providers"])
    tl = arc_query(TLINES, point=pt, miles=3, fields="VOLTAGE,VOLT_CLASS,OWNER,STATUS,SUB_1,SUB_2,TYPE", geometry=True, count=60, timeout=90)
    lines = []
    for f in tl:
        a, paths = f["attributes"], arc_paths(f.get("geometry"))
        d = dist_to_paths_mi(pt[0], pt[1], paths)
        if rings:
            d = min(d, min(dist_to_paths_mi(x, y, paths) for x, y in rings[0][::max(1, len(rings[0]) // 16)]))
        crosses = any(point_in_rings(p[0], p[1], rings) for path in paths for p in path) if rings else False
        kv = a.get("VOLTAGE") if (a.get("VOLTAGE") or 0) > 0 else None
        subs = [s for s in (a.get("SUB_1"), a.get("SUB_2")) if s and not str(s).upper().startswith(("UNKNOWN", "NOT AVAIL"))]
        lines.append({"kv": kv, "class": a.get("VOLT_CLASS"), "owner": None if (a.get("OWNER") or "").startswith("NOT") else (a.get("OWNER") or "").title(),
                      "status": (a.get("STATUS") or "").title(), "between": " to ".join(s.title() for s in subs), "ft": round(d * 5280), "crosses": crosses, "_p": paths})
    lines.sort(key=lambda l: l["ft"])
    out["lines"] = [{k: v for k, v in l.items() if k != "_p"} for l in lines[:6]]
    out["nearest_line_ft"] = lines[0]["ft"] if lines else None
    out["line_on_site"] = any(l["crosses"] for l in lines)
    near = lines[0]["ft"] / 5280 if lines else 1
    bb = frame_for_rings(rings, pad=1.4, min_miles=max(0.5, min(3, near * 2.4))) if rings else frame(pt[0], pt[1], max(0.5, near * 2.4))
    ms.new("power", "Power lines", bb, "light")
    for l in lines:
        ms.add("power", "line", [simplify(p, 0.00003) for p in l["_p"]], style="tline", label=f'{l["kv"]} kV' if l["kv"] else None,
               props={k: v for k, v in {"n": "Transmission line", "c": l.get("class"), "owner": l.get("owner"),
                                        "distance": "Crosses the site" if l.get("crosses") else f'{l["ft"]:,} ft from the site' if l.get("ft") is not None else None}.items() if v})
    ms.raster("power", "Labels", BASES["light_ref"])
    add_parcel(ms, "power", ctx)
    ms.legend("power", "Transmission line", "tline")
    return R(data=out, sources=src, note="Service territories overlap at the edges; confirm the provider for the exact address.")


# ---------------------------------------------------------------- critical habitat (USFWS)

HABITAT = "https://services.arcgis.com/QVENGdaPbd4LUkLV/arcgis/rest/services/USFWS_Critical_Habitat/FeatureServer"


def habitat(ctx):
    """Federally designated critical habitat near the site (endangered and threatened species)."""
    c, ms, rings = ctx["site"]["center"], ctx["maps"], site_rings(ctx)
    pt = (c["lon"], c["lat"])
    out, src = {"species": []}, [S("US Fish & Wildlife Service Critical Habitat", HABITAT)]
    feats = []
    for lid, stage in ((0, "Final"), (2, "Proposed")):
        try:
            for f in arc_query(f"{HABITAT}/{lid}", env=envelope(pt[0], pt[1], 5), fields="comname,sciname,listing_status", geometry=True, count=50, timeout=90):
                f["stage"] = stage
                feats.append(f)
        except Exception:
            pass
    best = {}
    for f in feats:
        a, paths = f["attributes"], arc_paths(f.get("geometry"))
        g = f.get("geometry") or {}
        d = dist_to_rings_mi(pt[0], pt[1], paths) if g.get("rings") else dist_to_paths_mi(pt[0], pt[1], paths)
        inside = bool(g.get("rings")) and (point_in_rings(pt[0], pt[1], paths) or any(point_in_rings(x, y, paths) for x, y in (grid_in(rings, 4) if rings else [])))
        k = a.get("comname")
        rec = {"species": k, "scientific": a.get("sciname"), "status": a.get("listing_status"), "stage": f["stage"], "miles": 0 if inside else round(d, 2), "inside": inside}
        if k not in best or rec["miles"] < best[k]["miles"]:
            best[k] = rec
        f["_p"], f["_poly"] = paths, bool(g.get("rings"))
        f["_props"] = {k2: v for k2, v in {"n": f"Critical habitat: {k}" if k else "Critical habitat", "c": a.get("listing_status"), "scientific": a.get("sciname")}.items() if v}
    out["species"] = sorted(best.values(), key=lambda s: s["miles"])
    out["on_site"] = any(s["inside"] for s in out["species"])
    out["within_half_mile"] = [s["species"] for s in out["species"] if s["miles"] <= 0.5]
    bb = frame(pt[0], pt[1], 3)
    ms.new("habitat", "Critical habitat", bb, "light")
    for f in feats:
        if f["_poly"]:
            ms.add("habitat", "polygon", [simplify(r, 0.0001) for r in f["_p"]], style="habitat", props=f.get("_props"))
        else:
            ms.add("habitat", "line", [simplify(p, 0.00005) for p in f["_p"]], style="habitat-line", props=f.get("_props"))
    ms.raster("habitat", "Labels", BASES["light_ref"])
    add_parcel(ms, "habitat", ctx)
    ms.add("habitat", "point", [pt[0], pt[1]], style="site-pin", label="Site")
    ms.legend("habitat", "Critical habitat", "habitat")
    return R(data=out, sources=src, note=None if feats else "No designated critical habitat within 5 miles")
