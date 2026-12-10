"""Area modules: people, money, jobs, traffic, and what is nearby."""
from __future__ import annotations

import csv
import io
import json
import re
import math
import time
from collections import Counter, defaultdict

from .core import (arc_paths, arc_query, grid_in, drive_table, fetch, get_json, hav_mi, osm_point, overpass, pmap, qs)
from .maps import BASES, frame
from .mod_site import R, S, add_parcel

RINGS = (2, 5, 10)
TIGER = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/tigerWMS_Current/MapServer"


def _acs_year(key: str | None = None) -> int:
    y = int(time.strftime("%Y"))
    for yr in range(y - 1, y - 5, -1):
        try:
            j = get_json(f"https://api.census.gov/data/{yr}/acs/acs5?get=NAME&for=state:37" + (f"&key={key}" if key else ""), ttl=7 * 86400, timeout=30, retries=0)
            if j:
                return yr
        except Exception:
            continue
    return y - 3


AGE_GROUPS = [("Under 18", range(3, 7)), ("18–24", range(7, 11)), ("25–34", range(11, 13)), ("35–44", range(13, 15)),
              ("45–54", range(15, 17)), ("55–64", range(17, 20)), ("65–74", range(20, 23)), ("75+", range(23, 26))]
INC_BINS = [(0, 10), (10, 15), (15, 20), (20, 25), (25, 30), (30, 35), (35, 40), (40, 45), (45, 50), (50, 60), (60, 75), (75, 100),
            (100, 125), (125, 150), (150, 200), (200, 300)]
INC_GROUPS = [("< $25k", 0, 4), ("$25–50k", 4, 9), ("$50–75k", 9, 11), ("$75–100k", 11, 12), ("$100–150k", 12, 14), ("$150–200k", 14, 15), ("$200k+", 15, 16)]


def _median_from_bins(counts: list[float]) -> float | None:
    tot = sum(counts)
    if not tot:
        return None
    half, run = tot / 2, 0.0
    for (lo, hi), n in zip(INC_BINS, counts):
        if run + n >= half:
            return round((lo + (hi - lo) * (half - run) / max(n, 1e-9)) * 1000)
        run += n
    return 200000


# Bin edges for medians computed from distributions (the way the Census Bureau does it): linear inside the median's bin.
AGE_EDGES = [0, 5, 10, 15, 18, 20, 21, 22, 25, 30, 35, 40, 45, 50, 55, 60, 62, 65, 67, 70, 75, 80, 85, 95]  # B01001 _003.._025 (+24 female)
RENT_EDGES = [0, 100, 150, 200, 250, 300, 350, 400, 450, 500, 550, 600, 650, 700, 750, 800, 900, 1000, 1250, 1500, 2000, 2500, 3000, 3500, 4500]  # B25063 _003.._026
VALUE_EDGES = [0, 10, 15, 20, 25, 30, 35, 40, 50, 60, 70, 80, 90, 100, 125, 150, 175, 200, 250, 300, 400, 500, 750, 1000, 1500, 2000, 3000]  # $k, B25075 _002.._027
RENT_VARS = [f"B25063_{i:03d}E" for i in range(3, 27)]
VALUE_VARS = [f"B25075_{i:03d}E" for i in range(2, 28)]


def _median_edges(counts, edges):
    tot = sum(counts)
    if not tot:
        return None
    half, run = tot / 2, 0.0
    for i, n in enumerate(counts):
        if run + n >= half:
            lo, hi = edges[i], edges[i + 1]
            return lo + (hi - lo) * (half - run) / max(n, 1e-9)
        run += n
    return edges[-1]


def _census_bgs(c, key):
    bgs = arc_query(f"{TIGER}/10", point=(c["lon"], c["lat"]), miles=10.5, fields="GEOID,STATE,COUNTY,INTPTLAT,INTPTLON",
                    geometry=True, offset=0.0003, count=5000, ttl=30 * 86400, timeout=120)
    pts, polys = {}, {}
    for f in bgs:
        a = f["attributes"]
        pts[a["GEOID"]] = (hav_mi(c["lat"], c["lon"], float(a["INTPTLAT"]), float(a["INTPTLON"])), a["STATE"], a["COUNTY"])
        rr = arc_paths(f.get("geometry"))
        if rr:
            polys[a["GEOID"]] = rr
    counties = sorted({(v[1], v[2]) for v in pts.values()})
    yr = _acs_year(key)
    age_vars = [f"B01001_{i:03d}E" for i in range(1, 50)]
    v2 = ["B19001_%03dE" % i for i in range(2, 18)] + ["B11001_001E", "B19013_001E", "B25003_002E", "B25003_003E", "B25064_001E",
                                                       "B25077_001E", "B15003_001E", "B15003_022E", "B15003_023E", "B15003_024E",
                                                       "B15003_025E", "B25001_001E", "B25002_003E", "B01002_001E", "B19301_001E",
                                                       "B23025_003E", "B23025_005E", "B25024_001E", "B25024_007E", "B25024_008E", "B25024_009E"]
    rows: dict[str, dict] = {}
    def pull(a):
        (st, co), vs = a
        return get_json(f"https://api.census.gov/data/{yr}/acs/acs5?" + qs({"get": ",".join(vs), "for": "block group:*",
                        "in": f"state:{st} county:{co} tract:*", "key": key}), ttl=30 * 86400, timeout=90)
    groups = [age_vars, v2, RENT_VARS + VALUE_VARS]
    for j in pmap(pull, [((st, co), g) for g in groups for st, co in counties], 6):
        head = j[0]
        for r in j[1:]:
            d = dict(zip(head, r))
            g = d["state"] + d["county"] + d["tract"] + d["block group"]
            row = rows.setdefault(g, {})
            row.update({k: v for k, v in d.items() if k.startswith("B")})
    for row in rows.values():
        try:
            row["_bach"] = sum(float(row.get(f"B15003_{i:03d}E") or 0) for i in (22, 23, 24, 25))
        except (TypeError, ValueError):
            pass
    return pts, rows, yr, polys


ESRI_ACS = "https://services.arcgis.com/P3ePLMYs2RVChkJx/arcgis/rest/services"
ESRI_LAYERS = {  # Living Atlas ACS 5-year, tract centroids (layer 2), keyless
    "ACS_Population_View_Centroids": ",".join(["GEOID"] + [f"B01001_{i:03d}E" for i in range(1, 50)]),
    "ACS_Household_Income_Distribution_View_Centroids": ",".join(["GEOID"] + [f"B19001_{i:03d}E" for i in range(1, 18)]),
    "ACS_Population_and_Housing_Basics_View_Centroids": "GEOID,B01002_001E,B19049_001E,B25002_001E,B25002_003E,B25003_001E,B25003_002E,B25003_003E,B25058_001E,B25077_001E",
    "ACS_Educational_Attainment_View_Centroids": "GEOID,B15002_001E,B15002_calc_numGEBAE",
}


_CK: list = []


def key_env(name: str) -> bool:
    from .core import key
    return bool(key(name))


def _census_key() -> str | None:
    """The private Census key, once it answers. A key that has not been activated yet is skipped (keyless sources are used)."""
    from .core import key
    if not _CK:
        k = key("CENSUS_API_KEY")
        if k:
            try:
                get_json(f"https://api.census.gov/data/2022/acs/acs5?get=NAME&for=state:37&key={k}", ttl=0, timeout=20, retries=0)
            except Exception:
                k = None
        _CK.append(k)
    return _CK[0]


def _esri_tracts(c) -> tuple[dict, dict, str]:
    """Tract-level ACS from Esri Living Atlas. Returns (pts, rows, vintage)."""
    pts, rows, vintage = {}, {}, ""
    def one(name):
        url = f"{ESRI_ACS}/{name}/FeatureServer/2"
        return name, arc_query(url, point=(c["lon"], c["lat"]), miles=10.5, fields=ESRI_LAYERS[name], geometry=True,
                               count=2000, ttl=30 * 86400, timeout=120)
    for _name, feats in pmap(one, list(ESRI_LAYERS), 4):
        for f in feats:
            a, g = f["attributes"], f.get("geometry") or {}
            gid = a.get("GEOID")
            if not gid:
                continue
            if "x" in g and gid not in pts:
                pts[gid] = (hav_mi(c["lat"], c["lon"], g["y"], g["x"]), gid[:2], gid[2:5])
            d = rows.setdefault(gid, {})
            for k, v in a.items():
                if k.startswith("B"):
                    d[k] = v
            if "B15002_calc_numGEBAE" in a:
                d["B15003_001E"], d["_bach"] = a.get("B15002_001E"), a.get("B15002_calc_numGEBAE")
            if "B25058_001E" in a:
                d["B25064_001E"] = a.get("B25058_001E")
    try:
        meta = json.dumps(get_json(f"{ESRI_ACS}/ACS_Population_View_Centroids/FeatureServer/2?f=json", ttl=7 * 86400))
        m = re.search(r"_(20\d\d)_(20\d\d)_", meta)
        vintage = f"{m.group(1)}–{m.group(2)}" if m else ""
    except Exception:
        pass
    return pts, rows, vintage


