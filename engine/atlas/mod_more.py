"""More site and location modules: groceries, broadband, land cover history, historic places."""
from __future__ import annotations

import json
import re
import time

from .core import (arc_paths, arc_query, dist_to_rings_mi, drive_table, get_json, grid_in, hav_mi,
                   point_in_rings, qs, simplify)
from .maps import BASES, frame, frame_for_rings
from .mod_site import R, S, add_parcel, site_rings


def _pt(ctx):
    c = ctx["site"]["center"]
    return c["lon"], c["lat"]


def _ms_date(v):
    return time.strftime("%Y-%m-%d", time.gmtime(v / 1000)) if isinstance(v, (int, float)) else None


def _layer_date(url):
    """Last data edit date of an ArcGIS layer, if the server publishes it."""
    try:
        j = get_json(url + "?f=json", ttl=7 * 86400, timeout=30)
        return _ms_date((j.get("editingInfo") or {}).get("dataLastEditDate"))
    except Exception:
        return None


# ---------------------------------------------------------------- groceries (USDA SNAP retailers)

SNAP = "https://services1.arcgis.com/RLQu0rK7h4kbsBq5/arcgis/rest/services/snap_retailer_location_data/FeatureServer/0"
FULL_GROCERY = ("Supermarket", "Super Store")


def _store_name(n):
    n = (n or "").strip()
    n = re.sub(r"\s*(#|[A-Z]-|No\.?)?\s*\d{2,}\s*$", "", n)  # trailing store numbers ("#123", "T-1234")
    n = re.sub(r",?\s+(LP|LLC|Inc\.?|Co\.?)$", "", n, flags=re.I)
    return n.title().replace("'S", "'s") if n.isupper() else n


def _access_read(mins):
    if mins is None:
        return None
    if mins <= 5:
        return "Excellent"
    if mins <= 10:
        return "Good"
    if mins <= 15:
        return "Fair"
    return "Limited"


def grocery(ctx):
    """Full-line grocery stores (supermarkets and super stores) near the site, with drive times."""
    lon, lat = _pt(ctx)
    ms = ctx["maps"]
    types = ",".join(f"'{t}'" for t in FULL_GROCERY)
    feats = arc_query(SNAP, point=(lon, lat), miles=10, where=f"Store_Type IN ({types})",
                      fields="Store_Name,Store_Type,Latitude,Longitude,Store_Street_Address,City", count=2000, timeout=90)
    stores = []
    for f in feats:
        a = f["attributes"]
        try:
            y, x = float(a["Latitude"]), float(a["Longitude"])
        except (TypeError, ValueError, KeyError):
            continue
        stores.append({"name": _store_name(a.get("Store_Name")), "type": a.get("Store_Type"),
                       "address": " ".join(s for s in [(a.get("Store_Street_Address") or "").strip().title(),
                                                       (a.get("City") or "").strip().title()] if s),
                       "miles": round(hav_mi(lat, lon, y, x), 2), "lon": round(x, 6), "lat": round(y, 6)})
    stores.sort(key=lambda s: s["miles"])
    near = stores[:5]
    for s, (dmi, dmin) in zip(near, drive_table((lon, lat), [(s["lon"], s["lat"]) for s in near])):
        s["drive_miles"] = round(dmi, 1) if dmi is not None else None
        s["drive_min"] = round(dmin) if dmin is not None else None
    timed = [s["drive_min"] for s in near if s.get("drive_min") is not None]
    nearest_min = min(timed) if timed else None
    out = {
        "nearest": near,
        "count_1mi": sum(1 for s in stores if s["miles"] <= 1),
        "count_3mi": sum(1 for s in stores if s["miles"] <= 3),
        "count_5mi": sum(1 for s in stores if s["miles"] <= 5),
        "count_10mi": len(stores),
        "nearest_miles": stores[0]["miles"] if stores else None,
        "nearest_drive_min": nearest_min,
        "access": _access_read(nearest_min),
    }
    # map
    reach = max(1.0, min(10, (near[-1]["miles"] if near else 2) * 1.15))
    ms.new("grocery", "Grocery stores", frame(lon, lat, reach), "light")
    ms.raster("grocery", "Labels", BASES["light_ref"])
    add_parcel(ms, "grocery", ctx)
    named = {(s["lon"], s["lat"]) for s in near}
    for s in stores:
        if s["miles"] <= reach * 1.6:
            ms.add("grocery", "point", [s["lon"], s["lat"]], style="grocery",
                   label=s["name"] if (s["lon"], s["lat"]) in named else None,
                   props={"type": s["type"], "miles": s["miles"], "drive_min": s.get("drive_min")})
    ms.add("grocery", "point", [lon, lat], style="site-pin", label="Site")
    ms.legend("grocery", "Supermarket or super store", "grocery")
    note = "Counts are straight-line distance; drive times are typical, without traffic."
    if not stores:
        note = "No SNAP-authorized supermarket or super store within 10 miles."
    elif near and not timed:
        note += " Drive times were unavailable."
    return R(data=out, sources=[S("USDA SNAP Retailer Locations", SNAP, _layer_date(SNAP)),
                                S("OSRM routing (OpenStreetMap)", "https://router.project-osrm.org")], note=note)


