"""Automatic county onboarding.

When a report lands in a county with no registry file, find its open GIS layers (zoning, sales, sewer, water,
hydrants, manholes, city limits), check each one answers inside the county and is not stale, and write a draft
registry. Every automatic entry carries a caveat so the report says it was found automatically.

Sources searched:
  1. ArcGIS Online items whose footprint overlaps the county (county and town names as search terms).
  2. Common county GIS host names (gis.<county>county<st>.gov and similar), crawled one level of folders.
"""
from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from .core import FetchError, arc_query, get_json, qs

TIGER = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb"
AGOL = "https://www.arcgis.com/sharing/rest/search"
STATES = {"NC": ("37", "North Carolina"), "SC": ("45", "South Carolina"), "TN": ("47", "Tennessee"), "GA": ("13", "Georgia"),
          "VA": ("51", "Virginia"), "KY": ("21", "Kentucky"), "AL": ("01", "Alabama"), "WV": ("54", "West Virginia")}
STALE_YEARS = 6  # zoning or sales layers not edited in this long are skipped
SKIP_NAME = re.compile(r"storm|drain|overlay|moratori|translat|crosswalk|allowed|outline|generaliz|pre.?udo|\bsum\b|summary|conversion|labels?\b|stream|parking|rezon|ems|police|sheriff|asset|priority|water|sewer|snow|trash|garbage|hunt|school|flood|fire|request|case|change|histor|propos|future|draft|old|archive|"
                       r"vote|elect|census|test|buffer|notif|permit|complaint|survey|_form|fieldworker|equival|conflict|working|assignment|scratch|backup|temp\b|copy", re.I)


