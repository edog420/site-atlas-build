"""Extra site modules from the data catalog's tier 1-2 gaps: sewer plants, landslide models, grid capacity, rail, road projects.

Every module returns R(...) plus a "summary" tile {value, label, tone} computed by fixed rules from the data it found.
Nothing is filled in by guess: when a source fails the module says so (status "error" or "skipped") with a note.
"""
from __future__ import annotations

import base64
import io
import math
import re
import time

from .core import (arc_paths, arc_query, dist_to_paths_mi, envelope, get_json, hav_mi, merc, qs,
                   simplify, unmerc)
from .maps import BASES, export, frame, frame_for_rings
from .mod_site import R, S, add_parcel, site_rings

YEAR = int(time.strftime("%Y"))


def _pt(ctx):
    c = ctx["site"]["center"]
    return c["lon"], c["lat"]


def _ms_date(v):
    return time.strftime("%Y-%m-%d", time.gmtime(v / 1000)) if isinstance(v, (int, float)) else None


def _layer_date(url):
    try:
        j = get_json(url + "?f=json", ttl=7 * 86400, timeout=30)
        return _ms_date((j.get("editingInfo") or {}).get("dataLastEditDate"))
    except Exception:
        return None


def tile(value, label, tone="neutral"):
    return {"value": value, "label": label, "tone": tone}


def _done(r, summary):
    r["summary"] = summary
    return r


def _nc_only(ctx):
    return ctx["site"].get("state") != "NC"


def _clean(s):
    s = re.sub(r"\s+", " ", (s or "").strip())
    return s or None


def _title(s):
    s = _clean(s)
    if not s:
        return None
    if s.isupper() or s.islower():
        s = s.title()
    s = re.sub(r"\b(Nc|Us|Sr|Cp&L|Ii|Iii|Msd)\b", lambda m: m.group(0).upper(), s)
    s = re.sub(r"(?<=[\w).,] )(To|Of|And|The|At|In|On|Near|From|With|For)\b", lambda m: m.group(0).lower(), s)
    for a, b in (("Llc", "LLC"), ("Inc", "Inc"), ("Wwtp", "WWTP"), ("Wwtf", "WWTF"), ("Wrf", "WRF"), ("Msd", "MSD"), ("Nc ", "NC "),
                 ("Usda", "USDA"), ("U S ", "US "), ("Mhp", "MHP"), ("Wtp", "WTP"), ("Rewa", "ReWa"), ("Kub", "KUB"),
                 ("Stp", "STP"), ("Wrrf", "WRRF"), ("Mud", "MUD"), ("Psd", "PSD")):
        s = re.sub(rf"\b{a.strip()}\b", b.strip(), s)
    return s


# ---------------------------------------------------------------- sewer treatment plants (NC DWR NPDES)

NPDES = "https://services2.arcgis.com/kCu40SDxsCGcuUWO/arcgis/rest/services/NPDES_Wastewater_Discharge_Permits/FeatureServer/0"
NONDIS = "https://services2.arcgis.com/kCu40SDxsCGcuUWO/arcgis/rest/services/NPDES_Non_Discharge_Permits_(View)/FeatureServer/0"
SEWAGE_TYPES = ("Municipal Wastewater Discharge, Large", "Municipal Wastewater Discharge, < 1MGD", "Discharging 100% Domestic < 1MGD")
NONDIS_TYPES = ("Reclaimed Water", "Wastewater Irrigation", "Single-Family Residence Wastewater Irrigation", "High-Rate Infiltration",
                "Other Non-Discharge Wastewater", "Closed-Loop Recycle")


def _plant_kind(a):
    """public = a sewer utility plant (municipal permit, or a city/county-owned plant named as a sewer plant)."""
    t = a.get("PERMIT_TYPE") or ""
    own = a.get("OWNER_TYPE") or ""
    name = a.get("FACILITY") or ""
    if t.startswith("Municipal"):
        return "public"
    if own in ("Government - Municipal", "Government - County") and re.search(r"WWTP|WWTF|WRF|sewer|wastewater|water reclamation", name, re.I):
        return "public"
    return "private"


def _plants(url, lon, lat, miles, types, fields):
    w = "PERMIT_TYPE IN (" + ",".join("'" + t.replace("'", "''") + "'" for t in types) + ")"
    feats = arc_query(url, point=(lon, lat), miles=miles, where=w, fields=fields, geometry=True, count=2000, timeout=90)
    seen = {}
    for f in feats:
        a, g = f["attributes"], f.get("geometry") or {}
        if "x" not in g:
            continue
        pn = a.get("PERMITNUMBER")
        d = round(hav_mi(lat, lon, g["y"], g["x"]), 2)
        if pn not in seen or d < seen[pn]["miles"]:
            seen[pn] = {"a": a, "miles": d, "lon": round(g["x"], 6), "lat": round(g["y"], 6)}
    return sorted(seen.values(), key=lambda p: p["miles"])


# EPA ECHO: every Clean Water Act permit in the country, with design and actual average flow (MGD) from the
# discharge monitoring reports. Spatial queries on this service are unreliable, so filter on its lat/lon fields.
ECHO_CWA = "https://echogeo.epa.gov/arcgis/rest/services/ECHO/Facilities/MapServer/2"
ECHO_FIELDS = ("SOURCE_ID,CWP_NAME,CWP_FACILITY_TYPE_INDICATOR,CWP_PERMIT_TYPE_DESC,CWP_PERMIT_STATUS_DESC,"
               "CWP_MAJOR_MINOR_STATUS_FLAG,CWP_TOTAL_DESIGN_FLOW_NMBR,CWP_ACTUAL_AVERAGE_FLOW_NMBR,CWP_EXPIRATION_DATE,"
               "CWP_CURRENT_VIOL,CWP_STATE_WATER_BODY_NAME,DFR_URL,FAC_LAT,FAC_LONG")


def _echo(lon, lat, miles, potw_only=True):
    dy = miles / 69.0
    dx = miles / (69.0 * max(0.2, math.cos(math.radians(lat))))
    w = (f"FAC_LAT BETWEEN {lat - dy:.5f} AND {lat + dy:.5f} AND FAC_LONG BETWEEN {lon - dx:.5f} AND {lon + dx:.5f}")
    if potw_only:
        w = "CWP_FACILITY_TYPE_INDICATOR='POTW' AND " + w
    feats = arc_query(ECHO_CWA, where=w, fields=ECHO_FIELDS, count=1000, timeout=90)
    out = []
    for f in feats:
        a = f["attributes"]
        if a.get("FAC_LAT") is None or a.get("FAC_LONG") is None:
            continue
        d = round(hav_mi(lat, lon, a["FAC_LAT"], a["FAC_LONG"]), 2)
        if d <= miles:
            out.append((d, a))
    out.sort(key=lambda x: x[0])
    return out