# ---------------------------------------------------------------- broadband (FCC BDC via Esri; NC broadband status)

BDC = "https://services8.arcgis.com/peDZJliSvYims39Q/arcgis/rest/services/FCC_Broadband_Data_Collection_December_2024_View/FeatureServer"
BDC_VINTAGE = "December 2025"  # stated in the layer's item description (service name still reads 2024)
NCBB = "https://services.nconemap.gov/secure/rest/services/Broadband/NC_Broadband_Status_Latest/MapServer/10"
TECH = {0: "Other", 10: "Copper (DSL)", 40: "Cable", 50: "Fiber", 60: "Satellite (GSO)", 61: "Satellite (LEO)",
        70: "Fixed wireless (unlicensed)", 71: "Fixed wireless (licensed)", 72: "Fixed wireless (licensed by rule)"}
TIER = {"served": "100/20 Mbps or faster", "underserved": "25/3 to 100/20 Mbps", "unserved": "Under 25/3 Mbps"}


def broadband(ctx):
    """Who offers home internet at the site's census block(s), by technology and speed tier."""
    lon, lat = _pt(ctx)
    rings = site_rings(ctx)
    fields = "GEOID,TotalBSLs,ServedBSLs,UnderservedBSLs,UnservedBSLs,ServedBSLsFiber,ServedBSLsCable,UniqueProviders,UniqueProvidersFiber,UniqueProvidersCable"
    blocks = arc_query(f"{BDC}/4", rings=rings, fields=fields, count=50, timeout=90) if rings else []
    if not blocks:
        blocks = arc_query(f"{BDC}/4", point=(lon, lat), fields=fields, count=5, timeout=90)
    if not blocks:
        return R("error", note="No FCC broadband block found at the site")
    blk = [b["attributes"] for b in blocks]
    tot = lambda k: sum(int(b.get(k) or 0) for b in blk)
    geoids = [b["GEOID"] for b in blk]
    recs = arc_query(f"{BDC}/7", where="GEOID IN (" + ",".join(f"'{g}'" for g in geoids) + ")",
                     fields="GEOID,ProviderName,Technology,TotalBSLs,ServedBSLs,UnderservedBSLs,UnservedBSLs", count=2000, timeout=90)
    agg = {}
    for r in recs:
        a = r["attributes"]
        k = (a.get("ProviderName"), a.get("Technology"))
        d = agg.setdefault(k, {"total": 0, "served": 0, "underserved": 0, "unserved": 0})
        d["total"] += int(a.get("TotalBSLs") or 0)
        d["served"] += int(a.get("ServedBSLs") or 0)
        d["underserved"] += int(a.get("UnderservedBSLs") or 0)
        d["unserved"] += int(a.get("UnservedBSLs") or 0)
    nb = tot("TotalBSLs")
    providers = []
    for (name, tech), d in agg.items():
        best = "served" if d["served"] else "underserved" if d["underserved"] else "unserved"
        providers.append({"name": name, "technology": TECH.get(tech, str(tech)), "best_tier": TIER[best],
                          "locations": d["total"], "coverage_pct": round(100 * d["total"] / nb) if nb else None,
                          "locations_100_20": d["served"]})
    order = {"Fiber": 0, "Cable": 1}
    providers.sort(key=lambda p: (p["locations_100_20"] == 0, order.get(p["technology"], 2), -p["locations"]))
    wired = [p for p in providers if p["technology"] in ("Fiber", "Cable") and p["locations_100_20"]]
    out = {
        "vintage": BDC_VINTAGE,
        "blocks": geoids,
        "locations": nb,
        "served_pct": round(100 * tot("ServedBSLs") / nb) if nb else None,
        "underserved_pct": round(100 * tot("UnderservedBSLs") / nb) if nb else None,
        "unserved_pct": round(100 * tot("UnservedBSLs") / nb) if nb else None,
        "fiber_served_pct": round(100 * tot("ServedBSLsFiber") / nb) if nb else None,
        "cable_served_pct": round(100 * tot("ServedBSLsCable") / nb) if nb else None,
        "provider_count": len({p["name"] for p in providers}),
        "wired_100_20": sorted({p["name"] for p in wired}),
        "fiber_available": any(p["technology"] == "Fiber" and p["locations"] for p in providers),
        "providers": providers,
        "tiers": TIER,
    }
    src = [S(f"FCC Broadband Data Collection ({BDC_VINTAGE}), census block summary via Esri", BDC, BDC_VINTAGE)]
    if ctx["site"].get("state") == "NC":
        try:
            pts = arc_query(NCBB, point=(lon, lat), miles=0.25, fields="service_level,technology", count=2000, timeout=60)
            lv = [((p["attributes"].get("service_level") or "").lower()) for p in pts]
            out["nc_locations_quarter_mile"] = {"total": len(lv), "served": lv.count("served"),
                                                "underserved": lv.count("underserved"), "unserved": lv.count("unserved")}
            src.append(S("NC Broadband Office location status (NC OneMap)", NCBB))
        except Exception as e:
            out["nc_locations_error"] = str(e)
    note = ("Speeds are FCC speed tiers (served = 100/20 Mbps or faster), not exact plan speeds. "
            "Figures cover the whole census block; confirm service at the exact address.")
    return R(data=out, sources=src, note=note)