def demographics(ctx):
    c, ms = ctx["site"]["center"], ctx["maps"]
    key = _census_key()
    unit, yr, rows, pts, polys = "tract", None, {}, {}, {}
    if key:
        try:
            pts, rows, yr, polys = _census_bgs(c, key)
            unit = "block group"
        except Exception:
            rows = {}
    if not rows:
        try:
            pts, rows, vintage = _esri_tracts(c)
        except Exception as e:
            return R("error", note=f"Census data did not answer ({e}).")
        yr = int(vintage[-4:]) if vintage else None
    if not rows:
        return R("error", note="No census data came back for this area.")

    def num(d, k):
        try:
            v = float(d.get(k))
            return v if v >= 0 else 0.0
        except (TypeError, ValueError):
            return 0.0

    # Share of each area inside each ring, by land area: an area half inside a ring counts half its people.
    share = {g: {R_: (1.0 if v[0] <= R_ else 0.0) for R_ in RINGS} for g, v in pts.items()}
    for g, rr in polys.items():
        if g in rows:
            gp = grid_in(rr, 12)
            ds = [hav_mi(c["lat"], c["lon"], y, x) for x, y in gp]
            share[g] = {R_: sum(1 for d in ds if d <= R_) / len(ds) for R_ in RINGS}
    if unit == "tract":
        try:
            polys = arc_query(f"{TIGER}/8", point=(c["lon"], c["lat"]), miles=10.5, fields="GEOID", geometry=True,
                              count=2000, ttl=30 * 86400, timeout=120)
            for f in polys:
                g, rr = f["attributes"]["GEOID"], arc_paths(f.get("geometry"))
                if not rr or g not in rows:
                    continue
                gp = grid_in(rr, 16)
                ds = [hav_mi(c["lat"], c["lon"], y, x) for x, y in gp]
                share[g] = {R_: sum(1 for d in ds if d <= R_) / len(ds) for R_ in RINGS}
        except Exception:
            pass
    MEDIANS = {"B01002_001E", "B19049_001E", "B19013_001E", "B19301_001E", "B25058_001E", "B25064_001E", "B25077_001E"}
    base_rows = rows
    rings = {}
    for R_ in RINGS:
        rows = {}
        for g, d in base_rows.items():
            w = share.get(g, {}).get(R_, 0.0)
            if w <= 0:
                continue
            rows[g] = {}
            for k, v in d.items():
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                rows[g][k] = fv if k in MEDIANS else (fv * w if fv >= 0 else fv)
        sel = list(rows)
        pop = sum(num(rows[g], "B01001_001E") for g in sel)
        ages = []
        for label, idx in AGE_GROUPS:
            n = sum(num(rows[g], f"B01001_{i:03d}E") + num(rows[g], f"B01001_{i + 24:03d}E") for g in sel for i in idx)
            ages.append({"group": label, "n": round(n), "pct": round(n * 100 / pop, 1) if pop else 0})
        inc = [sum(num(rows[g], "B19001_%03dE" % (i + 2)) for g in sel) for i in range(16)]
        hh = sum(inc)
        inc_groups = [{"group": lab, "n": round(sum(inc[a:b])), "pct": round(sum(inc[a:b]) * 100 / hh, 1) if hh else 0} for lab, a, b in INC_GROUPS]
        own, rent = sum(num(rows[g], "B25003_002E") for g in sel), sum(num(rows[g], "B25003_003E") for g in sel)
        ed_base = sum(num(rows[g], "B15003_001E") for g in sel)
        bach = sum(num(rows[g], "_bach") for g in sel)
        units = sum(num(rows[g], "B25001_001E") or num(rows[g], "B25002_001E") for g in sel)
        vac = sum(num(rows[g], "B25002_003E") for g in sel)
        lf, unemp = sum(num(rows[g], "B23025_003E") for g in sel), sum(num(rows[g], "B23025_005E") for g in sel)
        mf = sum(num(rows[g], k) for g in sel for k in ("B25024_007E", "B25024_008E", "B25024_009E"))
        def wavg(k, w):
            s = [(num(rows[g], k), num(rows[g], w)) for g in sel if num(rows[g], k) > 0]
            tw = sum(b for _, b in s)
            return round(sum(a * b for a, b in s) / tw) if tw else None
        age_bins = [sum(num(rows[g], f"B01001_{i:03d}E") + num(rows[g], f"B01001_{i + 24:03d}E") for g in sel) for i in range(3, 26)]
        a = _median_edges(age_bins, AGE_EDGES)
        age_med = round(a, 1) if a is not None else None
        r = _median_edges([sum(num(rows[g], k) for g in sel) for k in RENT_VARS], RENT_EDGES)
        rent_med = round(r) if r else None
        v = _median_edges([sum(num(rows[g], k) for g in sel) for k in VALUE_VARS], VALUE_EDGES)
        val_med = int(round(v * 1000, -3)) if v else None
        rings[str(R_)] = {
            "population": round(pop), "households": round(hh), "median_income": _median_from_bins(inc),
            "per_capita_income": wavg("B19301_001E", "B01001_001E") if unit == "block group" else None,
            "median_age": age_med if age_med is not None else (round(sum(num(rows[g], "B01002_001E") * num(rows[g], "B01001_001E") for g in sel if num(rows[g], "B01002_001E") > 0) / pop, 1) if pop else None),
            "ages": ages, "income": inc_groups,
            "owner_pct": round(own * 100 / (own + rent), 1) if own + rent else None, "renter_pct": round(rent * 100 / (own + rent), 1) if own + rent else None,
            "median_rent": rent_med or wavg("B25064_001E", "B25003_003E"), "median_home_value": val_med or wavg("B25077_001E", "B25003_002E"),
            "bachelors_pct": round(bach * 100 / ed_base, 1) if ed_base else None,
            "housing_units": round(units), "vacancy_pct": round(vac * 100 / units, 1) if units else None,
            "unemployment_pct": round(unemp * 100 / lf, 1) if lf else None,
            "multifamily_units_pct": round(mf * 100 / units, 1) if units and unit == "block group" else None,
            "areas": len(sel), "unit": unit,
        }
    # Region map with the three rings
    ms.new("region", "Trade area", frame(c["lon"], c["lat"], 11.5), "light")
    ms.raster("region", "Roads", BASES["transport"], opacity=0.5, on=False)
    ms.raster("region", "Labels", BASES["light_ref"])
    for R_ in RINGS:
        ring = [[c["lon"] + R_ / (69.172 * math.cos(math.radians(c["lat"]))) * math.cos(t * math.pi / 64), c["lat"] + R_ / 69.0 * math.sin(t * math.pi / 64)] for t in range(129)]
        ms.add("region", "polygon", [ring], style=f"ring-{R_}", label=f"{R_} mi")
        ms.legend("region", f"{R_}-mile ring", f"ring-{R_}")
    ms.add("region", "point", [c["lon"], c["lat"]], style="site-pin", label="Site")
    span = f"{yr - 4}–{yr}" if yr else ""
    srcs = [S(f"US Census Bureau, American Community Survey 5-year {span}".strip(), "https://data.census.gov")]
    srcs.append(S("US Census TIGERweb block groups") if unit == "block group" else
                S("Esri Living Atlas, ACS tract centroids", "https://livingatlas.arcgis.com"))
    return R(data={"year": yr, "survey": f"ACS 5-year {span}".strip(), "unit": unit, "rings": rings,
                   "method": f"Census {unit}s split by the share of their land inside each ring; medians computed from the combined distributions"}, sources=srcs,
             note=("Uses census tracts, not block groups: the Census API key has not been activated yet." if unit == "tract" and key_env("CENSUS_API_KEY") else None))


PEP = "https://www2.census.gov/programs-surveys/popest/datasets"


def _pep_rows(span: str, st: str, co: str) -> tuple[dict, dict, list]:
    """County row, state row, and all county rows of a state from a Census PEP county file."""
    end = span.split("-")[1]
    t = fetch(f"{PEP}/{span}/counties/totals/co-est{end}-alldata.csv", ttl=30 * 86400, timeout=120, binary=True).decode("latin-1")
    cty, state, peers = {}, {}, []
    for r in csv.DictReader(io.StringIO(t)):
        if r["STATE"] != st:
            continue
        if r["COUNTY"] == "000":
            state = r
        else:
            peers.append(r)
            if r["COUNTY"] == co:
                cty = r
    return cty, state, peers


