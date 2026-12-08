"""Which clients fit this site? Reads any client spreadsheet and ranks the fits, with reasons.

`python3 -m atlas match <report dir> <clients.csv|xlsx> [--map mapping.json]`

The engine does the first pass: it guesses what each column means, reads ranges like "5-20 acres" or "$1M–3M",
and scores each client on what the sheet actually says. It never assumes a preference the sheet does not state:
a blank column scores as unknown, not as a match. Claude then reviews the mapping and the top fits, reads the
free-text notes, and writes the final picks with a one-line reason each.

The result (matches.json) is private to the owner: it goes in the owner's hub, never in a report sent to clients.
"""
from __future__ import annotations

import json
import os
import re
import sys

from .core import save_json
from .tables import guess, num, read_table

FIELDS = {
    "name": [r"^(client|contact|investor|buyer)( name)?$", r"^name$", r"full name", r"contact name", r"first name", r"\bname\b"],
    "company": [r"company", r"firm", r"organization", r"\bentity\b", r"fund"],
    "email": [r"e ?mail"],
    "phone": [r"phone", r"mobile", r"cell"],
    "asset": [r"asset( class| type)?s?", r"product( type)?", r"property type", r"\btypes?\b", r"sector", r"use type", r"looking for"],
    "location": [r"market", r"location", r"geograph", r"region", r"area", r"count(y|ies)", r"cit(y|ies)", r"state", r"target"],
    "acres_min": [r"min(imum)? (acre|acreage|size|land)", r"acres? min", r"acreage min"],
    "acres_max": [r"max(imum)? (acre|acreage|size|land)", r"acres? max", r"acreage max"],
    "acres": [r"acre", r"land size", r"site size", r"\bsize\b"],
    "units_min": [r"min(imum)? units", r"units? min"],
    "units_max": [r"max(imum)? units", r"units? max"],
    "units": [r"\bunits?\b", r"\bdoors\b"],
    "budget_min": [r"min(imum)? (price|budget|investment|check|deal)", r"(price|budget) min"],
    "budget_max": [r"max(imum)? (price|budget|investment|check|deal)", r"(price|budget) max"],
    "budget": [r"budget", r"price( range)?", r"check size", r"deal size", r"investment", r"capital"],
    "deal": [r"deal (type|structure)", r"structure", r"strategy", r"buy ?box", r"\bjv\b", r"acquisition"],
    "zoning": [r"zoning", r"entitle", r"\buses?\b"],
    "must": [r"must", r"require", r"criteria", r"non ?negotiable", r"deal ?breaker"],
    "status": [r"status", r"active", r"stage", r"tier"],
    "notes": [r"notes?", r"comments?", r"description", r"details", r"about"],
}

ASSETS = {
    "multifamily": r"multi ?family|apartment|\bmf\b|garden|wrap|mid ?rise|lihtc|workforce|affordable housing|senior housing|townhom|\bbtr\b|build ?to ?rent",
    "single_family": r"single ?family|\bsfr\b|subdivision|lots?\b|homebuild|\bbtr\b|build ?to ?rent|townhom",
    "retail": r"retail|shopping|strip|outparcel|\bqsr\b|restaurant|grocery|convenience|c ?store",
    "industrial": r"industrial|warehouse|flex|logistics|distribution|manufactur|\bios\b|outdoor storage",
    "office": r"office|medical office|\bmob\b",
    "mixed_use": r"mixed ?use|\bmxd?\b",
    "hospitality": r"hotel|hospitality|motel|\bstr\b|short ?term rental|resort",
    "self_storage": r"self ?storage|mini ?storage|storage",
    "land": r"\bland\b|raw|entitle|develop",
}
# what a site's zoning or project type supports
TYPE_FROM_PROJECT = {"multifamily": {"multifamily", "mixed_use", "land", "single_family"}, "single_family": {"single_family", "land"},
                     "retail": {"retail", "mixed_use", "land"}, "industrial": {"industrial", "land", "self_storage"},
                     "mixed_use": {"mixed_use", "multifamily", "retail", "land"}, "office": {"office", "mixed_use"},
                     "hospitality": {"hospitality", "mixed_use"}, "self_storage": {"self_storage", "industrial"}}
ZONE_FAMILY = {"z-mixed": {"mixed_use", "multifamily", "retail", "office", "land"}, "z-mf": {"multifamily", "land"},
               "z-res": {"single_family", "land"}, "z-com": {"retail", "office", "hospitality", "self_storage", "land"},
               "z-ind": {"industrial", "self_storage", "land"}, "z-ag": {"land", "single_family"}}

