"""Comps: apartments, new-home communities, land sales and absorption.

    python3 -m atlas comps <report dir> [--obs observations.json] [--miles 10] [--units N] [--class A] [--product garden]

What makes it accurate rather than easy:
- Candidates come from official records first (county assessor parcels, recorded deeds, HUD LIHTC), not from whatever a
  search engine shows. Every apartment complex within the radius is in the pool, so the five picked are the five that
  match best, not the five that were easiest to find.
- Each comp gets a comparability score (distance, vintage, size, class, product) and a separate confidence score
  (how many sources, do they agree, how fresh, how reliable, how complete). Ranking uses both.
- Rents are cross-checked across sources per unit type. Disagreements are shown, never averaged away silently.
- Land sales are screened for arm's length (deed type, assessor flags, sale-to-assessed ratio), bundled deals are
  combined, prices are time-adjusted with the FHFA house price index, and robust outliers (MAD) are removed.
- Nothing is invented: a figure with no source stays blank and the gap is listed.

Web research (rents, occupancy, builder prices) goes in an observations file that Claude fills. Run once without
--obs to get comps-todo.json, the exact list of properties and facts to collect. Format is in OBS_FORMAT below.
Writes comps.json (full detail) and research-comps.json (merge with `python3 -m atlas merge <dir> <file>`).
"""
from __future__ import annotations

import difflib
import json
import math
import os
import re
import statistics as st
import sys
import time
from datetime import date, datetime, timedelta, timezone

from .core import arc_paths, centroid, sale_price, get_json, hav_mi, key, osm_point, overpass, pmap, qs, rings_area_acres, save_json
from .locate import load_county
from .reliability import rate

TODAY = date.today()
YEAR = TODAY.year
ONEMAP = "https://services.nconemap.gov/secure/rest/services/NC1Map_Parcels/FeatureServer/1"
LIHTC = "https://services.arcgis.com/VTyQ9soqVukalItT/arcgis/rest/services/LIHTC/FeatureServer/0"
HUD_MF = "https://services.arcgis.com/VTyQ9soqVukalItT/arcgis/rest/services/MULTIFAMILY_PROPERTIES_ASSISTED/FeatureServer/0"
ACS_VAC = "https://services.arcgis.com/P3ePLMYs2RVChkJx/arcgis/rest/services/ACS_Housing_Units_Vacancy_Status_View_Centroids/FeatureServer/1"
BPS = "https://www2.census.gov/econ/bps/County/co{yymm}{kind}.txt"
HPI_DEFAULT = {"NC": "NCSTHPI", "TN": "TNSTHPI"}   # FHFA all-transactions index; registry can name a metro series

OBS_FORMAT = {
    "apartments": [{
        "key": "id from comps-todo.json (or leave out and give name + lat/lon)", "name": "Seasons at Cane Creek",
        "units": 276, "year_built": 2016, "renovated": None, "product": "garden | midrise | townhome | btr | senior",
        "affordable": False, "amenities": ["pool", "fitness", "clubhouse", "garages", "dog park"],
        "observations": [
            {"kind": "rent", "beds": 2, "rent_min": 1500, "rent_max": 1720, "sqft_min": 1050, "sqft_max": 1200,
             "basis": "from | range | unit | average", "source": "Property website", "url": "https://...", "asOf": "2026-12-07"},
            {"kind": "unit", "beds": 2, "rent": 1585, "sqft": 1104, "source": "apartments.com", "url": "https://...", "asOf": "2026-12-07"},
            {"kind": "occupancy", "value": 94.5, "source": "Broker report", "url": "https://...", "asOf": "2026-10-01"},
            {"kind": "available", "value": 12, "source": "Property website", "url": "https://...", "asOf": "2026-12-07"},
            {"kind": "concession", "months_free": 1, "text": "One month free on 13-month leases", "source": "...", "url": "...", "asOf": "..."},
            {"kind": "leaseup", "opened": "2025-03", "occupancy": 88, "source": "News", "url": "...", "asOf": "2026-11-15"},
            {"kind": "class", "value": "A", "source": "Broker report", "url": "...", "asOf": "..."},
        ]}],
    "communities": [{
        "key": "id from comps-todo.json", "name": "Tap Root", "builder": "...",
        "observations": [
            {"kind": "listing", "price": 489900, "sqft": 1850, "beds": 3, "status": "active | pending", "source": "Zillow", "url": "...", "asOf": "..."},
            {"kind": "base_price", "plan": "The Aspen", "price": 449900, "sqft": 1700, "source": "Builder website", "url": "...", "asOf": "..."},
            {"kind": "lots_total", "value": 120, "source": "Planning approval", "url": "...", "asOf": "..."}]},
        {"name": "Shiloh Valley", "builder": "Meritage Homes", "product": "detached | townhome", "address": "123 Main St, Piedmont, SC",
         "lat": 34.70, "lon": -82.46, "note": "No key: a community selling now with no county-record match (NewHomeSource first).",
         "observations": [{"kind": "base_price", "plan": "From", "price": 304900, "sqft": 1542, "sqft_max": 2995,
                           "source": "NewHomeSource", "url": "https://www.newhomesource.com/community/...", "asOf": "2026-12-08"}]}],
    "land": [{"kind": "listing", "price": 900000, "acres": 10.2, "address": "...", "lat": 35.4, "lon": -82.5,
              "zoning": "...", "source": "LoopNet", "url": "...", "asOf": "..."}],
}


# ---------------------------------------------------------------- small helpers

def _arc_all(layer: str, where: str, *, point=None, miles=None, fields="*", geometry=False, centroid_=False,
             max_rows=6000, timeout=120) -> list[dict]:
    """ArcGIS query with paging (arc_query stops at the server's page size)."""
    out, off = [], 0
    while len(out) < max_rows:
        p = {"f": "json", "where": where, "outFields": fields, "returnGeometry": str(geometry).lower(), "outSR": 4326,
             "inSR": 4326, "geometryPrecision": 6, "spatialRel": "esriSpatialRelIntersects", "resultOffset": off or None}
        if centroid_:
            p["returnCentroid"] = "true"
        if point:
            p.update(geometry=json.dumps({"x": point[0], "y": point[1]}), geometryType="esriGeometryPoint",
                     distance=miles, units="esriSRUnit_StatuteMile")
        body = qs(p)
        j = get_json(layer.rstrip("/") + "/query", data=body.encode(), headers={"Content-Type": "application/x-www-form-urlencoded"},
                     timeout=timeout, ttl=12 * 3600)
        if j.get("error"):
            raise RuntimeError(f"{layer}: {j['error'].get('message')}")
        f = j.get("features", [])
        out += f
        if not f or not (j.get("exceededTransferLimit") or (j.get("properties") or {}).get("exceededTransferLimit")):
            break
        off += len(f)
    return out


def _pt(feat) -> tuple[float, float] | None:
    c = feat.get("centroid")
    if c and "x" in c:
        return c["x"], c["y"]
    g = feat.get("geometry") or {}
    if "x" in g:
        return g["x"], g["y"]
    r = arc_paths(g)
    return centroid(r) if r else None


def _num(v):
    try:
        if v in (None, "", " "):
            return None
        return float(str(v).replace(",", "").replace("$", ""))
    except ValueError:
        return None


def _date(v) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000, tz=timezone.utc).date() if v > 1e11 else None
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%m/%d/%Y", "%Y-%m", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:len(datetime(2000, 1, 1).strftime(fmt))], fmt).date()
        except ValueError:
            continue
    return None


def _wmedian(vals: list[tuple[float, float]]) -> float | None:
    """Weighted median of (value, weight)."""
    v = sorted((x, w) for x, w in vals if x is not None and w and w > 0)
    if not v:
        return None
    tot, run = sum(w for _, w in v), 0.0
    for x, w in v:
        run += w
        if run >= tot / 2:
            return x
    return v[-1][0]


def _wq(vals, q):
    v = sorted((x, w) for x, w in vals if x is not None and w and w > 0)
    if not v:
        return None
    tot, run = sum(w for _, w in v), 0.0
    for x, w in v:
        run += w
        if run >= tot * q:
            return x
    return v[-1][0]


def _mad_z(vals: list[float]) -> list[float]:
    """Robust z-scores (median absolute deviation). Stable with few points, unlike mean/stdev."""
    if len(vals) < 4:
        return [0.0] * len(vals)
    m = st.median(vals)
    mad = st.median([abs(v - m) for v in vals]) or 1e-9
    return [0.6745 * (v - m) / mad for v in vals]


def _fresh(d: date | None) -> float:
    """1.0 when read in the last 30 days, falling to 0.3 at 180 days and 0 after a year."""
    if not d:
        return 0.2
    age = (TODAY - d).days
    if age <= 30:
        return 1.0
    if age <= 180:
        return 1.0 - 0.7 * (age - 30) / 150
    if age <= 365:
        return 0.3 * (365 - age) / 185
    return 0.0


def _grade(x: float) -> str:
    return "High" if x >= 75 else "Medium" if x >= 50 else "Low"


def _src(name, url, as_of=None, extra=None):
    s = {"name": name, "url": url, "asOf": as_of or TODAY.isoformat()}
    s["reliability"] = rate(name, url)
    if extra:
        s.update(extra)
    return s


def _short(v) -> str:
    """$850k, $2.19M"""
    return "–" if v is None else f"${v / 1e6:.2f}M" if v >= 1e6 else f"${v / 1000:.0f}k"


def _count_word(n: int) -> str:
    return ("No", "One", "Two", "Three", "Four", "Five")[min(5, n)]


def _money(v, d=0):
    return "–" if v is None else f"${v:,.{d}f}"


# ---------------------------------------------------------------- subject

def subject(rep: dict, args) -> dict:
    site = rep["site"]
    ins = {i["id"]: i for i in rep.get("insights", [])}
    z = ((rep.get("sections", {}).get("zoning") or {}).get("data") or {}).get("district") or {}
    units = args.units or (ins.get("unit_yield") or {}).get("value")
    return {"lat": site["center"]["lat"], "lon": site["center"]["lon"], "county": site["county"], "state": site["state"],
            "acres": site.get("acres_recorded") or site.get("acres_gis"), "zoning": z.get("code"), "jurisdiction": z.get("jurisdiction"),
            "land_value": ((rep.get("sections", {}).get("overview") or {}).get("data") or {}).get("land_value"),
            "type": rep["meta"].get("project_type", "multifamily"), "units": units, "year": YEAR + 2,
            "klass": (args.klass or "A").upper(), "product": args.product or "garden"}


# ---------------------------------------------------------------- county sales adapters

def _registry(state: str, county: str) -> dict:
    return load_county(state, county) if state and county else {}


def counties_near(sub: dict, miles: float) -> list[tuple[str, str]]:
    """Counties whose land falls inside the search radius (TIGERweb)."""
    try:
        j = get_json("https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/tigerWMS_Current/MapServer/82/query?" + qs({
            "geometry": f"{sub['lon']},{sub['lat']}", "geometryType": "esriGeometryPoint", "inSR": 4326, "distance": miles,
            "units": "esriSRUnit_StatuteMile", "outFields": "BASENAME,STATE", "returnGeometry": "false", "f": "json"}), ttl=30 * 86400)
        st_ab = {"37": "NC", "47": "TN", "45": "SC", "13": "GA", "51": "VA"}
        out = [(st_ab.get(f["attributes"]["STATE"], ""), f["attributes"]["BASENAME"]) for f in j.get("features", [])]
        return [x for x in out if x[0]] or [(sub["state"], sub["county"])]
    except Exception:
        return [(sub["state"], sub["county"])]


BAD_INSTRUMENTS = {"QCD", "DCL", "DTH", "CRD", "TRD", "ADJ", "PLT", "EAD", "WLL", "CMD", "ESM", "EST"}  # deeds that are not open-market sales


def sales_for_county(state: str, county: str, sub: dict, miles: float, months: int) -> tuple[list[dict], dict | None]:
    """Recorded sales from the county's open layer, normalized. Uses registry 'comps_sales' (preferred) or 'sales'."""
    reg = _registry(state, county)
    cfg = reg.get("comps_sales") or reg.get("sales")
    if not cfg:
        return [], None
    since = TODAY - timedelta(days=30 * months)
    cw = (cfg.get("where") or "").replace("{since_year}", str(since.year))
    if isinstance(cfg["date"], list) or "{since_year}" in (cfg.get("where") or ""):
        where = cw or "1=1"  # text or year-and-month dates (TN CAMA, Cabarrus): the layer's own year filter, then dates checked here
    elif cfg.get("date_format") == "yyyymmdd":
        where = f"{cfg['date']} >= '{since.strftime('%Y%m%d')}'" + (f" AND ({cw})" if cw else "")
    else:
        where = f"{cfg['date']} >= DATE '{since.isoformat()}'" + (f" AND ({cw})" if cw else "")
    feats = _arc_all(cfg["url"], where, point=(sub["lon"], sub["lat"]), miles=miles, geometry=True, max_rows=20000, timeout=180)
    rows = []
    for f in feats:
        a = f["attributes"]
        p = _pt(f)
        if not p:
            continue
        if cfg.get("price"):
            price = sale_price(a.get(cfg["price"]), cfg)
        else:
            stamps = _num(a.get(cfg["stamps"]))
            price = stamps * 500 if stamps else None    # NC excise stamps: $1 per $500 of price
        if isinstance(cfg["date"], list):
            y, mo = (_num(a.get(k)) for k in cfg["date"][:2])
            d = date(int(y), int(mo), 1) if y and mo and 1900 < y < 2100 and 1 <= mo <= 12 else None
        else:
            d = _date(a.get(cfg["date"]))
        if not price or not d or d < since or d > TODAY:  # future deed dates are typos (Pickens SC)
            continue
        addr = a.get(cfg.get("address")) if isinstance(cfg.get("address"), str) else \
            " ".join(str(a.get(k) or "").strip() for k in cfg.get("address", []) if a.get(k))
        rows.append({
            "county": county, "state": state, "price": price, "date": d,
            "acres": _num(a.get(cfg.get("acres"))) or (round(rings_area_acres(arc_paths(f.get("geometry"))), 2) or None),
            "address": _addr(addr, a.get(cfg.get("pin"))), "owner": str(a.get(cfg.get("owner")) or "").strip(),
            "year_built": int(_num(a.get(cfg.get("year_built"))) or 0) or None, "sqft": _num(a.get(cfg.get("size"))),
            "vacant": (str(a.get(cfg["type"]) or "").strip().upper() != cfg["improved_type"].upper()) if cfg.get("type") and cfg.get("improved_type")
            else ((_num(a.get(cfg["improved_if"])) or 0) <= 0) if cfg.get("improved_if")
            else (str(a.get(cfg["type"])).upper() == cfg.get("vacant_value", "LAND ONLY")) if cfg.get("type")
            else (str(a.get(cfg.get("improved"))).upper() == "N") if cfg.get("improved")
            else ((_num(a.get(cfg["vacant_if_zero"])) or 0) == 0) if cfg.get("vacant_if_zero") else None,
            "qual_flag": str(a.get(cfg.get("qual")) or "").strip() if cfg.get("qual") else "",
            "instrument": str(a.get(cfg.get("instrument")) or "").strip() if cfg.get("instrument") else "",
            "price_source": str(a.get(cfg.get("price_source")) or "").strip() if cfg.get("price_source") else ("Excise stamps" if cfg.get("stamps") else ""),
            "land_value": _num(a.get(cfg.get("land_value"))), "pin": str(a.get(cfg.get("pin")) or ""),
            "subdivision": str(a.get(cfg.get("subdivision")) or "").strip(),
            "lon": round(p[0], 6), "lat": round(p[1], 6), "miles": round(hav_mi(sub["lat"], sub["lon"], p[1], p[0]), 2)})
    src = _src(f"{county} County recorded sales", cfg["url"], extra={"note": cfg.get("note")})
    return rows, src