def growth(ctx):
    """County population every year since 2010 (Census estimates), what drives it, and how it ranks in the state."""
    fips = ctx["site"].get("county_fips")
    if not fips:
        return R("unavailable", note="County not identified.")
    st, co = fips[:2], fips[2:]
    y = int(time.strftime("%Y"))
    latest = None
    for end in range(y, y - 3, -1):
        try:
            cur = _pep_rows(f"2020-{end}", st, co)
            latest = end
            break
        except Exception:
            continue
    if not latest or not cur[0]:
        return R("error", note="Census population estimates did not answer.")
    try:
        old = _pep_rows("2010-2020", st, co)
    except Exception:
        old = ({}, {}, [])
    cty, state, peers = cur
    def n(r, k):
        try:
            return int(float(r.get(k) or 0))
        except ValueError:
            return 0
    series = [{"year": yr, "population": n(old[0], f"POPESTIMATE{yr}")} for yr in range(2010, 2020) if old[0]]
    for yr in range(2020, latest + 1):
        series.append({"year": yr, "population": n(cty, f"POPESTIMATE{yr}"), "births": n(cty, f"BIRTHS{yr}"),
                       "deaths": n(cty, f"DEATHS{yr}"), "domestic": n(cty, f"DOMESTICMIG{yr}"),
                       "international": n(cty, f"INTERNATIONALMIG{yr}"), "natural": n(cty, f"NATURALCHG{yr}")})
    series = [r for r in series if r["population"]]
    if not series:
        return R("error", note="Census population estimates had no rows for this county.")
    first, last = series[0], series[-1]
    five = next((r for r in series if r["year"] == latest - 5), first)
    def pct(a, b):
        return round((b - a) * 100 / a, 1) if a else None
    rank = sorted(peers, key=lambda r: -(n(r, f"POPESTIMATE{latest}") - n(r, f"POPESTIMATE{latest - 5}")) / max(n(r, f"POPESTIMATE{latest - 5}"), 1))
    pos = next((i + 1 for i, r in enumerate(rank) if r["COUNTY"] == co), None)
    since20 = [r for r in series if r["year"] > 2020]
    data = {
        "county": cty.get("CTYNAME"), "state": state.get("STNAME"), "latest_year": latest,
        "population": last["population"],
        "change_5yr_pct": pct(five["population"], last["population"]), "span_5yr": f"{five['year']}–{latest}",
        "change_since_2010_pct": pct(first["population"], last["population"]) if first["year"] == 2010 else None,
        "state_change_5yr_pct": pct(n(state, f"POPESTIMATE{latest - 5}") or n(old[1], f"POPESTIMATE{latest - 5}"), n(state, f"POPESTIMATE{latest}")),
        "growth_rank_in_state": pos, "counties_in_state": len(peers),
        "domestic_movers_since_2020": sum(r.get("domestic", 0) for r in since20),
        "international_since_2020": sum(r.get("international", 0) for r in since20),
        "natural_since_2020": sum(r.get("natural", 0) for r in since20),
        "county_series": series,
    }
    return R(data=data, sources=[S(f"US Census Bureau, Population Estimates Program (Vintage {latest})",
                                   "https://www.census.gov/programs-surveys/popest.html")])


def housing_market(ctx):
    """Zillow home values and rents for the county and ZIP, plus Census building permits."""
    fips = ctx["site"].get("county_fips") or ""
    out, src = {}, []
    zbase = "https://files.zillowstatic.com/research/public_csvs"
    def series(url, match):
        t = fetch(url, ttl=3 * 86400, timeout=120)
        rd = csv.reader(io.StringIO(t))
        head = next(rd)
        for row in rd:
            d = dict(zip(head, row))
            if match(d):
                dates = [h for h in head if h[:2] in ("19", "20")]
                vals = [(h, float(d[h])) for h in dates if d.get(h)]
                return vals
        return None
    def cmatch(d):
        return d.get("StateCodeFIPS", "").zfill(2) + d.get("MunicipalCodeFIPS", "").zfill(3) == fips
    try:
        v = series(f"{zbase}/zhvi/County_zhvi_uc_sfrcondo_tier_0.33_0.67_sm_sa_month.csv", cmatch)
        if v:
            out["home_value"] = [{"m": d[:7], "v": round(x)} for d, x in v[-121:]]
            src.append(S("Zillow Home Value Index (county)", "https://www.zillow.com/research/data/"))
    except Exception:
        pass
    try:
        v = series(f"{zbase}/zori/County_zori_uc_sfrcondomfr_sm_month.csv", cmatch)
        if v:
            out["rent"] = [{"m": d[:7], "v": round(x)} for d, x in v[-121:]]
            src.append(S("Zillow Observed Rent Index (county)", "https://www.zillow.com/research/data/"))
    except Exception:
        pass
    # Census building permits by county, last years available
    y = int(time.strftime("%Y"))
    def bps(yr):
        try:
            t = fetch(f"https://www2.census.gov/econ/bps/County/co{yr}a.txt", ttl=30 * 86400, timeout=60, retries=0)
        except Exception:
            return None
        for line in t.splitlines()[3:]:
            p = line.split(",")
            if len(p) > 20 and p[1].strip().zfill(2) + p[2].strip().zfill(3) == fips:
                n = lambda i: int(float(p[i] or 0))
                return {"year": yr, "single_family": n(7), "two_units": n(10), "three_four": n(13), "five_plus": n(16)}
        return None
    # Rental vacancy: tract, county and state (ACS 5-year via Esri Living Atlas). Under about 5% is a tight market.
    VAC = "https://services.arcgis.com/P3ePLMYs2RVChkJx/arcgis/rest/services/ACS_Housing_Units_Vacancy_Status_View_Centroids/FeatureServer"
    tract = ((ctx["site"].get("census") or {}).get("tract") or {}).get("geoid")
    rv = {}
    for lvl, lyr, gid in (("tract", 2, tract), ("county", 1, fips), ("state", 0, fips[:2])):
        if not gid:
            continue
        try:
            f = arc_query(f"{VAC}/{lyr}", where=f"GEOID = '{gid}'", fields="NAME,B25004_calc_pctRVE,B25004_calc_pctRVM,B25004_002E,B25003_003E", ttl=30 * 86400, timeout=40)
            if f and f[0]["attributes"].get("B25004_calc_pctRVE") is not None:
                a = f[0]["attributes"]
                rv[lvl] = {"pct": round(a["B25004_calc_pctRVE"], 1), "moe": round(a.get("B25004_calc_pctRVM") or 0, 1), "for_rent": a.get("B25004_002E"),
                           "renters": a.get("B25003_003E"), "area": a.get("NAME")}
        except Exception:
            pass
    if rv:
        out["rental_vacancy"] = rv
        src.append(S("US Census Bureau ACS 5-year rental vacancy, via Esri Living Atlas", f"{VAC}/1"))
    permits = [p for p in pmap(bps, list(range(y - 10, y)), 5) if p]
    if permits:
        out["permits"] = permits
        src.append(S("US Census Bureau Building Permits Survey", "https://www.census.gov/construction/bps/"))
    return R("done" if out else "unavailable", data=out, sources=src)


_BK: list = []


def _bls_key() -> dict:
    """{"registrationkey": key} once the private BLS key is accepted, else {} (keyless works with lower limits)."""
    from .core import key
    if not _BK:
        k = key("BLS_API_KEY")
        if k:
            try:
                j = get_json(f"https://api.bls.gov/publicAPI/v2/timeseries/data/LAUCN370890000000003?registrationkey={k}", ttl=0, timeout=20, retries=0)
                k = k if j.get("status") == "REQUEST_SUCCEEDED" else None
            except Exception:
                k = None
        _BK.append(k)
    return {"registrationkey": _BK[0]} if _BK[0] else {}


def _laus_from_fred(fips: str) -> dict | None:
    from .core import key
    if not key("FRED_API_KEY"):
        return None
    try:
        from .mod_econ import _fred
        _, ur = _fred(f"LAUCN{fips}000000000" + "3A", 11, 7 * 86400)
        _, em = _fred(f"LAUCN{fips}000000000" + "5A", 11, 7 * 86400)
        _, em_m = _fred(f"LAUCN{fips}000000000" + "5", 1, 3 * 86400)
        if not ur and not em:
            return None
        lab = lambda p: time.strftime("%B %Y", time.strptime(p["d"], "%Y-%m-%d"))
        return {"unemployment": [{"year": int(p["d"][:4]), "rate": p["v"]} for p in ur],
                "employment": [{"year": int(p["d"][:4]), "n": p["v"]} for p in em],
                "latest": {"unemployment": {"period": "Annual " + ur[-1]["d"][:4], "value": ur[-1]["v"]} if ur else None,
                           "employment": {"period": lab(em_m[-1]), "value": em_m[-1]["v"]} if em_m else None, "labor_force": None}}
    except Exception:
        return None