def _mgd(v):
    return round(v, 3) if isinstance(v, (int, float)) and v > 0 else None


def _used_pct(design, actual):
    return round(100 * actual / design) if design and actual is not None and actual >= 0 else None


def _echo_plant(d, a):
    design, actual = _mgd(a.get("CWP_TOTAL_DESIGN_FLOW_NMBR")), a.get("CWP_ACTUAL_AVERAGE_FLOW_NMBR")
    actual = round(actual, 3) if isinstance(actual, (int, float)) and actual >= 0 else None
    status = a.get("CWP_PERMIT_STATUS_DESC")
    name = a.get("CWP_NAME") or ""
    public = (a.get("CWP_FACILITY_TYPE_INDICATOR") == "POTW" and status != "Terminated"
              and not re.search(r"sludge|biosolid|pretreat", name, re.I))
    return {"name": _title(name), "permit": a.get("SOURCE_ID"), "owner": None, "owner_type": None,
            "kind": "public" if public else "private", "permit_type": a.get("CWP_PERMIT_TYPE_DESC"),
            "major": a.get("CWP_MAJOR_MINOR_STATUS_FLAG") == "M", "design_mgd": design,
            "design_gpd": round(design * 1e6) if design else None, "actual_mgd": actual if design else actual,
            "used_pct": _used_pct(design, actual), "violation_now": a.get("CWP_CURRENT_VIOL") == "Yes",
            "receiving_water": _title(a.get("CWP_STATE_WATER_BODY_NAME")),
            "permit_status": status, "permit_expires": _ms_date(a.get("CWP_EXPIRATION_DATE")),
            "facility_status": None, "miles": d, "record": (a.get("DFR_URL") or "").replace("http://", "https://") or None,
            "lon": round(a["FAC_LONG"], 6), "lat": round(a["FAC_LAT"], 6)}


def _sewer_plants_echo(ctx):
    """Outside NC: public sewer plants from EPA ECHO (design and actual flow), 10 miles, widening to 30 if few."""
    lon, lat = _pt(ctx)
    ms = ctx["maps"]
    raw = _echo(lon, lat, 30)
    allp = [_echo_plant(d, a) for d, a in raw if not re.search(r"sludge|biosolid|pretreat", a.get("CWP_NAME") or "", re.I)]
    plants = [p for p in allp if p["miles"] <= 10 and p["permit_status"] != "Terminated"]
    public = [p for p in plants if p["kind"] == "public"]
    wider = [p for p in allp if p["miles"] > 10 and p["kind"] == "public"] if len(public) < 2 else []
    big = [p for p in public if p["design_mgd"]]
    used = [p for p in big if p["actual_mgd"] is not None]
    headroom = round(sum(p["design_mgd"] - p["actual_mgd"] for p in used), 3) if used else None
    out = {
        "plants": plants[:12], "count_10mi": len(plants), "public_count_10mi": len(public),
        "private_count_10mi": len(plants) - len(public),
        "nearest_public": public[0] if public else None,
        "largest_10mi": max(big, key=lambda p: p["design_mgd"]) if big else None,
        "total_design_mgd_10mi": round(sum(p["design_mgd"] for p in big), 3) if big else None,
        "total_actual_mgd_10mi": round(sum(p["actual_mgd"] for p in used), 3) if used else None,
        "headroom_mgd_10mi": headroom,
        "regional_public_10_30mi": [{k: p[k] for k in ("name", "permit", "owner", "design_mgd", "actual_mgd", "used_pct",
                                                        "permit_status", "miles", "record", "lon", "lat")} for p in wider[:4]],
        "non_discharge_10mi": None,
        "flow_basis": "EPA ECHO: design flow on the permit and actual average flow from discharge monitoring reports",
    }
    np_ = public[0] if public else (wider[0] if wider else None)
    if np_:
        mi = np_["miles"]
        tone = "good" if mi <= 3 else "watch" if mi <= 10 else "bad"
        if np_.get("used_pct") is not None and np_["used_pct"] >= 85:
            tone = "watch" if tone == "good" else tone
        summ = tile(f"{mi:.1f} mi", "Nearest public sewer plant", tone)
    else:
        summ = tile("None", "Public sewer plant in 30 mi", "bad")
    reach = max(1.5, min(30, max([p["miles"] for p in (public[:2] or plants[:3] or wider[:1])] or [3]) * 1.2))
    ms.new("sewer_plants", "Sewer treatment plants", frame(lon, lat, reach), "light")
    ms.raster("sewer_plants", "Labels", BASES["light_ref"])
    add_parcel(ms, "sewer_plants", ctx)
    for p in plants + wider[:2]:
        ms.add("sewer_plants", "point", [p["lon"], p["lat"]], style="wwtp-public" if p["kind"] == "public" else "wwtp-private",
               label=p["name"] if p["kind"] == "public" else None,
               props={"mgd": p["design_mgd"], "used_pct": p.get("used_pct"), "miles": p["miles"]})
    ms.add("sewer_plants", "point", [lon, lat], style="site-pin", label="Site")
    ms.legend("sewer_plants", "Public treatment plant", "wwtp-public")
    if len(plants) > len(public):
        ms.legend("sewer_plants", "Other sewage permit", "wwtp-private")
    note = ("Design flow is the permitted capacity and actual flow the recent average reported to EPA, both in million gallons per day; "
            "the gap is a rough ceiling on spare capacity, not an allocation. Ask the utility what it can commit.")
    if not plants:
        note = "No sewage treatment plant permits within 10 miles. " + note
    return _done(R(data=out, sources=[S("EPA ECHO Clean Water Act facilities (NPDES)", "https://echo.epa.gov/")], note=note), summ)


