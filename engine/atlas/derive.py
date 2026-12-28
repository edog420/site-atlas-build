"""Sections computed from the rest of the report once every module has run: unit yield and the land budget per unit.

Both are recomputed whenever the report changes (run, refresh, merge), so research added later (the zoning ordinance's
density, land comps) flows straight into them. Every input is listed with its source; every assumption is named in the
section, with the published benchmark behind it.
"""
from __future__ import annotations

import math
import re
from datetime import date

SQFT_AC = 43560
# Published benchmarks (cited in the sections)
NAHB_LOT_SHARE = 0.137          # finished lot, share of new-home sales price: NAHB Cost of Constructing a Home, 2024
NAHB_SRC = {"name": "NAHB, Cost of Constructing a Home 2024 (finished lot 13.7% of sales price)", "url": "https://eyeonhousing.org/2025/01/cost-of-constructing-a-home-in-2024/", "asOf": "2025-01"}
CAP = 0.055                     # stabilized garden apartments, secondary Southeast metros
CAP_SRC = {"name": "CBRE U.S. Cap Rate Survey H1 2026 (Class A suburban multifamily about 4.5% to 5.5% in Southeast metros)", "url": "https://www.cbre.com/insights/reports/us-cap-rate-survey-h1-2026", "asOf": "2026"}
OPEX = 0.40                     # operating expenses, share of collected rent

# Physical fit on developable land, by product. Ranges are typical suburban layouts; the middle value is used.
PRODUCTS = {
    "sf":  {"label": "Single-family lots", "short": "single-family lots", "eff": 0.70, "lot_sqft": 7500, "range": (5000, 12000)},
    "th":  {"label": "Townhomes", "short": "townhomes", "per_ac": 10, "range": (8, 12)},
    "apt": {"label": "Garden apartments, 3 stories", "short": "apartments", "per_ac": 18, "range": (16, 22)},
}
BY_TYPE = {"multifamily": ["apt", "th"], "single-family": ["sf", "th"], "mixed-use": ["apt", "th", "sf"], "land": ["sf", "th", "apt"],
           "commercial": [], "industrial": []}
COVERAGE = {"commercial": (0.22, "retail and office, one story with surface parking"), "industrial": (0.35, "warehouse and flex with truck courts")}
URBAN = r"^(UC|UMUD|UR-?\d|TOD|MUDD|CBD|DT|DX|D-|CX|C-?C\b|U-?MX|UMX|CAC|RAC|MU-?[3-9]|MX-?[3-9]|MXS-?D|.*\b(DOWNTOWN|URBAN|UPTOWN|CENTRAL BUSINESS)\b)"
NONRES = r"^(C|B|GB|HB|HC|CB|CBD|NB|LB|I|M|LI|HI|IL|IH|IND|O|OI|O-I|M-?\d|I-?\d|C-?\d|B-?\d)\b"


def _g(d, *p):
    for k in p:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _n(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"-?\d[\d,]*\.?\d*", str(v))
    return float(m.group(0).replace(",", "")) if m else None


def _src(rep, k):
    s = (_g(rep, "sections", k, "sources") or [{}])[0] or {}
    return s.get("name") or k


def _metric(r: dict, pat: str):
    for m in (r or {}).get("metrics") or []:
        if re.search(pat, m.get("label") or "", re.I):
            return _n(m.get("value"))
    return None


def _ac(v):
    return f"{v:,.1f}" if v >= 10 else f"{v:,.2f}"


def _usd(v):
    return "–" if v is None else f"${v:,.0f}"


def _pct(v):
    return "–" if v is None else f"{v:.1f}%".replace(".0%", "%")


