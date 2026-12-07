"""MLS listings into comps, absorption and pricing.

Two ways in, one analysis:
1. A file: any MLS export (CSV or Excel, any column layout). `python3 -m atlas mls <report dir> <file>`
2. A live feed: Canopy MLS through the RESO Web API, once keys exist. Put them in the environment:
     CANOPY_RESO_URL       e.g. https://<vendor-host>/reso/odata   (from Canopy's data vendor)
     CANOPY_TOKEN          a bearer token, or
     CANOPY_CLIENT_ID / CANOPY_CLIENT_SECRET / CANOPY_TOKEN_URL   for OAuth client credentials
   Then `python3 -m atlas mls <report dir> live`.
RESO field names are standard (ListPrice, ClosePrice, CloseDate, StandardStatus...), so the live feed needs no mapping.

Output goes into the report's research as home_comps, absorption and mls_market, with the MLS as the source.
"""
from __future__ import annotations

import json
import os
import statistics as st
import sys
from datetime import date, timedelta

from .core import get_json, hav_mi, qs
from .tables import guess, num, read_table, to_date

FIELDS = {
    "status": [r"^standard status$", r"^status$", r"\bstatus\b"],
    "close_price": [r"close price", r"sold price", r"sale price", r"closing price", r"^sp$"],
    "list_price": [r"^list price$", r"current price", r"list price", r"asking", r"^lp$"],
    "orig_price": [r"original list price", r"orig.*price"],
    "close_date": [r"close date", r"closing date", r"sold date", r"sale date", r"settled"],
    "list_date": [r"list(ing)? date", r"on market date", r"listing contract date"],
    "dom": [r"^cdom$", r"cumulative days", r"^dom$", r"days on market", r"\bdom\b"],
    "address": [r"unparsed address", r"full address", r"^address$", r"street address", r"address"],
    "city": [r"^city$", r"city"],
    "zip": [r"postal code", r"^zip", r"zip"],
    "sqft": [r"living area", r"heated", r"sq ?ft", r"square f", r"sqft", r"total area"],
    "beds": [r"bedrooms total", r"^beds?$", r"bedroom", r"\bbr\b"],
    "baths": [r"bathrooms total", r"^baths?$", r"bathroom", r"\bba\b"],
    "year_built": [r"year built", r"yr built", r"^built$"],
    "acres": [r"lot size acres", r"acres", r"acreage", r"lot size"],
    "type": [r"property sub ?type", r"sub ?type", r"property type", r"^type$", r"style"],
    "lat": [r"^latitude$", r"\blat\b", r"latitude"],
    "lon": [r"^longitude$", r"\blon\b", r"\blng\b", r"longitude"],
    "mls": [r"listing ?id", r"^mls\b", r"mls ?#", r"mls number", r"^ml ?#", r"listing number"],
    "subdivision": [r"subdivision", r"neighborhood", r"community"],
}

RESO_SELECT = ("ListingId,StandardStatus,ListPrice,OriginalListPrice,ClosePrice,CloseDate,ListingContractDate,DaysOnMarket,"
               "CumulativeDaysOnMarket,UnparsedAddress,City,PostalCode,LivingArea,BedroomsTotal,BathroomsTotalInteger,YearBuilt,"
               "LotSizeAcres,PropertyType,PropertySubType,Latitude,Longitude,SubdivisionName")
RESO_MAP = {"status": "StandardStatus", "close_price": "ClosePrice", "list_price": "ListPrice", "orig_price": "OriginalListPrice",
            "close_date": "CloseDate", "list_date": "ListingContractDate", "dom": "CumulativeDaysOnMarket", "address": "UnparsedAddress",
            "city": "City", "zip": "PostalCode", "sqft": "LivingArea", "beds": "BedroomsTotal", "baths": "BathroomsTotalInteger",
            "year_built": "YearBuilt", "acres": "LotSizeAcres", "type": "PropertySubType", "lat": "Latitude", "lon": "Longitude",
            "mls": "ListingId", "subdivision": "SubdivisionName"}


def _status(s) -> str:
    s = str(s or "").lower()
    if any(w in s for w in ("closed", "sold", "settled")):
        return "closed"
    if any(w in s for w in ("pending", "under contract", "contingent", "uc", "active under")):
        return "pending"
    if "active" in s or "coming" in s or s == "a":
        return "active"
    if any(w in s for w in ("expired", "withdrawn", "cancel", "terminated")):
        return "off"
    return s or "unknown"