def sewer_plants(ctx):
    """Wastewater treatment plants near the site: who owns them, how big they are built, how far away."""
    if _nc_only(ctx):
        return _sewer_plants_echo(ctx)
    lon, lat = _pt(ctx)
    ms = ctx["maps"]
    fields = "PERMITNUMBER,PERMIT_TYPE,PERMIT_STATUS,PERMIT_EXPIRATION_DT,FACILITY,FACILITY_STATUS,OWNER,OWNER_TYPE,MAJOR,ASBUILTFLOWQTYGPD,URL"
    raw = _plants(NPDES, lon, lat, 10, SEWAGE_TYPES, fields)
    plants = []
    for p in raw:
        a = p["a"]
        gpd = a.get("ASBUILTFLOWQTYGPD")
        plants.append({
            "name": _title(a.get("FACILITY")), "permit": a.get("PERMITNUMBER"), "owner": _title(a.get("OWNER")),
            "owner_type": a.get("OWNER_TYPE"), "kind": _plant_kind(a), "permit_type": a.get("PERMIT_TYPE"),
            "major": a.get("MAJOR") == 1, "design_mgd": round(gpd / 1e6, 3) if isinstance(gpd, (int, float)) and gpd > 0 else None,
            "design_gpd": gpd if isinstance(gpd, (int, float)) and gpd > 0 else None,
            "permit_status": a.get("PERMIT_STATUS"), "permit_expires": _ms_date(a.get("PERMIT_EXPIRATION_DT")) or a.get("PERMIT_EXPIRATION_DT"),
            "facility_status": a.get("FACILITY_STATUS"), "miles": p["miles"], "record": a.get("URL"),
            "lon": p["lon"], "lat": p["lat"]})
    public = [p for p in plants if p["kind"] == "public"]
    src = [S("NC DWR NPDES wastewater discharge permits", NPDES, _layer_date(NPDES))]
    try:  # actual average flow from EPA ECHO, matched by permit number
        flows = {a.get("SOURCE_ID"): a for _, a in _echo(lon, lat, 30)}
        for p in plants:
            a = flows.get(p["permit"])
            if a:
                act = a.get("CWP_ACTUAL_AVERAGE_FLOW_NMBR")
                p["actual_mgd"] = round(act, 3) if isinstance(act, (int, float)) and act >= 0 else None
                p["used_pct"] = _used_pct(p["design_mgd"], p["actual_mgd"])
                p["violation_now"] = a.get("CWP_CURRENT_VIOL") == "Yes"
        if any("actual_mgd" in p for p in plants):
            src.append(S("EPA ECHO discharge monitoring (actual average flow)", "https://echo.epa.gov/"))
    except Exception:
        pass
    wider = []
    if len(public) < 2:  # look farther for the regional public plants a project would most likely tie into
        try:
            for p in _plants(NPDES, lon, lat, 30, SEWAGE_TYPES[:2], fields):
                a = p["a"]
                if p["miles"] <= 10 or a.get("PERMITNUMBER") in {x["permit"] for x in plants}:
                    continue
                gpd = a.get("ASBUILTFLOWQTYGPD")
                wider.append({"name": _title(a.get("FACILITY")), "permit": a.get("PERMITNUMBER"), "owner": _title(a.get("OWNER")),
                              "design_mgd": round(gpd / 1e6, 3) if isinstance(gpd, (int, float)) and gpd > 0 else None,
                              "permit_status": a.get("PERMIT_STATUS"), "miles": p["miles"], "record": a.get("URL"),
                              "lon": p["lon"], "lat": p["lat"]})
        except Exception:
            pass
    nondis = []
    try:
        for p in _plants(NONDIS, lon, lat, 10, NONDIS_TYPES,
                         "PERMITNUMBER,PERMIT_TYPE,PERMIT_STATUS,FACILITY,FACILITY_STATUS,OWNER,OWNER_TYPE,URL"):
            a = p["a"]
            nondis.append({"name": _title(a.get("FACILITY")), "permit": a.get("PERMITNUMBER"), "type": a.get("PERMIT_TYPE"),
                           "owner": _title(a.get("OWNER")), "permit_status": a.get("PERMIT_STATUS"), "miles": p["miles"],
                           "record": a.get("URL"), "lon": p["lon"], "lat": p["lat"]})
        src.append(S("NC DWR non-discharge permits (spray, drip, reclaimed water)", NONDIS, _layer_date(NONDIS)))
    except Exception as e:
        nondis = None
        nd_err = str(e)
    big = [p for p in plants if p["design_mgd"]]
    out = {
        "plants": plants[:12],
        "count_10mi": len(plants),
        "public_count_10mi": len(public),
        "private_count_10mi": len(plants) - len(public),
        "nearest_public": public[0] if public else None,
        "largest_10mi": max(big, key=lambda p: p["design_mgd"]) if big else None,
        "total_design_mgd_10mi": round(sum(p["design_mgd"] for p in big), 3) if big else None,
        "total_actual_mgd_10mi": round(sum(p["actual_mgd"] for p in big if p.get("actual_mgd") is not None), 3) if any(p.get("actual_mgd") is not None for p in big) else None,
        "headroom_mgd_10mi": round(sum(p["design_mgd"] - p["actual_mgd"] for p in big if p["kind"] == "public" and p.get("actual_mgd") is not None), 3) if any(p["kind"] == "public" and p.get("actual_mgd") is not None for p in big) else None,
        "regional_public_10_30mi": wider[:4],
        "non_discharge_10mi": nondis[:8] if nondis else ([] if nondis is not None else None),
    }
    if nondis is None:
        out["non_discharge_error"] = nd_err
    # tile: distance to the nearest public plant
    np_ = public[0] if public else (wider[0] if wider else None)
    if np_:
        mi = np_["miles"]
        tone = "good" if mi <= 3 else "watch" if mi <= 10 else "bad"
        summ = tile(f"{mi:.1f} mi", "Nearest public sewer plant", tone)
    else:
        summ = tile("None", "Public sewer plant in 30 mi", "bad")
    # map
    reach = max(1.5, min(30, max([p["miles"] for p in (public[:2] or plants[:3] or wider[:1])] or [3]) * 1.2))
    ms.new("sewer_plants", "Sewer treatment plants", frame(lon, lat, reach), "light")
    ms.raster("sewer_plants", "Labels", BASES["light_ref"])
    add_parcel(ms, "sewer_plants", ctx)
    for p in plants:
        ms.add("sewer_plants", "point", [p["lon"], p["lat"]], style="wwtp-public" if p["kind"] == "public" else "wwtp-private",
               label=p["name"] if (p["kind"] == "public" or (p["design_mgd"] or 0) >= 0.05) else None,
               props={"mgd": p["design_mgd"], "owner": p["owner"], "miles": p["miles"]})
    for p in wider[:2]:
        ms.add("sewer_plants", "point", [p["lon"], p["lat"]], style="wwtp-public", label=p["name"],
               props={"mgd": p["design_mgd"], "owner": p["owner"], "miles": p["miles"]})
    for p in nondis or []:
        ms.add("sewer_plants", "point", [p["lon"], p["lat"]], style="nondischarge", label=None, props={"type": p["type"], "miles": p["miles"]})
    ms.add("sewer_plants", "point", [lon, lat], style="site-pin", label="Site")
    ms.legend("sewer_plants", "Public treatment plant", "wwtp-public")
    if len(plants) > len(public):
        ms.legend("sewer_plants", "Private or package plant", "wwtp-private")
    if nondis:
        ms.legend("sewer_plants", "Non-discharge system (spray, drip, reuse)", "nondischarge")
    note = ("Design flow is the as-built capacity on the state permit (million gallons per day); it is not how much capacity is left. "
            "Ask the utility for allocation. Many small permits show 'Expired' while the state renews them.")
    if not plants:
        note = "No sewage treatment plant permits within 10 miles. " + note
    return _done(R(data=out, sources=src, note=note), summ)


# ---------------------------------------------------------------- landslide models (NC Geological Survey via NC DEQ)