def jobs(ctx):
    fips = ctx["site"].get("county_fips")
    if not fips:
        return R("unavailable")
    out, src = {}, []
    y = int(time.strftime("%Y"))
    try:
        sid = [f"LAUCN{fips}000000000{k}" for k in (3, 5, 6)]
        j = get_json("https://api.bls.gov/publicAPI/v2/timeseries/data/", data=json.dumps({"seriesid": sid, "startyear": str(y - 10), "endyear": str(y), "annualaverage": True, **_bls_key()}).encode(),
                     headers={"Content-Type": "application/json"}, ttl=3 * 86400, timeout=60)
        series = {}
        for s in j.get("Results", {}).get("series", []):
            k = s["seriesID"][-1]
            series[k] = sorted((int(d["year"]), float(d["value"])) for d in s["data"] if d["period"] == "M13")
            latest = s["data"][0] if s["data"] else None
            if latest:
                series[k + "_latest"] = {"period": f"{latest['periodName']} {latest['year']}", "value": float(latest["value"])}
        if not series.get("3") and not series.get("5"):
            raise ValueError(j.get("message") or "BLS returned no series")
        out["unemployment"] = [{"year": a, "rate": b} for a, b in series.get("3", [])]
        out["employment"] = [{"year": a, "n": b} for a, b in series.get("5", [])]
        out["latest"] = {"unemployment": series.get("3_latest"), "employment": series.get("5_latest"), "labor_force": series.get("6_latest")}
        src.append(S("US Bureau of Labor Statistics, LAUS", "https://www.bls.gov/lau/"))
    except Exception as e:
        fb = _laus_from_fred(fips)  # BLS limits keyless use to 25 requests a day; FRED carries the same LAUS series
        if fb:
            out.update(fb)
            src.append(S("US Bureau of Labor Statistics, LAUS (via FRED)", "https://fred.stlouisfed.org/"))
        else:
            out["laus_error"] = str(e)
    # QCEW: jobs and pay by industry, latest annual and five years before
    def qcew(yr):
        try:
            t = fetch(f"https://data.bls.gov/cew/data/api/{yr}/a/area/{fips}.csv", ttl=30 * 86400, timeout=60, retries=0)
            return yr, list(csv.DictReader(io.StringIO(t)))
        except Exception:
            return yr, None
    got = dict(pmap(qcew, [y - 1, y - 2, y - 6, y - 7], 4))
    latest = next((yr for yr in (y - 1, y - 2) if got.get(yr)), None)
    base = next((yr for yr in (latest - 5 if latest else 0,) if got.get(yr)), None) if latest else None
    if latest:
        def sect(rows):
            d = {}
            for r in rows:
                if r["own_code"] == "5" and r["agglvl_code"] == "74":  # private, NAICS sector
                    d[r["industry_code"]] = (int(r["annual_avg_emplvl"] or 0), int(r["avg_annual_pay"] or 0))
                if r["own_code"] == "0" and r["agglvl_code"] == "70":
                    d["_total"] = (int(r["annual_avg_emplvl"] or 0), int(r["avg_annual_pay"] or 0))
            return d
        names = {"11": "Agriculture", "21": "Mining", "22": "Utilities", "23": "Construction", "31-33": "Manufacturing", "42": "Wholesale",
                 "44-45": "Retail", "48-49": "Transportation", "51": "Information", "52": "Finance", "53": "Real estate", "54": "Professional services",
                 "55": "Management", "56": "Admin and support", "61": "Education", "62": "Health care", "71": "Arts and recreation",
                 "72": "Hotels and food", "81": "Other services", "99": "Unclassified"}
        L = sect(got[latest]); B = sect(got[base]) if base else {}
        inds = []
        for code, (n, pay) in L.items():
            if code.startswith("_") or code not in names:
                continue
            b = B.get(code, (0, 0))[0]
            inds.append({"industry": names[code], "jobs": n, "pay": pay, "growth_pct": round((n - b) * 100 / b, 1) if b else None})
        inds.sort(key=lambda r: -r["jobs"])
        out["industries"] = inds
        out["qcew_year"] = latest
        out["qcew_base_year"] = base
        if "_total" in L:
            out["total_jobs"] = L["_total"][0]; out["avg_pay"] = L["_total"][1]
            if "_total" in B and B["_total"][0]:
                out["job_growth_pct"] = round((L["_total"][0] - B["_total"][0]) * 100 / B["_total"][0], 1)
        src.append(S(f"US Bureau of Labor Statistics, QCEW {latest}", "https://www.bls.gov/cew/"))
    return R("done" if out.get("industries") or out.get("unemployment") else "partial", data=out, sources=src)


def title_case(t):
    return " ".join(w if any(ch.isdigit() for ch in w) or w in ("NC", "US", "SR", "TN", "I") else w.capitalize() for w in str(t or "").split())


def _sc_route(at: dict, a: dict) -> str:
    pre = a.get("route_prefix", {}).get(str(at.get(a.get("route_type")) or "").strip(), "")
    num = str(at.get(a["route"]) or "").strip()
    aux = str(at.get(a.get("route_aux")) or "").strip()
    out = f"{pre}{num}" if pre else num
    return out + (f" ({aux.lower()})" if aux and aux.lower() not in ("main line", "0") else "")


def _traffic_lines(a: dict, feats: list, c: dict) -> list[dict]:
    """Segment layers (one AADT per stretch of road). The front-of-site pick still uses `segments`."""
    from .core import arc_paths, dist_to_paths_mi
    kx = math.cos(math.radians(c["lat"]))
    best: dict = {}
    for x in feats:
        at = x["attributes"]
        paths = arc_paths(x.get("geometry"))
        verts = [pt for pth in paths for pt in pth]
        if not verts:
            continue
        try:
            v, y = int(float(at.get(a["value"]) or 0)), int(float(at.get(a["year"]) or 0))
        except (TypeError, ValueError):
            continue
        if not v:
            continue
        px, py = min(verts, key=lambda q: ((q[0] - c["lon"]) * kx) ** 2 + (q[1] - c["lat"]) ** 2)
        key = (at.get(a.get("county")), at.get(a.get("station")))
        r = {"route": _sc_route(at, a), "where": tidy_termini(at.get(a.get("location"))), "miles": round(dist_to_paths_mi(c["lon"], c["lat"], paths), 2),
             "aadt": v, "year": y, "history": [{"year": y, "aadt": v}], "lon": px, "lat": py, "_key": key}
        if key not in best or r["miles"] < best[key]["miles"]:
            best[key] = r
    rows = list(best.values())
    for h in a.get("history_layers", []):  # earlier years, joined by county + station number
        try:
            hf = arc_query(h["url"], point=(c["lon"], c["lat"]), miles=2.5, fields="*", geometry=False, count=400, timeout=60)
        except Exception:
            continue
        for x in hf:
            at = x["attributes"]
            k = (at.get(h.get("county")), at.get(h.get("station")))
            try:
                hv, hy = int(float(at.get(h["value"]) or 0)), int(float(at.get(h["year"]) or 0))
            except (TypeError, ValueError):
                continue
            for r in rows:
                if r["_key"] == k and hv and hy and all(p["year"] != hy for p in r["history"]):
                    r["history"].append({"year": hy, "aadt": hv})
    for r in rows:
        r.pop("_key", None)
        r["history"].sort(key=lambda p: p["year"])
    return rows


def tidy_termini(t) -> str:
    """'US 25 (AUGUSTA RD), S- 1147 TO SC 20 (PIEDMONT HWY)' -> 'Augusta Rd to Piedmont Hwy' style, keeping route numbers."""
    t = re.sub(r"\s+", " ", str(t or "")).strip()
    if not t:
        return ""
    t = re.sub(r"\b([SL])- ?(\d+)", r"\1-\2", t)
    def cap(w):
        if re.search(r"\d", w) or w in ("US", "SC", "TO", "I"):
            return w
        return re.sub(r"^([^A-Za-z]*)([A-Za-z])(.*)$", lambda m: m.group(1) + m.group(2).upper() + m.group(3).lower(), w)
    return " ".join(cap(w) for w in t.split(" ")).replace(" TO ", " to ")