def normalize(rows: list[dict], mapping: dict) -> list[dict]:
    out = []
    for r in rows:
        g = lambda f: r.get(mapping[f]) if f in mapping else None
        x = {"status": _status(g("status")), "close_price": num(g("close_price")), "list_price": num(g("list_price")),
             "orig_price": num(g("orig_price")), "close_date": to_date(g("close_date")), "list_date": to_date(g("list_date")),
             "dom": num(g("dom")), "address": str(g("address") or "").strip(), "city": str(g("city") or "").strip(),
             "zip": str(g("zip") or "").strip()[:5], "sqft": num(g("sqft")), "beds": num(g("beds")), "baths": num(g("baths")),
             "year_built": num(g("year_built")), "acres": num(g("acres")), "type": str(g("type") or "").strip(),
             "lat": num(g("lat")), "lon": num(g("lon")), "mls": str(g("mls") or "").strip(), "subdivision": str(g("subdivision") or "").strip()}
        if x["close_price"] and x["status"] == "unknown":
            x["status"] = "closed"
        out.append(x)
    return out


def reso_fetch(center: dict, miles: float, months: int = 24) -> tuple[list[dict], str]:
    """Live Canopy MLS pull over RESO Web API. Returns raw RESO records and the feed name."""
    base = os.environ.get("CANOPY_RESO_URL")
    if not base:
        raise SystemExit("No live MLS feed yet. Set CANOPY_RESO_URL and a token (see atlas/mls.py), or pass an export file.")
    tok = os.environ.get("CANOPY_TOKEN")
    if not tok and os.environ.get("CANOPY_CLIENT_ID"):
        t = get_json(os.environ["CANOPY_TOKEN_URL"], data=qs({"grant_type": "client_credentials", "client_id": os.environ["CANOPY_CLIENT_ID"],
                     "client_secret": os.environ["CANOPY_CLIENT_SECRET"]}).encode(),
                     headers={"Content-Type": "application/x-www-form-urlencoded"}, ttl=0)
        tok = t["access_token"]
    dlat = miles / 69.0
    dlon = miles / (69.172 * max(0.2, abs(__import__("math").cos(__import__("math").radians(center["lat"])))))
    since = (date.today() - timedelta(days=30 * months)).isoformat()
    flt = (f"Latitude ge {center['lat'] - dlat:.5f} and Latitude le {center['lat'] + dlat:.5f} and "
           f"Longitude ge {center['lon'] - dlon:.5f} and Longitude le {center['lon'] + dlon:.5f} and "
           f"(StandardStatus ne 'Closed' or CloseDate ge {since})")
    url = base.rstrip("/") + "/Property?" + qs({"$select": RESO_SELECT, "$filter": flt, "$top": 1000})
    rows = []
    while url and len(rows) < 10000:
        j = get_json(url, headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"}, ttl=6 * 3600, timeout=120)
        rows += j.get("value", [])
        url = j.get("@odata.nextLink")
    return rows, "Canopy MLS (RESO Web API)"


def analyze(listings: list[dict], center: dict, miles: float, site_type: str = "") -> dict:
    today = date.today()
    for x in listings:
        x["miles"] = round(hav_mi(center["lat"], center["lon"], x["lat"], x["lon"]), 2) if x["lat"] and x["lon"] else None
    near = [x for x in listings if x["miles"] is None or x["miles"] <= miles]
    closed12 = [x for x in near if x["status"] == "closed" and x["close_price"] and x["close_date"] and (today - x["close_date"]).days <= 365]
    closed_prev = [x for x in near if x["status"] == "closed" and x["close_price"] and x["close_date"] and 365 < (today - x["close_date"]).days <= 730]
    active = [x for x in near if x["status"] == "active"]
    pending = [x for x in near if x["status"] == "pending"]
    med = lambda v: round(st.median(v)) if v else None
    ppsf = lambda xs: [x["close_price"] / x["sqft"] for x in xs if x["sqft"]]
    per_month = len(closed12) / 12 if closed12 else 0
    stats = {
        "closed_12mo": len(closed12), "active": len(active), "pending": len(pending),
        "median_price": med([x["close_price"] for x in closed12]), "median_price_prior": med([x["close_price"] for x in closed_prev]),
        "median_ppsf": med(ppsf(closed12)), "median_ppsf_prior": med(ppsf(closed_prev)),
        "median_dom": med([x["dom"] for x in closed12 if x["dom"] is not None]),
        "sale_to_list_pct": round(st.median([x["close_price"] / (x["orig_price"] or x["list_price"]) * 100 for x in closed12 if (x["orig_price"] or x["list_price"])]), 1)
        if any((x["orig_price"] or x["list_price"]) for x in closed12) else None,
        "months_of_supply": round(len(active) / per_month, 1) if per_month else None,
        "sales_per_month": round(per_month, 1), "radius_mi": miles,
        "new_construction_closed_12mo": len([x for x in closed12 if x["year_built"] and x["year_built"] >= today.year - 2]),
    }
    # quarterly price per sq ft
    q = {}
    for x in near:
        if x["status"] == "closed" and x["close_date"] and x["sqft"] and x["close_price"]:
            k = f"{x['close_date'].year} Q{(x['close_date'].month - 1) // 3 + 1}"
            q.setdefault(k, []).append(x["close_price"] / x["sqft"])
    stats["ppsf_by_quarter"] = [{"q": k, "v": round(st.median(v)), "n": len(v)} for k, v in sorted(q.items())][-8:]
    # five best comps: newest construction first, then nearest, then most recent
    def score(x):
        age = (today - x["close_date"]).days if x["close_date"] else 999
        newness = (today.year - x["year_built"]) if x["year_built"] else 30
        return (min(newness, 30) * 2) + (x["miles"] or miles) * 6 + age / 30
    comps = sorted(closed12, key=score)[:5]
    return {"stats": stats, "comps": comps, "active": sorted(active, key=lambda x: x["miles"] or 99)[:5]}


def to_research(a: dict, source: dict) -> dict:
    s, today = a["stats"], date.today()
    fmt = lambda v: f"${v:,.0f}" if v else "–"
    rows = [[c["address"] or c["mls"], c["close_date"].isoformat() if c["close_date"] else "",
             fmt(c["close_price"]), f"{c['sqft']:,.0f}" if c["sqft"] else "–", fmt(c["close_price"] / c["sqft"]) if c["sqft"] else "–",
             f"{c['year_built']:.0f}" if c["year_built"] else "–", f"{c['dom']:.0f}" if c["dom"] is not None else "–",
             f"{c['miles']} mi" if c["miles"] is not None else "–"] for c in a["comps"]]
    trend = None
    if s["median_ppsf"] and s["median_ppsf_prior"]:
        trend = round((s["median_ppsf"] / s["median_ppsf_prior"] - 1) * 100, 1)
    metrics = [{"label": "Closed sales, last 12 months", "value": f"{s['closed_12mo']:,}"},
               {"label": "Median sale price", "value": fmt(s["median_price"])},
               {"label": "Median price per sq ft", "value": fmt(s["median_ppsf"])},
               {"label": "Median days on market", "value": f"{s['median_dom']}" if s["median_dom"] is not None else "–"},
               {"label": "Months of supply", "value": f"{s['months_of_supply']}" if s["months_of_supply"] is not None else "–"},
               {"label": "Sale to list price", "value": f"{s['sale_to_list_pct']}%" if s["sale_to_list_pct"] else "–"}]
    src = [dict(source)]
    out = {
        "home_comps": {"status": "done", "headline": f"Five closest new-home comps, median {fmt(s['median_ppsf'])} a sq ft",
                       "summary": f"Closed sales within {s['radius_mi']:g} miles in the last 12 months, newest and nearest first.",
                       "tables": [{"columns": ["Address", "Closed", "Price", "Sq ft", "Per sq ft", "Built", "Days on market", "Away"],
                                   "numeric": [2, 3, 4, 5, 6, 7], "rows": rows}], "sources": src},
        "absorption": {"status": "done",
                       "headline": (f"{s['sales_per_month']:g} home sales a month, {s['months_of_supply']:g} months of supply"
                                    if s["months_of_supply"] is not None else f"{s['sales_per_month']:g} home sales a month"),
                       "summary": f"{s['closed_12mo']:,} closed and {s['active']:,} active listings within {s['radius_mi']:g} miles. "
                                  + (f"Price per sq ft is {'up' if trend >= 0 else 'down'} {abs(trend)}% on the year before." if trend is not None else ""),
                       "metrics": metrics,
                       "chart": {"label": "Median price per sq ft by quarter", "unit": "$",
                                 "items": [{"label": f"{x['q']} ({x['n']})", "value": x["v"]} for x in s["ppsf_by_quarter"]]},
                       "stats": s, "sources": src},
    }
    return out


def cli(a):
    rep_path = os.path.join(a.dir, "report.json")
    rep = json.load(open(rep_path))
    center = rep["site"]["center"]
    if a.file == "live":
        raw, feed = reso_fetch(center, a.miles)
        listings = normalize(raw, RESO_MAP)
        source = {"name": feed, "url": "https://www.canopymls.com", "asOf": date.today().isoformat()}
        mapping = RESO_MAP
    else:
        head, rows = read_table(a.file)
        mapping = guess(head, FIELDS)
        if a.map:
            mapping.update(json.loads(open(a.map).read() if os.path.exists(a.map) else a.map))
        listings = normalize(rows, mapping)
        source = {"name": "Canopy MLS export", "url": "https://www.canopymls.com",
                  "asOf": date.fromtimestamp(os.path.getmtime(a.file)).isoformat()}
        unmapped = [h for h in head if h not in mapping.values()]
        print(json.dumps({"rows": len(rows), "mapping": mapping, "unmapped_columns": unmapped[:60],
                          "missing": [f for f in ("status", "close_price", "close_date", "sqft", "lat", "lon") if f not in mapping]}, indent=1), file=sys.stderr)
    res = analyze(listings, center, a.miles)
    out = to_research(res, source)
    p = os.path.join(a.dir, "research-mls.json")
    json.dump(out, open(p, "w"), indent=1, default=str)
    print(json.dumps(res["stats"], indent=1, default=str))
    print(f"wrote {p}. Merge with: python3 -m atlas merge {a.dir} {p}", file=sys.stderr)