REGIONS = {
    r"western (nc|north carolina)|\bwnc\b|blue ridge|mountains?": {"NC:Buncombe", "NC:Henderson", "NC:Haywood", "NC:Madison", "NC:Transylvania",
                                                                  "NC:Polk", "NC:Rutherford", "NC:McDowell", "NC:Jackson", "NC:Macon", "NC:Yancey", "NC:Mitchell"},
    r"asheville( msa| metro| area)?": {"NC:Buncombe", "NC:Henderson", "NC:Haywood", "NC:Madison"},
    r"hendersonville|mills river|fletcher|laurel park|flat rock": {"NC:Henderson"},
    r"asheville|weaverville|black mountain|woodfin|arden|candler": {"NC:Buncombe"},
    r"east(ern)? (tn|tennessee)|knoxville|tri ?cities|johnson city|kingsport": {"TN:Knox", "TN:Sevier", "TN:Blount", "TN:Washington", "TN:Sullivan",
                                                                                "TN:Hamblen", "TN:Jefferson", "TN:Loudon", "TN:Anderson"},
    r"upstate (sc|south carolina)|greenville|spartanburg": {"SC:Greenville", "SC:Spartanburg", "SC:Anderson", "SC:Pickens", "SC:Oconee"},
    r"charlotte": {"NC:Mecklenburg", "NC:Union", "NC:Cabarrus", "NC:Gaston", "NC:Iredell"},
    r"southeast|sun ?belt|carolinas?": {"NC:*", "SC:*"},
    r"\bnc\b|north carolina": {"NC:*"}, r"\btn\b|tennessee": {"TN:*"}, r"\bsc\b|south carolina": {"SC:*"},
    r"nationwide|national|anywhere|\bus\b|united states": {"*"},
}