def traffic(ctx):
    c, st = ctx["site"]["center"], ctx["st"]
    a = st.get("aadt")
    if not a:
        return R("unavailable", note="No statewide traffic count layer registered for this state.")
    try:
        f = arc_query(a["url"], point=(c["lon"], c["lat"]), miles=1.5, fields="*", geometry=True, count=200, timeout=90)
    except Exception as e:
        return R("error", note=str(e))
    rows = []
    if a.get("lines"):  # count segments only (SCDOT): one row per segment, placed at its point closest to the site
        rows = _traffic_lines(a, f, c)
        f = []
    for x in f:
        at, g = x["attributes"], x.get("geometry") or {}
        if "x" not in g:
            continue
        d = hav_mi(c["lat"], c["lon"], g["y"], g["x"])
        if a.get("year_prefix"):
            hist = []
            for k, v in at.items():
                if k.startswith(a["year_prefix"]) and k[len(a["year_prefix"]):].isdigit():
                    try:
                        hist.append({"year": int(k[len(a["year_prefix"]):]), "aadt": int(float(str(v).strip()))})
                    except ValueError:
                        pass
            hist.sort(key=lambda h: h["year"])
            if not hist:
                continue
            cur = hist[-1]
        else:
            try:
                cur = {"year": int(at.get(a["year"]) or 0), "aadt": int(at.get(a["value"]) or 0)}
            except (TypeError, ValueError):
                continue
            hist = [cur]
        where = " ".join(str(at.get(k) or "").strip() for k in (a.get("approach"), a.get("location")) if k and at.get(k)).strip()
        rows.append({"route": str(at.get(a["route"]) or "").strip(), "where": where.title(), "miles": round(d, 2),
                     "aadt": cur["aadt"], "year": cur["year"], "history": hist[-12:], "lon": g["x"], "lat": g["y"]})
    if not a.get("year_prefix") and not a.get("lines"):  # one record per station per year (TDOT): fold into one row per station
        by: dict = {}
        for r in rows:
            k = (r["where"], round(r["lon"], 5), round(r["lat"], 5))
            if k not in by:
                by[k] = r
            else:
                by[k]["history"] += r["history"]
        rows = []
        for r in by.values():
            hist = sorted({h["year"]: h for h in r["history"] if h["year"]}.values(), key=lambda h: h["year"])
            if not hist:
                continue
            r.update({"history": hist[-12:], "aadt": hist[-1]["aadt"], "year": hist[-1]["year"]})
            m = re.fullmatch(r"(SR|I|US)0*(\d+)", r["route"])
            if m:
                r["route"] = f"I-{m.group(2)}" if m.group(1) == "I" else f"{m.group(1)} {m.group(2)}"
            elif r["route"].isdigit():
                r["route"] = f"Local road {r['route']}"
            if re.fullmatch(r"\d+[A-Z]?", r["where"]):
                r["where"] = f"Station {r['where']}"
            rows.append(r)
    rows.sort(key=lambda r: r["miles"])
    for r in rows:
        h = [p for p in r["history"] if p["year"] >= r["year"] - 10]
        if len(h) >= 2 and h[0]["aadt"]:
            r["change_pct"] = round((h[-1]["aadt"] - h[0]["aadt"]) * 100 / h[0]["aadt"], 1)
    front = None
    seg = a.get("segments")
    if seg:
        try:
            from .core import arc_paths, dist_to_paths_mi
            fs = arc_query(seg["url"], point=(c["lon"], c["lat"]), miles=0.25, fields="*", geometry=True, count=50)
            best = None
            for x in fs:
                d = dist_to_paths_mi(c["lon"], c["lat"], arc_paths(x.get("geometry")))
                if best is None or d < best[0]:
                    best = (d, x)
            if best:
                at = best[1]["attributes"]
                tr = (at.get(seg.get("trucks_su")) or 0) + (at.get(seg.get("trucks_mu")) or 0)
                tr = tr * 100 if tr < 1 else tr  # NCDOT SU_PCT / MU_PCT are fractions (0.02 = 2%)
                front = {"route": at.get(seg["route"]), "route_id": at.get(seg["route"]), "aadt": at.get(seg["aadt"]), "year": at.get(seg["year"]),
                         "feet": round(best[0] * 5280), "trucks_pct": round(tr, 1)}
                fpaths = arc_paths(best[1].get("geometry"))
                verts = [pt for pth in fpaths for pt in pth]
                if verts:  # where the count applies: the point of the segment closest to the site
                    kx = math.cos(math.radians(c["lat"]))
                    px, py = min(verts, key=lambda v: ((v[0] - c["lon"]) * kx) ** 2 + (v[1] - c["lat"]) ** 2)
                    front.update({"lon": px, "lat": py, "paths": fpaths})
                # RouteID is an LRS code (e.g. 50098935088); name the road from a count station on the same segment
                near = [r for r in rows if r["miles"] <= 0.3 and r["aadt"] == front["aadt"]] or [r for r in rows if r["miles"] <= best[0] + 0.05]
                rid = str(front["route_id"] or "")
                m = re.fullmatch(r"([1-4])(\d)(\d{6})(\d{3})", rid)  # NCDOT LRS: class, suffix (0 = mainline), route number, county
                if near:
                    front["route"] = near[0]["route"]
                elif m:
                    front["route"] = {"1": "I-", "2": "US ", "3": "NC ", "4": "SR "}[m.group(1)] + str(int(m.group(3))) + ("" if m.group(2) == "0" else " (business or alternate)")
                else:
                    front["route"] = "Road in front of site"
        except Exception:
            pass
    ms = ctx["maps"]
    if rows:
        ms.new("traffic", "Traffic counts", frame(c["lon"], c["lat"], 1.0), "streets")
        for r in rows[:14]:
            ms.add("traffic", "point", [r["lon"], r["lat"]], style="aadt", label=f"{r['aadt']:,}",
                   props={"route": r["route"], "where": title_case(r.get("where")), "Count year": str(r.get("year") or "")})
        if front and front.get("lon") is not None and front.get("aadt"):
            ms.add("traffic", "line", front.pop("paths"), style="aadt-seg",
                   props={k: v for k, v in {"n": front.get("route"), "Cars a day": f"{int(front['aadt']):,}", "Count year": str(front.get("year") or "")}.items() if v})
            ms.add("traffic", "point", [front["lon"], front["lat"]], style="aadt-front", label=f"{int(front['aadt']):,}",
                   props={"route": front["route"], "where": "Road in front of the site", "Count year": str(front.get("year") or "")})
            ms.legend("traffic", f"In front of the site ({front.get('year')})", "aadt-front")
        add_parcel(ms, "traffic", ctx)
        ms.legend("traffic", "Count station (AADT)", "aadt")
    if front:
        front.pop("paths", None)
    return R("done" if rows else "unavailable", data={"stations": rows[:12], "front": front}, sources=[S(a["source"] + " AADT", a["url"])])


# ---------------------------------------------------------------- nearby places (OpenStreetMap)

CATS = [
    ("grocery", "Grocery", lambda t: t.get("shop") in ("supermarket", "grocery", "greengrocer", "wholesale")),
    ("restaurant", "Restaurants", lambda t: t.get("amenity") in ("restaurant", "fast_food", "cafe", "bar", "pub", "ice_cream")),
    ("retail", "Retail", lambda t: t.get("shop") in ("department_store", "mall", "general", "variety_store", "hardware", "doityourself", "clothes",
                                                        "convenience", "electronics", "furniture", "sports", "garden_centre", "chemist", "books", "shoes", "pet")
     or t.get("amenity") in ("pharmacy",)),
    ("fuel", "Gas and services", lambda t: t.get("amenity") in ("fuel", "bank", "post_office", "car_wash")),
    ("health", "Health", lambda t: t.get("amenity") in ("clinic", "doctors", "dentist", "urgent_care") or t.get("healthcare") in ("clinic", "doctor", "urgent_care")),
    ("fitness", "Fitness", lambda t: t.get("leisure") in ("fitness_centre", "sports_centre") ),
]


def nearby(ctx):
    c, ms = ctx["site"]["center"], ctx["maps"]
    q = f"""[out:json][timeout:80];
(nwr(around:8047,{c['lat']},{c['lon']})[shop];
 nwr(around:8047,{c['lat']},{c['lon']})[amenity~"^(restaurant|fast_food|cafe|bar|pub|ice_cream|pharmacy|fuel|bank|post_office|clinic|doctors|dentist|car_wash)$"];
 nwr(around:8047,{c['lat']},{c['lon']})[leisure~"^(fitness_centre|sports_centre)$"];
 nwr(around:8047,{c['lat']},{c['lon']})[healthcare];);
out center tags;"""
    try:
        els = overpass(q)
        source = "OpenStreetMap"
    except Exception:
        els = []
        source = None
    items = []
    for e in els:
        t = e.get("tags", {})
        p = osm_point(e)
        if not p or not t.get("name"):
            continue
        cat = next((k for k, _, fn in CATS if fn(t)), None)
        if not cat:
            continue
        items.append({"name": t["name"], "cat": cat, "brand": t.get("brand"), "lon": round(p[0], 6), "lat": round(p[1], 6),
                      "miles": round(hav_mi(c["lat"], c["lon"], p[1], p[0]), 2)})
    if len(items) < 10:  # fall back to Esri's place search
        items += _esri_places(c, {"Grocery": "grocery", "Restaurant": "restaurant", "Shopping Center": "retail", "Pharmacy": "retail",
                                  "Gas Station": "fuel", "Coffee Shop": "restaurant"}, 5)
        source = (source + " and " if source else "") + "Esri World Geocoder places"
    seen = set()
    uniq = []
    for i in sorted(items, key=lambda i: i["miles"]):
        k = (i["name"].lower(), round(i["lon"], 3), round(i["lat"], 3))
        if k in seen:
            continue
        seen.add(k); uniq.append(i)
    by = defaultdict(list)
    for i in uniq:
        by[i["cat"]].append(i)
    summary = {k: {"label": lab, "count_1mi": sum(1 for i in by[k] if i["miles"] <= 1), "count_3mi": sum(1 for i in by[k] if i["miles"] <= 3),
                   "count_5mi": len(by[k]), "nearest": by[k][:6]} for k, lab, _ in CATS}
    # anchors: named grocery chains and big boxes
    anchors = [i for i in uniq if i["cat"] in ("grocery", "retail") and (i.get("brand") or "").strip()][:12]
    ms.new("retail", "Shops, groceries and restaurants", frame(c["lon"], c["lat"], 3.2), "light")
    ms.raster("retail", "Roads", BASES["transport"], opacity=0.6)
    for i in uniq:
        if i["miles"] <= 3.6:
            ms.add("retail", "point", [i["lon"], i["lat"]], style=f"poi-{i['cat']}", label=i["name"] if i in anchors[:8] or (i["cat"] == "grocery" and i["miles"] < 3) else None,
                   props={"n": i["name"], "c": i["cat"]})
    for k, lab, _ in CATS:
        if by[k]:
            ms.legend("retail", lab, f"poi-{k}")
    ms.add("retail", "point", [c["lon"], c["lat"]], style="site-pin", label="Site")
    for r in range(1, 4):
        ring = [[c["lon"] + r / (69.172 * math.cos(math.radians(c["lat"]))) * math.cos(t * math.pi / 48), c["lat"] + r / 69.0 * math.sin(t * math.pi / 48)] for t in range(97)]
        ms.add("retail", "line", [ring], style="ring-thin", label=f"{r} mi")
    return R(data={"categories": summary, "anchors": anchors, "total_5mi": len(uniq)}, sources=[S(source or "OpenStreetMap")])


