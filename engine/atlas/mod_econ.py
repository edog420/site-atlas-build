"""Keyed federal sources: FRED (listings, prices, income, GDP, rates) and HUD (Fair Market Rents, income limits)."""
from __future__ import annotations

import json
import urllib.request

from .core import fetch, get_json, key, pmap, qs
from .mod_site import R, S

FRED = "https://api.stlouisfed.org/fred"
HUD = "https://www.huduser.gov/hudapi/public"

# id pattern -> (key in output, label, kind)
COUNTY_SERIES = [
    ("MEDLISPRI{f}", "list_price", "Median listing price", "monthly"),
    ("ACTLISCOU{f}", "active_listings", "Active listings", "monthly"),
    ("MEDDAYONMAR{f}", "days_on_market", "Median days on market", "monthly"),
    ("NEWLISCOU{f}", "new_listings", "New listings", "monthly"),
    ("PRIREDCOU{f}", "price_cuts", "Listings with a price cut", "monthly"),
    ("ATNHPIUS{f}A", "hpi", "House price index", "annual"),
    ("PCPI{f}", "per_capita_income", "Per capita personal income", "annual"),
    ("REALGDPALL{f}", "real_gdp", "Real GDP, all industries (thousands of 2017 dollars)", "annual"),
]
NATIONAL = [("MORTGAGE30US", "mortgage_30", "30-year fixed mortgage rate"), ("DGS10", "treasury_10", "10-year Treasury yield"),
            ("SOFR", "sofr", "SOFR"), ("FEDFUNDS", "fed_funds", "Fed funds rate")]


def _fred(sid: str, n: int, ttl: int) -> tuple[dict, list]:
    k = key("FRED_API_KEY")
    meta = get_json(f"{FRED}/series?" + qs({"series_id": sid, "api_key": k, "file_type": "json"}), ttl=ttl, timeout=40, retries=1)
    obs = get_json(f"{FRED}/series/observations?" + qs({"series_id": sid, "api_key": k, "file_type": "json", "sort_order": "desc", "limit": n}),
                   ttl=ttl, timeout=40, retries=1)
    s = (meta.get("seriess") or [{}])[0]
    pts = []
    for o in obs.get("observations", []):
        try:
            pts.append({"d": o["date"], "v": float(o["value"])})
        except (TypeError, ValueError):
            continue
    return s, pts[::-1]


def economy(ctx):
    """County listings, prices, income and output from FRED, plus the rates that price debt today."""
    if not key("FRED_API_KEY"):
        return R("unavailable", note="Add a FRED key to the private keys file to turn this on.")
    fips = ctx["site"].get("county_fips")
    if not fips:
        return R("unavailable")
    out, src, errs = {"series": {}, "rates": {}}, [], []

    def county(row):
        pat, k, label, freq = row
        sid = pat.format(f=fips)
        try:
            meta, pts = _fred(sid, 61 if freq == "monthly" else 21, 3 * 86400)
            return k, sid, label, freq, meta, pts, None
        except Exception as e:
            return k, sid, label, freq, {}, [], str(e)

    def national(row):
        sid, k, label = row
        try:
            meta, pts = _fred(sid, 400 if sid == "DGS10" else 120, 86400)
            return k, sid, label, meta, pts, None
        except Exception as e:
            return k, sid, label, {}, [], str(e)

    for k, sid, label, freq, meta, pts, err in pmap(county, COUNTY_SERIES, 6):
        if err or not pts:
            errs.append(sid)
            continue
        last = pts[-1]
        back = 12 if freq == "monthly" else 1
        prev = pts[-1 - back] if len(pts) > back else None
        out["series"][k] = {"id": sid, "label": label, "freq": freq, "units": meta.get("units_short") or meta.get("units"),
                            "points": pts, "latest": last, "yoy_pct": round((last["v"] / prev["v"] - 1) * 100, 1) if prev and prev["v"] else None}
    for k, sid, label, meta, pts, err in pmap(national, NATIONAL, 4):
        if err or not pts:
            continue
        last = pts[-1]
        yr = next((p for p in reversed(pts) if p["d"] <= f"{int(last['d'][:4]) - 1}{last['d'][4:]}"), None)
        out["rates"][k] = {"id": sid, "label": label, "latest": last, "year_ago": yr,
                           "points": pts[-60:] if sid != "DGS10" else pts[::5][-60:]}
    if not out["series"] and not out["rates"]:
        return R("error", note="FRED did not answer.")
    s = out["series"]
    if "active_listings" in s and "new_listings" in s and s["new_listings"]["latest"]["v"]:
        out["months_of_listings"] = round(s["active_listings"]["latest"]["v"] / s["new_listings"]["latest"]["v"], 1)
    if "price_cuts" in s and "active_listings" in s and s["active_listings"]["latest"]["v"]:
        out["price_cut_pct"] = round(s["price_cuts"]["latest"]["v"] * 100 / s["active_listings"]["latest"]["v"])
    if out["series"]:
        src.append(S("Realtor.com housing inventory via FRED (county)", f"https://fred.stlouisfed.org/series/MEDLISPRI{fips}",
                     s.get("list_price", {}).get("latest", {}).get("d")))
    if "hpi" in s:
        src.append(S("FHFA All-Transactions House Price Index via FRED", f"https://fred.stlouisfed.org/series/ATNHPIUS{fips}A", s["hpi"]["latest"]["d"]))
    if "per_capita_income" in s or "real_gdp" in s:
        src.append(S("BEA regional accounts via FRED (county income and GDP)", f"https://fred.stlouisfed.org/series/PCPI{fips}"))
    if out["rates"]:
        src.append(S("Federal Reserve and Freddie Mac rates via FRED", "https://fred.stlouisfed.org/series/MORTGAGE30US",
                     out["rates"].get("mortgage_30", {}).get("latest", {}).get("d")))
    if errs:
        out["missing"] = errs
    return R("done", out, src)