# ---------------------------------------------------------------- land cover (Annual NLCD, USGS)

NLCD = "https://imagery.geoplatform.gov/iipp/rest/services/Vegetation/USFS_EDW_NLCD_Landcover_CONUS/ImageServer"
NLCD_CLASS = {  # code: (name, group, official NLCD color)
    11: ("Open water", "Water", "#466b9f"), 12: ("Perennial ice/snow", "Water", "#d1def8"),
    21: ("Developed, open space", "Developed", "#dec5c5"), 22: ("Developed, low intensity", "Developed", "#d99282"),
    23: ("Developed, medium intensity", "Developed", "#eb0000"), 24: ("Developed, high intensity", "Developed", "#ab0000"),
    31: ("Barren land", "Barren", "#b3ac9f"), 41: ("Deciduous forest", "Forest", "#68ab5f"),
    42: ("Evergreen forest", "Forest", "#1c5f2c"), 43: ("Mixed forest", "Forest", "#b5c58f"),
    52: ("Shrub/scrub", "Shrub and grass", "#ccb879"), 71: ("Grassland/herbaceous", "Shrub and grass", "#dfdfc2"),
    81: ("Pasture/hay", "Pasture and crops", "#dcd939"), 82: ("Cultivated crops", "Pasture and crops", "#ab6c28"),
    90: ("Woody wetlands", "Wetlands", "#b8d9eb"), 95: ("Emergent herbaceous wetlands", "Wetlands", "#6c9fb8"),
}


def _nlcd_hist(rings, oid):
    p = {"f": "json", "geometry": json.dumps({"rings": rings, "spatialReference": {"wkid": 4326}}),
         "geometryType": "esriGeometryPolygon",
         "mosaicRule": json.dumps({"mosaicMethod": "esriMosaicLockRaster", "lockRasterIds": [oid]})}
    j = get_json(NLCD + "/computeHistograms", data=qs(p).encode(),
                 headers={"Content-Type": "application/x-www-form-urlencoded"}, ttl=30 * 86400, timeout=90)
    if j.get("error"):
        raise RuntimeError(j["error"].get("message"))
    h = (j.get("histograms") or [None])[0]
    if not h:
        return {}
    lo = int(round(h["min"] + 0.5))
    return {lo + i: n for i, n in enumerate(h["counts"]) if n and (lo + i) in NLCD_CLASS}