def _esri_places(c, cats: dict, miles: float) -> list[dict]:
    out = []
    x0, y0 = c["lon"] - miles / 55, c["lat"] - miles / 69
    x1, y1 = c["lon"] + miles / 55, c["lat"] + miles / 69
    for cat, key in cats.items():
        try:
            j = get_json("https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates?" + qs({
                "f": "json", "category": cat, "location": f"{c['lon']},{c['lat']}", "searchExtent": f"{x0},{y0},{x1},{y1}",
                "maxLocations": 50, "outFields": "PlaceName,Type,Place_addr"}), ttl=7 * 86400)
            for k in j.get("candidates", []):
                a = k["attributes"]
                lon, lat = k["location"]["x"], k["location"]["y"]
                out.append({"name": a.get("PlaceName"), "cat": key, "lon": lon, "lat": lat, "miles": round(hav_mi(c["lat"], c["lon"], lat, lon), 2)})
        except Exception:
            pass
    return out


AIRPORTS = [
    ("AVL", "Asheville Regional", -82.5418, 35.4362, "Regional"), ("GSP", "Greenville-Spartanburg International", -82.2189, 34.8957, "Medium hub"),
    ("CLT", "Charlotte Douglas International", -80.9431, 35.2140, "Large hub"), ("TYS", "Knoxville McGhee Tyson", -83.9940, 35.8110, "Small hub"),
    ("TRI", "Tri-Cities Regional", -82.4074, 36.4752, "Regional"), ("ATL", "Atlanta Hartsfield-Jackson", -84.4277, 33.6407, "Large hub"),
    ("CHA", "Chattanooga Metropolitan", -85.2038, 35.0353, "Small hub"), ("GSO", "Piedmont Triad International", -79.9373, 36.0978, "Small hub"),
    ("RDU", "Raleigh-Durham International", -78.7880, 35.8801, "Medium hub"), ("BNA", "Nashville International", -86.6782, 36.1263, "Large hub"),
    ("CAE", "Columbia Metropolitan", -81.1195, 33.9388, "Small hub"), ("ROA", "Roanoke-Blacksburg Regional", -79.9754, 37.3255, "Small hub"),
]
CITIES = [
    ("Asheville", -82.5515, 35.5951), ("Hendersonville", -82.4609, 35.3187), ("Charlotte", -80.8431, 35.2271), ("Knoxville", -83.9207, 35.9606),
    ("Greenville, SC", -82.3940, 34.8526), ("Spartanburg", -81.9320, 34.9496), ("Johnson City", -82.3535, 36.3134), ("Chattanooga", -85.3097, 35.0456),
    ("Atlanta", -84.3880, 33.7490), ("Raleigh", -78.6382, 35.7796), ("Nashville", -86.7816, 36.1627), ("Winston-Salem", -80.2442, 36.0999),
    ("Greensboro", -79.7920, 36.0726), ("Columbia, SC", -81.0348, 34.0007), ("Boone", -81.6746, 36.2168), ("Waynesville", -82.9890, 35.4887),
    ("Brevard", -82.7343, 35.2334), ("Morganton", -81.6848, 35.7454), ("Hickory", -81.3412, 35.7332),
]


HIFLD_HOSP = "https://services.arcgis.com/XG15cJAlne2vxtgt/arcgis/rest/services/Hospitals_RAPT/FeatureServer/6"
HOSP_SKIP = ("PSYCHIATRIC", "LONG TERM CARE", "CHRONIC DISEASE")


def _hosp_name(n):
    n = " ".join((n or "").split()).title()
    n = re.sub(r"(?<=\S )(Of|And|The|For|At|In|On)\b", lambda m: m.group(0).lower(), n)
    n = re.sub(r"\b(Unc|Va|Ut|Hca|Ecu|Musc|Llc|Ii|Iii|Mcleod|Ahec)\b",
               lambda m: {"Mcleod": "McLeod", "Ahec": "AHEC"}.get(m.group(0), m.group(0).upper()), n)
    return n


KEY_CITIES = ("Asheville", "Charlotte", "Knoxville")          # always shown, with miles
KEY_AIRPORTS = ("AVL", "GSP", "CLT", "TYS")


def access(ctx):
    """Drive distance to hospitals, airports, big cities and the nearest interstate."""
    c, ms = ctx["site"]["center"], ctx["maps"]
    o = (c["lon"], c["lat"])
    out, src = {}, [S("OpenStreetMap"), S("OSRM road routing (OpenStreetMap)")]
    hosp, hosp_err = [], None
    from concurrent.futures import ThreadPoolExecutor
    _bg = ThreadPoolExecutor(max_workers=1)  # the interchange lookup (slowest call here) runs while hospitals load
    ix_job = _bg.submit(overpass, f'[out:json][timeout:80];node(around:40000,{c["lat"]},{c["lon"]})["highway"="motorway_junction"];'
                        'foreach(out;way(bn)["highway"="motorway"];out tags;);')
    _bg.shutdown(wait=False)
    try:  # HIFLD hospitals (federal, with beds, type and trauma level); OpenStreetMap only if it fails
        seen = set()
        for f in arc_query(HIFLD_HOSP, point=o, miles=40, where="STATUS='OPEN'",
                           fields="NAME,TYPE,BEDS,TRAUMA,HELIPAD,CITY,LATITUDE,LONGITUDE", count=200, ttl=30 * 86400, timeout=60):
            a = f["attributes"]
            if a.get("LATITUDE") is None or (a.get("TYPE") or "") in HOSP_SKIP:
                continue
            nm = _hosp_name(a.get("NAME"))
            if nm.lower() in seen:
                continue
            seen.add(nm.lower())
            tr = a.get("TRAUMA") if a.get("TRAUMA") and not str(a.get("TRAUMA")).startswith("NOT") else None
            beds = a.get("BEDS") if isinstance(a.get("BEDS"), (int, float)) and a["BEDS"] > 0 else None
            hosp.append({"name": nm, "lon": a["LONGITUDE"], "lat": a["LATITUDE"], "beds": beds,
                         "type": (a.get("TYPE") or "").title() or None, "trauma": re.sub(r"\b[IV]{1,4}\b", lambda m: m.group(0).upper(), tr.title(), flags=re.I) if tr else None,
                         "emergency": "yes" if (a.get("TYPE") in ("GENERAL ACUTE CARE", "CRITICAL ACCESS")) else None})
        if hosp:
            src.insert(0, S("HIFLD Hospitals (DHS, via FEMA)", HIFLD_HOSP))
    except Exception:
        hosp = []
    if not hosp:
      try:
        els = overpass(f'[out:json][timeout:60];nwr(around:64000,{c["lat"]},{c["lon"]})["amenity"="hospital"];out center tags;')
        for e in els:
            p = osm_point(e); t = e.get("tags", {})
            nm = (t.get("name") or "").lower()
            if p and nm and "veterinar" not in nm and (t.get("emergency") == "yes" or t.get("beds") or any(w in nm for w in ("hospital", "medical center", "health system"))):
                hosp.append({"name": t["name"], "lon": p[0], "lat": p[1], "beds": t.get("beds"), "emergency": t.get("emergency")})
      except Exception as e:
        hosp_err = f"Hospital lookup failed (OpenStreetMap did not answer: {e}). Re-run access or add hospitals in research."
    for h in hosp:
        h["crow_mi"] = hav_mi(c["lat"], c["lon"], h["lat"], h["lon"])
    hosp.sort(key=lambda h: h["crow_mi"])
    hosp = hosp[:10]
    ap = [{"code": a, "name": n, "lon": x, "lat": y, "size": s, "crow_mi": hav_mi(c["lat"], c["lon"], y, x)} for a, n, x, y, s in AIRPORTS]
    ap.sort(key=lambda a: a["crow_mi"])
    ap = [a for i, a in enumerate(ap) if i < 4 or (a["code"] in KEY_AIRPORTS and a["crow_mi"] < 220)]
    for a in ap:
        a["key"] = a["code"] in KEY_AIRPORTS
    ci = [{"name": n, "lon": x, "lat": y, "crow_mi": hav_mi(c["lat"], c["lon"], y, x)} for n, x, y in CITIES]
    ci = [x for x in ci if x["crow_mi"] > 2]
    ci.sort(key=lambda x: x["crow_mi"]); ci = ci[:8]
    for x in ci:
        x["key"] = x["name"] in KEY_CITIES
    for must in KEY_CITIES:
        if not any(x["name"] == must for x in ci):
            m = next(x for x in [{"name": n, "lon": xx, "lat": yy, "crow_mi": hav_mi(c["lat"], c["lon"], yy, xx)} for n, xx, yy in CITIES] if x["name"] == must)
            m["key"] = True
            ci.append(m)
    # interstate access: nearest interchange on each interstate (junction node, then the motorway it sits on)
    ix = []
    try:
        els = ix_job.result()
        cur = None
        for e in els:
            if e["type"] == "node":
                t = e.get("tags", {})
                cur = {"name": (t.get("ref") and f"Exit {t['ref']}") or t.get("name") or "Interchange", "road": "", "lon": e["lon"], "lat": e["lat"],
                       "crow_mi": hav_mi(c["lat"], c["lon"], e["lat"], e["lon"]), "exit_to": t.get("exit_to") or t.get("destination") or ""}
                ix.append(cur)
            elif cur is not None and not cur["road"]:
                ref = (e.get("tags", {}).get("ref") or "").split(";")[0].strip()
                if ref:
                    cur["road"] = ref.replace("I ", "I-")
        best = {}
        for i in sorted(ix, key=lambda i: i["crow_mi"]):
            k = i["road"]
            if k and k not in best:
                best[k] = i
        ix = sorted(best.values(), key=lambda i: i["crow_mi"])[:3]
        for i in ix:
            i["label"] = f'{i["road"]} {i["name"]}'.strip()
    except Exception:
        pass
    allp = hosp + ap + ci + ix
    dt = drive_table(o, [(p["lon"], p["lat"]) for p in allp])
    for p, (mi, mn) in zip(allp, dt):
        p["drive_mi"] = round(mi, 1) if mi else None
        p["drive_min"] = round(mn) if mn else None
        p["crow_mi"] = round(p["crow_mi"], 1)
    out = {"hospitals": hosp, "airports": ap, "cities": sorted(ci, key=lambda x: x["crow_mi"]), "interstate": ix}
    from .maps import W as _MW, H as _MH
    def need(x):  # half-height in miles that keeps the point (and its label) inside the frame
        dy = abs(x["lat"] - c["lat"]) * 69.0
        dx = abs(x["lon"] - c["lon"]) * 69.172 * math.cos(math.radians(c["lat"]))
        return max(dy, dx / (_MW / _MH)) * 1.18 + 6
    reach = max([60] + [need(x) for x in out["cities"] + ap if x.get("key")])
    ms.new("access", "Access", frame(c["lon"], c["lat"], min(reach, 160)), "light")
    ms.raster("access", "Highways", BASES["transport"], opacity=0.7)
    ms.raster("access", "Labels", BASES["light_ref"])
    for a in ap:
        ms.add("access", "point", [a["lon"], a["lat"]], style="airport", label=a["code"])
    for x in out["cities"]:
        ms.add("access", "point", [x["lon"], x["lat"]], style="city", label=x["name"])
    for h in hosp[:4]:
        ms.add("access", "point", [h["lon"], h["lat"]], style="hospital",
               props={k: h[k] for k in ("name", "type", "beds", "trauma", "emergency", "drive_mi", "drive_min") if h.get(k) not in (None, "")})
    for i in ix:
        ms.add("access", "point", [i["lon"], i["lat"]], style="interchange", label=i["label"])
    ms.add("access", "point", [c["lon"], c["lat"]], style="site-pin", label="Site")
    if ix:
        ms.legend("access", "Interstate exit", "interchange")
    ms.legend("access", "Airport", "airport"); ms.legend("access", "Hospital", "hospital"); ms.legend("access", "City", "city")
    if hosp_err:
        out["needs_research"] = True
        return R("partial", data=out, sources=src, note=hosp_err)
    return R(data=out, sources=src)