def _hud(path: str):
    tok = key("HUD_API_TOKEN")
    t = fetch(f"{HUD}/{path}", headers={"Authorization": f"Bearer {tok}"}, ttl=7 * 86400, timeout=40, retries=1)
    return json.loads(t).get("data") or {}


BEDS = [("Studio", "Efficiency", 1.0), ("1 BR", "One-Bedroom", 1.5), ("2 BR", "Two-Bedroom", 3.0), ("3 BR", "Three-Bedroom", 4.5), ("4 BR", "Four-Bedroom", 6.0)]


def _il_for(il: dict, persons: float, pct: int) -> float | None:
    """Income limit at pct of AMI for a (possibly fractional) household size, from HUD's 50% limits."""
    def at(n):
        v = (il.get("very_low") or {}).get(f"il50_p{n}")
        return v * pct / 50 if v else None
    lo, hi = int(persons), int(persons) + (persons % 1 > 0)
    a, b = at(max(lo, 1)), at(min(max(hi, 1), 8))
    if a is None or b is None:
        return None
    return a + (b - a) * (persons - lo) if hi != lo else a


def hud_rents(ctx):
    """HUD Fair Market Rents and income limits for the county, and the affordable (LIHTC-style) rent ceilings they imply."""
    if not key("HUD_API_TOKEN"):
        return R("unavailable", note="Add a HUD key to the private keys file to turn this on.")
    fips = ctx["site"].get("county_fips")
    if not fips:
        return R("unavailable")
    ent = f"{fips}99999"
    try:
        fmr = _hud(f"fmr/data/{ent}")
    except Exception as e:
        return R("error", note=f"HUD did not answer ({e}).")
    out, src = {"area": fmr.get("area_name"), "metro": fmr.get("metro_name")}, []
    bd = fmr.get("basicdata")
    zip_rows = []
    if isinstance(bd, list):  # Small Area FMRs by ZIP
        zip_rows = bd
        z = str(ctx["site"].get("zip") or "")
        bd = next((r for r in bd if str(r.get("zip_code")) == z), None) or next((r for r in bd if r.get("zip_code") == "MSA level"), bd[0] if bd else {})
        out["small_area"] = True
    if bd:
        yr = str(bd.get("year") or fmr.get("year") or "")
        out["fmr_year"] = yr
        out["fmr"] = [{"unit": u, "rent": bd.get(k)} for u, k, _ in BEDS if bd.get(k)]
        try:
            prev = _hud(f"fmr/data/{ent}?year={int(yr) - 1}").get("basicdata")
            if isinstance(prev, dict):
                out["fmr_prev"] = [{"unit": u, "rent": prev.get(k)} for u, k, _ in BEDS if prev.get(k)]
        except Exception:
            pass
        src.append(S(f"HUD Fair Market Rents, FY{yr}", "https://www.huduser.gov/portal/datasets/fmr.html", yr))
    if zip_rows:
        out["zip_count"] = len(zip_rows)
    try:
        il = _hud(f"il/data/{ent}")
        out["il_year"] = il.get("year")
        out["median_income"] = il.get("median_income")
        out["income_limits"] = [{"persons": n,
                                 "p30": (il.get("extremely_low") or {}).get(f"il30_p{n}"),
                                 "p50": (il.get("very_low") or {}).get(f"il50_p{n}"),
                                 "p60": round((il.get("very_low") or {}).get(f"il50_p{n}", 0) * 1.2) or None,
                                 "p80": (il.get("low") or {}).get(f"il80_p{n}")} for n in range(1, 7)]
        # Max gross rent = 30% of the limit for 1.5 persons per bedroom (studio = 1 person). This is the standard LIHTC method.
        out["max_rents"] = [{"unit": u, **{f"p{p}": round(_il_for(il, per, p) * 0.3 / 12) if _il_for(il, per, p) else None for p in (50, 60, 80)}}
                            for u, _, per in BEDS]
        src.append(S(f"HUD income limits, FY{il.get('year')}", "https://www.huduser.gov/portal/datasets/il.html", il.get("year")))
    except Exception as e:
        out["il_error"] = str(e)
    if not out.get("fmr") and not out.get("income_limits"):
        return R("error", note="HUD returned no rents or limits for this county.")
    return R("done", out, src)