def _addr(addr, pin) -> str:
    a = re.sub(r"\s+", " ", str(addr or "")).strip()
    if not a or a.startswith(("0 ", "99999 ")) or "NO ADDRESS" in a.upper():
        road = re.sub(r"^(0|99999)\s+", "", a) if a and "NO ADDRESS" not in a.upper() else ""
        return (f"{road.title()} (parcel {pin})" if road else f"Parcel {pin}") if pin else (road.title() or "No address")
    return a.title()


def onemap_open() -> bool:
    """NC OneMap's statewide parcels began asking for a login in late 2026; probe before leaning on it."""
    try:
        # a real (empty) query, not the service page: the page can answer while queries are refused or time out
        j = get_json(ONEMAP + "/query?" + qs({"where": "1=0", "returnCountOnly": "true", "f": "json"}), ttl=3600, timeout=20)
        return isinstance(j, dict) and not j.get("error") and "count" in j
    except Exception:
        return False


ONEMAP_ROLES = {"pin": "parno", "subdivision": "subdivisio", "year_built": "structyear", "total_value": "parval", "use": "parusedesc",
                "acres": "gisacres", "address": "siteadd", "owner": "ownname"}


def county_parcels_as_onemap(sub: dict, where_role: str, where_sql, miles: float, max_rows: int = 20000) -> tuple[list[dict], list[dict]]:
    """The same records from each county's own open parcel layer, renamed to OneMap's fields, for counties whose layer
    carries the field the query needs. where_sql(field) builds the clause. Returns (features, sources)."""
    out, srcs = [], []
    for stt, cn in sub.get("_counties") or [(sub["state"], sub.get("county"))]:
        nh = (_registry(stt, cn) or {}).get("new_homes")
        if nh and where_role == "year_built":
            got = (_new_homes_plats if nh.get("kind") == "plats" else _new_homes_joined)(nh, where_sql, sub, miles, cn.replace(" County", ""), max_rows)
            if got is not None:
                out += got
                srcs.append(_src(nh["source"], nh["url"]))
                continue
        pm = (_registry(stt, cn) or {}).get("parcels") or {}
        m = pm.get("map") or {}
        if not pm.get("url") or not isinstance(m.get(where_role), str):
            continue
        pin = m.get("pin") or (pm.get("pin") or [None])[0]
        roles = {r: f for r, f in m.items() if r in ONEMAP_ROLES and isinstance(f, str)}
        if pin:
            roles["pin"] = pin
        try:
            feats = _arc_all(pm["url"], where_sql(m[where_role]), point=(sub["lon"], sub["lat"]), miles=miles,
                             fields=",".join(sorted(set(roles.values()))), centroid_=True, max_rows=max_rows)
            if feats and not any(_pt(f) for f in feats[:20]):  # MapServer layers ignore returnCentroid (Bradley TN): take the outlines
                feats = _arc_all(pm["url"], where_sql(m[where_role]), point=(sub["lon"], sub["lat"]), miles=miles,
                                 fields=",".join(sorted(set(roles.values()))), geometry=True, max_rows=max_rows)
        except Exception:
            continue
        name = cn.replace(" County", "")
        for f in feats:
            a = f.get("attributes") or {}
            b = {ONEMAP_ROLES[r]: a.get(fld) for r, fld in roles.items()}
            b["cntyname"] = name
            try:
                b["structyear"] = int(float(b["structyear"])) if b.get("structyear") not in (None, "") else None
            except (TypeError, ValueError):
                b["structyear"] = None
            for k in ("parval", "gisacres"):
                b[k] = _num(b.get(k))
            out.append({**f, "attributes": b})
        srcs.append(_src(pm.get("source") or f"{name} County parcels", pm["url"]))
    return out, srcs


def _new_homes_joined(nh: dict, where_sql, sub: dict, miles: float, county: str, max_rows: int) -> list[dict] | None:
    """Counties whose year built sits on a building layer: take recent buildings, then join each to its parcel for the
    subdivision (read from the parcel description), value, acres and use. OneMap field names out. None if the layer fails."""
    m, pmap = nh["map"], nh["parcels_map"]
    try:
        blds = _arc_all(nh["url"], where_sql(m["year_built"]), point=(sub["lon"], sub["lat"]), miles=miles,
                        fields=",".join(v for v in m.values()), geometry=True, max_rows=max_rows)
    except Exception:
        return None
    keys = sorted({str(b["attributes"].get(m["key"])) for b in blds if b["attributes"].get(m["key"]) not in (None, "")})
    parcels = {}
    for i in range(0, len(keys), 200):
        chunk = ",".join("'" + k.replace("'", "''") + "'" for k in keys[i:i + 200])
        try:
            for f in _arc_all(nh["parcels_url"], f"{pmap['key']} IN ({chunk})", fields=",".join(pmap.values()), max_rows=1000):
                parcels[str(f["attributes"].get(pmap["key"]))] = f["attributes"]
        except Exception:
            return None
    strip = re.compile(nh.get("subdivision_strip") or r"$^", re.I)
    out, seen = [], set()
    for b in blds:
        a, g = b["attributes"], b.get("geometry") or {}
        k = str(a.get(m["key"]))
        if k in seen or "x" not in g:   # one record per parcel (a house with a second card counts once)
            continue
        seen.add(k)
        pa = parcels.get(k) or {}
        try:
            yb = int(float(a.get(m["year_built"])))
        except (TypeError, ValueError):
            continue
        out.append({"attributes": {"parno": pa.get(pmap.get("pin")) or k, "subdivisio": strip.sub("", str(pa.get(pmap["subdivision"]) or "")).strip() or None,
                                   "structyear": yb, "cntyname": county, "parval": _num(pa.get(pmap.get("total_value"))),
                                   "parusedesc": " ".join(str(x) for x in (pa.get(pmap.get("use")), a.get(m.get("type"))) if x),
                                   "gisacres": _num(pa.get(pmap.get("acres"))), "recareano": None, "siteadd": a.get(m.get("address"))},
                    "centroid": {"x": g["x"], "y": g["y"]}, "geometry": g})
    return out


def _new_homes_plats(nh: dict, where_sql, sub: dict, miles: float, county: str, max_rows: int) -> list[dict] | None:
    """Counties with no year built anywhere (Greenville SC): subdivision plats recorded in the last six years, then the
    improved parcels in them. A house in a plat recorded that recently is new construction, so the plat's year stands in
    for year built. OneMap field names out. None if a layer fails."""
    since = YEAR - 6
    try:
        plats = _arc_all(nh["plats_url"], f"{nh['plat_date']} >= DATE '{since}-01-01'", point=(sub["lon"], sub["lat"]), miles=miles,
                         fields=f"{nh['plat_name']},{nh['plat_date']}", max_rows=max_rows)
    except Exception:
        return None
    first: dict[str, int] = {}
    for f in plats:
        a = f["attributes"]
        name, d = str(a.get(nh["plat_name"]) or "").strip().upper(), a.get(nh["plat_date"])
        if not name or not isinstance(d, (int, float)):
            continue
        y = datetime.fromtimestamp(d / 1000, tz=timezone.utc).year
        first[name] = min(first.get(name, y), y)
    pm = nh["parcels_map"]
    out, names = [], sorted(first)
    for i in range(0, len(names), 100):
        chunk = ",".join("'" + n.replace("'", "''") + "'" for n in names[i:i + 100])
        try:
            feats = _arc_all(nh["parcels_url"], f"UPPER({pm['subdivision']}) IN ({chunk}) AND {nh['improved_if']} > 0",
                             point=(sub["lon"], sub["lat"]), miles=miles, fields="*", geometry=True, max_rows=max_rows)
        except Exception:
            return None
        for f in feats:
            a = f["attributes"]
            sd = str(a.get(pm["subdivision"]) or "").strip().upper()
            ad = pm.get("address")
            addr = " ".join(str(a.get(k) or "").strip() for k in ad if str(a.get(k) or "").strip()) if isinstance(ad, list) else a.get(ad)
            out.append({"attributes": {"parno": a.get(pm.get("pin")), "subdivisio": sd or None, "structyear": first.get(sd),
                                       "cntyname": county, "parval": _num(a.get(pm.get("total_value"))), "parusedesc": str(a.get(pm.get("use")) or ""),
                                       "gisacres": _num(a.get(pm.get("acres"))), "recareano": None, "siteadd": addr or None},
                        "geometry": f.get("geometry")})
    return out


def onemap_parcel(lon, lat) -> dict:
    """NC OneMap parcel at a point (assessed land value, use, zoning-free)."""
    try:
        f = _arc_all(ONEMAP, "1=1", point=(lon, lat), miles=0.001, fields="parno,landval,parval,parusedesc,gisacres,subdivisio,structyear,siteadd",
                     max_rows=3)
        return f[0]["attributes"] if f else {}
    except Exception:
        return {}


# ---------------------------------------------------------------- price index (time adjustment)