SCHOOL_DISTRICTS = "https://services1.arcgis.com/Ua5sjt3LWTPigjyD/arcgis/rest/services/School_Districts_Current/FeatureServer/0"
SABS = "https://nces.ed.gov/opengis/rest/services/K12_School_Locations/SABS_1516/MapServer/0"


def schools(ctx):
    c = ctx["site"]["center"]
    out = []
    src = []
    for name, url in (("Public", "https://services1.arcgis.com/Ua5sjt3LWTPigjyD/arcgis/rest/services/Public_School_Locations_Current/FeatureServer/0"),
                      ("Private", "https://services1.arcgis.com/Ua5sjt3LWTPigjyD/arcgis/rest/services/Private_School_Locations_Current/FeatureServer/0")):
        try:
            f = arc_query(url, point=(c["lon"], c["lat"]), miles=7, fields="NCESSCH,NAME,STREET,CITY,LAT,LON,LOCALE,SCHOOLYEAR", count=200, ttl=30 * 86400)
            for x in f:
                a = x["attributes"]
                out.append({"name": a["NAME"].title() if a["NAME"].isupper() else a["NAME"], "type": name, "id": a.get("NCESSCH"), "city": (a.get("CITY") or "").title(),
                            "lon": a["LON"], "lat": a["LAT"], "miles": round(hav_mi(c["lat"], c["lon"], a["LAT"], a["LON"]), 1), "year": a.get("SCHOOLYEAR")})
            src.append(S(f"NCES {name} School Locations", url))
        except Exception:
            pass
    out.sort(key=lambda s: s["miles"])
    def level(n):
        n = n.lower()
        if "high" in n or "early college" in n:
            return "High"
        if "middle" in n:
            return "Middle"
        if "elementary" in n or "primary" in n:
            return "Elementary"
        return "Other"
    for s in out:
        s["level"] = level(s["name"])
    dt = drive_table((c["lon"], c["lat"]), [(s["lon"], s["lat"]) for s in out[:25]])
    for s, (mi, mn) in zip(out[:25], dt):
        s["drive_mi"], s["drive_min"] = (round(mi, 1) if mi else None), (round(mn) if mn else None)
    grades = None
    if ctx["site"].get("state", "").upper() in ("NC", "NORTH CAROLINA"):
        grades = _nc_grades(out[:25], src)
    elif ctx["site"].get("state", "").upper() in ("SC", "SOUTH CAROLINA"):
        grades = _sc_grades(out[:25], src)
    # The district the site sits in (current) and its attendance-zone schools (latest national survey, 2015-16)
    district, assigned = None, []
    try:
        f = arc_query(SCHOOL_DISTRICTS, point=(c["lon"], c["lat"]), fields="NAME,LOGRADE,HIGRADE,SCHOOLYEAR", ttl=90 * 86400)
        if f:
            a = f[0]["attributes"]
            district = {"name": a["NAME"], "grades": f"{a.get('LOGRADE') or ''}–{a.get('HIGRADE') or ''}".strip("–"), "year": a.get("SCHOOLYEAR")}
            src.append(S("NCES school district boundaries", SCHOOL_DISTRICTS, a.get("SCHOOLYEAR")))
    except Exception:
        pass
    try:
        lv = {"1": "Elementary", "2": "Middle", "3": "High"}
        ids = {s.get("id"): s for s in out}
        for x in arc_query(SABS, point=(c["lon"], c["lat"]), fields="schnam,level,gslo,gshi,ncessch", ttl=90 * 86400):
            a = x["attributes"]
            nm = (a.get("schnam") or "").strip()
            if not nm or any(r["name"] == nm for r in assigned):
                continue
            near = ids.get(a.get("ncessch"))
            if not near:  # closed since 2015-16, or a district-wide choice school far from the site
                continue
            if near:
                near["assigned"] = True
            assigned.append({"name": near["name"] if near else nm, "level": lv.get(str(a.get("level")), "Other"), "grades": f"{(a.get('gslo') or '').lstrip('0').replace('KG', 'K').replace('PK', 'Pre-K') or 'K'}–{(a.get('gshi') or '').lstrip('0')}",
                             "id": a.get("ncessch"), "open": bool(near), "miles": near["miles"] if near else None, "grade": ((near or {}).get("dpi") or {}).get("grade")})
        # Some districts filed every school's zone as the whole county: a level with 3+ "zoned" schools says nothing
        per = {lv_: sum(r["level"] == lv_ for r in assigned) for lv_ in {r["level"] for r in assigned}}
        assigned = [r for r in assigned if per[r["level"]] <= 2 and r["level"] != "Other"]
        for s_ in out:
            if s_.get("assigned") and not any(r["id"] == s_.get("id") for r in assigned):
                s_.pop("assigned")
        assigned.sort(key=lambda r: ("Elementary", "Middle", "High", "Other").index(r["level"]))
        if assigned:
            src.append(S("NCES School Attendance Boundary Survey (2015-16)", SABS, "2015-16"))
    except Exception:
        pass
    ms = ctx["maps"]
    ms.new("schools", "Schools", frame(c["lon"], c["lat"], 4.2), "light")
    ms.raster("schools", "Roads", BASES["transport"], opacity=0.55)
    # Label only the closest few: in a town, every school within 4 miles piles labels on top of each other.
    for i, s in enumerate(out[:30]):
        ms.add("schools", "point", [s["lon"], s["lat"]], style="school-pub" if s["type"] == "Public" else "school-pvt", label=s["name"] if i < 6 and s["miles"] < 4 else None,
               props={k: v for k, v in (("n", s["name"]), ("type", s.get("type")), ("level", s.get("level")), ("grade", (s.get("dpi") or {}).get("grade")),
                                        ("miles", s.get("miles")), ("drive_min", s.get("drive_min"))) if v not in (None, "")})
    ms.legend("schools", "Public school", "school-pub"); ms.legend("schools", "Private school", "school-pvt")
    ms.add("schools", "point", [c["lon"], c["lat"]], style="site-pin", label="Site")
    data = {"schools": out[:25], "needs_ratings": not grades}
    if district:
        data["district"] = district
    if assigned:
        data["assigned"] = assigned
        data["assigned_note"] = "Attendance zones from the 2015-16 national survey, the latest available; zones change, so confirm with the district."
    if grades:
        data["grades"] = grades
    return R(data=data, sources=src)