DEQ = "https://maps.deq.nc.gov/arcgis/rest/services/DEMLR"
SLIDE = f"{DEQ}/North_Carolina_Probability_of_Sliding_Model/MapServer"
DEBRIS = f"{DEQ}/North_Carolina_Channelized_Debris_Flow_Model/MapServer"


def _legend_colors(service):
    """label -> RGB of each legend swatch, read from the service itself."""
    j = get_json(service + "/legend?f=json", ttl=30 * 86400, timeout=60)
    from PIL import Image
    out = {}
    for lyr in j.get("layers", []):
        for x in lyr.get("legend", []):
            try:
                im = Image.open(io.BytesIO(base64.b64decode(x["imageData"]))).convert("RGBA")
                px = im.getpixel((im.width // 2, im.height // 2))
                if px[3] > 0:
                    out[x.get("label") or lyr.get("layerName") or "Mapped"] = px[:3]
            except Exception:
                continue
    return out


def _seg_d(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = 0 if dx == dy == 0 else max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - ax - t * dx, py - ay - t * dy)


def _raster_classes(service, bbox, colors, rings, size=900):
    """Read a map service's own rendering over bbox (Web Mercator) and, per legend class, measure the share of the
    parcel's pixels in it and the distance from the parcel to the nearest pixel of it.
    Returns ({label: share_pct}, {label: nearest_ft}, pixels_inside)."""
    from PIL import Image, ImageDraw
    x0, y0, x1, y1 = bbox
    if (x1 - x0) >= (y1 - y0):
        w, h = size, max(200, round(size * (y1 - y0) / (x1 - x0)))
    else:
        w, h = max(200, round(size * (x1 - x0) / (y1 - y0))), size
    b = export(service, list(bbox), transparent=True, size=(w, h), timeout=120)
    if not b:
        raise RuntimeError("map service returned no image")
    im = Image.open(io.BytesIO(b)).convert("RGBA")
    W, H = im.size
    prings = [[((merc(x, y)[0] - x0) / (x1 - x0) * W, (y1 - merc(x, y)[1]) / (y1 - y0) * H) for x, y in r] for r in rings]
    mask = Image.new("L", (W, H), 0)
    dr = ImageDraw.Draw(mask)
    for r in prings:  # each parcel of the site
        dr.polygon(r, fill=255)
    mk = mask.load()
    px = im.load()
    lut = {}
    def cls(p):
        if p[3] < 128:
            return None
        k = p[:3]
        if k not in lut:
            best = None
            for lab, c in colors.items():
                d = abs(k[0] - c[0]) + abs(k[1] - c[1]) + abs(k[2] - c[2])
                if d <= 60 and (best is None or d < best[0]):
                    best = (d, lab)
            lut[k] = best[1] if best else None
        return lut[k]
    inside_n, hit_in, outside = 0, {k: 0 for k in colors}, {k: [] for k in colors}
    for yy in range(H):
        for xx in range(W):
            lab = cls(px[xx, yy])
            if mk[xx, yy]:
                inside_n += 1
                if lab:
                    hit_in[lab] += 1
            elif lab:
                outside[lab].append((xx + 0.5, yy + 0.5))
    bx0 = min(x for r in prings for x, _ in r); bx1 = max(x for r in prings for x, _ in r)
    by0 = min(y for r in prings for _, y in r); by1 = max(y for r in prings for _, y in r)
    segs = [(r[i - 1][0], r[i - 1][1], r[i][0], r[i][1]) for r in prings for i in range(len(r))]
    m_per_px = (x1 - x0) / W * math.cos(math.radians(unmerc((x0 + x1) / 2, (y0 + y1) / 2)[1]))
    share, near_ft = {}, {}
    for lab in colors:
        share[lab] = round(100 * hit_in[lab] / inside_n, 1) if inside_n else None
        if hit_in[lab]:
            near_ft[lab] = 0
            continue
        lb = sorted((math.hypot(max(bx0 - x, 0, x - bx1), max(by0 - y, 0, y - by1)), x, y) for x, y in outside[lab])
        best = None
        for low, x, y in lb:  # bounding-box distance is a lower bound, so stop once it passes the best exact distance
            if best is not None and low >= best:
                break
            d = min(_seg_d(x, y, *s) for s in segs)
            best = d if best is None else min(best, d)
        near_ft[lab] = round(best * m_per_px * 3.28084) if best is not None else None
    return share, near_ft, inside_n, round(m_per_px, 2)


USGS_SLIDE = "https://tiles.arcgis.com/tiles/v01gqwM5QqNysAAi/arcgis/rest/services/US_Landslide_Susceptibility/MapServer"
USGS_LS_PTS = "https://services.arcgis.com/v01gqwM5QqNysAAi/arcgis/rest/services/US_Landslide_point_v2/FeatureServer/11"
USGS_CLASS = {"1": "Lowest", "2": "Low", "3": "Moderate", "4": "High", "5": "Highest"}


def _usgs_slide(ctx):
    """Outside NC: the USGS national landslide susceptibility map (Mirus et al. 2024, ~90 m) and the USGS landslide inventory."""
    rings, ms = site_rings(ctx), ctx["maps"]
    lon, lat = _pt(ctx)
    if not rings:
        return R("skipped", note="No parcel outline to measure")
    bbox = frame_for_rings(rings, pad=0.6, min_miles=0.3)
    out, src, errs = {}, [], []
    try:
        cs = {USGS_CLASS.get(k, k): v for k, v in _legend_colors(USGS_SLIDE).items() if k in USGS_CLASS}
        if not cs:
            raise RuntimeError("no legend")
        share, near, n, mpp = _raster_classes(USGS_SLIDE, bbox, cs, rings)
        share = {k: v for k, v in share.items() if v}
        out["classes"] = share
        out["high_pct"] = round(sum(v for k, v in share.items() if k in ("High", "Highest")), 1)
        out["moderate_pct"] = round(share.get("Moderate", 0), 1)
        out["susceptible"] = bool(out["high_pct"] or out["moderate_pct"])
        out["top_class"] = next((k for k in reversed(list(USGS_CLASS.values())) if share.get(k)), None)
        src.append(S("USGS U.S. Landslide Susceptibility map (2024, ~90 m)", "https://www.usgs.gov/tools/us-landslide-inventory-and-susceptibility-map"))
    except Exception as e:
        errs.append(f"susceptibility map: {e}")
    try:
        pts = arc_query(USGS_LS_PTS, point=(lon, lat), miles=5, fields="LS_Type,Date_Min,Confidence,Fatalities", geometry=True, count=500, timeout=60)
        rows = []
        for f in pts:
            g, a = f.get("geometry") or {}, f["attributes"]
            if "x" not in g:
                continue
            rows.append({"lon": round(g["x"], 5), "lat": round(g["y"], 5), "miles": round(hav_mi(lon, lat, g["x"], g["y"]), 2),
                         "type": (a.get("LS_Type") or "").strip() or None, "confidence": a.get("Confidence"),
                         "date": time.strftime("%Y-%m-%d", time.gmtime(a["Date_Min"] / 1000)) if isinstance(a.get("Date_Min"), (int, float)) else None})
        rows.sort(key=lambda r: r["miles"])
        out["inventory"] = {"within_1mi": sum(r["miles"] <= 1 for r in rows), "within_5mi": len(rows), "nearest": rows[:12]}
        src.append(S("USGS U.S. Landslide Inventory", USGS_LS_PTS))
    except Exception as e:
        errs.append(f"landslide inventory: {e}")
    if not src:
        return R("error", note="; ".join(errs))
    hi, mod = out.get("high_pct") or 0, out.get("moderate_pct") or 0
    inv1 = (out.get("inventory") or {}).get("within_1mi") or 0
    tone = "bad" if hi >= 10 or inv1 >= 3 else "watch" if hi or mod >= 10 or inv1 else "good"
    summ = tile(f"{hi:g}% high" if hi else f"{mod:g}% moderate" if mod else "Low", "Landslide-prone share of site", tone) if "classes" in out else \
        tile(str(inv1), "Mapped landslides within 1 mile", tone)
    ms.new("slide_risk", "Landslide susceptibility", bbox, "imagery")
    ms.raster("slide_risk", "USGS landslide susceptibility", USGS_SLIDE, opacity=0.55)
    ms.raster("slide_risk", "Roads and labels", BASES["transport"], opacity=0.9)
    add_parcel(ms, "slide_risk", ctx)
    for r in (out.get("inventory") or {}).get("nearest", []):
        ms.add("slide_risk", "point", [r["lon"], r["lat"]], style="slide-pt", props={"n": "Mapped landslide", **{k: r[k] for k in ("type", "date", "confidence", "miles") if r.get(k)}})
    for lab, sty in (("Highest or high susceptibility", "slide-high"), ("Moderate susceptibility", "slide-mod")):
        ms.legend("slide_risk", lab, sty)
    if out.get("inventory", {}).get("nearest"):
        ms.legend("slide_risk", "Mapped landslide", "slide-pt")
    note = ("Share of the parcel in each class of the USGS national susceptibility map, a ~90 m screening model that ranks "
            "places by relative likelihood; it flags steep ground broadly. A geotechnical study governs.")
    if errs:
        note += " Not available: " + "; ".join(errs) + "."
    return _done(R(data=out, sources=src, note=note), summ)


def slide_risk(ctx):
    """Is the parcel in a mapped landslide or debris-flow susceptible zone (NC Geological Survey statewide models;
    elsewhere the USGS national susceptibility map and landslide inventory)."""
    if _nc_only(ctx):
        return _usgs_slide(ctx)
    rings, ms = site_rings(ctx), ctx["maps"]
    lon, lat = _pt(ctx)
    if not rings:
        return R("skipped", note="No parcel outline to measure")
    bbox = frame_for_rings(rings, pad=0.6, min_miles=0.3)
    out, src, errs = {}, [], []
    try:
        cs = _legend_colors(SLIDE)
        if not cs:
            raise RuntimeError("no legend")
        share, near, n, mpp = _raster_classes(SLIDE, bbox, cs, rings)
        out["sliding"] = {"classes": list(cs), "parcel_pct": share, "nearest_ft": near, "pixels": n, "pixel_m": mpp}
        src.append(S("NC Geological Survey Probability of Sliding model (NC DEQ)", SLIDE))
    except Exception as e:
        errs.append(f"sliding model: {e}")
    try:
        cs = _legend_colors(DEBRIS)
        if not cs:
            raise RuntimeError("no legend")
        lab = next(iter(cs))
        share, near, n, mpp = _raster_classes(DEBRIS, bbox, {lab: cs[lab]}, rings)
        out["debris_flow"] = {"parcel_pct": share[lab], "nearest_ft": near[lab], "on_site": bool(share[lab]), "pixels": n, "pixel_m": mpp,
                              "what": "Source area and transport path of channelized debris flows in a large storm (5+ in. of rain in 24 hours)"}
        src.append(S("NC Geological Survey Channelized Debris Flow model (NC DEQ)", DEBRIS))
    except Exception as e:
        errs.append(f"debris-flow model: {e}")
    if not src:
        return R("error", note="; ".join(errs))
    sl = (out.get("sliding") or {}).get("parcel_pct") or {}
    hi, mod = sl.get("High") or 0, sl.get("Moderate") or 0
    if out.get("sliding"):
        out["high_pct"], out["moderate_pct"] = hi, mod
        out["susceptible"] = bool(hi or mod)
    df = (out.get("debris_flow") or {}).get("parcel_pct") or 0
    # tile
    if "sliding" in out:
        if hi >= 5 or df >= 5:
            tone = "bad"
        elif hi > 0 or mod >= 10 or df > 0:
            tone = "watch"
        else:
            tone = "good"
        val = f"{hi:g}% high" if hi else f"{mod:g}% moderate" if mod else "None"
        summ = tile(val, "Landslide-prone share of site", tone)
    else:
        summ = tile(f"{df:g}%" if df else "None", "Debris-flow path on site", "bad" if df >= 5 else "watch" if df else "good")
    # map
    ms.new("slide_risk", "Landslide susceptibility", bbox, "imagery")
    ms.raster("slide_risk", "Probability of sliding", SLIDE, opacity=0.6)
    ms.raster("slide_risk", "Debris-flow paths", DEBRIS, opacity=0.8)
    ms.raster("slide_risk", "Roads and labels", BASES["transport"], opacity=0.9)
    add_parcel(ms, "slide_risk", ctx)
    ms.legend("slide_risk", "High probability of sliding", "slide-high")
    ms.legend("slide_risk", "Moderate probability of sliding", "slide-mod")
    ms.legend("slide_risk", "Debris-flow source and path", "debris-path")
    mpp = (out.get("sliding") or out.get("debris_flow") or {}).get("pixel_m")
    note = (f"Share of the parcel's area in each mapped class, measured from the state's own map at {mpp} m per pixel. "
            "The state says these models flag many places that never slide; a geotechnical study governs.")
    if errs:
        note += " Not available: " + "; ".join(errs) + "."
    return _done(R(data=out, sources=src, note=note), summ)


# ---------------------------------------------------------------- grid capacity for new generation (Duke Energy DG guidance)

DUKE_DG = "https://services3.arcgis.com/oX5r75R7mapdoI2F/arcgis/rest/services/Duke_Energy_Distributed_Guidance_2023/FeatureServer"
DG_STYLE = {"<2 MW Site Limit": "dg-2", "<3 MW Site Limit": "dg-3", "<6 MW Site Limit": "dg-6", "<10 MW Site Limit": "dg-10"}


def _clip(ring, box):
    """Sutherland-Hodgman clip of a ring to [x0, y0, x1, y1]."""
    x0, y0, x1, y1 = box
    def cut(pts, inside, inter):
        out = []
        for i, cur in enumerate(pts):
            prev = pts[i - 1]
            if inside(cur):
                if not inside(prev):
                    out.append(inter(prev, cur))
                out.append(cur)
            elif inside(prev):
                out.append(inter(prev, cur))
        return out
    def ix(xv):
        return lambda a, b: [xv, a[1] + (b[1] - a[1]) * (xv - a[0]) / ((b[0] - a[0]) or 1e-12)]
    def iy(yv):
        return lambda a, b: [a[0] + (b[0] - a[0]) * (yv - a[1]) / ((b[1] - a[1]) or 1e-12), yv]
    pts = ring
    for inside, inter in ((lambda p: p[0] >= x0, ix(x0)), (lambda p: p[0] <= x1, ix(x1)),
                          (lambda p: p[1] >= y0, iy(y0)), (lambda p: p[1] <= y1, iy(y1))):
        if not pts:
            break
        pts = cut(pts, inside, inter)
    return pts if len(pts) >= 3 else None


def _dg_shapes(layer, field, box):
    p = {"f": "json", "where": "1=1", "outFields": field, "returnGeometry": "true", "outSR": 4326, "inSR": 4326,
         "geometry": ",".join(str(round(v, 6)) for v in box), "geometryType": "esriGeometryEnvelope",
         "spatialRel": "esriSpatialRelIntersects", "geometryPrecision": 5, "maxAllowableOffset": 0.0002}
    j = get_json(f"{DUKE_DG}/{layer}/query?" + qs(p), ttl=30 * 86400, timeout=90)
    if j.get("error"):
        raise RuntimeError(j["error"].get("message"))
    out = []
    for f in j.get("features", []):
        rr = [c for c in (_clip(r, box) for r in arc_paths(f.get("geometry"))) if c]
        if rr:
            out.append((f["attributes"].get(field), rr))
    return out


def grid_capacity(ctx):
    """Duke Energy's published guidance on how much new distributed generation (solar, batteries) the local grid can take."""
    lon, lat = _pt(ctx)
    ms = ctx["maps"]
    try:
        lim = arc_query(f"{DUKE_DG}/2", point=(lon, lat), fields="Limits", count=5, ttl=30 * 86400)
        con = arc_query(f"{DUKE_DG}/3", point=(lon, lat), fields="Constrained_Category", count=5, ttl=30 * 86400)
    except Exception as e:
        return R("error", note=f"Duke Energy guidance map did not answer ({e}).")
    if not lim and not con:
        return _done(R("done", data={"in_duke_area": False}, sources=[S("Duke Energy Distributed Generation Locational Guidance (Feb 2023)", DUKE_DG, "2023-02")],
                       note="The site is outside the area Duke Energy mapped (it may be served by another utility or co-op)."),
                     tile("n/a", "Duke grid guidance", "neutral"))
    limit = lim[0]["attributes"].get("Limits") if lim else None
    cat = con[0]["attributes"].get("Constrained_Category") if con else None
    m = re.search(r"(\d+(?:\.\d+)?)\s*MW", limit or "")
    constrained = None if cat is None else not cat.lower().startswith("not constrained")
    out = {"in_duke_area": True, "site_limit": limit, "site_limit_mw": float(m.group(1)) if m else None,
           "constraint": cat, "constrained": constrained, "as_of": "February 2023",
           "what": "One-square-mile blocks; the limit is the largest single distributed-generation project the circuit is likely to accept."}
    mw = out["site_limit_mw"]
    if constrained:
        tone = "bad"
    elif mw is not None:
        tone = "good" if mw >= 6 else "watch"
    else:
        tone = "neutral"
    summ = tile(f"<{mw:g} MW" if mw is not None else ("Constrained" if constrained else "Open"), "Grid room for new solar", tone)
    # map: the 1-sq-mi blocks around the site, clipped to the frame
    bb = frame(lon, lat, 3)
    (ax, ay), (bx, by) = unmerc(bb[0], bb[1]), unmerc(bb[2], bb[3])
    box = [ax, ay, bx, by]
    ms.new("grid_capacity", "Grid capacity for new generation", bb, "light")
    try:
        for val, rr in _dg_shapes(2, "Limits", box):
            ms.add("grid_capacity", "polygon", [simplify(r, 0.0002) for r in rr], style=DG_STYLE.get(val, "dg-10"), props={"limit": val})
            ms.legend("grid_capacity", f"Site limit {val.replace(' Site Limit', '')}", DG_STYLE.get(val, "dg-10"))
        for val, rr in _dg_shapes(3, "Constrained_Category", box):
            if val and not val.lower().startswith("not"):
                ms.add("grid_capacity", "polygon", [simplify(r, 0.0002) for r in rr], style="dg-constrained", props={"category": val})
                ms.legend("grid_capacity", "Constrained circuit", "dg-constrained")
    except Exception as e:
        out["map_error"] = str(e)
    ms.raster("grid_capacity", "Labels", BASES["light_ref"])
    add_parcel(ms, "grid_capacity", ctx)
    ms.add("grid_capacity", "point", [lon, lat], style="site-pin", label="Site")
    return _done(R(data=out, sources=[S("Duke Energy Distributed Generation Locational Guidance (Feb 2023)", DUKE_DG, "2023-02")],
                   note="Guidance for generators (solar, storage), not a promise of service for new load; Duke runs an interconnection study for every project. Map dated February 2023."),
                 summ)


# ---------------------------------------------------------------- freight rail (BTS / FRA North American Rail Network)

RAIL = "https://services.arcgis.com/xOi1kZaI0eWDREZv/arcgis/rest/services/NTAD_North_American_Rail_Network_Lines/FeatureServer/0"
RAIL_OWNERS = {"NS": "Norfolk Southern", "CSXT": "CSX Transportation", "BLU": "Blue Ridge Southern Railroad", "AMTK": "Amtrak",
               "GSM": "Great Smoky Mountains Railroad", "NCRR": "North Carolina Railroad", "BNSF": "BNSF Railway", "UP": "Union Pacific"}
RAIL_NET = {"M": "Main line", "I": "Industrial or lead track", "A": "Abandoned"}


def rail(ctx):
    """Nearest rail lines, who runs them, and whether they are main line or industry track."""
    lon, lat = _pt(ctx)
    rings, ms = site_rings(ctx), ctx["maps"]
    feats = arc_query(RAIL, point=(lon, lat), miles=10, fields="RROWNER1,TRKRGHTS1,SUBDIV,NET,PASSNGR,TRACKS,YARDNAME",
                      geometry=True, count=2000, timeout=90)
    segs = []
    for f in feats:
        a, paths = f["attributes"], arc_paths(f.get("geometry"))
        if not paths:
            continue
        d = dist_to_paths_mi(lon, lat, paths)
        if rings:
            d = min(d, min(dist_to_paths_mi(x, y, paths) for x, y in rings[0][::max(1, len(rings[0]) // 12)]))
        own = a.get("RROWNER1")
        segs.append({"owner_code": own, "owner": RAIL_OWNERS.get(own, own), "net": a.get("NET"),
                     "type": RAIL_NET.get(a.get("NET"), f"Other (code {a.get('NET')})" if a.get("NET") else None),
                     "subdivision": _title(a.get("SUBDIV")), "passenger": bool(a.get("PASSNGR")), "miles": round(d, 2), "_p": paths})
    segs.sort(key=lambda s: s["miles"])
    active = [s for s in segs if s["net"] in ("M", "I")]
    lines, seen = [], set()
    for s in segs:
        k = (s["owner"], s["subdivision"], s["type"])
        if k in seen:
            continue
        seen.add(k)
        lines.append({k2: v for k2, v in s.items() if k2 != "_p"})
    out = {"lines": lines[:8], "nearest_active_miles": active[0]["miles"] if active else None,
           "nearest_active": {k: v for k, v in active[0].items() if k != "_p"} if active else None,
           "nearest_main_miles": next((s["miles"] for s in segs if s["net"] == "M"), None),
           "railroads_10mi": sorted({s["owner"] for s in active if s["owner"]}),
           "segments_10mi": len(segs)}
    mi = out["nearest_active_miles"]
    if mi is None:
        summ = tile("None", "Active rail within 10 mi", "bad" if ctx.get("type") == "industrial" else "neutral")
    else:
        tone = ("good" if mi <= 1 else "watch" if mi <= 5 else "bad") if ctx.get("type") == "industrial" else "neutral"
        summ = tile(f"{mi:.1f} mi", "Nearest active rail line", tone)
    reach = max(0.8, min(10, (mi or 3) * 1.4))
    bb = frame_for_rings(rings, pad=1.2, min_miles=reach) if rings else frame(lon, lat, reach)
    ms.new("rail", "Rail lines", bb, "light")
    for s in segs:
        if s["net"] == "A":
            continue
        ms.add("rail", "line", [simplify(p, 0.00003) for p in s["_p"]], style="rail-main" if s["net"] == "M" else "rail-other",
               props={"owner": s["owner"], "type": s["type"]})
    ms.raster("rail", "Labels", BASES["light_ref"])
    add_parcel(ms, "rail", ctx)
    ms.add("rail", "point", [lon, lat], style="site-pin", label="Site")
    ms.legend("rail", "Main line", "rail-main")
    ms.legend("rail", "Industrial, yard or other track", "rail-other")
    return _done(R(data=out, sources=[S("BTS/FRA North American Rail Network lines", RAIL, _layer_date(RAIL))],
                   note=None if segs else "No rail line within 10 miles."), summ)


# ---------------------------------------------------------------- planned road projects (NCDOT STIP 2024-2033)

STIP = "https://services.arcgis.com/NuWFvHYDMVmmxMeM/arcgis/rest/services/NCDOT_STIP_Financial_Data/FeatureServer"


def _stip_status(a):
    c = (a.get("comment") or "").upper()
    cy = (a.get("constructionyear") or "").strip().upper()
    if "COMPLETE" in c and "INCOMPLETE" not in c:
        return "Complete"
    if "UNDER CONSTRUCTION" in c:
        return "Under construction"
    if cy == "NOT FUNDED":
        return "Not funded"
    if "PRELIMINARY ENGINEERING" in cy:
        return "Design only"
    if cy.isdigit():
        return "Planned" if int(cy) >= YEAR else f"Scheduled {cy}"
    return "Listed"


SCDOT_PROJ = ("https://services1.arcgis.com/VaY7cY9pvUYUP1Lf/arcgis/rest/services/LinearProgrammedProjects1/FeatureServer/0",
              "https://services1.arcgis.com/VaY7cY9pvUYUP1Lf/arcgis/rest/services/Point_Programmed_Projects/FeatureServer/0")
TDOT_PROJ = "https://spatial.tdot.tn.gov/arcgis/rest/services/Roadway_Projects/Projects_Public_Viewer/FeatureServer/0"
TDOT_STATUS = {"LET": "Under construction", "ACTIVE": "Planned", "CONSTCOMP": "Complete", "COMPLETE": "Complete",
               "OPEN": "Under construction", "INACTIVE": "Not funded"}
TDOT_PHASE = {"PE": "Design", "PE-N": "Environmental study", "PE-D": "Design", "ROW": "Right of way", "CONST": "Construction"}


def _sc_status(a):
    act = (a.get("ProjectAct") or "").strip()
    cy = a.get("CON_Year") or 0
    if act == "Construction":
        return "Under construction" if not cy or cy >= YEAR - 2 else f"Let for construction {cy}"
    if act in ("Design/Development", "Right of Way", "Preconstruction"):
        return "Planned" if cy and cy >= YEAR else ("Design only" if not cy else f"Was scheduled {cy}")
    if "Complete" in act:
        return "Complete"
    return act or "Listed"


def _state_projects(ctx, lon, lat, box):
    """Yields (attrs-normalized dict, geometry) for SC and TN projects."""
    st = ctx["site"].get("state")
    if st == "SC":
        f = "ProjectID,ProjectNam,ProjectDes,ProjectTyp,ProjectAct,ROW_Year,CON_Year,RouteDescr,URL"
        for url in SCDOT_PROJ:
            for x in arc_query(url, env=box, fields=f, geometry=True, count=2000, timeout=90):
                a = x["attributes"]
                yield ({"tip": a.get("ProjectID"), "route": _clean(a.get("RouteDescr")) or _clean(a.get("ProjectNam")),
                        "what": _clean(a.get("ProjectDes")) or _clean(a.get("ProjectNam")), "mode": _clean(a.get("ProjectTyp")),
                        "category": None, "right_of_way": a.get("ROW_Year") or None, "construction": a.get("CON_Year") or None,
                        "cost_thousands": None, "status": _sc_status(a), "comment": _clean(a.get("ProjectAct")),
                        "link": (a.get("URL") or "").strip() or None}, x.get("geometry") or {})
    elif st == "TN":
        f = ("PIN,ROUTE_NUMBERS,PROJECT_TITLE,PROGRAM_TYPE,TERMINI,SCOPE_OF_WORK,PROJECT_BID_AMOUNT,CURRENT_BUDGETED_PHASE,"
             "ESTIMATED_COMPLETION_DATE,PROJECT_STATUS,PROJECT_WEB_LINK,WORK_TYPE_INDICATOR")
        for x in arc_query(TDOT_PROJ, env=box, fields=f, geometry=True, count=2000, timeout=90, offset=0.00005):
            a = x["attributes"]
            if (a.get("PROGRAM_TYPE") or "").lower().startswith("resurfac"):
                continue  # routine paving clutters the list
            status = TDOT_STATUS.get((a.get("PROJECT_STATUS") or "").upper(), _title(a.get("PROJECT_STATUS")) or "Listed")
            done = _ms_date(a.get("ESTIMATED_COMPLETION_DATE"))
            bid = a.get("PROJECT_BID_AMOUNT")
            yield ({"tip": a.get("PIN"), "route": _clean(a.get("ROUTE_NUMBERS")),
                    "what": _clean(a.get("PROJECT_TITLE")) or " ".join(filter(None, [_clean(a.get("WORK_TYPE_INDICATOR")), _clean(a.get("TERMINI"))])),
                    "mode": _clean(a.get("WORK_TYPE_INDICATOR")), "category": _clean(a.get("PROGRAM_TYPE")),
                    "right_of_way": None, "construction": done[:4] if done else None,
                    "phase": TDOT_PHASE.get(a.get("CURRENT_BUDGETED_PHASE") or "", a.get("CURRENT_BUDGETED_PHASE")),
                    "cost_thousands": round(bid / 1000) if isinstance(bid, (int, float)) and bid > 0 else None,
                    "status": status, "comment": _clean(a.get("SCOPE_OF_WORK")), "est_completion": done,
                    "link": a.get("PROJECT_WEB_LINK")}, x.get("geometry") or {})


ROAD_SRC = {
    "SC": ("SCDOT programmed projects (statewide map layers)", SCDOT_PROJ[0],
           "From SCDOT's public programmed-projects layers; years can lag the current STIP, so confirm schedules with SCDOT."),
    "TN": ("TDOT projects (public project viewer)", TDOT_PROJ,
           "From TDOT's public project viewer; routine resurfacing left out. Cost is the bid amount where the project has been let, in thousands."),
}


def road_projects(ctx):
    """State transportation projects within 5 miles: what, where, when, and the listed cost (NC STIP, SCDOT, TDOT)."""
    st = ctx["site"].get("state")
    if st not in ("NC", "SC", "TN"):
        return R("skipped", note="State road program data covers NC, SC and TN for now")
    lon, lat = _pt(ctx)
    rings, ms = site_rings(ctx), ctx["maps"]
    box = envelope(lon, lat, 5)
    fields = "tip,route,description,mode,category,rightofwayyear,constructionyear,projectcost,comment"
    projs = {}
    if st == "NC":
        rows = ((f["attributes"], f.get("geometry") or {}) for lid in (1, 0)
                for f in arc_query(f"{STIP}/{lid}", env=box, fields=fields, geometry=True, count=2000, timeout=90))
    else:
        rows = _state_projects(ctx, lon, lat, box)
    for a, g in rows:
        if True:
            paths = arc_paths(g) or ([[[g["x"], g["y"]]]] if "x" in g else [[pt] for pt in g.get("points") or []])
            if not paths:
                continue
            d = dist_to_paths_mi(lon, lat, paths) if any(len(p) > 1 for p in paths) else hav_mi(lat, lon, paths[0][0][1], paths[0][0][0])
            if rings:
                d = min(d, min(dist_to_paths_mi(x, y, paths) if any(len(p) > 1 for p in paths) else
                               hav_mi(y, x, paths[0][0][1], paths[0][0][0]) for x, y in rings[0][::max(1, len(rings[0]) // 12)]))
            if d > 5:
                continue
            tip = a.get("tip")
            if st == "NC":
                base = {"tip": tip, "route": _title(a.get("route")), "what": _title(a.get("description")),
                        "mode": _title(a.get("mode")), "category": a.get("category"),
                        "right_of_way": _clean(a.get("rightofwayyear")), "construction": _clean(a.get("constructionyear")),
                        "cost_thousands": a.get("projectcost"), "status": _stip_status(a), "comment": _clean(a.get("comment"))}
            else:
                base = {k: (_title(v) if k in ("what",) and isinstance(v, str) and v.isupper() else v) for k, v in a.items()}
            p = projs.setdefault(tip, dict(base, miles=round(d, 2), _g=[], _pt=not any(len(x) > 1 for x in paths)))
            p["miles"] = min(p["miles"], round(d, 2))
            p["_g"] += paths
    lst = sorted(projs.values(), key=lambda p: p["miles"])
    active = [p for p in lst if p["status"] not in ("Complete",)]
    funded = [p for p in active if p["status"] in ("Under construction", "Planned")
              or (p["status"].startswith("Scheduled") and p["status"][-4:].isdigit() and int(p["status"][-4:]) >= YEAR - 1)]
    out = {"projects": [{k: v for k, v in p.items() if not k.startswith("_")} for p in lst[:20]],
           "count_5mi": len(lst), "open_5mi": len(active), "funded_3mi": sum(1 for p in funded if p["miles"] <= 3),
           "nearest": {k: v for k, v in active[0].items() if not k.startswith("_")} if active else None,
           "cost_units": "STIP cost in thousands of dollars, as listed"}
    n3 = out["funded_3mi"]
    summ = tile(str(n3), "Funded road projects, 3 mi", "good" if n3 else "neutral")
    reach = max(1.0, min(5, (lst[min(len(lst), 8) - 1]["miles"] if lst else 2) * 1.2))
    bb = frame_for_rings(rings, pad=1.2, min_miles=reach) if rings else frame(lon, lat, reach)
    ms.new("road_projects", "Planned road projects", bb, "light")
    for p in lst:
        sty = "stip-done" if p["status"] == "Complete" else "stip-unfunded" if p["status"] in ("Not funded", "Design only") else "stip"
        if p["_pt"]:
            ms.add("road_projects", "point", p["_g"][0][0], style=sty + "-pt", label=p["tip"], props={"what": p["what"], "status": p["status"]})
        else:
            ms.add("road_projects", "line", [simplify(x, 0.00003) for x in p["_g"]], style=sty, label=p["tip"],
                   props={"what": p["what"], "status": p["status"]})
    ms.raster("road_projects", "Labels", BASES["light_ref"])
    add_parcel(ms, "road_projects", ctx)
    ms.add("road_projects", "point", [lon, lat], style="site-pin", label="Site")
    ms.legend("road_projects", "Funded or under construction", "stip")
    ms.legend("road_projects", "Not funded or design only", "stip-unfunded")
    ms.legend("road_projects", "Complete", "stip-done")
    if st == "NC":
        src = S("NCDOT STIP 2024-2033 project locations", STIP, _layer_date(f"{STIP}/1"))
        note = ("From the adopted 2024-2033 STIP map; schedules shift with each update, so confirm dates with NCDOT. "
                "Costs are as listed in the STIP, in thousands of dollars.")
    else:
        name, url, note = ROAD_SRC[st]
        src = S(name, url, _layer_date(url))
    return _done(R(data=out, sources=[src], note=note if lst else "No state road project within 5 miles."), summ)