def unit_yield(rep: dict) -> dict | None:
    S = rep.get("sections") or {}
    ov = _g(S, "overview", "data") or {}
    gross = _n(ov.get("acres")) or _n(ov.get("acres_gis")) or _n(_g(rep, "site", "acres_gis"))
    if not gross:
        return {"status": "skipped", "data": {}, "sources": [], "note": "No parcel acreage, so nothing to lay out."}
    ptype = _g(rep, "meta", "project_type") or "multifamily"
    tp, fl, wa = _g(S, "topography", "data") or {}, _g(S, "flood", "data") or {}, _g(S, "water", "data") or {}
    zr = _g(rep, "research", "zoning_rules") or {}
    zr_ok = zr.get("status") == "done"
    flood = (_n(fl.get("sfha_pct")) or 0) / 100 if _g(S, "flood", "status") in ("done", "partial") else None
    steep_pct = _n(tp.get("steep_share_pct"))
    steep_basis = "over 25% slope"
    if steep_pct is None and tp.get("gentle_share_pct") is not None:
        steep_pct, steep_basis = 100 - _n(tp["gentle_share_pct"]), "over 15% slope (the steeper-than-25% share was not measured for this report)"
    steep = steep_pct / 100 if steep_pct is not None else None
    lost = 1 - (1 - (flood or 0)) * (1 - (steep or 0))   # flood and slope counted once where they overlap, assuming they are independent
    net = round(gross * (1 - lost), 2)
    bd = _g(S, "buildable", "data") or {}
    mapped = _g(S, "buildable", "status") in ("done", "partial") and _n(bd.get("net_acres")) is not None
    if mapped:  # the cell-by-cell map (setbacks, buffers, floodplain, slope) beats the parcel-wide shares
        net = round(_n(bd["net_acres"]) * gross / (_n(bd.get("parcel_acres")) or gross), 2)
    dens = _n(zr.get("density_units_per_acre")) if zr_ok else None
    min_lot = _n(zr.get("min_lot_sqft")) if zr_ok else None
    height = _n(zr.get("max_height_ft")) if zr_ok else None
    zone = _g(S, "zoning", "data", "district", "code") or ""
    warn = []
    if ptype in ("multifamily", "single-family", "mixed-use") and re.match(NONRES, zone.strip(), re.I) and not dens:
        warn.append(f"The site is zoned {zone}, a commercial or industrial district by its name; homes would likely need a rezoning.")
    urban = bool(re.match(URBAN, zone.strip(), re.I))
    if urban:
        warn.append(f"{zone.title() if zone.isupper() and len(zone) > 6 else zone} is an urban or downtown district, where buildings go up rather than out: the surface-parked layouts here understate what the land can hold. "
                    "Use the ordinance's height and density for the real number.")
    if _g(S, "water", "data", "wetlands_on_site"):
        warn.append("Mapped wetlands touch the parcel; their area is not subtracted here, and a delineation will set it.")
    if wa.get("stream_on_site") and not mapped:
        warn.append("A stream crosses the parcel; its buffer (often 30 to 100 feet each side) comes off the developable land.")
    # An approval on the land can limit it more than the district does (a conditional zoning that bars apartments, a unit cap).
    note = zr.get("yield_note") if zr_ok else None
    if note:
        warn.insert(0, note)
    rows, out = [], {}
    for k in BY_TYPE.get(ptype, ["sf", "th", "apt"]):
        P = PRODUCTS[k]
        if k == "sf":
            lot = min_lot or P["lot_sqft"]
            fit = math.floor(net * P["eff"] * SQFT_AC / lot)
            lo, hi = math.floor(net * P["eff"] * SQFT_AC / P["range"][1]), math.floor(net * P["eff"] * SQFT_AC / P["range"][0])
            how = f"{lot:,.0f} sq ft lots on {P['eff']:.0%} of the developable land, the rest for streets, stormwater and open space" + ("" if min_lot else " (typical lot; zoning minimum not yet read)")
        else:
            fit = math.floor(net * P["per_ac"])
            lo, hi = math.floor(net * P["range"][0]), math.floor(net * P["range"][1])
            how = f"{P['per_ac']} units per developable acre, typical for {P['label'].lower()} (range {P['range'][0]} to {P['range'][1]})"
            if k == "apt" and height and height < 35:
                fit, lo, hi = math.floor(fit * 2 / 3), math.floor(lo * 2 / 3), math.floor(hi * 2 / 3)
                how += f"; cut to two stories by the {height:g} ft height limit"
        cap = math.floor(dens * gross) if dens else None
        units = min(fit, cap) if cap is not None else fit
        bind = "zoning density" if cap is not None and cap < fit else "developable land"
        out[k] = {"label": P["label"], "short": P["short"], "physical": fit, "range": [lo, hi], "zoning_cap": cap, "units": units, "binding": bind, "how": how}
        rows.append([P["label"], f"{fit:,}", f"{lo:,} to {hi:,}", f"{cap:,}" if cap is not None else "Needs ordinance", f"{units:,}", bind.capitalize()])
    bldg = None
    if ptype in COVERAGE:
        cov, what = COVERAGE[ptype]
        bldg = round(net * SQFT_AC * cov, -2)
        out["building_sqft"] = {"sqft": bldg, "coverage": cov, "how": f"{cov:.0%} building coverage of the developable land, typical for {what}"}
    data = {"gross_acres": gross, "flood_pct": round(flood * 100, 1) if flood is not None else None, "steep_pct": steep_pct, "steep_basis": steep_basis,
            "net_acres": net, "density_units_per_acre": dens, "min_lot_sqft": min_lot, "max_height_ft": height, "zone": zone,
            "zoning_read": bool(dens or min_lot), "products": out, "warnings": warn, "from_map": mapped}
    best = max((v for v in out.values() if isinstance(v, dict) and "units" in v), key=lambda v: v["units"], default=None)
    view = {"metrics": [{"label": "Parcel acres", "value": _ac(gross)},
                        {"label": "Developable acres", "value": _ac(net), "tone": "watch" if net < gross * 0.7 else ""}],
            "charts": [], "tables": [], "points": []}
    for k, v in out.items():
        if k != "building_sqft":
            view["metrics"].append({"label": v["label"].split(",")[0], "value": f"{v['units']:,}"})
    if bldg:
        view["metrics"].append({"label": "Building that fits, sq ft", "value": f"{bldg:,.0f}"})
    view["metrics"] = view["metrics"][:4]
    if net < 0.1 * gross and net < 1:
        view["headline"] = (f"Almost none of the {gross:,.2f} acres is developable: "
                            + (f"{data['flood_pct']:g}% is in the 100-year floodplain" if (flood or 0) >= 0.5 else f"{_pct(steep_pct)} is {steep_basis.split(' (')[0]}"))
    elif best:
        view["headline"] = (f"About {best['units']:,} {best['short']} fit on {_ac(net)} developable acres"
                            + (f", capped by zoning at {dens:g} units an acre" if best["binding"] == "zoning density" else ""))
    elif bldg:
        view["headline"] = f"About {bldg:,.0f} sq ft of building fits on {_ac(net)} developable acres"
    fl_txt = ("the floodplain (not measured)" if flood is None else "nothing for floodplain" if not flood else f"{_pct(data['flood_pct'])} in the 100-year floodplain")
    sl_txt = ("slopes (not measured)" if steep_pct is None else "nothing for steep ground" if not steep_pct else f"{_pct(steep_pct)} {steep_basis.split(' (')[0]}")
    view["lede"] = (f"Starts from the {_ac(net)} buildable acres on the Where to build map (setbacks, buffers, floodplain and slope already out), then lays out each product at a typical density. "
                    if mapped else f"Starts from {gross:,.2f} acres, takes out {fl_txt} and {sl_txt}, then lays out each product at a typical density. ")
    view["lede"] += (
                    ("Zoning allows " + (f"{dens:g} units an acre" if dens else "") + (" and " if dens and min_lot else "") + (f"{min_lot:,.0f} sq ft minimum lots" if min_lot else "") + " (from the ordinance)."
                       if (dens or min_lot) else "The ordinance's density has not been read yet, so these are physical fits; zoning may allow fewer."))
    if note:
        view["lede"] += " " + note
    if any(isinstance(v, dict) and "physical" in v for v in out.values()):
        view["tables"].append({"title": "What fits, by product", "columns": ["Product", "Fits on the land", "Range", "Zoning allows", "Yield", "Limited by"], "numeric": [1, 3, 4],
                               "rows": rows})
    if mapped:
        rm = bd.get("removed") or {}
        k_ = gross / (_n(bd.get("parcel_acres")) or gross)
        names = {"setback": "property line setback", "flood": "100-year floodplain and buffer", "water": "streams, ponds, wetlands and buffer",
                 "power": "power lines and buffer", "steep": "steep slopes", "slope": "moderate slopes", "small": "slivers too small to build"}
        view["tables"].append({"title": "How the developable land is figured", "columns": ["Step", "Acres", "Source"], "numeric": [1],
                               "rows": [["Parcel", f"{gross:,.2f}", _src(rep, "overview")]]
                               + [[f"Less {names.get(k2, k2)}", f"{_n(v) * k_:,.2f}", "Where to build map"] for k2, v in rm.items() if (_n(v) or 0) >= 0.01]
                               + [["Developable", f"{net:,.2f}", "Where to build map, each cell counted once"]]})
    else:
        view["tables"].append({"title": "How the developable land is figured", "columns": ["Step", "Acres", "Source"], "numeric": [1],
                               "rows": [["Parcel", f"{gross:,.2f}", _src(rep, "overview")],
                                        [f"Less 100-year floodplain ({_pct(data['flood_pct'])})", f"{gross * (flood or 0):,.2f}", _src(rep, "flood")],
                                        [f"Less ground {steep_basis.split(' (')[0]} ({_pct(steep_pct)})", f"{gross * (1 - (flood or 0)) * (steep or 0):,.2f}", _src(rep, "topography")],
                                        ["Developable", f"{net:,.2f}", "Parcel less both, overlap counted once"]]})
    for k, v in out.items():
        if isinstance(v, dict) and v.get("how"):
            view["points"].append(f"{v.get('label', 'Building')}: {v['how']}.")
    view["points"] += warn
    view["points"].append("A screening estimate: setbacks, buffers, road frontage, utilities and the site plan review set the real count.")
    data["view"] = view
    srcs = [{"name": "Site Atlas yield model on this report's parcel, flood and slope data", "url": None, "asOf": None}]
    if zr_ok and (dens or min_lot):
        srcs += (zr.get("sources") or [])[:2]
    return {"status": "done", "data": data, "sources": srcs}