def hpi_series(state: str, county: str) -> tuple[dict, dict | None]:
    """Quarterly FHFA index from FRED, as {(year, quarter): value}. Empty if no key."""
    fred = key("FRED_API_KEY")
    sid = _registry(state, county).get("hpi_series") or HPI_DEFAULT.get(state)
    if not fred or not sid:
        return {}, None
    try:
        j = get_json("https://api.stlouisfed.org/fred/series/observations?" + qs({"series_id": sid, "api_key": fred, "file_type": "json",
                     "observation_start": (TODAY - timedelta(days=365 * 6)).isoformat()}), ttl=7 * 86400)
        s = {}
        for o in j.get("observations", []):
            v = _num(o["value"])
            if v:
                d = _date(o["date"])
                s[(d.year, (d.month - 1) // 3 + 1)] = v
        return s, _src(f"FHFA House Price Index ({sid}) via FRED", f"https://fred.stlouisfed.org/series/{sid}")
    except Exception:
        return {}, None


def time_factor(hpi: dict, d: date) -> float | None:
    if not hpi:
        return None
    q = (d.year, (d.month - 1) // 3 + 1)
    last = max(hpi)
    base = hpi.get(q)
    if base is None:
        older = [k for k in hpi if k <= q]
        base = hpi[max(older)] if older else None
    return round(hpi[last] / base, 4) if base else None


# ---------------------------------------------------------------- zoning at a point

def zoning_at(state, county, lon, lat) -> str | None:
    for z in _registry(state, county).get("zoning", []):
        try:
            f = _arc_all(z["url"], "1=1", point=(lon, lat), miles=0.001, fields=z.get("field") or "*", max_rows=1, timeout=45)
        except Exception:
            continue
        if f:
            a = f[0]["attributes"]
            v = a.get(z.get("field")) if z.get("field") else next((v for k, v in a.items() if "zon" in k.lower() and isinstance(v, str)), None)
            if v:
                return f"{v}" + (f" ({z['name']})" if z.get("name") else "")
    return None


def _zone_family(code: str | None) -> str:
    c = (code or "").upper()
    if re.search(r"\bI-|IND|LI\b|HI\b|\bM-?\d", c):
        return "industrial"
    if re.search(r"MU|MIX|TC|VC|CMU|DT", c):
        return "mixed"
    if re.search(r"\bC-|COM|CB|GB|HB|NB|OI|OFF|\bB-?\d|CC\b|RC\b", c):
        return "commercial"
    if re.search(r"\bR|RES|RM|RS|SF|MF|AG|RA|OS|PR", c):
        return "residential"
    return "other"


# ================================================================ LAND

def land_comps(sub: dict, miles: float, months: int, counties, hpi, obs: dict) -> dict:
    rows, srcs, gaps = [], [], []
    for stt, cty in counties:
        try:
            r, s = sales_for_county(stt, cty, sub, miles, months)
        except Exception as e:
            gaps.append(f"{cty} County sales layer failed: {e}")
            continue
        if s:
            rows += r
            srcs.append(s)
        else:
            gaps.append(f"{cty} County has no open sales layer in the registry; its land sales are not in this pool.")
    land = [r for r in rows if r["vacant"] and (r["acres"] or 0) >= 0.5]
    excluded = []
    # 1. deed screen: assessor flags and non-warranty deeds
    bad_inst = BAD_INSTRUMENTS
    keep = []
    for r in land:
        if r["qual_flag"]:
            excluded.append((r, f"assessor flagged the sale (code {r['qual_flag']})"))
        elif r["instrument"] and r["instrument"].upper() in bad_inst:
            excluded.append((r, f"deed type {r['instrument']} is not an open-market sale"))
        elif r["price"] < 15000:
            excluded.append((r, "price under $15,000"))
        else:
            keep.append(r)
    # 2. bundles: one deal recorded across several parcels (same buyer, same day)
    groups = {}
    for r in keep:
        k = (r["county"], r["date"], r["owner"].upper() or r["pin"])
        groups.setdefault(k, []).append(r)
    deals = []
    for g in groups.values():
        if len(g) == 1:
            deals.append(dict(g[0], parcels=1, bundle=None))
            continue
        same_price = len({x["price"] for x in g}) == 1
        price = g[0]["price"] if same_price else sum(x["price"] for x in g)
        ac = sum(x["acres"] or 0 for x in g)
        lv = sum(x["land_value"] or 0 for x in g) or None
        b = dict(g[0], price=price, acres=round(ac, 2), land_value=lv, parcels=len(g),
                 bundle="one price recorded on each parcel; counted once" if same_price else "separate prices summed",
                 address="; ".join(sorted({x["address"] for x in g if x["address"]}))[:120])
        deals.append(b)
    # 3. assessed land value (for the arm's-length ratio) where the sales layer lacks it
    need = [d for d in deals if not d.get("land_value") and sub["state"] == "NC"]
    for d, a in zip(need, pmap(lambda d: onemap_parcel(d["lon"], d["lat"]), need, 8)):
        d["land_value"] = _num(a.get("landval"))
        d["use"] = a.get("parusedesc")
    sa = sub["acres"] or 1
    pool = []
    for d in deals:
        d["per_acre"] = d["price"] / d["acres"] if d["acres"] else None
        d["ratio"] = round(d["price"] / d["land_value"], 2) if d.get("land_value") else None
        if d["ratio"] is not None and d["ratio"] < 0.25:
            excluded.append((d, f"sold at {d['ratio']}× assessed land value; likely not arm's length"))
            continue
        if d["ratio"] is not None and d["ratio"] > 8:
            excluded.append((d, f"sold at {d['ratio']}× assessed land value; likely included buildings or entitlements"))
            continue
        tf = time_factor(hpi, d["date"])
        d["time_factor"] = tf
        d["per_acre_adj"] = d["per_acre"] * (tf or 1.0)
        pool.append(d)
    # 4. size adjustment, only when the market itself shows the size discount (log-log fit on enough sales)
    b = None
    fit = [(math.log(d["acres"]), math.log(d["per_acre_adj"])) for d in pool if d["acres"] and d["per_acre_adj"]]
    if len(fit) >= 10:
        mx, my = st.mean(x for x, _ in fit), st.mean(y for _, y in fit)
        sxx = sum((x - mx) ** 2 for x, _ in fit)
        if sxx > 0:
            b_raw = sum((x - mx) * (y - my) for x, y in fit) / sxx
            b = max(-0.8, min(0.0, b_raw))
    for d in pool:
        d["size_factor"] = round((sa / d["acres"]) ** b, 3) if b is not None and d["acres"] else None
        d["per_acre_ind"] = d["per_acre_adj"] * (d["size_factor"] or 1.0)
    # 5. size band: a comp must be within 0.3x to 3x the site's acres (widened only if too few)
    for lo_f, hi_f in ((0.3, 3.0), (0.2, 5.0), (0.1, 10.0)):
        band = [d for d in pool if d["acres"] and lo_f * sa <= d["acres"] <= hi_f * sa]
        if len(band) >= 12:
            break
    size_band = (round(lo_f * sa, 1), round(hi_f * sa, 1))
    for d in pool:
        if d not in band:
            excluded.append((d, "outside the size band for this site"))
    # 6. robust outliers on the log of the indicated $/acre, within the comparable band and the nearest sales
    band.sort(key=lambda d: d["miles"])
    local = band[:max(15, len(band) // 2)]
    z = dict(zip(map(id, local), _mad_z([math.log(d["per_acre_ind"]) for d in local])))
    zall = dict(zip(map(id, band), _mad_z([math.log(d["per_acre_ind"]) for d in band])))
    clean = []
    for d in band:
        zz = z.get(id(d), zall[id(d)])
        d["z"] = round(zz, 2)
        if abs(zz) > 2.5 or abs(zall[id(d)]) > 3.0:
            excluded.append((d, f"price per acre is a statistical outlier (robust z {zz:.1f})"))
        else:
            clean.append(d)
    # 6. comparability: distance, size, recency, zoning, same jurisdiction
    def comp_score(d):
        dist = math.exp(-d["miles"] / 4.0)
        size = math.exp(-abs(math.log((d["acres"] or 0.1) / sa)) / 1.0)
        age = (TODAY - d["date"]).days / 30.4
        rec = math.exp(-age / 18)
        return dist, size, rec
    for d in clean:
        dist, size, rec = comp_score(d)
        d["_pre"] = 0.35 * dist + 0.35 * size + 0.30 * rec
    clean.sort(key=lambda d: -d["_pre"])
    top = clean[:20]
    for d, zn in zip(top, pmap(lambda d: zoning_at(d["state"], d["county"], d["lon"], d["lat"]), top, 6)):
        d["zoning"] = zn
    sub_fam = _zone_family(sub["zoning"])
    for d in clean:
        dist, size, rec = comp_score(d)
        if d.get("zoning"):
            zf = 1.0 if sub["zoning"] and sub["zoning"].upper() in d["zoning"].upper() else 0.7 if _zone_family(d["zoning"]) == sub_fam else 0.3
        else:
            zf = 0.5
        same = 1.0 if d["county"] == sub["county"] else 0.6
        d["comparability"] = round(100 * (0.30 * dist + 0.25 * size + 0.20 * rec + 0.15 * zf + 0.10 * same))
        d["comparability_parts"] = {"distance": round(dist, 2), "size": round(size, 2), "recency": round(rec, 2), "zoning": zf, "jurisdiction": same}
        conf = 1.0
        why = []
        if d["price_source"].upper() in ("REV", "EXCISE STAMPS"):
            why.append("price from deed excise stamps")
        elif d["price_source"].upper() == "MLS":
            conf *= 0.95; why.append("price from MLS")
        else:
            conf *= 0.85; why.append("price source not stated")
        if d["ratio"] is None:
            conf *= 0.85; why.append("no assessed value to test arm's length")
        elif not 0.5 <= d["ratio"] <= 4:
            conf *= 0.8; why.append(f"{d['ratio']}× assessed land value")
        if d["parcels"] > 1:
            conf *= 0.85; why.append(f"{d['parcels']}-parcel deal")
        if (TODAY - d["date"]).days > 730:
            conf *= 0.85; why.append("over two years old")
        if not d.get("zoning"):
            conf *= 0.95
        d["confidence"] = round(100 * conf)
        d["confidence_why"] = "; ".join(why)
    clean.sort(key=lambda d: -(d["comparability"] * (0.5 + d["confidence"] / 200)))
    picks = clean[:6]
    w = [(d["per_acre_ind"], d["comparability"] * d["confidence"]) for d in picks]
    ind = _wmedian(w)
    lo, hi = _wq(w, 0.25), _wq(w, 0.75)
    # second, independent indication: sale-to-assessed ratio of same-county comps x the site's assessed land value.
    # The assessor's land model already prices location, so this corrects for submarket in a way distance cannot.
    ratio_ind = None
    if sub.get("land_value"):
        same = sorted([d for d in clean if d["county"] == sub["county"] and d.get("ratio")], key=lambda d: -d["comparability"])[:15]
        if len(same) >= 5:
            rw = [(d["ratio"] * (d["time_factor"] or 1.0), d["comparability"] * d["confidence"]) for d in same]
            r_med = _wmedian(rw)
            ratio_ind = {"ratio": round(r_med, 2), "n": len(same), "low": round(_wq(rw, 0.25), 2), "high": round(_wq(rw, 0.75), 2),
                         "site_land_value": sub["land_value"], "value": round(r_med * sub["land_value"]),
                         "per_acre": round(r_med * sub["land_value"] / sa)}
    recon = None
    if ind and ratio_ind:
        gap = ratio_ind["per_acre"] / ind - 1
        recon = {"gap_pct": round(gap * 100, 1), "agree": abs(gap) <= 0.2,
                 "low": round(min(ind, ratio_ind["per_acre"])), "high": round(max(ind, ratio_ind["per_acre"]))}
    # asking-price listings from research, shown beside closed sales (never mixed into the indication)
    listings = []
    for o in (obs.get("land") or []):
        p, ac = _num(o.get("price")), _num(o.get("acres"))
        if p and ac:
            listings.append({"address": o.get("address"), "price": p, "acres": ac, "per_acre": round(p / ac), "zoning": o.get("zoning"),
                             "miles": round(hav_mi(sub["lat"], sub["lon"], o["lat"], o["lon"]), 2) if o.get("lat") else None,
                             "source": o.get("source"), "url": o.get("url"), "asOf": o.get("asOf")})
    return {"picks": picks, "pool": len(pool), "clean": len(clean), "raw": len(land), "excluded": excluded, "size_exponent": b, "size_band": size_band,
            "indicated_per_acre": ind, "range_per_acre": [lo, hi], "ratio_method": ratio_ind, "reconcile": recon, "indicated_value": ind * sa if ind else None,
            "listings": listings, "sources": srcs, "gaps": gaps, "all_rows": rows}


# ================================================================ NEW-HOME COMMUNITIES

JUNK_SUB = re.compile(r"^(|RECOMBINATION|TO BE RECOMBINED|MINOR SUBDIVISION|MAJOR SUBDIVISION|SURVEY|EXEMPT.*|NONE|N/A|.*SURVEY FOR.*|"
                      r"DIVISION|PROPERTY OF.*|LOT \d+.*)$")


def norm_sub(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").upper()).strip()
    s = re.sub(r"^(MAJOR|MINOR)\s+SUBDIVISION\s+(OF\s+)?", "", s)
    s = re.sub(r"\s+[\d.]+\s+ACRES?$", "", s)
    s = re.sub(r"\s+(SDV|SUBDIVISION|SUBD|S/D|SUB)\b.*$", "", s)  # York SC: "WINDELL WOODS SDV PHASE 1, SECTION MAP 2"
    s = re.sub(r"(\s+|,\s*)(PHASE|PH|SECTION|SEC|MAP)\.?\s*[\w-]+$", "", s)
    s = re.sub(r"(\s+|,\s*)(PHASE|PH|SECTION|SEC|MAP)\.?\s*[\w-]+$", "", s)
    s = re.sub(r"\s+(LOTS?|LT)\s*[\d-]+.*$", "", s)
    return s.strip()


def communities(sub: dict, miles: float, sales_rows: list[dict], obs: dict) -> dict:
    gaps = []
    since = YEAR - 6
    if sub["state"] != "NC":  # no statewide layer with year built: county parcel layers that carry year built and subdivision (York SC)
        feats, com_src = county_parcels_as_onemap(sub, "year_built", lambda f: f"{f} >= {since}", miles)
        feats = [f for f in feats if f["attributes"].get("structyear") and f["attributes"].get("subdivisio")]
        if not feats:
            listed = listed_communities(sub, miles, obs, set())
            return {"picks": [], "all": [], "listed": listed, "sources": [],
                    "gaps": ["Recorded new-home closings by community need a parcel layer with year built and subdivision, which no county here publishes, so this area shows asking prices only."]}
        if any("plats" in (x.get("name") or "") for x in com_src):
            gaps.append("The county publishes no year built, so new homes are the improved parcels in subdivision plats recorded since "
                        f"{since}; a community's years are its plat years, and only each home's latest sale is on record.")
    else:
        feats = None
        if onemap_open():
            try:  # the service page can answer while queries fail or time out
                feats = _arc_all(ONEMAP, f"structyear >= {since}", point=(sub["lon"], sub["lat"]), miles=miles,
                                 fields="parno,subdivisio,structyear,cntyname,parval,parusedesc,gisacres,recareano,siteadd", centroid_=True, max_rows=20000)
                com_src = [_src("NC OneMap statewide parcels (year built, subdivision)", ONEMAP)]
            except Exception:
                feats = None
    if feats is None:
        feats, com_src = county_parcels_as_onemap(sub, "year_built", lambda f: f"{f} >= {since}", miles)
        feats = [f for f in feats if f["attributes"].get("structyear") and f["attributes"].get("subdivisio")]
        gaps.append("NC OneMap's statewide parcels now need a login, so new-home closings come from county parcel layers that carry year built.")
    have_year = {f["attributes"]["cntyname"] for f in feats}
    groups: dict[str, dict] = {}
    for f in feats:
        a = f["attributes"]
        u = (a.get("parusedesc") or "").upper()
        if "APART" in u or "COMMERC" in u or "EXEMPT" in u:  # exempt: schools, churches, government (York SC)
            continue
        name = norm_sub(a.get("subdivisio"))
        if JUNK_SUB.match(name):
            continue
        p = _pt(f)
        if not p:
            continue
        g = groups.setdefault((a["cntyname"], name), {"name": name.title(), "county": a["cntyname"], "pts": [], "years": [], "vals": [],
                                                    "lots": [], "uses": [], "addrs": set()})
        g["pts"].append(p); g["years"].append(a["structyear"]); g["vals"].append(a.get("parval") or 0)
        g["lots"].append(a.get("recareano") or a.get("gisacres") or 0); g["uses"].append(u)
        if a.get("siteadd"):
            g["addrs"].add(re.sub(r"\s+", " ", a["siteadd"]).strip().upper())
    # merge near-duplicate names (typos like MILLLS RIVER TOWNHOMES) in the same county
    keys = sorted(groups, key=lambda k: -len(groups[k]["pts"]))
    for i, k in enumerate(keys):
        if k not in groups:
            continue
        for k2 in keys[i + 1:]:
            if k2 in groups and k2[0] == k[0] and difflib.SequenceMatcher(None, k[1], k2[1]).ratio() >= 0.92:
                g, g2 = groups[k], groups.pop(k2)
                for f in ("pts", "years", "vals", "lots", "uses"):
                    g[f] += g2[f]
                g["addrs"] |= g2["addrs"]
    comms = []
    for (cty, name), g in groups.items():
        if len(g["pts"]) < 5:
            continue
        lon = st.median(p[0] for p in g["pts"]); lat = st.median(p[1] for p in g["pts"])
        spread = max(hav_mi(lat, lon, p[1], p[0]) for p in g["pts"])
        if spread > 2.5:   # a common name reused across the county is not one community
            continue
        by_year = {}
        for y in g["years"]:
            by_year[y] = by_year.get(y, 0) + 1
        lot = st.median(x for x in g["lots"] if x) if any(g["lots"]) else None
        th = sum(1 for u in g["uses"] if "TOWN" in u or "CONDO" in u) > len(g["uses"]) / 2 or (lot is not None and lot < 0.07)
        comms.append({"key": f"com-{cty.lower()}-{re.sub(r'[^a-z0-9]+', '-', name.lower())}", "name": g["name"], "county": cty,
                      "lon": round(lon, 6), "lat": round(lat, 6), "miles": round(hav_mi(sub["lat"], sub["lon"], lat, lon), 2),
                      "homes_built": len(g["pts"]), "built_by_year": dict(sorted(by_year.items())), "first_year": min(g["years"]),
                      "last_year": max(g["years"]), "median_lot_acres": round(lot, 3) if lot else None,
                      "product": "townhome" if th else "detached", "median_assessed": round(st.median(v for v in g["vals"] if v)) if any(g["vals"]) else None,
                      "_pts": g["pts"], "_addrs": g["addrs"]})
    # join recorded sales: address first, then nearest new-home parcel within ~35 m
    def norm_addr(s):
        return re.sub(r"\s+", " ", (s or "").upper()).strip()
    addr_ix = {}
    for c in comms:
        for a in c["_addrs"]:
            addr_ix[a] = c
    for r in sales_rows:
        if r.get("vacant"):
            continue
        c = addr_ix.get(norm_addr(r["address"]))
        if not c:
            best = None
            for cc in comms:
                if abs(cc["lat"] - r["lat"]) > 0.03 or abs(cc["lon"] - r["lon"]) > 0.03:
                    continue
                dm = min(hav_mi(r["lat"], r["lon"], p[1], p[0]) for p in cc["_pts"])
                if dm < 0.022 and (not best or dm < best[0]):
                    best = (dm, cc)
            c = best[1] if best else None
        if c:
            c.setdefault("_sales", []).append(r)
    cutoff12, cutoff24 = TODAY - timedelta(days=365), TODAY - timedelta(days=730)
    for c in comms:
        s = [x for x in c.pop("_sales", []) if x["price"] >= 75000]
        new = [x for x in s if not x.get("year_built") or x["year_built"] >= x["date"].year - 1]   # first sales of new homes
        s12 = [x for x in new if x["date"] >= cutoff12]
        s24 = [x for x in new if x["date"] >= cutoff24]
        c["closed_12mo"], c["closed_24mo"] = len(s12), len(s24)
        base = s12 if len(s12) >= 3 else s24
        c["median_price"] = round(st.median(x["price"] for x in base)) if base else None
        ps = [x["price"] / x["sqft"] for x in base if x.get("sqft")]
        c["median_ppsf"] = round(st.median(ps)) if ps else None
        c["median_sqft"] = round(st.median(x["sqft"] for x in base if x.get("sqft"))) if any(x.get("sqft") for x in base) else None
        c["price_range"] = [min(x["price"] for x in base), max(x["price"] for x in base)] if base else None
        c["closings_per_month"] = round(len(s12) / 12, 1) if s12 else (round(len(s24) / 24, 1) if s24 else 0)
        c["last_sale"] = max(x["date"] for x in s).isoformat() if s else None
        yrs = [YEAR - 1, YEAR - 2, YEAR - 3]
        c["built_per_year_3y"] = round(sum(c["built_by_year"].get(y, 0) for y in yrs) / 3, 1)
        c["_sale_rows"] = sorted(base, key=lambda x: x["date"], reverse=True)[:12]
        c.pop("_pts"); c.pop("_addrs")
    # research: asking prices
    ob = {}
    for o in (obs.get("communities") or []):
        k = o.get("key") or ("name:" + (o.get("name") or "").upper())
        ob[k] = o
    for c in comms:
        o = ob.get(c["key"]) or ob.get("name:" + c["name"].upper())
        if not o:
            continue
        c["builder"] = o.get("builder")
        a = _ask_stats(o.get("observations", []))
        if a:
            c.update(a)
            if c.get("median_price"):
                c["ask_vs_closed_pct"] = round((c["asking_median"] / c["median_price"] - 1) * 100, 1)
        for x in o.get("observations", []):
            if x.get("kind") == "lots_total" and _num(x.get("value")):
                c["lots_total"] = int(_num(x["value"]))
                c["lots_remaining_est"] = max(0, c["lots_total"] - c["homes_built"])
    # scores
    sub_prod = "townhome" if sub["product"] in ("townhome", "btr") else "detached"
    for c in comms:
        dist = math.exp(-c["miles"] / 4.0)
        active = 1.0 if c["last_year"] >= YEAR - 1 else 0.6 if c["last_year"] >= YEAR - 3 else 0.3
        prod = 1.0 if c["product"] == sub_prod else 0.6
        scale = min(1.0, c["homes_built"] / 40)
        c["comparability"] = round(100 * (0.40 * dist + 0.25 * active + 0.20 * prod + 0.15 * scale))
        n = c["closed_12mo"] or c["closed_24mo"]
        conf = (1.0 if n >= 10 else 0.85 if n >= 5 else 0.65 if n >= 2 else 0.4)
        if c.get("asking_median"):
            conf = min(1.0, conf + 0.1)
            if abs(c.get("ask_vs_closed_pct") or 0) > 20:
                conf *= 0.85
        c["confidence"] = round(100 * conf)
    comms.sort(key=lambda c: -(c["comparability"] * (0.5 + c["confidence"] / 200)))
    ok = [c for c in comms if c["closed_24mo"] >= 3]
    used = {k for c in comms for k in (c["key"], "name:" + c["name"].upper()) if c.get("asking_median")}
    return {"picks": ok[:5], "all": comms, "listed": listed_communities(sub, miles, obs, used),
            "counties_with_year_built": sorted(have_year), "gaps": gaps,
            "sources": com_src}


def _ask_stats(obs_rows: list[dict]) -> dict:
    """Asking-price summary from listing and builder base-price observations."""
    asks = [x for x in obs_rows if x.get("kind") in ("listing", "base_price") and _num(x.get("price"))]
    if not asks:
        return {}
    pr = [_num(x["price"]) for x in asks]
    sq = [v for x in asks for v in (_num(x.get("sqft")), _num(x.get("sqft_max"))) if v]
    ap = [_num(x["price"]) / _num(x["sqft"]) for x in asks if _num(x.get("sqft"))]
    return {"asking_median": round(st.median(pr)), "asking_from": round(min(pr)), "asking_to": round(max(pr)),
            "asking_ppsf": round(st.median(ap)) if ap else None, "asking_n": len(asks),
            "sqft_range": [round(min(sq)), round(max(sq))] if sq else None,
            "asking_sources": sorted({x.get("source") for x in asks if x.get("source")}),
            "asking_asof": max((x.get("asOf") or "") for x in asks),
            "asking_urls": list(dict.fromkeys(x.get("url") for x in asks if x.get("url")))[:3]}


def listed_communities(sub: dict, miles: float, obs: dict, used: set) -> list[dict]:
    """New-home communities selling now, from researched builder and listing sites (NewHomeSource first).
    These are asking prices, not closings. Used everywhere, and the only new-home view where county
    records have no year built."""
    out = []
    for o in (obs.get("communities") or []):
        if o.get("key") in used or ("name:" + (o.get("name") or "").upper()) in used:
            continue
        lat, lon = _num(o.get("lat")), _num(o.get("lon"))
        if lat is None or lon is None:
            continue
        mi = round(hav_mi(sub["lat"], sub["lon"], lat, lon), 2)
        if mi > miles * 1.5:
            continue
        a = _ask_stats(o.get("observations") or [])
        if not a:
            continue
        prod = (o.get("product") or "detached").lower()
        sub_prod = "townhome" if sub["product"] in ("townhome", "btr") else "detached"
        recent = 1.0 if (a["asking_asof"] or "") >= (TODAY - timedelta(days=60)).isoformat() else 0.7
        two = len({s for s in a["asking_sources"]}) >= 2
        plans = sum(1 for x in o.get("observations") or [] if x.get("kind") == "base_price" and x.get("plan"))
        c = {"key": o.get("key") or f"nhs-{re.sub(r'[^a-z0-9]+', '-', (o.get('name') or '').lower()).strip('-')}",
             "name": o.get("name"), "builder": o.get("builder"), "product": prod, "address": o.get("address"), "city": o.get("city"),
             "lat": round(lat, 6), "lon": round(lon, 6), "miles": mi, "plans": plans or None, **a}
        c["comparability"] = round(100 * (0.55 * math.exp(-mi / 4.0) + 0.30 * (1.0 if prod == sub_prod else 0.6) + 0.15 * recent))
        c["confidence"] = round(100 * min(1.0, (0.55 if not two else 0.7) + (0.1 if a["asking_n"] >= 3 else 0) + (0.05 if recent == 1.0 else 0)))
        out.append(c)
    out.sort(key=lambda c: -c["comparability"])
    return out


# ================================================================ APARTMENTS

PREMIUM = {"pool", "fitness", "gym", "clubhouse", "garage", "garages", "dog park", "pet spa", "ev", "ev charging", "package lockers",
           "in-unit laundry", "washer/dryer", "w/d", "coworking", "business center", "grill", "fire pit", "elevator", "smart home", "storage"}


def apartment_inventory(sub: dict, miles: float) -> tuple[list[dict], list[dict], list[str]]:
    gaps, srcs, props = [], [], {}
    if sub["state"] == "NC" and onemap_open():
        feats = _arc_all(ONEMAP, "(UPPER(parusedesc) LIKE '%APART%' OR UPPER(parusedesc) LIKE '%APT-%' OR UPPER(parusedesc) LIKE '%APT %') AND parval >= 1500000", point=(sub["lon"], sub["lat"]), miles=miles,
                         fields="parno,ownname,parval,improvval,siteadd,gisacres,recareano,structyear,cntyname,sourcedatx", centroid_=True, max_rows=5000)
        for f in feats:
            a, p = f["attributes"], _pt(f)
            if not p:
                continue
            k = (a["ownname"] or "", re.sub(r"\s+", " ", a.get("siteadd") or ""))
            if k in props:
                continue
            props[k] = {"owner": a["ownname"], "address": re.sub(r"\s+", " ", (a.get("siteadd") or "")).strip().title(), "county": a["cntyname"],
                        "assessed": a["parval"], "acres": round(a.get("recareano") or a.get("gisacres") or 0, 2) or None,
                        "year_built": a.get("structyear") or None, "lon": round(p[0], 6), "lat": round(p[1], 6), "parno": a["parno"]}
        srcs.append(_src("NC OneMap statewide parcels (assessor land use: apartments)", ONEMAP))
    else:
        got = False
        for stt, cn in sub.get("_counties") or [(sub["state"], sub.get("county"))]:
            ap = _registry(stt, cn).get("apartments") if cn else None
            if not ap:
                continue
            m = ap["map"]
            try:
                feats = _arc_all(ap["url"], ap["where"], point=(sub["lon"], sub["lat"]), miles=miles, fields="*", centroid_=True,
                                 geometry=bool(ap.get("geometry")), max_rows=5000)
            except Exception as e:
                gaps.append(f"{cn} County apartment parcels failed: {e}"); continue
            for f in feats:
                a, p = f["attributes"], _pt(f)
                if not p:
                    continue
                addr = " ".join(str(a.get(k) or "").strip() for k in m["address"] if str(a.get(k) or "").strip()) if isinstance(m["address"], list) else (a.get(m["address"]) or "")
                k = (a.get(m["owner"]) or "", addr)
                if k in props:
                    continue
                props[k] = {"owner": a.get(m["owner"]), "address": addr.strip().title(), "county": cn, "assessed": _num(a.get(m["value"])),
                            "acres": round(_num(a.get(m.get("acres"))) or 0, 2) or None, "year_built": _num(a.get(m.get("year_built"))) or None,
                            "lon": round(p[0], 6), "lat": round(p[1], 6), "parno": a.get(m["pin"])}
            srcs.append(_src(f"{cn} County parcels (assessor land use: apartments)", ap["url"]))
            got = True
        if not got:
            gaps.append("No assessor apartment layer registered here; uses LIHTC, HUD and OpenStreetMap.")
    inv = list(props.values())
    # merge same-owner phases that sit together; keep the total value
    inv.sort(key=lambda x: -(x["assessed"] or 0))
    merged = []
    for x in inv:
        tgt = next((m for m in merged if m["owner"] and x["owner"] and m["owner"][:18] == x["owner"][:18]
                    and hav_mi(m["lat"], m["lon"], x["lat"], x["lon"]) < 0.3), None)
        if tgt:
            tgt["assessed"] = (tgt["assessed"] or 0) + (x["assessed"] or 0) or None
            tgt["parcels"] = tgt.get("parcels", 1) + 1
        else:
            merged.append(dict(x, parcels=1))
    # HUD LIHTC and assisted housing: units, year, affordability
    try:
        lt = _arc_all(LIHTC, "1=1", point=(sub["lon"], sub["lat"]), miles=miles, geometry=True, max_rows=500)
        srcs.append(_src("HUD LIHTC database", "https://lihtc.huduser.gov/"))
    except Exception as e:
        lt = []; gaps.append(f"HUD LIHTC layer failed: {e}")
    try:
        mf = _arc_all(HUD_MF, "1=1", point=(sub["lon"], sub["lat"]), miles=miles, geometry=True, max_rows=500)
        srcs.append(_src("HUD multifamily assisted properties", "https://www.hud.gov/program_offices/housing/mfh"))
    except Exception as e:
        mf = []; gaps.append(f"HUD assisted housing layer failed: {e}")
    aff = []
    for f in lt:
        a, p = f["attributes"], _pt(f)
        if p:
            aff.append({"name": (a.get("PROJECT") or "").title(), "address": (a.get("PROJ_ADD") or "").title(), "units": a.get("N_UNITS"),
                        "li_units": a.get("LI_UNITS"), "year": a.get("YR_PIS") if str(a.get("YR_PIS")) not in ("8888", "9999") else a.get("YR_ALLOC"),
                        "program": "LIHTC", "lon": p[0], "lat": p[1]})
    for f in mf:
        a, p = f["attributes"], _pt(f)
        if p:
            aff.append({"name": (a.get("PROPERTY_NAME_TEXT") or "").title(), "address": (a.get("ADDRESS_LINE1_TEXT") or "").title(),
                        "units": a.get("TOTAL_UNIT_COUNT"), "li_units": a.get("TOTAL_ASSISTED_UNIT_COUNT"), "program": "HUD assisted",
                        "lon": p[0], "lat": p[1]})
    for x in merged:
        hit = min(aff, key=lambda h: hav_mi(x["lat"], x["lon"], h["lat"], h["lon"]), default=None)
        if hit and hav_mi(x["lat"], x["lon"], hit["lat"], hit["lon"]) < 0.12:
            x.update(affordable=True, program=hit["program"], name=x.get("name") or hit["name"], units=hit.get("units"),
                     units_source=hit["program"], year_built=x.get("year_built") or _num(hit.get("year")))
            hit["_used"] = True
    for h in aff:   # affordable properties the assessor did not tag as apartments
        if not h.get("_used") and (h.get("units") or 0) >= 20:
            merged.append({"owner": None, "address": h["address"], "county": None, "assessed": None, "acres": None,
                           "year_built": _num(h.get("year")), "lon": round(h["lon"], 6), "lat": round(h["lat"], 6), "name": h["name"],
                           "units": h["units"], "units_source": h["program"], "affordable": True, "program": h["program"], "parcels": 1})
    # names from OpenStreetMap when the owner is an LLC
    try:
        r_m = int(miles * 1609)
        els = overpass(f'[out:json][timeout:60];(nwr["building"="apartments"]["name"](around:{r_m},{sub["lat"]},{sub["lon"]});'
                       f'nwr["landuse"="residential"]["residential"="apartments"]["name"](around:{r_m},{sub["lat"]},{sub["lon"]});'
                       f'nwr["residential"="apartments"]["name"](around:{r_m},{sub["lat"]},{sub["lon"]}););out center tags;')
        osm = [(e["tags"]["name"], osm_point(e), e["tags"]) for e in els if osm_point(e)]
        srcs.append(_src("OpenStreetMap named apartment buildings", "https://www.openstreetmap.org"))
    except Exception:
        osm = []
    for x in merged:
        if x.get("name"):
            continue
        near = [(hav_mi(x["lat"], x["lon"], p[1], p[0]), n, t) for n, p, t in osm]
        near = [n for n in near if n[0] < 0.2]
        if near:
            d, n, t = min(near)
            x["name"], x["name_source"] = n, "OpenStreetMap"
            if t.get("building:flats") and not x.get("units"):
                pass   # OSM unit tags are per building; not used as a property total
        else:
            o = (x.get("owner") or "")
            m = re.match(r"^(.*?)(?:\s+(?:APARTMENTS?|APTS?)\b.*|\s+(?:OWNER|LLC|L\.?P|INC|DST|TIC)\b.*)$", o)
            x["name"] = (m.group(1) if m and m.group(1) else o).title() + " (owner name)" if o else x["address"]
            x["name_source"] = "Owner on deed"
    for x in merged:
        x["miles"] = round(hav_mi(sub["lat"], sub["lon"], x["lat"], x["lon"]), 2)
        x["key"] = "apt-" + re.sub(r"[^a-z0-9]+", "-", f"{x.get('county') or ''}-{x['address'] or x['name']}".lower()).strip("-")
    merged.sort(key=lambda x: x["miles"])
    return merged, srcs, gaps


def _bed(v) -> int | None:
    if v is None:
        return None
    s = str(v).lower()
    if s in ("0", "studio", "s", "eff", "efficiency"):
        return 0
    n = _num(re.sub(r"[^\d.]", "", s))
    return int(n) if n is not None else None


def apartments(sub: dict, inv: list[dict], obs: dict, fmr: dict | None, market_vac: dict | None) -> dict:
    ob = {}
    for o in (obs.get("apartments") or []):
        ob[o.get("key") or ("name:" + (o.get("name") or "").upper())] = o
    used = set()
    props = []
    for x in inv:
        o = ob.get(x["key"])
        if not o:
            for k, v in ob.items():
                if k.startswith("name:") and x.get("name") and difflib.SequenceMatcher(None, k[5:], x["name"].upper()).ratio() > 0.85:
                    o = v; break
                if v.get("lat") and hav_mi(x["lat"], x["lon"], v["lat"], v["lon"]) < 0.1:
                    o = v; break
        p = dict(x)
        if o:
            used.add(id(o))
            p["researched"] = True
            for f in ("name", "units", "year_built", "renovated", "product", "affordable", "amenities"):
                if o.get(f) not in (None, "", []):
                    rec, res = _num(p.get(f)), _num(o[f])
                    if f in ("units", "year_built") and rec and res is not None and abs(res - rec) > (2 if f == "year_built" else max(5, 0.05 * rec)):
                        p.setdefault("conflicts", []).append(f"{f.replace('_', ' ')}: records say {rec:.0f}, research says {res:.0f}")
                    p[f] = o[f]
            p["observations"] = o.get("observations", [])
        props.append(p)
    for o in (obs.get("apartments") or []):   # researched properties that are not in the official pool
        if id(o) not in used and o.get("lat"):
            props.append({"key": o.get("key") or "apt-" + re.sub(r"[^a-z0-9]+", "-", o["name"].lower()), "name": o["name"], "lat": o["lat"], "lon": o["lon"],
                          "miles": round(hav_mi(sub["lat"], sub["lon"], o["lat"], o["lon"]), 2), "units": o.get("units"),
                          "year_built": o.get("year_built"), "product": o.get("product"), "affordable": o.get("affordable"),
                          "amenities": o.get("amenities"), "observations": o.get("observations", []), "researched": True, "not_in_records": True})
    fmr2 = (fmr or {}).get("2")
    for p in props:
        obsl = p.get("observations") or []
        rents = {}
        for o in obsl:
            if o.get("kind") not in ("rent", "unit"):
                continue
            b = _bed(o.get("beds"))
            if b is None:
                continue
            lo = hi = None
            if o["kind"] == "unit":
                v, sf, basis = _num(o.get("rent")), _num(o.get("sqft")), "unit"
            else:
                lo, hi = _num(o.get("rent_min")), _num(o.get("rent_max"))
                basis = o.get("basis") or ("range" if lo and hi else "from")
                # A wide range (premium floors, renovated units, short leases) skews its midpoint high: take its low end, like a "from" price.
                if lo and hi and basis != "from" and hi > lo * 1.25:
                    v, basis = lo, "from"
                else:
                    v = (lo + hi) / 2 if lo and hi and basis != "from" else lo or hi
                slo, shi = _num(o.get("sqft_min")), _num(o.get("sqft_max"))
                sf = (slo + shi) / 2 if slo and shi else slo or shi
            if not v:
                continue
            rel = rate(o.get("source") or "", o.get("url"))["score"]
            rents.setdefault(b, []).append({"rent": v, "lo": lo or v, "hi": hi or v, "sqft": sf, "basis": basis, "source": o.get("source"), "url": o.get("url"),
                                            "asOf": o.get("asOf"), "rel": rel, "fresh": _fresh(_date(o.get("asOf")))})
        by_bed = {}
        for b, lst in rents.items():
            # unit-level listings beat ranges beat "from" prices: collapse each source to its best basis
            per_src = {}
            for r in lst:
                k = r["source"] or r["url"]
                rank = {"unit": 3, "average": 3, "range": 2, "from": 1}.get(r["basis"], 1)
                per_src.setdefault(k, []).append((rank, r))
            vals = []
            for k, rs in per_src.items():
                top = max(x[0] for x in rs)
                best = [r for rk, r in rs if rk == top]
                newest = max((_date(r["asOf"]) or date.min) for r in best)
                best = [r for r in best if (_date(r["asOf"]) or date.min) == newest]
                rr = [r["rent"] for r in best]
                vals.append({"rent": st.median(rr), "lo": min(r["lo"] for r in best), "hi": max(r["hi"] for r in best),
                             "sqft": st.median([r["sqft"] for r in best if r["sqft"]]) if any(r["sqft"] for r in best) else None,
                             "basis": best[0]["basis"], "rank": top, "source": k, "url": best[0]["url"], "asOf": best[0]["asOf"], "rel": best[0]["rel"],
                             "fresh": best[0]["fresh"], "n_units": len(best) if top == 3 else None})
            fresh_vals = [v for v in vals if v["fresh"] >= 0.3] or vals
            # the figure comes only from the strongest basis (unit listings > ranges > "from" prices); the rest cross-check it
            top_rank = max(v["rank"] for v in fresh_vals)
            lead = [v for v in fresh_vals if v["rank"] == top_rank]
            rent = _wmedian([(v["rent"], v["rel"] * v["fresh"] + 0.01) for v in lead])
            # compare like with like: a "from" price against the lowest unit, a range midpoint against the unit midpoint
            gaps = []
            for v in fresh_vals:
                for w in fresh_vals:
                    if v is w or v["source"] >= w["source"]:
                        continue
                    if "from" in (v["basis"], w["basis"]):
                        a_, b_ = v["lo"], w["lo"]
                    elif "range" in (v["basis"], w["basis"]):
                        a_, b_ = (v["lo"] + v["hi"]) / 2, (w["lo"] + w["hi"]) / 2
                    else:
                        a_, b_ = v["rent"], w["rent"]
                    gaps.append(abs(a_ - b_) / max(a_, b_))
            spread = max(gaps) if gaps else None
            agree = None if spread is None else "agree" if spread <= 0.05 else "minor gap" if spread <= 0.12 else "conflict"
            sfs = [v["sqft"] for v in lead if v["sqft"]]
            by_bed[b] = {"rent": round(rent), "sqft": round(st.median(sfs)) if sfs else None, "per_sqft": round(rent / st.median(sfs), 2) if sfs else None,
                         "sources": len(fresh_vals), "agreement": agree, "spread_pct": round(spread * 100, 1) if spread is not None else None,
                         "basis": sorted({v["basis"] for v in lead}), "values": fresh_vals}
        # sanity: a bigger unit should not ask less than a smaller one at the same property
        for b in sorted(by_bed):
            nb = by_bed.get(b + 1)
            if nb and by_bed[b]["rent"] > nb["rent"]:
                by_bed[b]["agreement"] = nb["agreement"] = "conflict"
                by_bed[b]["order_flag"] = f"{b}-bed figure is above the {b + 1}-bed figure; recheck the listing"
        p["rents"] = by_bed
        # concessions -> net effective rent
        mf = [(_num(o.get("months_free")), o) for o in obsl if o.get("kind") == "concession" and _num(o.get("months_free"))]
        if mf:
            m, o = max(mf, key=lambda t: _date(t[1].get("asOf")) or date.min)
            p["concession"] = {"months_free": m, "text": o.get("text"), "source": o.get("source"), "url": o.get("url"), "asOf": o.get("asOf")}
            lease = _num(o.get("lease_months")) or 12
            for b in by_bed.values():
                b["net_effective"] = round(b["rent"] * (lease - m) / lease)
        # occupancy: published beats listed availability; both shown
        occ = [o for o in obsl if o.get("kind") == "occupancy" and _num(o.get("value"))]
        if occ:
            o = max(occ, key=lambda o: _date(o.get("asOf")) or date.min)
            p["vacancy"] = {"pct": round(100 - _num(o["value"]), 1), "basis": "published occupancy", "source": o.get("source"), "url": o.get("url"), "asOf": o.get("asOf")}
            if len(occ) > 1:
                vs = [100 - _num(x["value"]) for x in occ if _fresh(_date(x.get("asOf"))) > 0.3]
                if len(vs) > 1 and max(vs) - min(vs) > 3:
                    p.setdefault("conflicts", []).append(f"vacancy differs by source: {min(vs):.1f}% to {max(vs):.1f}%")
        av = [o for o in obsl if o.get("kind") == "available" and _num(o.get("value")) is not None]
        if av and _num(p.get("units")):
            o = max(av, key=lambda o: _date(o.get("asOf")) or date.min)
            p["availability"] = {"pct": round(100 * _num(o["value"]) / _num(p["units"]), 1), "units_listed": int(_num(o["value"])),
                                 "basis": "units listed as available ÷ total units (includes upcoming move-outs; not true vacancy)",
                                 "source": o.get("source"), "url": o.get("url"), "asOf": o.get("asOf")}
        lu = [o for o in obsl if o.get("kind") == "leaseup" and _date(o.get("opened")) and _num(o.get("occupancy")) and _num(p.get("units"))]
        if lu:
            o = max(lu, key=lambda o: _date(o.get("asOf")) or date.min)
            months = max(1, ((_date(o.get("asOf")) or TODAY) - _date(o["opened"])).days / 30.4)
            p["leaseup"] = {"units_per_month": round(_num(p["units"]) * _num(o["occupancy"]) / 100 / months, 1), "months": round(months),
                            "occupancy": _num(o["occupancy"]), "source": o.get("source"), "url": o.get("url"), "asOf": o.get("asOf")}
        # class: reproducible points from vintage, rent against HUD FMR, amenities
        sig = {}
        yb = _num(p.get("renovated")) or _num(p.get("year_built"))
        if yb:
            sig["vintage"] = 3 if yb >= YEAR - 10 else 2 if yb >= YEAR - 25 else 1
        r2 = (by_bed.get(2) or {}).get("rent")
        if r2 and fmr2:
            p["rent_index_fmr"] = round(r2 / fmr2, 2)
        if p.get("amenities"):
            n = len({a.lower() for a in p["amenities"]} & PREMIUM)
            sig["amenities"] = 3 if n >= 5 else 2 if n >= 2 else 1
        if sig:
            p["class_signals"] = sig
        stated = [o.get("value") for o in obsl if o.get("kind") == "class" and o.get("value")]
        if stated:
            p["class_stated"] = stated[-1]
    # class, rent signal: 2-bed rent against the median of every researched property (market-relative; HUD FMR is a
    # metro-wide 40th percentile and runs above this submarket, so it is shown as a benchmark, not used to grade)
    r2s = [p["rents"][2]["rent"] for p in props if 2 in p.get("rents", {})]
    if len(r2s) >= 3:
        m2 = st.median(r2s)
        for p in props:
            if 2 in p.get("rents", {}):
                idx = p["rents"][2]["rent"] / m2
                p["rent_index_market"] = round(idx, 2)
                p.setdefault("class_signals", {})["rent_vs_market"] = 3 if idx >= 1.05 else 2 if idx >= 0.92 else 1
    for p in props:
        sig = p.get("class_signals")
        if sig:
            p["class"] = "A" if st.mean(sig.values()) >= 2.5 else "B" if st.mean(sig.values()) >= 1.75 else "C"
            if p.get("class_stated") and p["class_stated"].upper()[:1] != p["class"]:
                p.setdefault("conflicts", []).append(f"class: computed {p['class']}, source says {p['class_stated']}")
        # a new property still leasing up: its availability is not stabilized vacancy
        if p.get("availability") and _num(p.get("year_built")) and _num(p["year_built"]) >= YEAR - 2 and p["availability"]["pct"] > 8:
            p["availability"]["leaseup"] = True
    # rent per sq ft outliers across everything with data, per bedroom count
    for b in (0, 1, 2, 3):
        xs = [(p, p["rents"][b]["per_sqft"]) for p in props if b in p.get("rents", {}) and p["rents"][b].get("per_sqft")]
        for (p, _), z in zip(xs, _mad_z([v for _, v in xs])):
            if abs(z) > 3.0:
                p["rents"][b]["outlier"] = round(z, 1)
    # comparability and confidence
    order = {"A": 3, "B": 2, "C": 1}
    for p in props:
        dist = math.exp(-p["miles"] / 4.0)
        yb = _num(p.get("renovated")) or _num(p.get("year_built"))
        vint = math.exp(-abs(sub["year"] - yb) / 12) if yb else 0.4
        cl = p.get("class") or p.get("class_stated")
        cls = 1.0 if cl and cl[:1] == sub["klass"] else 0.5 if cl and abs(order.get(cl[:1], 2) - order.get(sub["klass"], 3)) == 1 else 0.15 if cl else 0.4
        u = _num(p.get("units"))
        size = math.exp(-abs(math.log(u / sub["units"])) / 1.2) if u and sub.get("units") else 0.5
        prod = p.get("product")
        pr = 1.0 if prod == sub["product"] else 0.6 if prod and {prod, sub["product"]} <= {"garden", "midrise", "townhome", "btr"} else 0.3 if prod else 0.6
        p["comparability"] = round(100 * (0.30 * dist + 0.25 * vint + 0.15 * cls + 0.15 * size + 0.15 * pr))
        p["comparability_parts"] = {"distance": round(dist, 2), "vintage": round(vint, 2), "class": cls, "size": round(size, 2), "product": pr}
        r = p.get("rents") or {}
        if not r:
            p["confidence"] = 0
            continue
        nsrc = max(v["sources"] for v in r.values())
        agree = [v["agreement"] for v in r.values() if v["agreement"]]
        ag = 1.0 if not agree else min({"agree": 1.0, "minor gap": 0.85, "conflict": 0.6}[a] for a in agree)
        if not agree:
            ag = 0.75   # one source: nothing to cross-check against
        fr = max(x["fresh"] for v in r.values() for x in v["values"])
        rl = st.mean(x["rel"] for v in r.values() for x in v["values"]) / 5
        basis = 1.0 if any("unit" in v["basis"] or "average" in v["basis"] for v in r.values()) else 0.9 if any("range" in v["basis"] for v in r.values()) else 0.8
        comp = sum(1 for k in ("units", "year_built") if p.get(k)) / 2 * 0.5 + (0.5 if (p.get("vacancy") or p.get("availability")) else 0)
        src_f = 0.6 if nsrc == 1 else 0.85 if nsrc == 2 else 1.0
        p["confidence"] = round(100 * src_f * ag * (0.4 + 0.6 * fr) * (0.6 + 0.4 * rl) * basis * (0.7 + 0.3 * comp))
        p["confidence_parts"] = {"sources": nsrc, "agreement": round(ag, 2), "freshness": round(fr, 2), "reliability": round(rl * 5, 1),
                                 "basis": basis, "completeness": round(comp, 2)}
    want_aff = sub["type"] == "affordable"
    pool = [p for p in props if bool(p.get("affordable")) == want_aff]
    ready = [p for p in pool if p.get("confidence", 0) >= 35]
    ready.sort(key=lambda p: -(p["comparability"] * (0.5 + p["confidence"] / 200)))
    picks = ready[:5]
    todo = sorted([p for p in pool if not p.get("rents")], key=lambda p: -p["comparability"])[:12]
    # weighted market summary by bedroom count from the picks (outliers left out)
    summary = {}
    for b in (0, 1, 2, 3):
        vals = [(p["rents"][b]["rent"], p["comparability"] * p["confidence"]) for p in picks if b in p["rents"] and not p["rents"][b].get("outlier")]
        nets = [(p["rents"][b].get("net_effective") or p["rents"][b]["rent"], p["comparability"] * p["confidence"]) for p in picks
                if b in p["rents"] and not p["rents"][b].get("outlier")]
        psf = [(p["rents"][b]["per_sqft"], p["comparability"] * p["confidence"]) for p in picks if b in p["rents"] and p["rents"][b].get("per_sqft") and not p["rents"][b].get("outlier")]
        if vals:
            summary[b] = {"rent": round(_wmedian(vals)), "net_effective": round(_wmedian(nets)), "low": min(v for v, _ in vals), "high": max(v for v, _ in vals),
                          "per_sqft": round(_wmedian(psf), 2) if psf else None, "n": len(vals), "fmr": (fmr or {}).get(str(b))}
    vac = [p["vacancy"]["pct"] for p in picks if p.get("vacancy")]
    avail = [p["availability"]["pct"] for p in picks if p.get("availability") and not p["availability"].get("leaseup")]
    return {"picks": picks, "also": [p for p in ready[5:10]], "todo": todo, "pool": len(pool), "researched": sum(1 for p in pool if p.get("rents")),
            "summary": summary, "vacancy_published_avg": round(st.mean(vac), 1) if vac else None, "vacancy_n": len(vac),
            "availability_avg": round(st.mean(avail), 1) if avail else None, "availability_n": len(avail), "market_vacancy": market_vac,
            "affordable_nearby": [p for p in props if p.get("affordable")][:10]}


# ================================================================ benchmarks

def fmr_for(rep: dict) -> tuple[dict | None, dict | None]:
    tok = key("HUD_API_TOKEN")
    fips = rep["site"].get("county_fips") or ""
    if not tok or not fips:
        return None, None
    try:
        j = get_json(f"https://www.huduser.gov/hudapi/public/fmr/data/{fips}99999", headers={"Authorization": f"Bearer {tok}"}, ttl=30 * 86400)
        d = j["data"]["basicdata"]
        if isinstance(d, list):   # small-area FMR areas return a list by ZIP; take the county row
            d = next((x for x in d if x.get("zip_code") in ("MSA level", None)), d[0])
        out = {"0": d.get("Efficiency"), "1": d.get("One-Bedroom"), "2": d.get("Two-Bedroom"), "3": d.get("Three-Bedroom"),
               "4": d.get("Four-Bedroom"), "year": d.get("year"), "area": j["data"].get("area_name")}
        return out, _src(f"HUD Fair Market Rents FY{out['year']}, {out['area']}", "https://www.huduser.gov/portal/datasets/fmr.html")
    except Exception:
        return None, None


def market_vacancy(rep: dict) -> tuple[dict | None, dict | None]:
    fips = rep["site"].get("county_fips")
    if not fips:
        return None, None
    try:
        j = get_json(ACS_VAC + "/query?" + qs({"where": f"GEOID='{fips}'", "outFields": "NAME,B25004_calc_pctRVE,B25004_calc_pctRVM,B25004_002E,B25003_003E",
                                               "f": "json"}), ttl=30 * 86400)
        a = j["features"][0]["attributes"]
        return ({"pct": a["B25004_calc_pctRVE"], "moe": round(a["B25004_calc_pctRVM"], 1), "for_rent": a["B25004_002E"], "renters": a["B25003_003E"],
                 "area": a["NAME"]},
                _src("US Census Bureau, American Community Survey 5-year (rental vacancy), via Esri Living Atlas", ACS_VAC))
    except Exception:
        return None, None


def permits(rep: dict) -> tuple[dict | None, dict | None]:
    """Census Building Permits Survey: county units by type, year to date and last full year."""
    fips = rep["site"].get("county_fips") or ""
    if len(fips) != 5:
        return None, None
    from .core import fetch
    out = {}
    def row(url):
        t = fetch(url, ttl=7 * 86400)
        for line in t.splitlines()[2:]:
            c = line.split(",")
            if len(c) > 18 and c[1] == fips[:2] and c[2] == fips[2:]:
                return {"sf": int(c[7]), "u5": int(c[16]), "u2_4": int(c[10]) + int(c[13])}
        return None
    try:
        out["last_year"] = YEAR - 1
        out["year"] = row(f"https://www2.census.gov/econ/bps/County/co{YEAR - 1}a.txt")
        for back in range(1, 5):
            m = TODAY.replace(day=1) - timedelta(days=28 * back)
            try:
                r = row(BPS.format(yymm=f"{m.year % 100:02d}{m.month:02d}", kind="y"))
            except Exception:
                continue
            if r:
                out["ytd"], out["ytd_through"] = r, f"{m.year}-{m.month:02d}"
                break
        return out, _src("US Census Bureau Building Permits Survey (county)", "https://www.census.gov/construction/bps/")
    except Exception:
        return None, None


# ================================================================ research sections for the report

def _cell(text, url=None):
    return {"text": text, "url": url} if url else text


def build_research(sub, apt, com, land, fmr, fmr_src, mv, mv_src, bp, bp_src, hpi_src, mls) -> dict:
    out = {}
    # ---- apartments
    s = apt["summary"]
    srcs = []
    for p in apt["picks"]:
        for v in (x for b in p["rents"].values() for x in b["values"]):
            if v.get("url") and v["url"].startswith("https") and not any(x["url"] == v["url"] for x in srcs):
                srcs.append(_src(v["source"] or "Listing", v["url"], v.get("asOf")))
    for extra in (fmr_src, mv_src):
        if extra:
            srcs.append(extra)
    srcs += [x for x in apt.get("_inv_sources", [])]
    if apt["picks"]:
        rows = []
        for p in apt["picks"]:
            r = p["rents"]
            def rc(b):
                if b not in r:
                    return "–"
                t = _money(r[b]["rent"])
                if r[b].get("net_effective") and r[b]["net_effective"] != r[b]["rent"]:
                    t += f" ({_money(r[b]['net_effective'])} net)"
                if r[b].get("agreement") == "conflict":
                    t += " ⚠"
                return t
            av = p.get("availability") or {}
            vac = f"{p['vacancy']['pct']}%" if p.get("vacancy") else (f"{av['pct']}% listed" + (", leasing up" if av.get("leaseup") else "") if av else "–")
            url = next((x["url"] for b in r.values() for x in b["values"] if x.get("url")), None)
            rows.append([_cell(p["name"], url), f"{p['miles']} mi", f"{p['year_built']:.0f}" if _num(p.get("year_built")) else "–",
                         f"{_num(p['units']):.0f}" if _num(p.get("units")) else "–", p.get("class") or p.get("class_stated") or "–",
                         rc(1), rc(2), rc(3), vac, f"{p['comparability']}", f"{p['confidence']} {_grade(p['confidence'])}"])
        tables = [{"title": f"{_count_word(len(apt['picks']))} best apartment comp{'' if len(apt['picks']) == 1 else 's'}", "columns": ["Community", "Away", "Built", "Units", "Class", "1 bed", "2 bed", "3 bed", "Vacancy",
                                                                       "Match /100", "Confidence"], "numeric": [1, 2, 3, 5, 6, 7, 8, 9], "rows": rows}]
        mrows = []
        for b, lab in ((0, "Studio"), (1, "1 bed"), (2, "2 bed"), (3, "3 bed")):
            if b in s:
                x = s[b]
                mrows.append([lab, _money(x["rent"]), _money(x["net_effective"]), f"{_money(x['low'])} – {_money(x['high'])}",
                              f"${x['per_sqft']:.2f}" if x["per_sqft"] else "–", _money(x["fmr"]) if x.get("fmr") else "–", f"{x['n']}"])
        tables.append({"title": "Market rent from the comps (weighted by match and confidence)", "columns": ["Unit", "Asking", "Net effective", "Range",
                       "Per sq ft", "HUD FMR", "Comps"], "numeric": [1, 2, 4, 5, 6], "rows": mrows})
        xrows = []
        for p in apt["picks"]:
            for b, v in sorted(p["rents"].items()):
                for x in v["values"]:
                    xrows.append([p["name"], {0: "Studio"}.get(b, f"{b} bed"), _cell(x["source"] or "–", x.get("url")), _money(x["rent"]), x["basis"],
                                  x.get("asOf") or "–", v.get("agreement") or "one source"])
        tables.append({"title": "Every rent read, by source (cross-check)", "columns": ["Community", "Unit", "Source", "Rent", "Basis", "Read on", "Sources agree"],
                       "numeric": [3], "rows": xrows})
        if apt["also"]:
            tables.append({"title": "Also checked", "columns": ["Community", "Away", "Match /100", "Confidence"], "numeric": [1, 2, 3],
                           "rows": [[p["name"], f"{p['miles']} mi", f"{p['comparability']}", f"{p['confidence']}"] for p in apt["also"]]})
        pts = []
        for p in apt["picks"]:
            for c in p.get("conflicts", []):
                pts.append(f"{p['name']}: {c}.")
            for b, v in p["rents"].items():
                if v.get("agreement") == "conflict":
                    pts.append(f"{p['name']} {b} bed: sources differ by {v['spread_pct']}%; the more reliable, fresher read is used.")
                if v.get("outlier"):
                    pts.append(f"{p['name']} {b} bed: rent per sq ft is an outlier (robust z {v['outlier']}); left out of the market average.")
        if mv:
            pts.append(f"County rental vacancy (Census ACS 5-year): {mv['pct']}% ± {mv['moe']}. Survey-based and lagged; use as a floor check, not a current read.")
        lu_names = [p["name"] for p in apt["picks"] if (p.get("availability") or {}).get("leaseup")]
        if lu_names:
            pts.append(f"{', '.join(lu_names)} opened recently and are still leasing up; their listed availability is left out of the average.")
        pts.append("Class is scored the same way for every property: vintage, 2-bed rent against the median of all researched comps, and amenities.")
        if apt["vacancy_n"] == 0 and apt["availability_n"]:
            pts.append("No published occupancy found for the picks. 'Listed' vacancy is units advertised ÷ total units, which overstates true vacancy.")
        pts.append(f"Pool: {apt['pool']} apartment properties within the radius from assessor records; {apt['researched']} have rent research. "
                   "Match weighs distance 30%, vintage 25%, class 15%, size 15%, product 15%.")
        two = s.get(2)
        if not two:
            head = "Apartment comps ranked by match and confidence"
        elif _money(two["net_effective"]) == _money(two["rent"]):
            head = f"Two-bedroom comps ask {_money(two['rent'])} a month, with no concessions listed"
        else:
            head = f"Two-bedroom comps ask {_money(two['rent'])} a month, {_money(two['net_effective'])} net of concessions"
        metrics = []
        if two:
            metrics.append({"label": "2 bed asking (weighted)", "value": _money(two["rent"])})
            if two.get("per_sqft"):
                metrics.append({"label": "2 bed per sq ft", "value": f"${two['per_sqft']:.2f}"})
        if apt["vacancy_published_avg"] is not None:
            metrics.append({"label": f"Published vacancy, {apt['vacancy_n']} comps", "value": f"{apt['vacancy_published_avg']}%"})
        elif apt["availability_avg"] is not None:
            metrics.append({"label": f"Listed availability, {apt['availability_n']} stabilized comps", "value": f"{apt['availability_avg']}%"})
        if mv:
            metrics.append({"label": "County rental vacancy (ACS)", "value": f"{mv['pct']}%"})
        chart = {"label": "Two-bedroom asking rent", "unit": "$", "items": [{"label": p["name"], "value": p["rents"][2]["rent"]} for p in apt["picks"] if 2 in p["rents"]]}
        if fmr and fmr.get("2"):
            chart["items"].append({"label": f"HUD FMR FY{fmr['year']}", "value": fmr["2"]})
        av_items = [{"label": p["name"] + (" (leasing up)" if p["availability"].get("leaseup") else ""), "value": p["availability"]["pct"],
                     "tip": f'{p["availability"]["units_listed"]} of {p.get("units")} units listed, {p["availability"].get("source") or ""} {p["availability"].get("asOf") or ""}'.strip()}
                    for p in apt["picks"] + apt.get("also", []) if p.get("availability")]
        vac_items = [{"label": p["name"], "value": p["vacancy"]["pct"]} for p in apt["picks"] + apt.get("also", []) if (p.get("vacancy") or {}).get("pct") is not None]
        charts = []
        if vac_items:
            charts.append({"label": "Published vacancy", "unit": "%", "items": vac_items})
        if av_items:
            charts.append({"label": "Listed availability", "note": "units advertised ÷ total units, overstates true vacancy", "unit": "%", "items": av_items})
        out["apartment_comps"] = {"status": "done", "headline": head, "charts": charts,
                                  "summary": f"{_count_word(len(apt['picks']))} communit{'y' if len(apt['picks']) == 1 else 'ies'} picked from {apt['pool']} in county records by how closely they match a new class {sub['klass']} "
                                             f"{sub['product']} project, then by how well their rents are confirmed.",
                                  "metrics": metrics, "chart": chart, "tables": tables, "points": pts, "sources": srcs, "method": "atlas comps"}
    else:
        out["apartment_comps"] = {"status": "todo", "headline": "Rent research needed", "summary": f"{apt['pool']} apartment properties found in county records. "
                                  "Run comps with an observations file to rank them.", "sources": srcs}
    # ---- new-home communities
    if com.get("picks"):
        rows = []
        for c in com["picks"]:
            rows.append([c["name"], f"{c['miles']} mi", c["product"], f"{c['homes_built']}", f"{c['first_year']}–{c['last_year']}",
                         _money(c.get("median_price")), _money(c.get("median_ppsf")), _money(c.get("asking_median")) if c.get("asking_median") else "–",
                         f"{c['closed_12mo']}", f"{c['closings_per_month']}", f"{c['comparability']}", f"{c['confidence']} {_grade(c['confidence'])}"])
        pts = []
        for c in com["picks"]:
            if c.get("ask_vs_closed_pct") is not None and abs(c["ask_vs_closed_pct"]) > 10:
                pts.append(f"{c['name']}: asking prices are {c['ask_vs_closed_pct']:+}% vs recorded closings. Check for upgrades, a new phase or stale listings.")
            elif c.get("ask_vs_closed_pct") is not None:
                pts.append(f"{c['name']}: builder asking prices are within {abs(c['ask_vs_closed_pct'])}% of recorded closings, so the two sources confirm each other.")
            if c.get("lots_remaining_est") is not None:
                pts.append(f"{c['name']}: about {c['lots_remaining_est']} lots left of {c['lots_total']} approved.")
        pts += com.get("gaps", [])
        missing = [cty for cty in {c for _, c in sub.get("_counties", [])} if cty not in com.get("counties_with_year_built", [])]
        if missing:
            pts.append(f"Not in this pool: {', '.join(sorted(missing))} County, whose open parcel data has no year built. Add from MLS or builder sites.")
        pts.append("Prices are first sales of new homes from recorded deeds (excise stamps). Homes built counts come from assessor year built.")
        srcs = list(com.get("sources", [])) + [x for x in sub.get("_sales_sources", [])]
        for c in com["picks"]:
            for u in c.get("asking_urls", []):
                if u and u.startswith("https"):
                    srcs.append(_src(", ".join(c.get("asking_sources") or ["Listing"]), u, c.get("asking_asof")))
        best = com["picks"][0]
        out["home_comps"] = {"status": "done",
                             "headline": f"{best['name']} is the closest match: {_money(best.get('median_price'))} median new-home sale, {best['closings_per_month']} closings a month",
                             "summary": f"{_count_word(len(com['picks']))} communit{'y' if len(com['picks']) == 1 else 'ies'} with homes built since {YEAR - 6}, ranked by distance, recent building, product and scale, then by how many recorded sales back the prices.",
                             "metrics": [{"label": "Median new-home sale, top pick", "value": _money(best.get("median_price"))},
                                         {"label": "Per sq ft, top pick", "value": _money(best.get("median_ppsf"))},
                                         {"label": "Closings a month, top 5", "value": f"{sum(c['closings_per_month'] for c in com['picks']):.1f}"},
                                         {"label": "Communities found", "value": f"{len(com.get('all', []))}"}],
                             "chart": {"label": "Median recorded new-home price", "unit": "$", "items": [{"label": c["name"], "value": c["median_price"]} for c in com["picks"] if c.get("median_price")]},
                             "tables": [{"title": f"{_count_word(len(com['picks']))} best new-home communit{'y' if len(com['picks']) == 1 else 'ies'}", "columns": ["Community", "Away", "Type", "Homes built", "Years", "Median sale",
                                         "Per sq ft", "Asking", "Sales, 12 mo", "Per month", "Match /100", "Confidence"], "numeric": [1, 3, 5, 6, 7, 8, 9, 10], "rows": rows}],
                             "points": pts, "sources": srcs, "method": "atlas comps"}
    # ---- new homes for sale now (builder and listing sites, NewHomeSource first)
    sale = sorted([c for c in com.get("picks") or [] if c.get("asking_from")] + list(com.get("listed") or []),
                  key=lambda c: -c["comparability"])[:8]
    if sale:
        def _rng(c):
            a, b = c.get("asking_from"), c.get("asking_to")
            return _money(a) if a == b else f"{_short(a)}–{_short(b)}"
        rows = [[c["name"], c.get("builder") or "–", f"{c['miles']} mi", c["product"], _rng(c),
                 f"{c['sqft_range'][0]:,}–{c['sqft_range'][1]:,}" if c.get("sqft_range") and c["sqft_range"][0] != c["sqft_range"][1]
                 else (f"{c['sqft_range'][0]:,}" if c.get("sqft_range") else "–"),
                 _money(c.get("asking_ppsf")), ", ".join(c.get("asking_sources") or []), c.get("asking_asof") or "–"] for c in sale]
        tbl = {"title": "New homes for sale now", "columns": ["Community", "Builder", "Away", "Type", "Asking", "Sq ft", "Per sq ft", "Source", "Read"],
               "numeric": [2, 4, 5, 6], "rows": rows}
        asof = max(c.get("asking_asof") or "" for c in sale)
        note = (f"Asking prices are builder base prices and active listings as published on {asof}. They come before upgrades, lot premiums "
                "and incentives, so closings usually land somewhere else. Use them for positioning, not value.")
        ssrc = []
        for c in sale:
            for u in c.get("asking_urls", []):
                if u and u.startswith("https"):
                    ssrc.append(_src(", ".join(c.get("asking_sources") or ["Listing"]), u, c.get("asking_asof")))
        if out.get("home_comps"):
            out["home_comps"]["tables"].append(tbl)
            out["home_comps"]["points"].append(note)
            out["home_comps"]["sources"] += [x for x in ssrc if x["url"] not in {y.get("url") for y in out["home_comps"]["sources"]}]
        else:
            best = sale[0]
            fr = [c["asking_from"] for c in sale]
            pp = [c["asking_ppsf"] for c in sale if c.get("asking_ppsf")]
            n = len(sale)
            word = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight"][min(8, n)]
            out["home_comps"] = {"status": "done",
                                 "headline": f"{best['name']}{' by ' + best['builder'] if best.get('builder') else ''} is the closest new-home match, from {_short(best['asking_from'])}",
                                 "summary": f"{word} new-home communit{'y' if n == 1 else 'ies'} selling now near the site, ranked by distance, product and how fresh the prices are. "
                                            "These are asking prices; this state's open parcel data cannot yet show recorded closings by community.",
                                 "metrics": [{"label": "Lowest starting price nearby", "value": _money(min(fr))},
                                             {"label": "Median starting price", "value": _money(round(st.median(fr)))},
                                             {"label": "Median asking per sq ft", "value": _money(round(st.median(pp))) if pp else "–"},
                                             {"label": "Communities selling now", "value": f"{n}"}],
                                 "chart": {"label": "Starting price by community", "unit": "$",
                                           "items": [{"label": c["name"], "value": c["asking_from"]} for c in sale]},
                                 "tables": [tbl], "points": [note] + list(com.get("gaps") or []), "sources": ssrc, "method": "atlas comps"}
    # ---- land
    if land.get("picks"):
        rows = []
        for d in land["picks"]:
            rows.append([d["address"] or "No address", d["date"].isoformat(), f"{d['acres']:,}", _money(d["price"]), _money(d["per_acre"]),
                         f"{d['time_factor']:.3f}" if d.get("time_factor") else "–", f"{d['size_factor']:.3f}" if d.get("size_factor") else "–",
                         _money(d["per_acre_ind"]), d.get("zoning") or "–", f"{d['miles']} mi", f"{d['ratio']}×" if d.get("ratio") else "–",
                         f"{d['comparability']}", f"{d['confidence']} {_grade(d['confidence'])}"])
        ex = {}
        for _, why in land["excluded"]:
            k = re.sub(r"[\d.]+×", "N×", re.sub(r"\(robust z .*?\)", "", re.sub(r"code \w+", "code", why))).strip()
            ex[k] = ex.get(k, 0) + 1
        pts = [f"{land['raw']} vacant land sales recorded in the radius; {land['clean']} passed the screens and the size band of {land['size_band'][0]:g} to {land['size_band'][1]:g} acres. Left out: "
               + "; ".join(f"{n} {k}" for k, n in sorted(ex.items(), key=lambda t: -t[1])) + "."]
        if land.get("size_exponent") is not None:
            pts.append(f"Size adjustment fitted from the sales themselves: price per acre scales with acres to the power {land['size_exponent']:.2f}.")
        else:
            pts.append("Too few sales to fit a size adjustment; comps are matched on size instead.")
        if hpi_src:
            pts.append("Time adjustment uses the FHFA house price index. It tracks homes, not land, so it is a light touch, shown separately.")
        rm, rc = land.get("ratio_method"), land.get("reconcile")
        if rm:
            pts.append(f"Check by a second method: {rm['n']} same-county sales sold at a median {rm['ratio']}× their assessed land value "
                       f"(middle range {rm['low']}× to {rm['high']}×). Applied to the site's assessed land value of {_money(rm['site_land_value'])}, "
                       f"that points to {_money(rm['value'])}, or {_money(rm['per_acre'])} an acre.")
        if rc:
            pts.append(f"The two methods {'agree' if rc['agree'] else 'differ'} by {abs(rc['gap_pct'])}%. "
                       + ("Treat the range between them as the market." if not rc["agree"] else "That raises confidence in the indication."))
        pts.append("Indicated value is a market indication from comps, not an appraisal.")
        pts += land.get("gaps", [])
        lrows = [[_cell(x["address"] or "Listing", x.get("url")), f"{x['acres']:,}", _money(x["price"]), _money(x["per_acre"]), x.get("zoning") or "–",
                  f"{x['miles']} mi" if x.get("miles") is not None else "–", x.get("asOf") or "–"] for x in land.get("listings", [])]
        tables = [{"title": "Best land sale comps", "columns": ["Address", "Sold", "Acres", "Price", "Per acre", "Time adj", "Size adj", "Indicated / ac",
                   "Zoning", "Away", "Price ÷ assessed", "Match /100", "Confidence"], "numeric": [2, 3, 4, 5, 6, 7, 9, 10, 11], "rows": rows}]
        if lrows:
            tables.append({"title": "Asking prices (listings, not sales)", "columns": ["Listing", "Acres", "Asking", "Per acre", "Zoning", "Away", "Read on"],
                           "numeric": [1, 2, 3, 5], "rows": lrows})
        srcs = list(land["sources"]) + ([hpi_src] if hpi_src else [])
        srcs += [_src(x.get("source") or "Listing", x["url"], x.get("asOf")) for x in land.get("listings", []) if (x.get("url") or "").startswith("https")]
        lo, hi = land["range_per_acre"]
        out["land_comps"] = {"status": "done",
                             "headline": f"Land comps point to about ${land['indicated_per_acre'] / 1000:.0f}k an acre, about {_short(land['indicated_value'])} for the site",
                             "summary": f"Six closest-matching vacant land sales from recorded deeds, screened for arm's length, bundled deals and outliers. "
                                        f"Middle range {_money(lo)} to {_money(hi)} an acre.",
                             "metrics": [{"label": "Indicated per acre", "value": _money(land["indicated_per_acre"])},
                                         {"label": "Middle range per acre", "value": f"{_money(lo)} – {_money(hi)}"},
                                         {"label": "Indicated site value", "value": _money(land["indicated_value"])},
                                         *([{"label": "By assessed-value ratio", "value": _money(land["ratio_method"]["value"])}] if land.get("ratio_method") else []),
                                         {"label": "Sales that passed screens", "value": f"{land['clean']}"}],
                             "chart": {"label": "Indicated price per acre", "unit": "$", "items": [{"label": f"{d['acres']} ac, {d['date'].strftime('%b %Y')}",
                                                                                                    "value": round(d["per_acre_ind"])} for d in land["picks"]]},
                             "tables": tables, "points": pts, "sources": srcs, "method": "atlas comps",
                             "indicated_per_acre": round(land["indicated_per_acre"]) if land["indicated_per_acre"] else None}
    # ---- absorption
    m, pts, src = [], [], []
    picks = com.get("picks") or []
    if picks:
        tot = sum(c["closings_per_month"] for c in picks)
        m.append({"label": "New-home closings a month, top 5 communities", "value": f"{tot:.1f}"})
        best = max(picks, key=lambda c: c["closings_per_month"])
        pts.append(f"Fastest of the five: {best['name']} at {best['closings_per_month']} recorded closings a month (deeds, last 12 months).")
        src += com.get("sources", []) + list(sub.get("_sales_sources", []))
    lu = [p for p in apt.get("picks", []) + apt.get("also", []) if p.get("leaseup")]
    for p in lu:
        x = p["leaseup"]
        pts.append(f"{p['name']} leased about {x['units_per_month']} units a month over {x['months']} months to {x['occupancy']}% (measured from published occupancy).")
        if (x.get("url") or "").startswith("https"):
            src.append(_src(x.get("source") or "Lease-up report", x["url"], x.get("asOf")))
    if lu:
        m.append({"label": "Apartment lease-up, units a month", "value": f"{st.median(p['leaseup']['units_per_month'] for p in lu):.1f}"})
    if bp and bp.get("ytd"):
        y = bp["ytd"]
        m.append({"label": f"County homes permitted this year through {_month_name(bp['ytd_through'])}", "value": f"{y['sf']:,} single family, {y['u5']:,} in 5+ unit buildings"})
        src.append(bp_src)
    if bp and bp.get("year"):
        pts.append(f"County permits in {bp['last_year']}: {bp['year']['sf']:,} single-family and {bp['year']['u5']:,} units in buildings of 5 or more.")
    if mv:
        pts.append(f"County rental vacancy {mv['pct']}% (± {mv['moe']}), {mv['for_rent']:,} units for rent among {mv['renters']:,} renter households (ACS 5-year).")
        src.append(mv_src)
    if mls and mls.get("stats"):
        s = mls["stats"]
        if s.get("months_of_supply") is not None:
            m.append({"label": "Months of supply (MLS)", "value": f"{s['months_of_supply']}"})
        pts.append("MLS figures are from the export or feed merged into this report.")
    if m:
        if picks:
            head = f"The five busiest nearby communities close about {tot:.0f} new homes a month"
        elif lu:
            head = f"New apartments here lease about {m[0]['value']} units a month"
        elif bp and bp.get("ytd"):
            head = f"The county permitted {bp['ytd']['sf']:,} single-family homes and {bp['ytd']['u5']:,} units in 5+ unit buildings this year through {_month_name(bp['ytd_through'])}"
        else:
            head = m[0]["label"] + ": " + m[0]["value"]
        out["absorption"] = {"status": "done", "headline": head,
                             "summary": "What is measured: recorded closings per community, lease-up from published occupancy, county permits and Census vacancy. Nothing here is modeled.",
                             "metrics": m, "points": pts, "sources": [x for x in src if x], "method": "atlas comps"}
    return out


def _month_name(ym) -> str:
    """'2026-10' -> 'October 2026'; anything else comes back as given."""
    import calendar
    mt = re.match(r"^(\d{4})-(\d{1,2})$", str(ym or ""))
    return f"{calendar.month_name[int(mt.group(2))]} {mt.group(1)}" if mt and 1 <= int(mt.group(2)) <= 12 else str(ym)


# ================================================================ CLI

def todo_file(apt, com) -> dict:
    return {
        "how": "Fill observations for each property below (format in atlas/comps.py OBS_FORMAT). Read the property's own site and at least one listing site "
               "(apartments.com, rentcafe, zillow) so rents can be cross-checked. Record the date you read each. Leave out what you cannot find.",
        "apartments": [{"key": p["key"], "name": p["name"], "address": p.get("address"), "miles": p["miles"], "year_built": p.get("year_built"),
                        "units": p.get("units"), "match_before_research": p["comparability"], "owner": p.get("owner")} for p in apt["todo"]],
        "communities": [{"key": c["key"], "name": c["name"], "county": c["county"], "miles": c["miles"], "homes_built": c["homes_built"],
                         "last_year": c["last_year"]} for c in (com.get("picks") or []) if not c.get("asking_median")],
        "new_homes": "Communities selling now within the radius from NewHomeSource (newhomesource.com/communities/<st>/<metro>/<city>), "
                     "read with a page reader, never scraped past its bot check. For each: name, builder, product, address, lat/lon, "
                     "starting price and sq ft range as kind=base_price, source NewHomeSource, the community URL and the date read.",
        "land": "Optional: current land listings within the radius (LoopNet, Crexi, LandWatch) as kind=listing; shown beside sales, never mixed in.",
    }


def _clean(o):
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items() if not str(k).startswith("_")}
    if isinstance(o, list):
        return [_clean(v) for v in o]
    if isinstance(o, tuple):
        return [_clean(v) for v in o]
    if isinstance(o, date):
        return o.isoformat()
    return o


def _pipeline_map(d, rep, apt, com):
    """A map of what has been built lately: apartments from the last five years and new-home communities still selling.
    Drawn on the sales map's base (same frame), so it needs no new imagery."""
    base = (rep.get("maps") or {}).get("sales")
    if not base:
        return
    feats = [f for f in base.get("features", []) if f.get("s") in ("parcel", "site-pin")]
    n = 0
    for p in apt.get("picks", []) + apt.get("also", []):
        if p.get("lat") and (_num(p.get("year_built")) or 0) >= YEAR - 5:
            feats.append({"k": "point", "c": [p["lon"], p["lat"]], "s": "dev-apt", "l": p["name"],
                          "p": {"Built": p.get("year_built"), "Units": p.get("units"), "Type": "Apartments"}})
            n += 1
    for c in (com.get("all") or com.get("picks") or []):
        if c.get("lat") and (c.get("first_year") or 0) >= YEAR - 5 and (c.get("homes_built") or 0) >= 10:
            feats.append({"k": "point", "c": [c["lon"], c["lat"]], "s": "dev-home", "l": c["name"],
                          "p": {"Homes so far": c.get("homes_built"), "Since": c.get("first_year"), "Sales a month": c.get("closings_per_month"), "Type": "New-home community"}})
            n += 1
    for c in com.get("listed") or []:
        feats.append({"k": "point", "c": [c["lon"], c["lat"]], "s": "dev-home", "l": c["name"],
                      "p": {"Builder": c.get("builder"), "From": _money(c.get("asking_from")), "Source": ", ".join(c.get("asking_sources") or []), "Type": "New homes for sale"}})
        n += 1
    if not n:
        return
    m = {k: v for k, v in base.items() if k not in ("features", "legend")}
    m.update({"id": "pipeline", "title": "Built in the last five years", "features": feats,
              "legend": [{"l": "Site", "s": "parcel"}, {"l": "Apartments", "s": "dev-apt"}, {"l": "New-home community", "s": "dev-home"}]})
    rep.setdefault("maps", {})["pipeline"] = m
    save_json(os.path.join(d, "report.json"), rep, separators=(",", ":"))


def cli(a):
    t0 = time.time()
    rep = json.load(open(os.path.join(a.dir, "report.json")))
    obs = json.load(open(a.obs)) if a.obs else {}
    sub = subject(rep, a)
    log = lambda *x: print(*x, file=sys.stderr)
    log(f"Subject: {sub['acres']} ac, {sub['zoning']}, {sub['units']} units planned, class {sub['klass']} {sub['product']}")
    counties = counties_near(sub, a.miles)
    sub["_counties"] = counties
    log("Counties in radius:", ", ".join(c for _, c in counties))
    hpi, hpi_src = hpi_series(sub["state"], sub["county"])
    fmr, fmr_src = fmr_for(rep)
    mv, mv_src = market_vacancy(rep)
    bp, bp_src = permits(rep)
    log(f"Benchmarks: HPI {'yes' if hpi else 'no'}, FMR {'yes' if fmr else 'no'}, ACS vacancy {'yes' if mv else 'no'}, permits {'yes' if bp else 'no'}")
    land = land_comps(sub, a.land_miles, a.months, counties, hpi, obs)
    sub["_sales_sources"] = land["sources"]
    log(f"Land: {land['raw']} vacant sales, {land['clean']} after screens, indicated ${land['indicated_per_acre'] or 0:,.0f}/ac")
    com = communities(sub, a.miles, land.pop("all_rows"), obs)
    log(f"Communities: {len(com.get('all', []))} found, top: {[c['name'] for c in com['picks']]}")
    inv, inv_src, inv_gaps = apartment_inventory(sub, a.miles)
    apt = apartments(sub, inv, obs, fmr, mv)
    apt["_inv_sources"] = inv_src
    log(f"Apartments: {apt['pool']} in pool, {apt['researched']} researched, {len(apt['picks'])} picked")
    mls = None
    mp = os.path.join(a.dir, "research-mls.json")
    if os.path.exists(mp):
        mls = json.load(open(mp)).get("absorption")
    res = build_research(sub, apt, com, land, fmr, fmr_src, mv, mv_src, bp, bp_src, hpi_src, mls)
    full = {"created": TODAY.isoformat(), "subject": sub, "apartments": apt, "communities": com, "land": {**land, "excluded": [
        {"address": d.get("address"), "date": d.get("date"), "price": d.get("price"), "acres": d.get("acres"), "why": w} for d, w in land["excluded"]]},
        "benchmarks": {"fmr": fmr, "market_vacancy": mv, "permits": bp, "hpi_last": max(hpi.items())[1] if hpi else None},
        "gaps": inv_gaps + land["gaps"] + com.get("gaps", [])}
    _pipeline_map(a.dir, rep, apt, com)
    save_json(os.path.join(a.dir, "comps.json"), _clean(full), indent=1)
    save_json(os.path.join(a.dir, "comps-todo.json"), _clean(todo_file(apt, com)), indent=1)
    p = os.path.join(a.dir, "research-comps.json")
    save_json(p, _clean(res), indent=1)
    log(f"Done in {time.time() - t0:.0f}s. Wrote comps.json, comps-todo.json and {p}.")
    log(f"Merge with: python3 -m atlas merge {a.dir} {p}")