def _range(v):
    """'5-20', '5 to 20 acres', '$1M–$3M', '10+', 'up to 50', 'under 2M' -> (lo, hi)."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return (float(v), float(v))
    s = str(v).lower().replace(",", "")
    nums = [num(m.group(0)) for m in re.finditer(r"\$?\d+(\.\d+)?\s*(k|m|mm|million)?\b", s)]
    nums = [n for n in nums if n is not None]
    if not nums:
        return None
    if re.search(r"\+|plus|over|above|min(imum)?|at least|>", s) and len(nums) == 1:
        return (nums[0], None)
    if re.search(r"up to|under|below|max(imum)?|less than|<", s) and len(nums) == 1:
        return (None, nums[0])
    if len(nums) >= 2:
        return (min(nums[:2]), max(nums[:2]))
    return (nums[0] * 0.7, nums[0] * 1.3)  # a single number reads as "around"


def _in_range(x, r, slack=0.15):
    if x is None or not r:
        return None
    lo, hi = r
    if (lo is None or x >= lo) and (hi is None or x <= hi):
        return 1.0
    if (lo is not None and x >= lo * (1 - slack)) and (hi is None or x <= hi * (1 + slack)):
        return 0.5
    if (lo is None or x >= lo * (1 - slack)) and (hi is not None and x <= hi * (1 + slack)):
        return 0.5
    return 0.0


def site_profile(rep: dict) -> dict:
    S = rep["sections"]
    g = lambda *p: _dig(S, *p)
    acres = g("overview", "data", "acres") or rep["site"].get("acres_gis")
    zoning_style = None
    feats = (rep.get("maps", {}).get("zoning") or {}).get("features", [])
    code = g("zoning", "data", "district", "code")
    for f in feats:
        if f.get("l") == code and f.get("s", "").startswith("z-"):
            zoning_style = f["s"]
    ptype = (rep["meta"].get("project_type_asked") or rep["meta"].get("project_type") or "").replace("-", "_").replace(" ", "_")
    ptype = {"commercial": "retail", "townhomes": "single_family", "single_family_lots": "single_family", "build_to_rent": "multifamily",
             "btr": "multifamily", "storage": "self_storage", "hotel": "hospitality", "apartments": "multifamily"}.get(ptype, ptype)
    supports = set(TYPE_FROM_PROJECT.get(ptype, set())) | ZONE_FAMILY.get(zoning_style, set())
    sa = g("sales", "data") or {}
    ppa = sa.get("land_large_median_per_acre") or sa.get("land_median_per_acre")
    ut = g("utilities", "data") or {}
    sewer = min([l["nearest_ft"] for l in ut.get("lines", []) if l.get("kind") == "sewer" and l.get("nearest_ft") is not None] or [None], key=lambda v: v or 1e9)
    inc = g("incentives", "data") or {}
    dens = _dig(rep, "research", "zoning_rules", "density_units_per_acre")
    return {"state": rep["site"]["state"], "county": rep["site"]["county"], "city": g("jurisdiction", "data", "municipality") or "",
            "acres": acres, "zoning": code, "supports": sorted(supports), "price_est": round(acres * ppa) if acres and ppa else None,
            "price_basis": f"{acres:g} acres × ${ppa:,.0f} median land sale per acre nearby" if acres and ppa else None,
            "units_est": round(acres * dens) if dens and acres else None, "sewer_ft": sewer,
            "flood_pct": g("flood", "data", "sfha_pct"), "oz": (inc.get("oz") or {}).get("inside"), "qct": (inc.get("qct") or {}).get("inside"),
            "dda": (inc.get("dda") or {}).get("inside"), "traffic": (g("traffic", "data", "front") or {}).get("aadt")}


def _dig(d, *p):
    for k in p:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def score_client(c: dict, site: dict) -> dict:
    reasons, gaps, unknown = [], [], []
    pts, possible = 0.0, 0.0
    text = " ".join(str(c.get(k) or "") for k in ("asset", "location", "deal", "zoning", "must", "notes")).lower()

    # 1. Asset type (30)
    want = {a for a, pat in ASSETS.items() if re.search(pat, str(c.get("asset") or "") .lower() + " " + str(c.get("notes") or "").lower())}
    possible += 30
    if want:
        hit = want & set(site["supports"])
        if hit:
            pts += 30
            reasons.append("Buys " + ", ".join(sorted(h.replace("_", " ") for h in hit)))
        else:
            gaps.append("Buys " + ", ".join(sorted(w.replace("_", " ") for w in want)) + ", which this site does not fit as zoned")
    else:
        unknown.append("asset type")
        possible -= 30

    # 2. Location (25)
    loc = str(c.get("location") or "").lower() + " " + str(c.get("notes") or "").lower()
    possible += 25
    if loc.strip():
        here = f"{site['state']}:{site['county']}"
        areas = set().union(*[v for pat, v in REGIONS.items() if re.search(pat, loc)] or [set()])
        if site["county"].lower() in loc or (site["city"] and site["city"].lower() in loc) or here in areas:
            pts += 25
            reasons.append(f"Targets {site['county']} County" if site["county"].lower() in loc or here in areas else f"Targets {site['city'].title()}")
        elif f"{site['state']}:*" in areas or "*" in areas:
            pts += 14
            reasons.append(f"Buys across {site['state']}" if "*" not in areas else "Buys nationally")
        elif areas:
            gaps.append("Focused on other markets")
        else:
            unknown.append("location (could not read the market)")
            possible -= 25
    else:
        unknown.append("location")
        possible -= 25

    # 3. Size (20): acres, or units when zoning density is known
    ar = c.get("acres_range")
    possible += 20
    fit = _in_range(site["acres"], ar)
    if fit is not None:
        pts += 20 * fit
        (reasons if fit == 1 else gaps if fit == 0 else reasons).append(
            f"Size range {_fmt_r(ar, ' ac')} {'fits' if fit == 1 else 'is close to' if fit == 0.5 else 'does not fit'} {site['acres']:g} acres")
    elif c.get("units_range") and site["units_est"]:
        fit = _in_range(site["units_est"], c["units_range"])
        pts += 20 * fit
        (reasons if fit else gaps).append(f"Unit range {_fmt_r(c['units_range'], '')} against about {site['units_est']} units allowed")
    else:
        unknown.append("size")
        possible -= 20

    # 4. Budget (15)
    br = c.get("budget_range")
    possible += 15
    if br and site["price_est"]:
        fit = _in_range(site["price_est"], br, slack=0.25)
        pts += 15 * fit
        (reasons if fit else gaps).append(f"Budget {_fmt_r(br, '', money=True)} against an estimated ${site['price_est'] / 1e6:.1f}M land price")
    else:
        unknown.append("budget" if not br else "budget (no land price estimate)")
        possible -= 15

    # 5. Must-haves and bonuses (10)
    possible += 10
    must = 0.0
    if re.search(r"opportunity zone|\boz\b", text):
        must += 5 if site["oz"] else -5
        (reasons if site["oz"] else gaps).append("Wants Opportunity Zones: " + ("inside one" if site["oz"] else "not in one"))
    if re.search(r"lihtc|tax credit|affordable", text):
        boost = site["qct"] or site["dda"]
        must += 5 if boost else 0
        if boost:
            reasons.append("Tax credit buyer, and the site gets the 30% basis boost (" + ("QCT" if site["qct"] else "DDA") + ")")
    if re.search(r"sewer|utilit", text) and site["sewer_ft"] is not None:
        ok = site["sewer_ft"] <= 1500
        must += 3 if ok else -3
        (reasons if ok else gaps).append(f"Needs sewer: nearest main is {site['sewer_ft']:,.0f} ft away")
    if re.search(r"no flood|flood", text) and site["flood_pct"] is not None:
        ok = (site["flood_pct"] or 0) < 5
        must += 2 if ok else -4
        (reasons if ok else gaps).append("Avoids flood zones: " + ("site is clear" if ok else f"{site['flood_pct']}% in the floodplain"))
    if re.search(r"frontage|traffic|visib|high ?traffic", text) and site["traffic"]:
        ok = site["traffic"] >= 10000
        must += 3 if ok else -2
        (reasons if ok else gaps).append(f"Wants traffic: {site['traffic']:,} cars a day out front")
    pts += max(-10, min(10, must))

    status = str(c.get("status") or "").lower()
    inactive = bool(re.search(r"inactive|closed|dead|do not|dnc|paused|not buying|cold", status))
    score = round(100 * max(0.0, pts) / possible) if possible >= 40 else None
    return {"score": score, "confidence": "high" if possible >= 75 else "medium" if possible >= 50 else "low",
            "reasons": reasons, "gaps": gaps, "unknown": unknown, "inactive": inactive}


def _fmt_r(r, unit, money=False):
    f = (lambda v: f"${v / 1e6:.1f}M" if v >= 1e6 else f"${v / 1e3:.0f}k") if money else (lambda v: f"{v:g}")
    lo, hi = r
    if lo is not None and hi is not None:
        return f"{f(lo)}–{f(hi)}{unit}"
    return (f"{f(lo)}+" if lo is not None else f"up to {f(hi)}") + unit


def cli(a):
    rep = json.load(open(os.path.join(a.dir, "report.json")))
    head, rows = read_table(a.file)
    mapping = guess(head, FIELDS)
    if a.map:
        mapping.update(json.loads(open(a.map).read() if os.path.exists(a.map) else a.map))
    site = site_profile(rep)
    out = []
    for r in rows:
        g = lambda f: r.get(mapping[f]) if f in mapping else None
        name = g("name") or g("company") or g("email")
        if not name:
            continue
        c = {k: g(k) for k in ("name", "company", "email", "phone", "asset", "location", "deal", "zoning", "must", "status", "notes")}
        c["acres_range"] = _pair(g("acres_min"), g("acres_max")) or _range(g("acres"))
        c["units_range"] = _pair(g("units_min"), g("units_max")) or _range(g("units"))
        c["budget_range"] = _pair(g("budget_min"), g("budget_max")) or _range(g("budget"))
        s = score_client(c, site)
        out.append({"name": str(c["name"] or ""), "company": str(c["company"] or ""), "email": str(c["email"] or ""),
                    "phone": str(c["phone"] or ""), **s,
                    "row": {k: str(v) for k, v in r.items() if v not in (None, "")}})
    ranked = sorted(out, key=lambda x: (x["inactive"], -(x["score"] if x["score"] is not None else -1)))
    res = {"report": rep["meta"].get("id"), "site": site, "mapping": mapping,
           "unmapped_columns": [h for h in head if h not in mapping.values()], "clients": len(out), "matches": ranked}
    path = a.out or os.path.join(os.path.dirname(os.path.abspath(a.file)), f"matches-{rep['meta'].get('id')}.json")
    save_json(path, res, indent=1)
    print(json.dumps({"mapping": mapping, "unmapped": res["unmapped_columns"], "site": site}, indent=1, default=str), file=sys.stderr)
    for m in ranked[:15]:
        print(f"{m['score'] if m['score'] is not None else '–':>4}  {m['confidence']:<6} {m['name'][:28]:<28} {m['company'][:24]:<24} "
              f"{'; '.join(m['reasons'])[:110]}{'  INACTIVE' if m['inactive'] else ''}")
    print(f"wrote {path}", file=sys.stderr)


def _pair(lo, hi):
    lo, hi = num(lo), num(hi)
    if lo is None and hi is None:
        return None
    return (lo, hi)