def _nc_grades(schools, src):
    """NC DPI letter grades for nearby public schools. None when the state site can't be read."""
    from . import nc_dpi
    ids = [s["id"] for s in schools if s["type"] == "Public" and s.get("id")]
    if not ids:
        return None
    try:
        f = arc_query("https://services1.arcgis.com/Ua5sjt3LWTPigjyD/arcgis/rest/services/School_Characteristics_Current/FeatureServer/1",
                      where="NCESSCH IN (%s)" % ",".join("'%s'" % i for i in ids), fields="NCESSCH,LEA_NAME", ttl=90 * 86400)
        lea = {x["attributes"]["NCESSCH"]: x["attributes"]["LEA_NAME"] for x in f}
        n, t = nc_dpi.match(schools, lea)
    except Exception:
        return None
    if not n:
        return None
    gy = max((s["dpi"].get("grade_year", "") for s in schools if s.get("dpi")), default="")
    src.append(S(f"NC DPI School Performance Grades ({gy})", nc_dpi.SRC_PAGE, t["built"]))
    src.append(S("NC DPI School Assessment and Other Indicator Data", nc_dpi.SETS_PAGE, t["built"]))
    return {"matched": n, "grade_year": gy, "scale": "letter", "label": "NC grades", "glp_label": "On grade level", "growth_label": "Growth",
            "note": "Bar is the school's 0 to 100 performance score."}


def _sc_grades(schools, src):
    """SC Report Card overall ratings for nearby public schools. None when the state file can't be read."""
    from . import sc_reportcards
    ids = [s["id"] for s in schools if s["type"] == "Public" and s.get("id")]
    if not ids:
        return None
    try:
        f = arc_query("https://services1.arcgis.com/Ua5sjt3LWTPigjyD/arcgis/rest/services/School_Characteristics_Current/FeatureServer/1",
                      where="NCESSCH IN (%s)" % ",".join("'%s'" % i for i in ids), fields="NCESSCH,ST_LEAID", ttl=90 * 86400)
        lea = {x["attributes"]["NCESSCH"]: x["attributes"]["ST_LEAID"] for x in f}
        n, t = sc_reportcards.match(schools, lea)
    except Exception:
        return None
    if not n:
        return None
    src.append(S(f"SC School Report Card ratings ({t['year']})", t["url"], t["built"]))
    return {"matched": n, "grade_year": t["year"], "scale": "rating", "label": "SC ratings", "glp_label": "Achievement", "growth_label": "Progress",
            "note": "Bar is the school's 0 to 100 overall points; the rating bands are Excellent, Good, Average, Below Average and Unsatisfactory."}


def outdoors(ctx):
    """Parks, greenways, trails and notable places."""
    c, ms = ctx["site"]["center"], ctx["maps"]
    items, src = [], []
    try:
        els = overpass(f"""[out:json][timeout:80];
(nwr(around:16000,{c['lat']},{c['lon']})[leisure~"^(park|nature_reserve|golf_course|playground|sports_centre|dog_park)$"][name];
 nwr(around:16000,{c['lat']},{c['lon']})[boundary~"^(national_park|protected_area)$"][name];
 nwr(around:16000,{c['lat']},{c['lon']})[tourism~"^(attraction|museum|viewpoint|winery|zoo|theme_park)$"][name];
 nwr(around:16000,{c['lat']},{c['lon']})[craft="brewery"][name];
 way(around:8000,{c['lat']},{c['lon']})[highway~"^(cycleway|path|footway)$"][name~"[Gg]reenway|[Tt]rail"];);
out center tags;""")
        for e in els:
            t = e.get("tags", {}); p = osm_point(e)
            if not p:
                continue
            kind = ("Greenway or trail" if t.get("highway") else "Park" if t.get("leisure") in ("park", "dog_park", "playground") else
                    "Nature" if t.get("leisure") == "nature_reserve" or t.get("boundary") else "Golf" if t.get("leisure") == "golf_course" else
                    "Brewery" if t.get("craft") == "brewery" else (t.get("tourism") or t.get("leisure") or "Place").replace("_", " ").title())
            items.append({"name": t["name"], "kind": kind, "lon": p[0], "lat": p[1], "miles": round(hav_mi(c["lat"], c["lon"], p[1], p[0]), 1)})
        src.append(S("OpenStreetMap"))
    except Exception:
        pass
    seen, uniq = set(), []
    for i in sorted(items, key=lambda i: i["miles"]):
        if i["name"].lower() in seen:
            continue
        seen.add(i["name"].lower()); uniq.append(i)
    wiki = []
    try:
        j = get_json("https://en.wikipedia.org/w/api.php?" + qs({"action": "query", "list": "geosearch", "gscoord": f"{c['lat']}|{c['lon']}",
                                                                 "gsradius": 10000, "gslimit": 40, "format": "json"}), ttl=7 * 86400, retries=0, timeout=8)
        for g in j.get("query", {}).get("geosearch", []):
            wiki.append({"title": g["title"], "miles": round(g["dist"] / 1609.344, 1), "url": "https://en.wikipedia.org/wiki/" + g["title"].replace(" ", "_")})
        src.append(S("Wikipedia nearby articles"))
    except Exception:
        pass
    for g in ctx["reg"].get("greenways", []):
        try:
            f = arc_query(g["url"], point=(c["lon"], c["lat"]), miles=3, fields="*", count=50)
            if f:
                uniq.append({"name": g["name"], "kind": "Planned greenway", "miles": None, "count": len(f)})
        except Exception:
            pass
    ms.new("outdoors", "Parks and places", frame(c["lon"], c["lat"], 6.5), "light")
    ms.raster("outdoors", "Roads", BASES["transport"], opacity=0.5)
    for i in uniq:
        if i.get("lon") and i["miles"] is not None and i["miles"] < 7:
            ms.add("outdoors", "point", [i["lon"], i["lat"]], style="park" if i["kind"] in ("Park", "Nature", "Golf", "Greenway or trail") else "place",
                   label=i["name"] if i["kind"] in ("Nature", "Attraction", "Museum") and i["miles"] < 6 else None,
                   props={"n": i["name"], "kind": i["kind"], "miles": i["miles"]})
    ms.legend("outdoors", "Park, trail or nature", "park"); ms.legend("outdoors", "Attraction", "place")
    ms.add("outdoors", "point", [c["lon"], c["lat"]], style="site-pin", label="Site")
    kinds = Counter(i["kind"] for i in uniq)
    return R(data={"places": uniq[:40], "kinds": dict(kinds), "wikipedia": wiki[:20]}, sources=src)


def walkability(ctx):
    c = ctx["site"]["center"]
    try:
        f = arc_query("https://geodata.epa.gov/arcgis/rest/services/OA/WalkabilityIndex/MapServer/0", point=(c["lon"], c["lat"]),
                      fields="NatWalkInd,D2B_E8MIX,D3B,D4A,D1B,TotEmp,TotPop,CBSA_Name", ttl=30 * 86400)
    except Exception as e:
        return R("error", note=str(e))
    if not f:
        return R("unavailable")
    a = f[0]["attributes"]
    score = a.get("NatWalkInd")
    band = None if score is None else ("Least walkable" if score < 5.76 else "Below average" if score < 10.5 else "Above average" if score < 15.25 else "Most walkable")
    d4a = a.get("D4A")
    return R(data={"index": round(score, 1) if score is not None else None, "scale": "1 to 20", "band": band, "metro": a.get("CBSA_Name"),
                   "transit_ft": None if d4a is None or d4a < 0 else round(d4a * 3.281), "intersection_density": a.get("D3B"),
                   "jobs_in_block_group": a.get("TotEmp")},
             sources=[S("US EPA National Walkability Index", "https://www.epa.gov/smartgrowth/smart-location-mapping")],
             note="Walk Score is a paid service; Claude can add it if you provide a key.")