def land_budget(rep: dict) -> dict | None:
    S = rep.get("sections") or {}
    y = _g(S, "yield", "data") or {}
    prods = {k: v for k, v in (y.get("products") or {}).items() if isinstance(v, dict) and v.get("units")}
    bsq = _g(y, "products", "building_sqft", "sqft")
    if not prods and not bsq:
        return {"status": "skipped", "data": {}, "sources": [], "note": "No unit yield to divide the land price by."}
    ov = _g(S, "overview", "data") or {}
    acres = y.get("gross_acres")
    sa = _g(S, "sales", "data") or {}
    lc = _g(rep, "research", "land_comps") or {}
    bases = []
    comp = _metric(lc, r"indicated.*per acre|per acre.*indicated") if lc.get("status") == "done" else None
    if comp:
        bases.append(("Land comps, indicated value", comp * acres, f"{_usd(comp)} an acre from matched land sales", "Land comps (research)"))
    med = _n(sa.get("land_large_median_per_acre")) or _n(sa.get("land_median_per_acre"))
    if med:
        lab = f"tracts over {sa.get('large_floor_acres')} acres" if sa.get("land_large_median_per_acre") else "all land sales"
        bases.append(("Nearby land sales, median", med * acres, f"{_usd(med)} an acre, {lab}", _src(rep, "sales")))
    p0 = (ov.get("parcels") or [{}])[0] or {}
    sp, sd = _n(p0.get("sale_price")), str(p0.get("sale_date") or "")[:10]
    try:
        recent = sd and (date.today() - date.fromisoformat(sd[:10])).days <= 3 * 365
    except ValueError:
        recent = False
    if sp and sp >= 1000 and recent:
        bases.append(("Last recorded sale", sp, f"sold {sd[:7]}", _src(rep, "overview")))
    lv, tv = _n(ov.get("land_value")), _n(ov.get("total_value"))
    use = str(p0.get("use") or "").lower()
    vacant = bool(re.search(r"vacant|land|undevelop|agri|farm|timber|wood", use)) or (tv and acres and tv / acres < 60000)
    if lv:
        bases.append(("Assessed land value", lv, "county tax value of the land alone", _src(rep, "overview")))
    elif tv and vacant:
        bases.append(("Assessed value", tv, "county tax value (no buildings of note)", _src(rep, "overview")))
    improved = bool(tv and not lv and not vacant)
    # a sales median that sits 20 times off every other basis (or past $25M an acre with nothing to check it against) is a
    # data problem (bundled deeds, a tiny acreage field), not a price: leave it out and say so
    dropped = None
    sm = next((b for b in bases if b[0] == "Nearby land sales, median"), None)
    if sm:
        others = [b[1] for b in bases if b is not sm and b[1] > 0]
        off = all(sm[1] / o > 20 or o / sm[1] > 20 for o in others) if others else (acres and sm[1] / acres > 25_000_000)
        if off and sm[1] > 0:
            dropped = sm
            bases = [b for b in bases if b is not sm]
    name, total, how, bsrc = bases[0] if bases else (None, None, None, None)
    hs = _g(S, "housing", "data") or {}
    last = lambda a: (a or [{}])[-1].get("v") if a else None
    price = _n(sa.get("new_home_median")) or _n(sa.get("home_median"))
    price_src = "new homes sold nearby (county deeds)" if sa.get("new_home_median") else "homes sold nearby (county deeds)" if price else None
    if not price and last(hs.get("home_value")):
        price, price_src = _n(last(hs["home_value"])), "Zillow typical home value, county"
    rent = _n(last(hs.get("rent")))
    rent_src = "Zillow typical rent, county" if rent else None
    if not rent:
        f2 = next((r for r in (_g(S, "hud_rents", "data", "fmr") or []) if r.get("unit") == "2 BR"), None)
        rent, rent_src = (_n(f2["rent"]), "HUD Fair Market Rent, 2 bedroom") if f2 else (None, None)
    vac = _n(_g(S, "apt_trends", "data", "vacancy_3yr")) or _n(_g(hs, "rental_vacancy", "county", "pct")) or 6.0
    unit_value = rent * 12 * (1 - vac / 100) * (1 - OPEX) / CAP if rent else None
    rows, items, out = [], [], {}
    for k, v in prods.items():
        per = total / v["units"] if total else None
        if k in ("sf", "th") and price:
            bench, bl = price * NAHB_LOT_SHARE, "finished-lot budget (13.7% of home price)"
            share = per / price * 100 if per else None
            tone = ("good" if share <= 7 else "watch" if share <= 11 else "bad") if share is not None else None
            read = f"{share:.1f}% of a {_usd(price)} home" if share is not None else None
            cap_ = price * 0.07   # raw land that leaves room inside NAHB's finished-lot share for site work
        elif k == "apt" and unit_value:
            bench, bl = unit_value * 0.10, "10% of stabilized value per unit"
            share = per / unit_value * 100 if per else None
            tone = ("good" if share <= 10 else "watch" if share <= 15 else "bad") if share is not None else None
            read = f"{share:.1f}% of a {_usd(unit_value)} stabilized unit" if share is not None else None
            cap_ = unit_value * 0.10
        else:
            bench = bl = share = tone = read = cap_ = None
        out[k] = {"label": v["label"], "short": v.get("short") or v["label"].lower(), "units": v["units"], "per_unit": round(per) if per else None,
                  "benchmark": round(bench) if bench else None, "benchmark_label": bl, "share_pct": round(share, 1) if share is not None else None, "tone": tone,
                  "supportable_per_unit": round(cap_) if cap_ else None, "supportable_total": round(cap_ * v["units"], -3) if cap_ else None}
        rows.append([v["label"], f"{v['units']:,}", _usd(per), read or "–", _usd(cap_ * v["units"]) if cap_ else "–"])
        if per:
            items.append({"label": v["label"], "value": round(per)})
    if bsq and total:
        out["building_sqft"] = {"per_sqft": round(total / bsq, 2)}
        rows.append(["Building, per sq ft", f"{bsq:,.0f} sq ft", f"${total / bsq:,.2f}", "–", "–"])
    sup = [v for v in out.values() if v.get("supportable_total")]
    if not bases and not sup:
        return {"status": "skipped", "data": {"improved": improved}, "sources": [],
                "note": ("Only a combined land-and-building tax value is on record for this improved parcel, so the land has no price yet. Land comps will add one."
                         if improved else "No land price for this parcel: no nearby land sales, recent sale or assessed value.")}
    lead = max((v for v in out.values() if v.get("units")), key=lambda v: v["units"], default=None)
    data = {"improved": improved, "basis": name, "basis_total": round(total) if total else None, "basis_how": how, "bases": [{"name": b[0], "total": round(b[1]), "how": b[2], "source": b[3]} for b in bases],
            "acres": acres, "home_price": price, "home_price_source": price_src, "rent": rent, "rent_source": rent_src, "vacancy_pct": vac,
            "unit_value": round(unit_value) if unit_value else None, "cap_rate": CAP, "opex": OPEX, "products": out}
    view = {"metrics": [{"label": f"Land price, {name.lower()}", "value": _usd(total)}] if total else [], "charts": [], "tables": [], "points": []}
    per_rows = [(k, v) for k, v in out.items() if k != "building_sqft" and v.get("per_unit")]
    # green only when clearly favorable (well under the comfortable line); amber and red always show
    mtone = lambda v: ("good" if v.get("share_pct") is not None and v["share_pct"] <= (4 if (v.get("benchmark_label") or "").startswith("finished") else 6) else "") if v["tone"] == "good" else (v["tone"] or "")
    same = len(per_rows) > 1 and len({v["per_unit"] for _, v in per_rows}) == 1
    if same:   # zoning caps every product at the same count: one figure, not a repeat
        worst = next((t for t in ("bad", "watch") if any(v["tone"] == t for _, v in per_rows)), "")
        view["metrics"].append({"label": "Land per unit", "value": _usd(per_rows[0][1]["per_unit"]), "tone": worst})
    else:
        for k, v in per_rows:
            view["metrics"].append({"label": f"Land per {'lot' if k == 'sf' else 'unit'}, {v['short']}", "value": _usd(v["per_unit"]), "tone": mtone(v)})
    best_sup = max(sup, key=lambda v: v["supportable_total"], default=None)
    if best_sup:
        view["metrics"].append({"label": f"Land the {best_sup['short']} can carry", "value": _usd(best_sup["supportable_total"])})
    view["metrics"] = view["metrics"][:4]
    if not total and best_sup:
        view["headline"] = (f"{best_sup['label'].split(',')[0]} here can carry about {_usd(best_sup['supportable_total'])} of land, "
                            f"{_usd(best_sup['supportable_per_unit'])} a {'lot' if best_sup['label'].startswith('Single') else 'unit'}")
    elif lead and lead.get("per_unit"):
        view["headline"] = (f"About {_usd(lead['per_unit'])} of land per {'lot' if lead['label'].startswith('Single') else 'unit'} for {lead['short']}"
                            + (f", {lead['share_pct']}% of what one is worth" if lead["share_pct"] is not None else ""))
    else:
        view["headline"] = f"About ${total / bsq:,.2f} of land per square foot of building"
    view["lede"] = ((f"The land priced at {name.lower()} ({how}), divided by the yield above. " if total else
                     ("Only a combined land-and-building tax value is on record for this improved parcel, so this works backward: what the land can cost and still pencil. " if improved else
                      "No price on record for the land, so this works backward: what the land can cost and still pencil. "))
                    + ("Homes are weighed against the home price" if price and any(k in out for k in ("sf", "th")) else "")
                    + ("; apartments against what a stabilized unit is worth at today's rents." if unit_value and "apt" in out and price and any(k in out for k in ("sf", "th"))
                       else "Apartments are weighed against what a stabilized unit is worth at today's rents." if unit_value and "apt" in out else "")
                    + ("." if price and any(k in out for k in ("sf", "th")) and not (unit_value and "apt" in out) else ""))
    view["tables"].append({"title": "Land per unit", "columns": ["Product", "Units", "Land per unit", "Share of value", "Land it can carry"], "numeric": [1, 2, 4], "rows": rows})
    if bases:
        view["tables"].append({"title": "Land price, every basis", "columns": ["Basis", "Total", "Per acre", "How"], "numeric": [1, 2],
                               "rows": [[b[0], _usd(b[1]), _usd(b[1] / acres) if acres else "–", b[2]] for b in bases]})
    if len(items) >= 2 and len({i["value"] for i in items}) > 1:
        view["charts"].append({"type": "bars", "label": "Land per unit", "unit": "$", "items": items})
    if price and any(k in out for k in ("sf", "th")):
        view["points"].append(f"NAHB's 2024 builder survey puts the finished lot at 13.7% of the sales price, about {_usd(price * NAHB_LOT_SHARE)} on a {_usd(price)} home ({price_src}). "
                              "Raw land has to leave room inside that for streets, utilities, impact fees and carry: under about 7% of the price is comfortable (that is the 'can carry' figure), over 11% is tight.")
    if unit_value and "apt" in out:
        view["points"].append(f"A stabilized unit here is worth about {_usd(unit_value)}: {_usd(rent)} a month ({rent_src}), {vac:g}% vacancy, {OPEX:.0%} of rent to operating costs, "
                              f"capitalized at {CAP:.1%} (CBRE's 2026 survey has Class A suburban apartments in Southeast metros near 4.5% to 5.5%). "
                              f"Land under 10% of that value is typical for garden apartments (the 'can carry' figure); over 15% needs higher rents or density. At a {CAP - 0.005:.1%} cap the value is {_usd(unit_value * CAP / (CAP - 0.005))}, at {CAP + 0.005:.1%} it is {_usd(unit_value * CAP / (CAP + 0.005))}.")
    if dropped:
        view["points"].append(f"Nearby land sales ({dropped[2]}) were left out: about {_usd(dropped[1])} for this parcel is more than 20 times every other "
                              "basis, which points to bundled or mis-sized deeds rather than a market price.")
    if len(bases) > 1 and bases[0][1] > 0:
        lo, hi = min(b[1] for b in bases), max(b[1] for b in bases)
        if hi / max(lo, 1) > 2:
            view["points"].append(f"The bases disagree by more than two to one ({_usd(lo)} to {_usd(hi)}); the seller's price will decide, so use the table to bracket it.")
    view["points"].append("Rough budget only: it moves one for one with the price you negotiate, the yield and the rents.")
    data["view"] = view
    srcs = [{"name": bsrc, "url": None, "asOf": None}] if bsrc else []
    if price_src:
        srcs.append(NAHB_SRC)
    if unit_value and "apt" in out:
        srcs.append(CAP_SRC)
    return {"status": "done", "data": data, "sources": srcs}