def _county_info(st: str, county: str) -> dict | None:
    fips, _ = STATES.get(st.upper(), (None, None))
    if not fips:
        return None
    name = county.replace(" County", "").replace("'", "''")
    f = arc_query(f"{TIGER}/State_County/MapServer/1", where=f"STATE = '{fips}' AND BASENAME = '{name}'", fields="GEOID,BASENAME", geometry=True,
                  offset=0.01, ttl=90 * 86400)
    if not f:
        return None
    rings = f[0]["geometry"]["rings"]
    xs = [p[0] for r in rings for p in r]
    ys = [p[1] for r in rings for p in r]
    env = [min(xs), min(ys), max(xs), max(ys)]
    towns = []
    try:
        pl = arc_query(f"{TIGER}/Places_CouSub_ConCity_SubMCD/MapServer/4", env=env, where=f"STATE = '{fips}'", fields="BASENAME", count=60, ttl=90 * 86400)
        towns = sorted({p["attributes"]["BASENAME"] for p in pl})
    except FetchError:
        pass
    rings = [[[round(x, 3), round(y, 3)] for x, y in r[:: max(1, len(r) // 150)]] for r in rings[:3]]  # short enough for a GET
    return {"geoid": f[0]["attributes"]["GEOID"], "env": env, "rings": rings, "towns": towns, "fips": fips}


NOBBOX = " #nobbox"


def _agol_services(st: str, county: str, info: dict) -> dict[str, str]:
    """Service URL -> item title, for items whose footprint overlaps the county and is not statewide."""
    _, sname = STATES[st.upper()]
    e = info["env"]
    terms = [f'"{county} County" {sname}', f'"{county} County" {st}'] + [f'"{t}" {sname}' for t in info["towns"][:15]] \
        + [f'"{t}"' for t in info["towns"][:15]] + ["zoning", "zoning districts", "parcels sales", "sewer", "water mains", "hydrants", "city limits"]
    urls: dict[str, str] = {}
    owners: list[str] = []  # the county's own AGOL accounts: everything they publish is a candidate, found or not by keyword
    cname = re.sub(r"[^a-z]", "", county.lower())
    queries = [f'({t}) AND (type:"Feature Service" OR type:"Map Service")' for t in terms]
    # without the map-area filter: items saved with no extent never match a bbox search (Guilford, Greensboro)
    queries += [f'({x}) AND (type:"Feature Service" OR type:"Map Service")' + NOBBOX
                for x in [f'"{county} County" zoning', f'"{county} County" parcels'] + [f'"{t}" zoning' for t in info["towns"][:8]]]
    i = 0
    while i < len(queries):
        q = queries[i]
        i += 1
        try:
            res = get_json(AGOL + "?" + qs({"q": q.replace(NOBBOX, ""), "num": 100, "f": "json"} if q.startswith(("owner:", "orgid:")) or q.endswith(NOBBOX) else
                                           {"q": q, "bbox": ",".join(map(str, e)), "num": 50, "f": "json"}), ttl=7 * 86400, timeout=30)
        except FetchError:
            continue
        for r in res.get("results", []):
            u = (r.get("url") or "").rstrip("/")
            ow = r.get("owner") or ""
            org = re.search(r"//services\d*\.arcgis\.com/(\w+)/", u)
            title = r.get("title") or ""
            for key, qq, ok in ((ow, f'owner:"{ow}"', cname in re.sub(r"[^a-z]", "", ow.lower())),
                                (org and org[1], f'orgid:{org and org[1]}',
                                 cname in re.sub(r"[^a-z]", "", title.lower()) and re.search(r"parcel|zoning|tax", title, re.I))):
                if ok and key and key not in owners and len(owners) < 4:
                    owners.append(key)
                    queries.append(qq + ' AND (type:"Feature Service" OR type:"Map Service")')
            if not u or not re.search(r"/(Feature|Map)Server(/\d+)?$", u):
                continue
            ex = r.get("extent") or []
            if ex and len(ex) == 2:  # [[xmin,ymin],[xmax,ymax]] must overlap the county
                if ex[1][0] < e[0] or ex[0][0] > e[2] or ex[1][1] < e[1] or ex[0][1] > e[3]:
                    continue
                if (ex[1][0] - ex[0][0]) > 4 * (e[2] - e[0]):  # statewide or national layers are covered elsewhere
                    continue
            urls.setdefault(re.sub(r"/\d+$", "", u), r.get("title") or "")
    return urls


def _host_guesses(st: str, county: str) -> list[str]:
    c = county.lower().replace(" county", "").replace(" ", "")
    s = st.lower()
    hosts = [f"gis.{c}county{s}.gov", f"gis.{c}county{s}.org", f"gis.{c}countync.gov" if s == "nc" else None, f"maps.{c}county{s}.gov",
             f"gis.{c}county.org", f"gis.{c}co.org", f"gis.{c}{s}.gov", f"gis.{c}{s}.org", f"{c}county{s}.gov", f"maps.{c}county.org"]
    out = []
    for h in filter(None, dict.fromkeys(hosts)):
        for path in ("arcgis/rest/services", "server/rest/services"):
            out.append(f"https://{h}/{path}")
    return out


def _crawl_root(root: str, limit: int = 40) -> list[str]:
    try:
        d = get_json(root + "?f=json", ttl=7 * 86400, timeout=12)
    except FetchError:
        return []
    if not isinstance(d, dict) or "services" not in d:
        return []
    svcs = [s for s in d.get("services", [])]
    for f in d.get("folders", [])[:12]:
        if re.search(r"util|system|hosted|geocod|print|basemap|imagery|elevation", f, re.I):
            continue
        try:
            svcs += get_json(f"{root}/{f}?f=json", ttl=7 * 86400, timeout=12).get("services", [])
        except FetchError:
            pass
    return [f"{root}/{s['name']}/{s['type']}" for s in svcs if s.get("type") in ("MapServer", "FeatureServer")][:limit]


def _layers(svc: str) -> list[dict]:
    try:
        d = get_json(svc + "/layers?f=json", ttl=7 * 86400, timeout=20)
    except FetchError:
        return []
    return [dict(lyr, _url=f"{svc}/{lyr['id']}", _svc=svc) for lyr in d.get("layers", []) if lyr.get("type") == "Feature Layer"]


def _pick(fields: list[str], *pats: str) -> str | None:
    for p in pats:
        for f in fields:
            if re.fullmatch(p, f, re.I):
                return f
    return None


def _classify(lyr: dict) -> tuple[str, dict] | None:
    name, geom = lyr.get("name", ""), lyr.get("geometryType", "")
    fields = [f["name"] for f in lyr.get("fields") or []]
    if not fields:
        return None
    if geom == "esriGeometryPolygon" and re.search(r"zoning|zone ?dist|^zones?$|_zoning|zoning_", name, re.I) and not SKIP_NAME.search(name):
        fld = _pick(fields, r"base_?distr(ict)?", r"zone_?code", r"zoning", r"zone_?class", r"zon_?code", r"zone", r"zoning_?\d", r"zone_?id", r"zone1", r"zoning_?code", r"district", r"dist", r"(?!.*(objectid|_fid|globalid)).*zon(e|ing)(?!.*(objectid|_fid|globalid)).*")
        pb = bool(_pick(fields, r"owner_?name1?", r"own_?name1?", r"owner1?", r"gislink", r"parcel_?id", r"pin"))  # one row per parcel
        if not fld or re.search(r"juris|authority|admin", fld, re.I) or re.search(r"(19\d\d|200\d|201[0-5])(?!\d)", name):  # who zones it, or a decade-old snapshot
            return None
        if re.search(r"propos|future|flu|draft", fld + " " + name, re.I):  # a proposed or future map, not the adopted one
            return None
        return ("zoning", {"field": fld, **({"parcel_based": True} if pb else {})})
    price = _pick(fields, r"sale_?price", r"saleprice", r"price", r"sapric", r"sale_?amt", r"sale_?amount", r"consideration")
    date = _pick(fields, r"sale_?date", r"saledt", r"saledate", r"deed_?date", r"sale_?dt", r"transfer_?date")
    if price and date and geom in ("esriGeometryPolygon", "esriGeometryPoint"):
        return "sales", {"price": price, "date": date, "acres": _pick(fields, r"calc_?acre?s?", r"gis_?acres", r"deeded_?acreage", r"acres?", r"acreage", r"deed_?acres"),
                         "address": _pick(fields, r"(phys|site|location|prop)_?addr(ess)?", r"address", r"siteadd", r"physical_?addr"),
                         "year_built": _pick(fields, r"yr_?blt", r"year_?built", r"yearbuilt", r"structyear"), "size": _pick(fields, r"sfla", r"bldg_?size", r"heated_?(sq_?ft|area)", r"sq_?ft")}
    if re.search(r"storm|drain|culvert|reclaim|abandon|retired|proposed", name + " " + lyr.get("_svc", "").rsplit("/rest/services/", 1)[-1], re.I):
        return None
    if geom == "esriGeometryPolyline" and re.search(r"sewer|gravity|force ?main|sanitary|wastewater", name, re.I) and not re.search(r"lateral|service", name, re.I):
        return "sewer_lines", {"size_field": _pick(fields, r"diameter", r"pipe_?dia(meter)?", r"size", r"pipesize", r"dia")}
    if geom == "esriGeometryPolyline" and re.search(r"water ?main|water ?line|waterline|distribution main|^main$|water pipe", name, re.I) and not re.search(r"lateral|service", name, re.I):
        return "water_lines", {"size_field": _pick(fields, r"diameter", r"pipe_?dia(meter)?", r"size", r"pipesize", r"dia")}
    if geom == "esriGeometryPoint" and re.search(r"manhole", name, re.I):
        return "manholes", {}
    if geom == "esriGeometryPoint" and re.search(r"hydrant", name, re.I):
        return "hydrants", {}
    if geom == "esriGeometryPolygon" and re.search(r"city ?limit|corporate|municipal|incorporated|town ?limit", name, re.I):
        fld = _pick(fields, r"name", r"city", r"municipality", r"city_?name", r"town", r"juris(diction)?", r"label")
        return ("municipal", {"field": fld}) if fld else None
    return None


def _parcel_meta(lyr: dict) -> dict | None:
    """A county tax-parcel layer: polygons with an owner and a parcel number. Returns the field map for locate."""
    name, geom = lyr.get("name", ""), lyr.get("geometryType", "")
    fields = [f["name"] for f in lyr.get("fields") or []]
    text = [f["name"] for f in lyr.get("fields") or [] if f.get("type", "esriFieldTypeString") == "esriFieldTypeString"]
    if geom != "esriGeometryPolygon" or not re.search(r"parcel|tax ?map|cadast|propert", name, re.I) or re.search(r"lines?$|dimension|annotation|anno|label|hook|lot ?line|sold|sales|histor", name, re.I):
        return None
    owner = _pick(text, r"(current_?)?owner_?name_?1?", r"own_?name1?", r"ownnam1?", r"owner1?", r"own1", r"(?!.*(mail|addr|_id|prev|former|grantor|orig)).*owner.*", r"name_?1")
    pin = _pick(fields, r"pin", r"[a-z]{2}_?pin", r"tax_?map_?(no|num(ber)?)", r"parcel_?id", r"parcelid", r"parcel_?no", r"parcel_?num(ber)?", r"tms", r"tmsno", r"map_?no", r"parid", r"apn", r"gpin", r"pid", r"gislink", r"parcel")
    if not owner or not pin:
        return None
    m = {"owner": owner,
         "address": _pick(text, r"phys(ical)?_?(street_?)?addr(ess)?", r"(phys|site|location|loc|prop|property)_?addr(ess)?1?", r"site_?address", r"situs(_?addr(ess)?)?", r"address", r"full_?addr(ess)?", r"location"),
         "city": _pick(text, r"(phys|site|prop|situs)_?city", r"city"),
         "acres": _pick(fields, r"calc_?acre?s?", r"gis_?acres", r"deed_?acres", r"acres?", r"acreage", r"tot_?acres", r"legal_?acres"),
         "total_value": _pick(fields, r"tot(al)?_?(appr(aised)?|mkt|market|assessed)?_?val(ue)?", r"app_?value", r"appr_?val(ue)?", r"fair_?mkt_?val(ue)?", r"mkt_?val(ue)?", r"appraised_?val(ue)?", r"total_?value", r"totval", r"total_?fmv(_?cur(rent)?)?"),
         "land_value": _pick(fields, r"land_?(appr|mkt|market)?_?val(ue)?", r"landval", r"land_?fmv(_?cur(rent)?)?"),
         "sale_price": _pick(fields, r"sale_?price", r"saleprice", r"sale_?amt", r"sale1_?consd?", r"sales?_?amount", r"price"),
         "sale_date": _pick(fields, r"sale_?date", r"saledate", r"saledt", r"sale1_?date", r"deed_?date"),
         "use": _pick(fields, r"land_?use", r"use_?code", r"lu_?code", r"class(_?code)?", r"prop_?class")}
    return {"pin": [pin], "map": {k: v for k, v in m.items() if v}}


def _check(kind: str, lyr: dict, env: list, rings: list) -> dict | None:
    """The layer must have features inside the county; zoning and sales must not be stale."""
    url = lyr["_url"]
    try:
        meta = get_json(url + "?f=json", ttl=7 * 86400, timeout=20)
    except FetchError:
        return None
    edit = ((meta.get("editingInfo") or {}).get("dataLastEditDate") or (meta.get("editingInfo") or {}).get("lastEditDate") or 0) / 1000
    if kind in ("zoning", "sales") and edit and edit < time.time() - (2 if kind == "sales" else STALE_YEARS) * 365 * 86400:
        return None
    try:
        p = {"f": "json", "where": "1=1", "returnCountOnly": "true", "geometry": json.dumps({"rings": rings, "spatialReference": {"wkid": 4326}}),
             "geometryType": "esriGeometryPolygon", "inSR": 4326, "spatialRel": "esriSpatialRelIntersects"}
        n = get_json(url + "/query?" + qs(p), ttl=86400, timeout=25).get("count", 0)
        total = get_json(url + "/query?" + qs({"f": "json", "where": "1=1", "returnCountOnly": "true"}), ttl=86400, timeout=25).get("count", 0)
    except FetchError:
        return None
    if not n or (total and n / total < 0.5):  # mostly another county's layer that only touches this one
        return None
    if kind == "parcels" and n < 2000:  # a subdivision's or a town's lots, not the county's parcels
        return None
    if kind == "parcels":  # most rows must carry a parcel number and a real owner name
        m = lyr["_meta"]
        try:
            f = arc_query(url, env=env, where=f"{m['pin'][0]} IS NOT NULL", fields=",".join([m["pin"][0], m["map"]["owner"]]), count=40)
        except FetchError:
            return None
        ok = [x["attributes"] for x in f if str(x["attributes"].get(m["pin"][0]) or "").strip()
              and re.search(r"[A-Za-z]{2}", str(x["attributes"].get(m["map"]["owner"]) or ""))
              and not re.search(r"update in progress|unknown|n/?a$", str(x["attributes"].get(m["map"]["owner"])), re.I)]
        if len(ok) < max(10, len(f) * 0.6):  # a few placeholder rows are fine; a layer of them is not
            return None
    if kind == "sales":  # the engine filters by date on the server; the layer must accept that
        m = lyr["_meta"]
        since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 3 * 365 * 86400))
        try:
            recent = get_json(url + "/query?" + qs({"f": "json", "returnCountOnly": "true",
                                                    "where": f"{m['date']} >= DATE '{since}' AND {m['price']} >= 20000"}), ttl=86400, timeout=30).get("count", 0)
        except FetchError:
            return None
        if recent < 25:  # a town's clip, a frozen snapshot or a layer without prices: not a sales source
            return None
    if kind == "zoning":  # the code field must hold short codes, not long text or blanks
        try:
            f = arc_query(url, env=env, fields=lyr["_meta"]["field"], count=25)
        except FetchError:
            return None
        vals = [str(x["attributes"].get(lyr["_meta"]["field"]) or "").strip() for x in f]
        vals = [v for v in vals if v and v.lower() not in ("none", "null")]
        if len(vals) < max(3, len(f) // 2) or sum(len(v) for v in vals) / len(vals) > 18:
            return None
        if sum(bool(re.search(r"[A-Za-z]", v)) for v in vals) < len(vals) / 2:  # district numbers, not zoning codes
            return None
        if lyr["_meta"].get("_from_parcels"):  # a zoning column on county parcels: one code on most rows is a fill value, not zoning
            fld = lyr["_meta"]["field"]
            try:
                st = get_json(url + "/query?" + qs({"f": "json", "where": "1=1", "groupByFieldsForStatistics": fld, "outStatistics": json.dumps(
                    [{"statisticType": "count", "onStatisticField": fld, "outStatisticFieldName": "n"}])}), ttl=86400, timeout=30).get("features", [])
            except FetchError:
                st = []
            ns = sorted((x["attributes"].get("n") or 0 for x in st), reverse=True)
            if ns and sum(ns) and ns[0] / sum(ns) > 0.5:
                return None
    return {"count": n, "as_of": time.strftime("%Y-%m", time.gmtime(edit)) if edit else None, "title": meta.get("name")}


def _nice(name: str) -> str:
    """'SC_GaffneyCity_01 Zoning Districts' -> 'Gaffney City Zoning Districts'."""
    name = re.sub(r"(?i)\b(sde|dbo|gisadmin)[._ ]|(?<![A-Za-z])zd(?![A-Za-z])", " ", name)  # database schema prefixes: SDE.zd Zoning District
    name = re.sub(r"(?<=[A-Za-z])(\d{3,8}[A-Z]?)\b", "", name)  # date stamps glued on: City Zoning623, Zoning82426
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name.replace("_", " "))
    name = re.sub(r"\b(Mc|Mac|La) (?=[A-Z])", r"\1", name)  # McMinnville, not Mc Minnville
    name = re.sub(r"\b\d{6,8}[A-Z]?\b", "", name)
    words = [w for w in name.split() if not re.fullmatch(r"\d+|NC|SC|TN|GA|VA|FS|WFL\d*|View|Layer|Public|Publish", w)]
    return re.sub(r"\s+", " ", " ".join(words)).strip() or name


def _label(name: str, county: str) -> str:
    n = _nice(name)
    return f"{n} ({county} County area)" if re.fullmatch(r"(existing |municipal |current |official |city |town )?zoning( districts?)?", n, re.I) else n


def discover(st: str, county: str, *, budget: float = 150, log=lambda *_: None) -> dict:
    """Build a draft registry for a county. Returns {} when the county or state is unknown."""
    t0 = time.time()
    info = _county_info(st, county)
    if not info:
        return {}
    log(f"Looking for {county} County's open GIS layers…")
    services: dict[str, str] = _agol_services(st, county, info)
    with ThreadPoolExecutor(8) as ex:
        for roots in ex.map(_crawl_root, _host_guesses(st, county)):
            services.update({r: "" for r in roots if r not in services})
    found: dict[str, list] = {}
    with ThreadPoolExecutor(10) as ex:
        # big counties return hundreds of services: read the likely ones first (zoning, parcels, utilities, limits)
        want = re.compile(r"zon|parcel|tax|cadast|propert|sale|sewer|water|hydrant|manhole|limit|municipal|boundar|juris|land.?records|planning|public|opendata|open.?data", re.I)
        ranked = sorted(services, key=lambda u: (not want.search(u + " " + (services[u] or "")), list(services).index(u)))
        futs = [ex.submit(_layers, s) for s in ranked[:200]]
        layers = []
        for f in as_completed(futs, timeout=max(10, budget - (time.time() - t0))):
            try:
                layers += f.result()
            except Exception:
                pass
    cands = []
    for lyr in layers:
        c = _classify(lyr)
        if c:
            lyr["_meta"] = c[1]
            cands.append((c[0], lyr))
        pm = _parcel_meta(lyr)
        if pm:
            cands.append(("parcels", {**lyr, "_meta": pm}))
            svc = re.sub(r"/(Feature|Map)Server$", "", lyr.get("_svc", "")).rsplit("/", 1)[-1]
            zf = _pick([f["name"] for f in lyr.get("fields") or []], r"zoning", r"zone", r"zoning_?code", r"zone_?code")
            if (not c or c[0] != "zoning") and zf and re.search(r"zoning", svc, re.I):  # a town's zoning published as parcels with a zoning column
                name = re.sub(r"^(\d{2,4}_?)+|update_?|_?(tn|nc|sc)_?(?=zoning)", "", svc, flags=re.I)
                cands.append(("zoning", {**lyr, "name": name, "_meta": {"field": zf, "parcel_based": True, "_from_parcels": True}}))
    with ThreadPoolExecutor(10) as ex:
        futs = {ex.submit(_check, k, lyr, info["env"], info["rings"]): (k, lyr) for k, lyr in cands}
        try:
            for f in as_completed(futs, timeout=max(10, budget - (time.time() - t0))):
                ok = f.result()
                if ok:
                    k, lyr = futs[f]
                    found.setdefault(k, []).append((lyr, ok))
        except Exception:
            pass
    host = lambda u: re.sub(r"^https?://([^/]+).*", r"\1", u)
    cav = "Found automatically from {src}; confirm the district with the jurisdiction before relying on it."
    reg: dict = {"county": county.replace(" County", ""), "state": st.upper(), "fips": info["geoid"],
                 "auto": {"generated": time.strftime("%Y-%m-%d"), "services_checked": len(services), "layers_checked": len(layers)},
                 "zoning_note": "No zoning layer was found automatically; Claude looks it up in research." if not found.get("zoning") else None,
                 "zoning": [], "overlays": [], "sewer_lines": [], "water_lines": [], "manholes": [], "hydrants": []}
    # Smaller layers first: a town's zoning governs inside the town, the county's elsewhere.
    org = lambda u: u.split("/rest/services")[0]
    newest: dict[str, tuple] = {}  # one zoning layer per publisher: the most recently edited
    for lyr, ok in found.get("zoning", []):
        if SKIP_NAME.search(services.get(lyr["_svc"]) or ""):  # e.g. a water utility's pressure "Zones"
            continue
        # one layer per publisher and town: the newest edition (a county may publish every town's zoning in one service)
        k = org(lyr["_url"]) + "|" + re.sub(r"[^a-z]|zoning|districts?|official|current|existing|map|fs|wfl", "", (lyr.get("name") or "").lower())
        if any(v[0]["_url"] == lyr["_url"] or (v[0].get("name"), v[1]["count"]) == (lyr.get("name"), ok["count"]) for v in newest.values()):
            continue
        if k not in newest or (ok["as_of"] or "") > (newest[k][1]["as_of"] or ""):
            newest[k] = (lyr, ok)
    for lyr, ok in sorted(newest.values(), key=lambda x: x[1]["count"])[:10]:
        title = services.get(lyr["_svc"]) or ""
        own = _nice(lyr.get("name", ""))
        place = re.sub(r"(?i)zoning|districts?|official|current|existing|map|\s+", "", own)
        nm = own if len(place) > 2 else (title if re.search(r"zon", title, re.I) else (title + " " + lyr.get("name", "")).strip() or ok["title"])
        reg["zoning"].append({"name": _label(nm, reg["county"]), "url": lyr["_url"], "field": lyr["_meta"]["field"], "as_of": ok["as_of"],
                              "where": f"{lyr['_meta']['field']} IS NOT NULL AND {lyr['_meta']['field']} NOT IN ('', ' ', 'None', 'CITY', 'City')",
                              **({"parcel_based": True} if lyr["_meta"].get("parcel_based") else {}),
                              "caveat": cav.format(src=host(lyr["_url"])), "auto": True})
    if found.get("sales"):
        lyr, ok = max(found["sales"], key=lambda x: (x[1]["as_of"] or "", x[1]["count"]))
        m = {k: v for k, v in lyr["_meta"].items() if v}
        reg["sales"] = {"url": lyr["_url"], **m, "months": 36, "min_price": 20000, "note": f"Found automatically ({host(lyr['_url'])}, edited {ok['as_of'] or 'date unknown'})."}
    for k in ("sewer_lines", "water_lines", "manholes", "hydrants"):
        seen = set()
        for lyr, _ok in sorted(found.get(k, []), key=lambda x: -x[1]["count"]):
            if (lyr.get("name"), _ok["count"]) in seen or len(seen) >= 3:  # the same layer published twice
                continue
            seen.add((lyr.get("name"), _ok["count"]))
            e = {"name": f"{lyr.get('name')} ({services.get(lyr['_svc']) or host(lyr['_url'])})".replace("_", " "), "url": lyr["_url"], "auto": True}
            if lyr["_meta"].get("size_field"):
                e["size_field"] = lyr["_meta"]["size_field"]
            reg[k].append(e)
    if found.get("parcels"):  # the county's own tax parcels: owners, values and outlines where the state has none
        top = max(ok["count"] for _, ok in found["parcels"])  # among layers covering (nearly) the whole county, the one with the most fields mapped
        lyr, ok = max(found["parcels"], key=lambda x: (x[1]["count"] >= 0.9 * top, len(x[0]["_meta"]["map"]), x[1]["count"], x[1]["as_of"] or ""))
        old = ok["as_of"] and ok["as_of"] < time.strftime("%Y-%m", time.gmtime(time.time() - 365 * 86400))
        reg["parcels"] = {"url": lyr["_url"], "source": f"{reg['county']} County parcels (found automatically, {host(lyr['_url'])}"
                                                        + (f"; last updated {ok['as_of']}, so owners and sales may be out of date)" if old else ")"),
                          **lyr["_meta"], "as_of": ok["as_of"], "auto": True}
    if found.get("municipal"):
        lyr, _ = max(found["municipal"], key=lambda x: x[1]["count"])
        reg["municipal"] = {"url": lyr["_url"], "field": lyr["_meta"]["field"]}
    if reg["zoning_note"] is None:
        del reg["zoning_note"]
    log(f"Found {1 if reg.get('parcels') else 0} parcel, {len(reg['zoning'])} zoning, {1 if reg.get('sales') else 0} sales and "
        f"{sum(len(reg[k]) for k in ('sewer_lines', 'water_lines', 'manholes', 'hydrants'))} utility layers in {time.time() - t0:.0f}s.")
    return reg


def onboard(st: str, county: str, reg_dir: str, *, budget: float = 150, log=print) -> tuple[dict, str]:
    """Discover and save to registry/auto/ (never overwrites a hand-made registry)."""
    reg = discover(st, county, budget=budget, log=log)
    name = f"{st.lower()}-{county.lower().replace(' county', '').replace(' ', '-')}.json"
    path = os.path.join(reg_dir, "auto", name)
    if reg:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(reg, f, indent=1)
    return reg, path