def _nlcd_summary(counts, acres):
    n = sum(counts.values())
    classes = sorted(({"code": k, "name": NLCD_CLASS[k][0], "group": NLCD_CLASS[k][1], "color": NLCD_CLASS[k][2],
                       "pct": round(100 * v / n, 1), "acres": round(acres * v / n, 1) if acres else None}
                      for k, v in counts.items()), key=lambda c: -c["pct"])
    groups = {}
    for k, v in counts.items():
        g = NLCD_CLASS[k][1]
        groups[g] = groups.get(g, 0) + v
    return classes, {g: round(100 * v / n, 1) for g, v in sorted(groups.items(), key=lambda x: -x[1])}, n


def landcover(ctx):
    """Share of the parcel in each land cover class now and in the earliest year mapped, from 30 m satellite data."""
    rings, ms = site_rings(ctx), ctx["maps"]
    if not rings:
        return R("skipped", note="No parcel outline to measure")
    cat = arc_query(NLCD, fields="objectid,beginyear", count=200, ttl=7 * 86400)
    years = sorted((int(f["attributes"]["beginyear"]), int(f["attributes"]["objectid"])) for f in cat
                   if f["attributes"].get("beginyear") is not None)
    if not years:
        return R("error", note="Land cover service returned no years")
    (y0, o0), (y1, o1) = years[0], years[-1]
    acres = ctx["site"].get("acres_gis") or ctx["site"].get("acres_recorded")
    now_c, now_g, n1 = _nlcd_summary(_nlcd_hist(rings, o1), acres)
    then_c, then_g, n0 = _nlcd_summary(_nlcd_hist(rings, o0), acres)
    if not n1:
        return R("error", note="No land cover pixels returned for the parcel")
    change = []
    for g in sorted(set(now_g) | set(then_g), key=lambda g: -(now_g.get(g, 0) + then_g.get(g, 0))):
        a, b = then_g.get(g, 0.0), now_g.get(g, 0.0)
        change.append({"group": g, "from_pct": a, "to_pct": b, "change_pts": round(b - a, 1)})
    out = {"latest_year": y1, "earliest_year": y0, "latest": now_c, "earliest": then_c,
           "groups_latest": now_g, "groups_earliest": then_g, "change": change,
           "top_class": now_c[0]["name"] if now_c else None, "pixels": n1}
    bb = frame_for_rings(rings, pad=1.2, min_miles=0.65)  # gray canvas has no tiles past ~2.4 m/px
    ms.new("landcover", f"Land cover {y1}", bb, "light")
    ms.raster("landcover", f"NLCD {y1}", NLCD, image_server=True, opacity=0.75)
    ms.raster("landcover", "Labels", BASES["light_ref"])
    add_parcel(ms, "landcover", ctx)
    for c in now_c:
        ms.legend("landcover", c["name"], f"nlcd-{c['code']}")
    return R(data=out, sources=[S("USGS Annual NLCD land cover (Collection 1.1, 30 m)", NLCD, str(y1))],
             note="Measured from 30-meter satellite pixels touching the parcel; small features can be missed.")


# ---------------------------------------------------------------- historic places (National Register)

NRHP_PTS = "https://services2.arcgis.com/FiaPA4ga0iQKduv3/arcgis/rest/services/nrhp_points_v1/FeatureServer/0"
NRHP_POLY = "https://services3.arcgis.com/OYP7N6mAJJCyH6hd/arcgis/rest/services/NationalRegisterofHistoricPlaces_Polygon/FeatureServer/0"