DERIVED = {"yield": ("Site", "Units that fit", unit_yield), "land_budget": ("Site", "Land budget per unit", land_budget)}


def pad_units(rep: dict) -> None:
    """Share the unit yield (zoning cap and all) out over the Where to build pads, by acreage, so the two sections agree."""
    S = rep.get("sections") or {}
    bd, y = _g(S, "buildable", "data"), _g(S, "yield", "data")
    if not bd or not y or not bd.get("pads") or not _n(bd.get("net_acres")):
        return
    prods = [v for v in (y.get("products") or {}).values() if isinstance(v, dict) and "units" in v]
    best = max(prods, key=lambda v: v["units"], default=None)
    bs = (y.get("products") or {}).get("building_sqft")
    if best:
        total, what, metric = best["units"], best["label"].split(",")[0], f"{best['label'].split(',')[0]} that fit"
    elif bs:
        total, what, metric = bs["sqft"], "Building, sq ft", "Building that fits, sq ft"
    else:
        return
    net = _n(bd["net_acres"])
    for p in bd["pads"]:
        p["fits"], p["fits_what"] = math.floor(total * p["acres"] / net), what
    v = bd.get("view") or {}
    for t in v.get("tables") or []:
        if t.get("title", "").startswith("Buildable pads"):
            t["columns"][-1] = what
            for row, p in zip(t["rows"], bd["pads"]):
                row[-1] = f"{p['fits']:,}"
    ms = [m for m in v.get("metrics") or [] if not m.get("label", "").endswith(("that fit", "fits, sq ft"))]
    v["metrics"] = (ms + [{"label": metric, "value": f"{total:,.0f}"}])[:4]
    b = bd["pads"][0]
    v["points"] = [f"Start with {b['name']}: {b['acres']:.1f} acres at about {b['slope_pct']:g}% average slope, room for about {b['fits']:,} {what.lower()}."
                   if i == 0 and str(pt).startswith("Start with") and b.get("slope_pct") is not None and "sq ft" not in what else pt for i, pt in enumerate(v.get("points") or [])]


def derive(rep: dict) -> None:
    """Fill the derived sections in place (yield first: the land budget divides by it)."""
    rep.setdefault("sections", {})
    for k, (g, t, fn) in DERIVED.items():
        try:
            r = fn(rep)
        except Exception as e:  # a derived section never breaks the report
            r = {"status": "error", "data": {}, "sources": [], "note": f"{type(e).__name__}: {e}"}
        if r is None:
            continue
        r["ms"] = 0
        rep["sections"][k] = r
        rep.setdefault("catalog", {})[k] = {"group": g, "title": t}
    try:
        pad_units(rep)
    except Exception:  # never breaks the report
        pass
