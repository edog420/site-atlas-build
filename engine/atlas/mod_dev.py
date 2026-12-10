"""What is being built and asked for around the site: building permits, rezoning cases and hearings, and apartment
vacancy and absorption over time.

Permits and rezonings read the local government layers in registry/_dev_layers.json (each covers the area in its bbox),
and always add the Census Building Permits Survey for the town or county, which covers every place in the country.
Apartment trends use the Census ACS (1-year where published, else 5-year) for the county and metro, and the Census
permits for new apartment supply. Every number names its source; nothing is estimated where data is missing.

Each section returns its data plus a "view" in the shape the report's generic renderer draws:
{headline, lede, metrics[{label, value, tone}], charts[{type, label, unit, items, ref, refLabel, note}], tables[...], points[...]}.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone

from .core import FetchError, fetch, get_json, hav_mi, key, qs
from .maps import BASES, frame
from .maps import H as MH, W as MW
from .mod_site import R, S, add_parcel

HERE = os.path.dirname(os.path.abspath(__file__))
DEV = os.path.join(HERE, "..", "..", "registry", "_dev_layers.json")
TODAY = date.today()
AGOL = "https://www.arcgis.com/sharing/rest/search"


def _layers(kind: str, lon: float, lat: float) -> list[dict]:
    try:
        reg = json.load(open(DEV))["layers"]
    except (OSError, ValueError):
        return []
    m = 0.02
    return [L for L in reg if L["kind"] == kind and L.get("bbox") and L["bbox"][0] - m <= lon <= L["bbox"][2] + m and L["bbox"][1] - m <= lat <= L["bbox"][3] + m]


def resolve_layer(L: dict) -> str:
    """A layer republished each month under a new name (Chattanooga's Planning Commission agenda) is found by search."""
    s = L.get("search")
    if not s:
        return L["url"]
    try:
        res = get_json(AGOL + "?" + qs({"q": s["q"] + ' AND type:"Feature Service"', "sortField": "modified", "sortOrder": "desc", "num": 5, "f": "json"}), ttl=86400, timeout=30)
        for r in res.get("results", []):
            u = (r.get("url") or "").rstrip("/")
            if not u:
                continue
            svc = get_json(u + "?f=json", ttl=86400, timeout=30)
            for ly in svc.get("layers", []):
                if re.search(s["layer"], ly["name"], re.I):
                    return f"{u}/{ly['id']}"
    except FetchError:
        pass
    return L["url"]


def _fields(url: str) -> dict:
    try:
        return {f["name"]: f["type"] for f in get_json(url + "?f=json", ttl=7 * 86400, timeout=30).get("fields", [])}
    except FetchError:
        return {}


MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _date(v) -> date | None:
    """Epoch ms, ISO, m/d/yyyy, or 'Board of Adjustment May 7, 2026'."""
    if v in (None, "", 0):
        return None
    if isinstance(v, (int, float)):
        try:
            d = datetime.fromtimestamp(v / 1000, tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
        return d if 1950 < d.year < 2100 else None
    s = str(v).strip()
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", s)
        if m:
            mo, d, y = map(int, m.groups())
            y += 2000 if y < 100 else 0
        else:
            m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", s)
            if not m or m.group(1).lower() not in MONTHS:
                return None
            mo, d, y = MONTHS[m.group(1).lower()], int(m.group(2)), int(m.group(3))
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def _num(v):
    if v in (None, ""):
        return None
    try:
        x = float(str(v).replace(",", "").replace("$", "").strip())
    except ValueError:
        return None
    return x


def _txt(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def _query_all(url: str, *, where: str, lon: float, lat: float, miles: float, fields: str = "*", geometry: bool = True,
               cap: int = 6000, ttl: int = 86400) -> list[dict]:
    """Paged query around a point (servers cap each page at 1,000 or 2,000)."""
    out, off = [], 0
    while len(out) < cap:
        p = {"f": "json", "where": where, "outFields": fields, "returnGeometry": str(geometry).lower(), "outSR": 4326, "inSR": 4326,
             "geometry": json.dumps({"x": lon, "y": lat}), "geometryType": "esriGeometryPoint", "spatialRel": "esriSpatialRelIntersects",
             "distance": miles, "units": "esriSRUnit_StatuteMile", "resultOffset": off, "resultRecordCount": 1000, "geometryPrecision": 6,
             "returnCentroid": "false"}
        j = get_json(url + "/query", data=qs(p).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"}, ttl=ttl, timeout=90)
        if isinstance(j, dict) and j.get("error"):
            raise FetchError(f"{url.split('/')[2]}: {j['error'].get('message')}")
        fs = j.get("features", [])
        out += fs
        if not fs or not (j.get("exceededTransferLimit") or len(fs) >= 1000):
            break
        off += len(fs)
    return out


def _xy(g: dict | None):
    if not g:
        return None
    if "x" in g:
        return g["x"], g["y"]
    rings = g.get("rings") or []
    pts = [p for r in rings[:1] for p in r]
    if not pts:
        return None
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


_DATE_SYNTAX: dict[str, str | None] = {}


def _addr(v) -> str:
    a = re.sub(r"\*+|\s+(bldg|building|unit|ste|suite|#)\s*[\w-]*$", "", _txt(v).split(",")[0], flags=re.I).strip()
    return re.sub(r"(\d)(St|Nd|Rd|Th)\b", lambda m: m.group(1) + m.group(2).lower(), a.title())


def _pname(name: str) -> str:
    """Permit project names carry system codes ('445081-RV-000000-003 (RTAP 3)', 'MMF 1200 Metropolitan - Level 25 Units')."""
    n = re.sub(r"^\s*([a-z]{1,3}-?)?\d{4,}[\w-]*\s*", "", name or "", flags=re.I)
    n = re.sub(r"^(mmf|msf|mcom|mres|com|res)\b[:\s-]*", "", n, flags=re.I)
    n = re.split(r"\s+-\s+|\s*-\s*(?=(?:level|bldg|building|phase|shell|unit|lot|floor))", n, flags=re.I)[0]
    n = re.sub(r"\(\s*\)|\*+|waiver", "", n, flags=re.I).strip(" -,.")
    n = " / ".join(x for x in re.split(r"\s*/\s*", n) if x and not re.search(r"new res|plan rev|pln rev|^res$|^com$|review", x, re.I))
    n = re.sub(r"^\((.*)\)$", r"\1", n).strip()
    if len(n) < 4 or re.match(r"(bldg|building|phase|unit|units|lot|shell|core|new|sfd|townhome|level|floor)s?\b", n, re.I):
        return ""
    n = n.title() if sum(ch.isupper() for ch in n) > 0.6 * sum(ch.isalpha() for ch in n) or n.islower() else n
    return re.sub(r"\b(Llc|Inc|Lp|Llp)\b", lambda m: m.group(0).upper(), n)


def _date_sql(url: str, field: str, ftype: str | None, since: date) -> str | None:
    """Servers differ: hosted layers take DATE '...', older ArcGIS Server takes timestamp or a bare string. Try each once."""
    if ftype != "esriFieldTypeDate":
        return None
    if url not in _DATE_SYNTAX:
        _DATE_SYNTAX[url] = None
        for form in ("{f} >= DATE '{d}'", "{f} >= timestamp '{d} 00:00:00'", "{f} >= '{d}'"):
            w = form.format(f=field, d=since.isoformat())
            try:
                j = get_json(url + "/query?" + qs({"where": w, "returnCountOnly": "true", "f": "json"}), ttl=86400, timeout=40)
            except FetchError:
                continue
            if isinstance(j, dict) and "count" in j:
                _DATE_SYNTAX[url] = form
                break
    form = _DATE_SYNTAX[url]
    return form.format(f=field, d=since.isoformat()) if form else None


def _count(url: str, where: str) -> int | None:
    try:
        j = get_json(url + "/query?" + qs({"where": where, "returnCountOnly": "true", "f": "json"}), ttl=86400, timeout=60)
        return j.get("count") if isinstance(j, dict) else None
    except FetchError:
        return None


def _lagging(url: str, field: str, ftype: str | None) -> str | None:
    """A layer that stopped getting most records (Mecklenburg's map since 2025) undercounts recent months.
    Compare all permits countywide in the last six months with the same six months a year earlier."""
    a = _date_sql(url, field, ftype, TODAY - timedelta(days=182))
    b = _date_sql(url, field, ftype, TODAY - timedelta(days=547))
    c = _date_sql(url, field, ftype, TODAY - timedelta(days=365))
    if not (a and b and c):
        return None
    now = _count(url, a)
    then_ = (_count(url, b) or 0) - (_count(url, c) or 0)
    if now is not None and then_ >= 200 and now < then_ * 0.5:
        why = f"{now:,} permits of every kind in the last six months against {then_:,} in the same months a year earlier"
        try:
            j = get_json(url + "/query?" + qs({"where": "1=1", "outStatistics": json.dumps([{"statisticType": "max", "onStatisticField": field, "outStatisticFieldName": "m"}]), "f": "json"}), ttl=86400, timeout=60)
            last = _date(j["features"][0]["attributes"]["m"])
            if last and (TODAY - last).days > 45:
                why = f"its records run through {last.strftime('%B %Y')}; " + why
        except (FetchError, KeyError, IndexError, TypeError):
            pass
        return why
    return None


# ---------------------------------------------------------------- Census Building Permits Survey, by place
REGIONS = {"so": "South%20Region", "mw": "Midwest%20Region", "ne": "Northeast%20Region", "we": "West%20Region"}
ST_REGION = {s: "so" for s in "01 05 10 11 12 13 21 22 24 28 37 40 45 47 48 51 54".split()}
ST_REGION.update({s: "mw" for s in "17 18 19 20 26 27 29 31 38 39 46 55".split()})
ST_REGION.update({s: "ne" for s in "09 23 25 33 34 36 42 44 50".split()})
ST_REGION.update({s: "we" for s in "02 04 06 08 15 16 30 32 35 41 49 53 56".split()})


def bps_places(st_fips: str, yr: int) -> list[list[str]] | None:
    reg = ST_REGION.get(st_fips)
    if not reg:
        return None
    try:
        t = fetch(f"https://www2.census.gov/econ/bps/Place/{REGIONS[reg]}/{reg}{yr}a.txt", ttl=30 * 86400, timeout=90, retries=0)
    except Exception:
        return None
    rows = [[c.strip() for c in line.split(",")] for line in t.splitlines()[3:]]
    return [r for r in rows if len(r) > 28 and r[1] == st_fips]


def _units(r):
    n = lambda i: int(float(r[i] or 0))
    return {"single_family": n(18), "two_four": n(21) + n(24), "five_plus": n(27), "value": n(19) + n(22) + n(25) + n(28)}


def bps_series(st_fips: str, *, place: str | None = None, county: str | None = None, cbsa: str | None = None, years: int = 10,
               whole_county: bool = False) -> tuple[list, str | None]:
    """Yearly permits for one place (FIPS place), a county's unincorporated area, a whole county (every office in it), or a
    whole metro (sum of its places)."""
    out, name = [], None
    y0 = TODAY.year - 1
    for yr in range(y0 - years + 1, y0 + 1):
        rows = bps_places(st_fips, yr)
        if rows is None:
            continue
        if cbsa:
            sel = [r for r in rows if r[9] == cbsa]
        elif place:
            sel = [r for r in rows if r[5].strip() == place]
        elif whole_county:
            sel = [r for r in rows if r[3] == county]
        else:
            # the county's unincorporated area (99990), or a county office that permits for every town in it (00000, Mecklenburg)
            sel = [r for r in rows if r[3] == county and r[5].strip() in ("99990", "00000")]
        if not sel:
            continue
        name = name or (None if whole_county else _office(sel[0][16]))
        tot = {"year": yr, "single_family": 0, "two_four": 0, "five_plus": 0, "value": 0}
        for r in sel:
            for k, v in _units(r).items():
                tot[k] += v
        out.append(tot)
    return out, name


def _office(n: str) -> str:
    """'Greenville County Unincorporated Area' -> 'unincorporated Greenville County'; 'Black Mountain town' -> 'Black Mountain'."""
    n = re.sub(r"\s+", " ", n or "").strip()
    m = re.match(r"(.+ County) Unincorporated Area$", n)
    if m:
        return "unincorporated " + m.group(1)
    return re.sub(r" (town|city|village|borough|township)$", "", n)


def _bps_source():
    return S("US Census Bureau, Building Permits Survey (annual, by permit office)", "https://www.census.gov/construction/bps/")


def _place_ids(ctx) -> tuple[str, str | None, str | None]:
    """(state FIPS, place FIPS or None, county FIPS 3-digit)."""
    fips = ctx["site"].get("county_fips") or ""
    st, co = fips[:2], fips[2:]
    pl = (ctx["site"].get("census") or {}).get("place") or {}
    g = pl.get("geoid") or ""
    return st, (g[2:] if len(g) == 7 else None), co


# ---------------------------------------------------------------- building permits
CATS = [
    ("sf", "Single-family homes", r"\b101\b|new sfd|one family detached|single[- ]family (detached|dwelling|home|residence)|new single family|\bsfd\b|residential, new (one|single)"),
    ("th", "Townhomes", r"\b102\b|townh|one family attached|single[- ]family attached"),
    ("mf", "Apartments and multifamily", r"\b10[345]\b|five or more|5 or more|multi[- ]?family|apartment|duplex|two[- ]family|3 & 4|three[- ]family|four[- ]family|\br-?2\b"),
    ("com", "Commercial and industrial", r"\b(2[01]\d|3[0-2][0-7])\b|commercial, new|com:? new|new (commercial|office|retail|industrial|warehouse|hotel|medical|restaurant|store|bank)|non-?residential"),
]
SKIP = r"\b(32[89]|43\d|645|649)\b|accessory|alteration|addition|repair|remodel|renovat|demoli|pool|deck|sign|fence|retaining|shed|garage|carport|solar|upfit|interior|re-?roof|mobile home|manufactured|\b112\b"


def _classify(kind: str, desc: str = "") -> str | None:
    """New-construction category from the permit's type fields; the free-text description only when the type says nothing.
    Census survey codes (101 single-family ... 105 five-plus, 2xx-3xx nonresidential) are trusted first."""
    k, d = kind.lower(), desc.lower()[:160]
    if re.search(r"addition|existing bldg|alteration|repair|remodel|renovat", k):
        return None
    m = re.search(r"(?:^|\s)([1-4]\d\d)\b", k)
    if m:
        c = int(m.group(1))
        return "sf" if c == 101 else "th" if c == 102 else "mf" if 103 <= c <= 105 else "com" if 200 <= c < 400 and c not in (328, 329) else None
    if re.search(SKIP, k) or (re.search(SKIP, d) and not re.search(r"\bnew\b", k)):
        return None
    for text in (k, d):
        hits = [key_ for key_, _, rx in CATS if re.search(rx, text)]
        if hits:
            return hits[0]
    if re.search(r"\bnew (building|bldg|construction)\b|new bldg", k) and re.search(r"comm|non", k):
        return "com"
    return None


def permits(ctx):
    c = ctx["site"]["center"]
    lon, lat = c["lon"], c["lat"]
    since = TODAY - timedelta(days=730)
    miles = 3.0
    rows, used, errs, lags = [], [], [], []
    for L in _layers("permits", lon, lat):
        url = resolve_layer(L)
        F = L["fields"]
        types = _fields(url)
        if not types:
            errs.append(L["label"])
            continue
        w = [f"({L['new_where']})"] if L.get("new_where") else []
        ds = _date_sql(url, F["date"], types.get(F["date"]), since)
        lag = _lagging(url, F["date"], types.get(F["date"]))
        if lag:
            lags.append((L["label"], lag))
        if ds:
            w.append(ds)
        try:
            feats = _query_all(url, where=" AND ".join(w) or "1=1", lon=lon, lat=lat, miles=miles,
                               fields=",".join(sorted({f for v in F.values() for f in (v if isinstance(v, list) else [v])})))
        except FetchError:
            errs.append(L["label"])
            continue
        used.append(L)
        for f in feats:
            a = f["attributes"]
            d = _date(a.get(F["date"]))
            xy = _xy(f.get("geometry"))
            if not d or d < since or d > TODAY + timedelta(days=1) or not xy:
                continue
            kinds = F["kind"] if isinstance(F["kind"], list) else [F["kind"]]
            cat = _classify(" ".join(_txt(a.get(k)) for k in kinds), _txt(a.get(F.get("desc"))))
            if not cat:
                continue
            rows.append({"cat": cat, "date": d.isoformat(), "id": _txt(a.get(F.get("id"))), "name": _pname(_txt(a.get(F.get("name")))),
                         "address": _addr(a.get(F.get("address"))), "type": _txt(a.get(kinds[0]))[:60],
                         "value": _num(a.get(F.get("value"))) or 0, "units": int(_num(a.get(F.get("units"))) or 0) if F.get("units") else None,
                         "lon": round(xy[0], 6), "lat": round(xy[1], 6), "miles": round(hav_mi(lat, lon, xy[1], xy[0]), 2), "source": L["label"]})
    # de-duplicate the same permit seen through two layers
    seen, uniq = set(), []
    for r in rows:
        k = (r["id"], r["address"], r["date"]) if r["id"] else (r["address"], r["date"], r["value"])
        if k not in seen:
            seen.add(k)
            uniq.append(r)
    rows = uniq
    # Census permits for the town (or the county's unincorporated area) and the county, always
    st, pl, co = _place_ids(ctx)
    town, town_name = bps_series(st, place=pl) if pl else ([], None)
    stale_note = None
    if town:
        # a town that stopped reporting (Gastonia after 2022) shows a trailing zero or ends early: use the county instead
        cty, _ = bps_series(st, county=co, whole_county=True)
        cty_name = ((ctx["site"].get("census") or {}).get("county") or {}).get("name") or (str(ctx["site"].get("county") or "the county").replace(" County", "") + " County")
        tot_ = lambda y: y["single_family"] + y["two_four"] + y["five_plus"]
        prior = [tot_(y) for y in town[-4:-1]]
        stopped = tot_(town[-1]) == 0 and prior and sum(prior) / len(prior) >= 10
        behind = cty and town[-1]["year"] < cty[-1]["year"]
        if cty and (stopped or behind):
            last_ok = next((y["year"] for y in reversed(town) if tot_(y)), town[-1]["year"])
            stale_note = (f"The Census has no recent permit count for {town_name} (last full year reported: {last_ok}), "
                          f"so the figures are for all of {cty_name}.")
            town, town_name = cty, cty_name
    if not town:
        town, town_name = bps_series(st, county=co)
    sources = [S(L["label"], L.get("page") or L["url"]) for L in used] + ([_bps_source()] if town else [])
    if not rows and not town:
        return R("skipped" if not errs else "error", note=("The local permit servers did not respond: " + ", ".join(errs)) if errs else
                 "No permit data covers this site: no local permit layer, and the Census has no permit office here.")
    data = {"radius_mi": miles, "months": 24, "local": bool(used), "local_sources": [L["label"] for L in used], "down": errs,
            "town": town, "town_name": town_name}
    names = {k: n for k, n, _ in CATS}
    view = {"metrics": [], "charts": [], "tables": [], "points": []}
    if rows:
        def agg(rs):
            return {"permits": len(rs), "units": sum((r["units"] or (1 if r["cat"] == "sf" or r["cat"] == "th" else 0)) for r in rs),
                    "value": round(sum(r["value"] for r in rs))}
        near1 = [r for r in rows if r["miles"] <= 1]
        last12 = [r for r in rows if r["date"] >= (TODAY - timedelta(days=365)).isoformat()]
        prev12 = [r for r in rows if r["date"] < (TODAY - timedelta(days=365)).isoformat()]
        data["counts"] = {k: agg([r for r in rows if r["cat"] == k]) for k in names}
        data["counts_1mi"] = {k: agg([r for r in near1 if r["cat"] == k]) for k in names}
        data["last12"], data["prev12"] = agg(last12), agg(prev12)
        # projects: permits at one address in one category are one project (a building often has 5-20 permits)
        proj = {}
        for r in rows:
            k = (r["cat"], re.sub(r"\s+(unit|ste|suite|bldg|#).*$", "", r["address"].lower()) or r["name"].lower())
            p = proj.setdefault(k, {"cat": r["cat"], "name": r["name"], "address": r["address"], "permits": 0, "units": 0, "value": 0, "first": r["date"],
                                    "last": r["date"], "miles": r["miles"], "lon": r["lon"], "lat": r["lat"]})
            p["permits"] += 1
            p["units"] += r["units"] or 0
            p["value"] += r["value"]
            p["first"], p["last"] = min(p["first"], r["date"]), max(p["last"], r["date"])
            if len(r["name"]) > len(p["name"]):
                p["name"] = r["name"]
            if r["units"] and r["cat"] == "mf":
                p["units"] = p["units"]
        big = sorted(proj.values(), key=lambda p: (-p["value"], p["miles"]))
        data["projects"] = [{**p, "value": round(p["value"])} for p in big[:15]]
        # quarters, by category
        qs_ = {}
        for r in rows:
            d = date.fromisoformat(r["date"])
            q = f"{d.year} Q{(d.month - 1) // 3 + 1}"
            qs_.setdefault(q, {"sf": 0, "th": 0, "mf": 0, "com": 0})[r["cat"]] += 1
        data["quarters"] = [{"q": q, **v} for q, v in sorted(qs_.items())]
        cn = data["counts"]
        res_units = cn["sf"]["units"] + cn["th"]["units"] + cn["mf"]["units"]
        chg = (data["last12"]["permits"] / data["prev12"]["permits"] - 1) * 100 if data["prev12"]["permits"] >= 10 and not lags else None
        data["lagging"] = [{"layer": a, "why": b} for a, b in lags]
        view["headline"] = (f"{data['last12']['permits']:,} new-construction permits within {miles:g} miles in the last year"
                            + (f", {'up' if chg >= 0 else 'down'} {abs(chg):.0f}% from the year before" if chg is not None else "")) if not lags else \
            f"{len(rows):,} new-construction permits within {miles:g} miles in two years"
        mf_big = [p for p in big if p["cat"] == "mf" and p["value"] >= 1_000_000][:3]
        view["lede"] = (f"Local permit records from {', '.join(data['local_sources'])}, new buildings only (no remodels, pools or signs). "
                        + (f"The largest apartment work nearby: {', '.join((p['name'] or p['address']).title() for p in mf_big)}." if mf_big else ""))
        view["metrics"] = [
            {"label": "Single-family homes, 2 years", "value": f"{cn['sf']['permits']:,}"},
            {"label": "Townhomes, 2 years", "value": f"{cn['th']['permits']:,}"},
            {"label": "Apartment permits, 2 years" + (f", {cn['mf']['units']:,} units" if cn['mf']['units'] > cn['mf']['permits'] else ""), "value": f"{cn['mf']['permits']:,}"},
            {"label": "Commercial buildings, 2 years", "value": f"{cn['com']['permits']:,}"},
        ]
        view["charts"].append({"type": "col", "label": "New-construction permits by quarter", "note": f"within {miles:g} miles", "stack": True,
                               "items": [{"x": q["q"].replace(" Q", " Q"), "v": q["sf"] + q["th"], "v2": q["mf"] + q["com"],
                                          "tip": f"{q['sf']} single-family, {q['th']} townhome, {q['mf']} multifamily, {q['com']} commercial"} for q in data["quarters"][-8:]],
                               "legend": ["Homes and townhomes", "Apartments and commercial"]})
        view["tables"].append({"title": "Largest new projects nearby", "columns": ["Project", "Type", "Permits", "Value", "Last permit", "Away"], "numeric": [2, 3, 5],
                               "rows": [[(p["name"] or p["address"]).title()[:60] + (f", {p['address']}" if p["name"] and p["address"] else ""), names[p["cat"]],
                                         p["permits"], f"${p['value']:,.0f}" if p["value"] else "–", p["last"], f"{p['miles']:.1f} mi"] for p in data["projects"][:10]]})
        # map
        ms = ctx["maps"]
        ms.new("permits", "Building permits", frame(lon, lat, miles * 2.1), "light")
        sty = {"sf": "permit-sf", "th": "permit-sf", "mf": "permit-mf", "com": "permit-com"}
        for r in sorted(rows, key=lambda r: r["date"])[-900:]:
            ms.add("permits", "point", [r["lon"], r["lat"]], style=sty[r["cat"]], label=None,
                   props={"Type": names[r["cat"]], "Permit": r["id"] or None, "Project": r["name"].title() or None, "Address": r["address"] or None,
                          "Issued": r["date"], "Value": f"${r['value']:,.0f}" if r["value"] else None, "Units": r["units"] or None})
        ms.raster("permits", "Labels", BASES["light_ref"])
        add_parcel(ms, "permits", ctx)
        ms.add("permits", "point", [lon, lat], style="site-pin", label="Site")
        ms.legend("permits", "Homes and townhomes", "permit-sf"); ms.legend("permits", "Apartments", "permit-mf"); ms.legend("permits", "Commercial", "permit-com")
        if res_units:
            view["points"].append(f"About {res_units:,} new homes and apartments were permitted within {miles:g} miles in two years.")
    # a city-only permit map near a site outside that city shows the neighbor's building, not the site's: lead with the Census
    # count for the site's own permit office and keep the city's records as context
    site_pl = ((ctx["site"].get("census") or {}).get("place") or {}).get("geoid")
    partial = [L for L in used if L.get("place_geoid") and L["place_geoid"] != site_pl]
    partial = bool(rows) and len(partial) == len(used)
    data["local_partial"] = partial
    if partial:
        where = ", ".join(L["juris"] for L in used)
        view["charts"] = []   # a quarterly chart of a neighbor's permits reads as the site's market
        view["points"].insert(0, f"The site is outside {where}, whose permit map is the only local one here. Its {len(rows):,} new-construction permits "
                                 f"within {miles:g} miles in two years are on the map and in the table as context; the figures above are the Census count "
                                 "for the site's own permit office.")
        for t_ in view["tables"]:
            t_["title"] = f"Largest new projects nearby, {where} only"
    if town:
        t = town[-1]
        tot = lambda y: y["single_family"] + y["two_four"] + y["five_plus"]
        avg5 = sum(tot(y) for y in town[-5:]) / len(town[-5:])
        if not rows or partial:
            view["headline"] = (f"{town_name[0].upper() + town_name[1:]} permitted {tot(t):,} new home{'' if tot(t) == 1 else 's'} in {t['year']}"
                                + (f", {t['five_plus']:,} of them in apartment buildings" if t["five_plus"] else ", all in smaller buildings" if tot(t) else ""))
            view["lede"] = (("Every local permit map for this area was down when the report ran, so" if errs and not partial else
                             "No local permit map covers this site's jurisdiction, so" if partial else "No local permit map covers this site, so")
                            + f" this is the Census count of new homes permitted in {town_name}. It counts housing units only, not commercial buildings.")
            view["metrics"] = [{"label": f"New homes permitted, {t['year']}", "value": f"{tot(t):,}"},
                               {"label": "Single-family", "value": f"{t['single_family']:,}"},
                               {"label": "In buildings of 5+ units", "value": f"{t['five_plus']:,}"},
                               {"label": "Yearly average, 5 years", "value": f"{avg5:,.0f}"}]
        view["charts"].append({"type": "col", "label": f"New homes permitted a year, {town_name}", "note": "Census", "stack": True,
                               "items": [{"x": str(y["year"]), "v": y["single_family"], "v2": y["two_four"] + y["five_plus"],
                                          "tip": f"{y['single_family']:,} single-family, {y['two_four'] + y['five_plus']:,} in multi-unit buildings"} for y in town],
                               "legend": ["Single-family", "Multi-unit"]})
    if stale_note:
        view["points"].insert(0, stale_note)
    for a, b in lags:
        view["points"].append(f"{a} is missing many recent records ({b}), so the last few quarters are undercounted. "
                              "The Census count for the permit office is complete.")
    if errs:
        view["points"].append("Not reached when this report ran: " + ", ".join(errs) + ".")
    data["view"] = view
    return R("partial" if errs else "done", data=data, sources=sources)


# ---------------------------------------------------------------- rezonings and hearings
UPZONE = r"\b(R-?[3-9]\d|RM|MF|M-?F|R-?[4-9]|R-?1[0-9]|UR|TOD|MX|MU|NC|CAC|RAC|CC|C-|B-|GB|HB|HC|GC|I-|LI|HI|IND|PUD|PD|CD|TND|RN-?3|R-?4|R-?5)"


def _domains(url: str) -> dict:
    """{field: {code: name}} for fields with coded-value domains (zoning districts stored as numbers, for one)."""
    try:
        j = get_json(url + "?f=json", ttl=7 * 86400, timeout=30)
    except Exception:
        return {}
    return {f["name"]: {str(c["code"]): c["name"] for c in (f.get("domain") or {}).get("codedValues") or []}
            for f in (j.get("fields") or []) if (f.get("domain") or {}).get("type") == "codedValue"}


def _status(L, a, F) -> str:
    st = _txt(a.get(F.get("status")))
    st = (L.get("status_map") or {}).get(st, st)
    dec = _txt(a.get(F.get("decision")))
    s = " ".join([st, dec]).lower()
    if re.search(r"withdr", s):
        return "Withdrawn"
    if re.search(r"den(y|ied|ial)", s) and not re.search(r"approv", dec.lower()):
        return "Denied"
    if re.search(r"approv|adopt|granted", s) and not re.search(r"pending|staff", st.lower()):
        return "Approved"
    if re.search(r"pend|review|open|active|hearing|continu|1st|2nd|first|second|deferr|submitted|in progress", s) or s.strip() == "1":
        return "Pending"
    return st.title() if st and not st.isdigit() else (L.get("status_default") or "")


def rezonings(ctx):
    c = ctx["site"]["center"]
    lon, lat = c["lon"], c["lat"]
    miles = 2.0
    since = TODAY - timedelta(days=3 * 365)
    cases, used, errs = [], [], []
    for L in _layers("cases", lon, lat):
        url = resolve_layer(L)
        F = L["fields"]
        types = _fields(url)
        if not types:
            errs.append(L["label"])
            continue
        w = "1=1"
        if L.get("since_field"):
            w = _date_sql(url, L["since_field"], types.get(L["since_field"]), since) or "1=1"
        if L.get("where"):   # e.g. only the rezonings in a layer that also maps subdivisions
            w = f"({L['where']})" if w == "1=1" else f"({w}) AND ({L['where']})"
        try:
            feats = _query_all(url, where=w, lon=lon, lat=lat, miles=miles, cap=3000)
        except FetchError:
            errs.append(L["label"])
            continue
        used.append(L)
        coded = _domains(url)
        for f in feats:
            a = {k: coded.get(k, {}).get(str(v), v) if v is not None else v for k, v in f["attributes"].items()}
            g = lambda r: a.get(F[r]) if F.get(r) else None
            cid = _txt(g("id"))
            filed, hearing, decided = _date(g("filed")), _date(g("hearing")) or _date(g("hearing_text")), _date(g("decided"))
            yr = None
            if F.get("year"):
                m = re.search(r"(19|20)\d\d", _txt(g("year")))
                yr = int(m.group(0)) if m else None
            if L.get("year_from_id") and cid:
                m = re.match(r"((?:19|20)\d\d)", cid)
                yr = int(m.group(1)) if m else None
            when = hearing or decided or filed or (date(yr, 7, 1) if yr else None)
            if not when or when < since:
                continue
            xy = _xy(f.get("geometry"))
            typ = _txt(g("type"))
            typ = (L.get("types") or {}).get(typ, typ)
            if typ and re.search(r"variance|special use|conditional use|appeal|text", typ, re.I) and not F.get("to"):
                kind = typ
            else:
                kind = typ or "Rezoning"
            link = _txt(g("link"))
            status = _status(L, a, F)
            if not status and hearing and hearing < TODAY:
                status = "Heard"
            cases.append({
                "id": cid, "name": _txt(g("name")) or _txt(g("applicant"))[:80], "from": _txt(g("from"))[:60], "to": _txt(g("to"))[:60],
                "acres": round(_num(g("acres")), 2) if _num(g("acres")) else None, "units": int(_num(g("units"))) if _num(g("units")) else None,
                "use": _txt(g("use"))[:120], "desc": _txt(g("desc"))[:200], "status": status, "type": kind,
                "filed": filed.isoformat() if filed else None, "hearing": hearing.isoformat() if hearing else None,
                "decided": decided.isoformat() if decided else None, "year": yr or when.year, "when": when.isoformat(),
                "staff": _txt(g("staff"))[:40], "juris": _txt(g("juris")) or L["juris"],
                "link": link if link.startswith("http") else (L.get("page") or None),
                "miles": round(hav_mi(lat, lon, xy[1], xy[0]), 2) if xy else None, "lon": xy[0] if xy else None, "lat": xy[1] if xy else None,
                "geom": f.get("geometry"), "source": L["label"]})
    # one case seen in two layers (Greenville's docket and its case view): keep the record with more detail
    best = {}
    for k in cases:
        key_ = (k["juris"], k["id"]) if k["id"] else (k["source"], k["lon"], k["lat"], k["when"])
        old = best.get(key_)
        if not old or sum(v not in (None, "") for v in k.values()) > sum(v not in (None, "") for v in old.values()):
            best[key_] = k
    cases = sorted(best.values(), key=lambda k: (k["miles"] if k["miles"] is not None else 99))
    if not used:
        if errs:
            return R("error", note="The local rezoning servers did not respond: " + ", ".join(errs))
        return R("skipped", note="No public rezoning case map covers this site yet. Check the planning board agenda for upcoming hearings.")
    site_rings = ctx["site"].get("rings") or []
    on_site = []
    if site_rings:
        from .core import point_in_rings
        on_site = [k for k in cases if k["lon"] is not None and point_in_rings(k["lon"], k["lat"], site_rings)]
    upcoming = sorted([k for k in cases if k["hearing"] and k["hearing"] >= TODAY.isoformat() and k["status"] not in ("Withdrawn", "Denied")], key=lambda k: k["hearing"])
    pending = [k for k in cases if k["status"] == "Pending"]
    decided_ = [k for k in cases if k["status"] in ("Approved", "Denied")]
    appr = [k for k in decided_ if k["status"] == "Approved"]
    # the requests that matter most to a buyer here: more homes or apartments nearby
    res_up = [k for k in appr + pending if re.search(r"(R-?M|MF|multi|apart|townh|RN-?[34]|UR|R-?[4-9]\b|R-?1[0-9]\b|Residential)", k["to"] + " " + k["use"], re.I)]
    data = {"residential_requests": len(res_up), "radius_mi": miles, "years": 3, "sources_used": [L["label"] for L in used], "down": errs, "count": len(cases), "pending": len(pending),
            "upcoming": [{k2: v for k2, v in k.items() if k2 != "geom"} for k in upcoming[:12]], "on_site": [k["id"] or k["name"] for k in on_site],
            "approved": len(appr), "denied": len(decided_) - len(appr),
            "approval_rate_pct": round(len(appr) * 100 / len(decided_)) if len(decided_) >= 5 and len(decided_) > len(appr) else None,
            "cases": [{k2: v for k2, v in k.items() if k2 != "geom"} for k in cases[:60]]}
    nh = len(upcoming)
    first = upcoming[0] if upcoming else None
    view = {"headline": (f"No zoning cases on file within {miles:g} miles in three years" if not cases else
                         f"{len(cases)} zoning case{'s' if len(cases) != 1 else ''} within {miles:g} miles in three years"
                         + (f", {nh} with a hearing coming up" if nh else f", {len(pending)} still pending" if pending else "")),
            "lede": (("This parcel itself has a case on file: " + ", ".join(data["on_site"]) + ". ") if on_site else "")
            + (f"Next hearing: {first['id'] or first['name']} on {date.fromisoformat(first['hearing']).strftime('%B %-d, %Y')}"
               + (f", {first['from']} to {first['to']}" if first["from"] and first["to"] else f", to {first['to']}" if first["to"] else "")
               + (f", {first['miles']:.1f} miles away." if first["miles"] is not None else ".") if first else
               f"From {', '.join(data['sources_used'])}. " + (f"{len(res_up)} of them would add homes or apartments." if res_up else
                                                              "None would add homes or apartments." if cases else "")),
            "metrics": [{"label": "Cases, 3 years", "value": f"{len(cases):,}"},
                        {"label": "Pending now", "value": f"{len(pending):,}", "tone": "watch" if pending else ""},
                        {"label": "Hearings coming up", "value": f"{nh:,}", "tone": "watch" if nh else ""},
                        {"label": "Approved, 3 years", "value": f"{len(appr):,}"}],
            "charts": [], "tables": [], "points": []}
    if upcoming:
        view["tables"].append({"title": "Upcoming hearings", "columns": ["Hearing", "Case", "Request", "Acres", "Away"], "numeric": [3, 4],
                               "rows": [[k["hearing"], {"text": (k["id"] or k["name"])[:40], "url": k["link"]} if k["link"] else (k["id"] or k["name"])[:40],
                                         (f"{k['from']} to {k['to']}" if k["from"] else k["to"] or k["type"]) + (f", {k['use']}" if k["use"] else "") + (f", {k['units']} units" if k["units"] else ""),
                                         k["acres"] or "–", f"{k['miles']:.1f} mi" if k["miles"] is not None else "–"] for k in upcoming[:10]]})
    rest = [k for k in cases if k not in upcoming][:15]
    if rest:
        view["tables"].append({"title": "Recent cases nearby", "columns": ["Date", "Case", "Request", "Status", "Away"], "numeric": [4],
                               "rows": [[k["when"][:7], {"text": (k["id"] or k["name"])[:40], "url": k["link"]} if k["link"] else (k["id"] or k["name"])[:40],
                                         (f"{k['from']} to {k['to']}" if k["from"] else k["to"] or k["type"] or k["desc"][:60]) + (f", {k['units']} units" if k["units"] else ""),
                                         k["status"] or "–", f"{k['miles']:.1f} mi" if k["miles"] is not None else "–"] for k in rest]})
    by_year = {}
    for k in cases:
        by_year.setdefault(k["year"], [0, 0])[0 if k["status"] != "Approved" else 1] += 1
    if len(by_year) >= 2:
        view["charts"].append({"type": "col", "label": "Zoning cases a year", "note": f"within {miles:g} miles", "stack": True,
                               "items": [{"x": str(y), "v": v[1], "v2": v[0], "tip": f"{v[1]} approved, {v[0]} pending, denied or withdrawn"} for y, v in sorted(by_year.items())],
                               "legend": ["Approved", "Other"]})
    if res_up:
        view["points"].append(f"{len(res_up)} nearby requests add homes or apartments ({', '.join(sorted({k['to'] for k in res_up if k['to']})[:6])}): "
                              "a sign the area is being entitled for more housing.")
    if errs:
        view["points"].append("Not reached when this report ran: " + ", ".join(errs) + ".")
    for L in used:
        if L.get("covers"):
            view["points"].append(f"{L['label']} covers {L['covers']} only. A site inside a town is decided by that town's own planning board; check its agenda too.")
    view["points"].append("Hearing dates come from the planning department's own case map; confirm the date on the agenda before attending.")
    # map
    ms = ctx["maps"]
    # Frame the site and every case, so the markers read at a glance instead of as specks on a wide map.
    reach = 0.6
    for k in cases:
        pts = [p for r in ((k["geom"] or {}).get("rings") or []) for p in r] or ([[k["lon"], k["lat"]]] if k["lon"] is not None else [])
        for x, y in pts:
            reach = max(reach, hav_mi(lat, lon, y, lon), hav_mi(lat, lon, lat, x) / (MW / MH))
    ms.new("rezonings", "Zoning cases", frame(lon, lat, min(reach * 1.2, miles * 2.1)), "light")
    for k in cases:
        open_ = k["status"] == "Pending" or (k["hearing"] or "") >= TODAY.isoformat()
        g = k["geom"] or {}
        props = {"Case": k["id"] or None, "Name": k["name"] or None, "Request": (f"{k['from']} to {k['to']}" if k["from"] else k["to"]) or None,
                 "Use": k["use"] or None, "Status": k["status"] or None, "Hearing": k["hearing"], "Decided": k["decided"], "Acres": k["acres"]}
        if g.get("rings"):
            ms.add("rezonings", "polygon", g["rings"], style="case-open" if open_ else "case-done", props=props)
        elif k["lon"] is not None:
            ms.add("rezonings", "point", [k["lon"], k["lat"]], style="case-open-pt" if open_ else "case-done-pt", props=props)
    ms.raster("rezonings", "Labels", BASES["light_ref"])
    add_parcel(ms, "rezonings", ctx)
    ms.add("rezonings", "point", [lon, lat], style="site-pin", label="Site")
    ms.legend("rezonings", "Pending or upcoming", "case-open"); ms.legend("rezonings", "Decided", "case-done")
    data["view"] = view
    return R("partial" if errs else "done", data=data, sources=[S(L["label"], L.get("page") or resolve_layer(L)) for L in used])


# ---------------------------------------------------------------- apartment vacancy and absorption over time
ACS_VARS = ["B25004_002E", "B25004_002M", "B25004_003E", "B25004_006E", "B25003_003E", "B25032_018E", "B25032_019E", "B25032_020E", "B25032_021E", "B25064_001E"]


def _acs(year: int, ds: str, geo: str, within: str | None = None) -> dict | None:
    k = key("CENSUS_API_KEY")
    p = {"get": "NAME," + ",".join(ACS_VARS), "for": geo}
    if within:
        p["in"] = within
    if k:
        p["key"] = k
    try:
        j = get_json(f"https://api.census.gov/data/{year}/acs/{ds}?" + qs(p), ttl=90 * 86400, timeout=40, retries=1)
    except Exception:
        return None
    if not isinstance(j, list) or len(j) < 2:
        return None
    row = dict(zip(j[0], j[1]))
    v = lambda n: _num(row.get(n))
    fr, rno, ro = v("B25004_002E"), v("B25004_003E") or 0, v("B25003_003E")
    if fr is None or not ro:
        return None
    big = sum(v(n) or 0 for n in ("B25032_018E", "B25032_019E", "B25032_020E", "B25032_021E"))
    moe = v("B25004_002M")
    stock = ro + rno + fr
    return {"year": year, "name": row.get("NAME"), "vacancy_pct": round(fr * 100 / stock, 1), "vacancy_moe_pct": round(abs(moe) * 100 / stock, 1) if moe and moe > 0 else None,
            "for_rent": int(fr), "seasonal": int(v("B25004_006E") or 0), "renters": int(ro), "renters_5plus": int(big), "rent": int(v("B25064_001E")) if (v("B25064_001E") or 0) > 0 else None}


def _series(geo: str, within: str | None, last: int) -> tuple[list, str]:
    """ACS 1-year for 2010 on (2020 was never released), else 5-year for areas under 65,000 people."""
    one = [r for r in (_acs(y, "acs1", geo, within) for y in range(2010, last + 1) if y != 2020) if r]
    if len(one) >= 6:
        return one, "1-year"
    five = [r for r in (_acs(y, "acs5", geo, within) for y in range(2012, last + 1)) if r]
    return five, "5-year"


def _cbsa(lon, lat) -> tuple[str, str] | None:
    for lyr in (3, 4):  # metropolitan, then micropolitan statistical areas
        try:
            j = get_json(f"https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/CBSA/MapServer/{lyr}/query?" + qs(
                {"geometry": f"{lon},{lat}", "geometryType": "esriGeometryPoint", "inSR": 4326, "spatialRel": "esriSpatialRelIntersects",
                 "outFields": "CBSA,NAME", "returnGeometry": "false", "f": "json"}), ttl=180 * 86400, timeout=30)
            f = j.get("features") or []
            if f:
                return f[0]["attributes"]["CBSA"], f[0]["attributes"]["NAME"]
        except Exception:
            continue
    return None


def _short(name: str) -> str:
    """'Chattanooga, TN-GA Metro Area' -> 'Chattanooga metro'; 'Hamilton County, Tennessee' -> 'Hamilton County'."""
    n = name or ""
    if re.search(r"Metro Area$", n):
        return n.split(",")[0].split("-")[0] + " metro"
    if re.search(r"Micro Area$", n):
        return n.split(",")[0].split("-")[0] + " area"
    return n.split(",")[0]


def apt_trends(ctx):
    c = ctx["site"]["center"]
    fips = ctx["site"].get("county_fips") or ""
    if len(fips) != 5:
        return R("skipped", note="No county FIPS for this site.")
    last = TODAY.year - 1 if TODAY.month >= 10 else TODAY.year - 2   # ACS 1-year for year Y comes out each September of Y+1
    county, cds = _series(f"county:{fips[2:]}", f"state:{fips[:2]}", last)
    cb = _cbsa(c["lon"], c["lat"])
    metro, mds = (_series(f"metropolitan statistical area/micropolitan statistical area:{cb[0]}", None, last) if cb else ([], ""))
    state, _ = _series(f"state:{fips[:2]}", None, last)
    if not county and not metro:
        return R("error", note="The Census API did not answer for this county or metro.")
    st, _, co = _place_ids(ctx)
    sup_metro, _ = bps_series(st, cbsa=cb[0], years=14) if cb else ([], None)
    sup_county = []
    for yr in range(TODAY.year - 14, TODAY.year):
        rows = bps_places(st, yr)
        sel = [r for r in rows or [] if r[3] == co]
        if sel:
            sup_county.append({"year": yr, "five_plus": sum(_units(r)["five_plus"] for r in sel)})
    # the metro's yearly survey is the steadier read; a county under 65,000 people only has 5-year data
    use_metro = bool(metro) and mds == "1-year" and (cds != "1-year" or True)
    main, ds = (metro, mds) if use_metro else (county, cds)
    area = _short(main[-1]["name"]) if main else ""
    the = ("the " if area.endswith((" metro", " area")) else "") + area
    sup = sup_metro if use_metro and sup_metro else sup_county
    spm = {s_["year"]: s_["five_plus"] for s_ in sup}
    for s_ in (county, metro, state):
        for a, b in zip(s_, s_[1:]):
            b["absorbed_5plus"] = b["renters_5plus"] - a["renters_5plus"] if b["year"] - a["year"] == 1 else None
    m_last = main[-1]
    # Demand over a five-year span, not year to year: single ACS years swing by thousands from sampling alone.
    base = max((r for r in main if r["year"] <= m_last["year"] - 5), key=lambda r: r["year"], default=main[0])
    span = m_last["year"] - base["year"]
    absorb = (m_last["renters_5plus"] - base["renters_5plus"]) / span if span >= 3 else None
    # units permitted in the years before each survey (permits lead occupancy by about a year)
    sup_years = [y for y in range(base["year"], m_last["year"]) if y in spm]
    supply = sum(spm[y] for y in sup_years) / len(sup_years) if len(sup_years) >= 3 else None
    ratio = supply / absorb if (supply is not None and absorb and absorb > 0) else None
    recent = [r["vacancy_pct"] for r in main[-3:]]
    v3 = sum(recent) / len(recent)
    pre = [r["vacancy_pct"] for r in main if 2015 <= r["year"] <= 2019]
    pre_v = sum(pre) / len(pre) if len(pre) >= 3 else None
    v, vm = m_last["vacancy_pct"], m_last.get("vacancy_moe_pct")
    noisy = bool(vm and vm >= 1.5)
    lead = round(v3, 1) if noisy else v
    tone = "good" if lead < 5 else "watch" if lead < 8 else "bad"
    # Vacation rentals: when "vacant, for rent" jumps while "seasonal" homes fall by a like number, the survey is mostly
    # recounting short-term rentals (and, after a storm, damaged units), not empty apartments.
    shift = None
    pre_rows = [r for r in main if 2015 <= r["year"] <= 2019 and r.get("seasonal") is not None]
    if pre_v and lead > pre_v + 2 and len(pre_rows) >= 3:
        fr0 = sum(r["for_rent"] for r in pre_rows) / len(pre_rows); se0 = sum(r["seasonal"] for r in pre_rows) / len(pre_rows)
        d_fr, d_se = m_last["for_rent"] - fr0, se0 - m_last.get("seasonal", se0)
        if d_fr > 0 and d_se >= 0.5 * d_fr:
            shift = {"for_rent_added": round(d_fr), "seasonal_lost": round(d_se)}
            tone = "watch"
    data = {"dataset": ds, "area": area, "area_name": m_last["name"], "cbsa": cb[0] if cb else None, "cbsa_name": cb[1] if cb else None,
            "county": county, "metro": metro, "state": state[-14:], "supply_metro": sup_metro, "supply_county": sup_county,
            "span": [base["year"], m_last["year"]], "absorbed_per_year": round(absorb) if absorb is not None else None,
            "permitted_per_year": round(supply) if supply is not None else None, "supply_to_absorption": round(ratio, 2) if ratio else None,
            "vacancy_latest": v, "vacancy_moe": vm, "vacancy_3yr": round(v3, 1), "prepandemic_vacancy": round(pre_v, 1) if pre_v else None, "tone": tone, "seasonal_shift": shift}
    head = (f"Rental vacancy in {the} averaged {v3:.1f}% over the last three surveys" if noisy else
            f"Rental vacancy in {the} was {v}% in {m_last['year']}")
    if pre_v:
        head += f", {'below' if lead < pre_v - 0.3 else 'above' if lead > pre_v + 0.3 else 'close to'} the 2015 to 2019 average of {pre_v:.1f}%"
    view = {"headline": head,
            "lede": (f"Census survey data for {the}{' (1-year estimates)' if ds == '1-year' else ' (5-year estimates, the only ones for an area this size)'}. "
                     "Demand is the growth in renter households living in buildings of five or more units; supply is units in 5+ unit buildings permitted. "
                     "Permits lead move-ins by one to two years."),
            "metrics": [{"label": f"Rental vacancy, {m_last['year']}" + (f", ±{vm}" if vm else ""), "value": f"{v}%", "tone": tone},
                        {"label": f"Apartment households added a year, {base['year']} to {m_last['year']}", "value": f"{absorb:+,.0f}" if absorb is not None else "–"},
                        {"label": "Apartment units permitted a year, same years", "value": f"{supply:,.0f}" if supply is not None else "–"},
                        {"label": f"Median gross rent, {m_last['year']}", "value": f"${m_last['rent']:,}" if m_last.get("rent") else "–"}],
            "charts": [], "tables": [], "points": []}
    if shift:
        view["headline"] = f"Rental vacancy in {the} reads {lead}%, but most of the rise since 2019 tracks vacation homes now counted as for rent"
        view["points"].append(f"Read the vacancy rate with care: compared with 2015 to 2019, the survey's vacant for-rent units rose by about {shift['for_rent_added']:,} "
                              f"while seasonal and vacation homes fell by about {shift['seasonal_lost']:,}. That pattern usually means short-term rentals "
                              "(and storm-damaged units) being counted as for rent, so empty long-term apartments are far fewer than the rate suggests. "
                              "Check current leasing at nearby communities before relying on it.")
    stv = {r["year"]: r["vacancy_pct"] for r in state}
    view["charts"].append({"type": "line", "label": "Rental vacancy", "unit": "%", "note": f"{area}, state dashed",
                           "items": [{"x": str(r["year"]), "v": r["vacancy_pct"]} for r in main],
                           "ref": [{"x": str(r["year"]), "v": stv.get(r["year"])} for r in main if stv.get(r["year"]) is not None]})
    abm = {r["year"]: r.get("absorbed_5plus") for r in main}
    yrs = sorted(y for y in set(abm) | set(spm) if y >= TODAY.year - 11)
    view["charts"].append({"type": "pair", "label": "Apartment demand and new supply", "unit": "units",
                           "note": "households added in 5+ unit buildings, and units permitted",
                           "items": [{"x": str(y), "v": abm.get(y), "v2": spm.get(y), "tip": f"{y}: " + (f"{abm[y]:+,} households" if abm.get(y) is not None else "no survey")
                                      + ", " + (f"{spm[y]:,} units permitted" if spm.get(y) is not None else "no permit data")} for y in yrs],
                           "legend": ["Households added", "Units permitted"]})
    if ratio is not None:
        view["points"].append(f"From {base['year']} to {m_last['year']} {the} permitted about {supply:,.0f} apartment units a year and added about {absorb:,.0f} renter households in apartment buildings a year: "
                              + (("supply has run ahead of measured demand, yet vacancy has stayed low, so the new buildings are filling." if tone == "good" else
                                  "supply has run well ahead of demand, so expect concessions while new buildings lease up.") if ratio > 1.3 else
                                 "supply and demand have been roughly in balance." if ratio >= 0.8 else
                                 "demand has outrun new building, which supports rents and lease-up."))
    elif absorb is not None and absorb <= 0:
        view["points"].append(f"Renter households in apartment buildings did not grow from {base['year']} to {m_last['year']}; new apartments here would need to pull renters from older stock.")
    if noisy:
        view["points"].append(f"The ACS is a survey: the {m_last['year']} rate carries a margin of about ±{vm} points, so the three-survey average and the trend are the better read.")
    rents = [r for r in main if r.get("rent")]
    if len(rents) >= 6:
        a, b = rents[-6], rents[-1]
        view["points"].append(f"Median gross rent went from ${a['rent']:,} in {a['year']} to ${b['rent']:,} in {b['year']} ({(b['rent'] / a['rent'] - 1) * 100:+.0f}%).")
    if use_metro and county and cds == "1-year":
        cl = county[-1]
        view["points"].append(f"{_short(cl['name'])} alone: {cl['vacancy_pct']}% vacancy in {cl['year']}" + (f" (±{cl['vacancy_moe_pct']})" if cl.get("vacancy_moe_pct") else "") + ".")
    view["tables"].append({"title": f"By year, {area}", "columns": ["Year", "Vacancy", "Renter households", "In 5+ unit buildings", "Change", "Apartment units permitted"],
                           "numeric": [1, 2, 3, 4, 5],
                           "rows": [[r["year"], f"{r['vacancy_pct']}%", f"{r['renters']:,}", f"{r['renters_5plus']:,}",
                                     f"{r['absorbed_5plus']:+,}" if r.get("absorbed_5plus") is not None else "–", f"{spm[r['year']]:,}" if r["year"] in spm else "–"] for r in reversed(main)]})
    data["view"] = view
    srcs = [S(f"US Census Bureau, American Community Survey {ds} (tables B25004, B25003, B25032, B25064)", "https://data.census.gov"), _bps_source()]
    return R("done", data=data, sources=srcs)