def historic(ctx):
    """National Register of Historic Places listings and districts within a mile, and whether the site is inside one."""
    lon, lat = _pt(ctx)
    rings, ms = site_rings(ctx), ctx["maps"]
    pts = arc_query(NRHP_PTS, point=(lon, lat), miles=5, fields="RESNAME,ResType,CertDate,Status,Address,City,NRIS_Refnum,Is_NHL,NARA_URL",
                    geometry=True, count=500, timeout=90)
    polys = arc_query(NRHP_POLY, point=(lon, lat), miles=5, fields="RESNAME,BND_TYPE,NR_PROPERTYID", geometry=True, count=500, timeout=90)
    removed = {str(f["attributes"].get("NRIS_Refnum")) for f in pts if (f["attributes"].get("Status") or "") == "Removed"}
    pts = [f for f in pts if str(f["attributes"].get("NRIS_Refnum")) not in removed]
    polys = [f for f in polys if str(f["attributes"].get("NR_PROPERTYID")) not in removed]
    samp = [(lon, lat)] + (grid_in(rings, 5) if rings else [])
    shapes = {}
    for f in polys:
        a, rr = f["attributes"], arc_paths(f.get("geometry"))
        if not rr:
            continue
        inside = any(point_in_rings(x, y, rr) for x, y in samp)
        d = 0.0 if inside else min(dist_to_rings_mi(lon, lat, rr), min((dist_to_rings_mi(x, y, rr) for x, y in samp), default=9e9))
        ref = str(a.get("NR_PROPERTYID") or "")
        if ref not in shapes or d < shapes[ref]["miles"]:
            shapes[ref] = {"name": a.get("RESNAME"), "ref": ref, "inside": inside, "miles": round(d, 2), "_r": rr}
    items = {}
    for f in pts:
        a, g = f["attributes"], f.get("geometry") or {}
        if "x" not in g:
            continue
        ref = str(a.get("NRIS_Refnum") or "")
        sh = shapes.get(ref)
        d = sh["miles"] if sh else round(hav_mi(lat, lon, g["y"], g["x"]), 2)
        cert = (a.get("CertDate") or "")[:4]
        items[ref] = {"name": a.get("RESNAME"), "type": (a.get("ResType") or "").lower() or None,
                      "status": a.get("Status"), "listed": cert if cert.isdigit() else None,
                      "address": ", ".join(s for s in [a.get("Address"), a.get("City")] if s),
                      "landmark": (a.get("Is_NHL") or "").strip().upper() in ("X", "Y", "YES", "TRUE", "1"),
                      "miles": d, "inside": bool(sh and sh["inside"]), "ref": ref, "record": a.get("NARA_URL"),
                      "lon": round(g["x"], 6), "lat": round(g["y"], 6)}
    for ref, sh in shapes.items():  # boundaries with no point record
        if ref not in items:
            items[ref] = {"name": sh["name"], "type": "district" if "district" in (sh["name"] or "").lower() else None,
                          "status": None, "listed": None, "address": None, "landmark": False,
                          "miles": sh["miles"], "inside": sh["inside"], "ref": ref, "record": None}
    allp = sorted(items.values(), key=lambda p: p["miles"])
    within = [p for p in allp if p["miles"] <= 1]
    inside = [p for p in allp if p["inside"]]
    out = {
        "within_1mi": within,
        "count_1mi": len(within),
        "districts_1mi": [p["name"] for p in within if p["type"] == "district"],
        "inside_listing": bool(inside),
        "inside": [p["name"] for p in inside],
        "nearest": allp[:3] if not within else [],
        "count_5mi": len(allp),
    }
    near = within[-1]["miles"] if within else (allp[0]["miles"] if allp else 1)
    span = max(0.7, min(5, near * 1.3))
    bb = frame_for_rings(rings, pad=1.2, min_miles=span) if rings else frame(lon, lat, span)
    ms.new("historic", "Historic places", bb, "light")
    for sh in shapes.values():
        ms.add("historic", "polygon", [simplify(r, 0.00003) for r in sh["_r"]], style="historic", label=None,
               props={k: v for k, v in {"n": sh.get("name"), "National Register": sh.get("ref"), "On the site": "Yes" if sh.get("inside") else None}.items() if v})
    ms.raster("historic", "Labels", BASES["light_ref"])
    for p in allp:
        if "lon" in p:
            ms.add("historic", "point", [p["lon"], p["lat"]], style="historic-point", label=p["name"] if p["miles"] <= span * 1.5 else None,
                   props={"type": p["type"], "listed": p["listed"]})
    add_parcel(ms, "historic", ctx)
    ms.add("historic", "point", [lon, lat], style="site-pin", label="Site")
    if shapes:
        ms.legend("historic", "Listed boundary", "historic")
    ms.legend("historic", "National Register listing", "historic-point")
    note = None if within else ("No National Register listing within 1 mile" + ("" if allp else " or 5 miles"))
    return R(data=out, sources=[S("National Register of Historic Places points (NPS data via Esri)", NRHP_PTS, _layer_date(NRHP_PTS)),
                                S("National Register of Historic Places boundaries (NPS data via HIFLD)", NRHP_POLY, _layer_date(NRHP_POLY))],
             note=note)
