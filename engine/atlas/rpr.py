"""RPR (Realtors Property Resource) neighborhood data, read from Ethan's signed-in RPR session.

How it is collected (every report, see PLAYBOOK.md, "RPR"):
  1. In the Claude app's built-in browser (the pane where Ethan signed in), open
     https://www.narrpr.com/neighborhoods/details/summary/700<ZIP> for the site's ZIP.
  2. Run atlas/rpr_extract.js there with the javascript tool ("await " + file). It walks Summary, Housing, People and
     Economy and returns JSON. {"signed_out": true} means the sign-in lapsed: ask Ethan to sign in again, every time.
  3. Save the JSON as reports/<id>/rpr.json, then `python3 -m atlas rpr reports/<id>` and merge research-rpr.json.

Passwords are never typed or stored by Claude. RPR's API is for MLS partners only, so this reads the pages.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import date

SECTION = "market_now"


def _num(s):
    if s in (None, "", "–", "-"):
        return None
    m = re.match(r"^([+-]?)\$?([\d,.]+)([KMB%]?)$", str(s).strip())
    if not m:
        return None
    v = float(m.group(2).replace(",", ""))
    v *= {"K": 1e3, "M": 1e6, "B": 1e9}.get(m.group(3), 1)
    return -v if m.group(1) == "-" else v


def _card(d, page, title, stat):
    for c in d["pages"].get(page, {}).get("cards", []):
        if (title is None or c.get("title") == title) and stat in c.get("stats", {}):
            return c["stats"][stat][0], c.get("month"), (c["stats"][stat][1] if len(c["stats"][stat]) > 1 else None)
    return None, None, None


def to_research(d: dict) -> dict:
    read = d.get("read") or date.today().isoformat()
    area = d.get("area") or d.get("zip")
    zip_ = d.get("zip")
    hp = d["pages"].get("housing", {})
    cols = hp.get("cols") or d["pages"].get("people", {}).get("cols") or [zip_, "County", "State", "USA"]
    sold, month, _ = _card(d, "housing", "Sold Listings", "Median Sold Price")
    if not sold:
        sold, month, _ = _card(d, "summary", None, "Median Sold Price")
    n_sold = _card(d, "housing", "Sold Listings", "# of Properties")[0]
    s2l = _card(d, "housing", "Sold Listings", "Sold to List Price %")[0] or _card(d, "summary", None, "Sold to List Price %")[0]
    dom = _card(d, "housing", "Sold Listings", "Median Days in RPR")[0] or _card(d, "summary", None, "Median Days in RPR")[0]
    ppsf = _card(d, "housing", "Sold Listings", "Median $/Sqft")[0]
    mos = _card(d, "housing", "Months Supply of Inventory", "Months Supply of Inv.")[0] or _card(d, "summary", None, "Months of Inventory")[0]
    mos12 = _card(d, "housing", "Months Supply of Inventory", "12 Month Change")[0]
    act = _card(d, "housing", "Active Listings", "# of Properties")[0]
    act_p = _card(d, "housing", "Active Listings", "Median List Price")[0]
    act_dom = _card(d, "housing", "Active Listings", "Median Days in RPR")[0]
    pend = _card(d, "housing", "Pending Listings", "# of Properties")[0]
    newl = _card(d, "housing", "New Listings", "# of Properties")[0]
    est, est_m, _ = _card(d, "summary", "Median Estimated Property Value", "Median Estimated Value")
    est12 = _card(d, "summary", "Median Estimated Property Value", "12 Month Change")[0]
    ms = _num(mos)
    kind = "a seller's market" if ms is not None and ms < 4 else "a balanced market" if ms is not None and ms <= 6 else "a buyer's market" if ms is not None else None
    if sold and ms is not None:
        head = f"Homes in {zip_} sell for a median {sold} in {dom} days, with {ms:.1f} months of supply"
    elif sold:
        head = f"Homes in {zip_} sell for a median {sold}"
    else:
        head = f"RPR market data for {area}"
    summary = (f"What the MLS shows right now for {area}, {month or 'latest month'}, all home types. "
               + (f"Under 4 months of supply is {kind}; " if kind == "a seller's market" else f"This reads as {kind}; " if kind else "")
               + "the comparison table puts the ZIP beside the county, state and country.")
    metrics = [m for m in [
        {"label": f"Median sold price, {month}" if month else "Median sold price", "value": sold} if sold else None,
        {"label": "Sold to list price", "value": s2l} if s2l else None,
        {"label": "Median days to sell", "value": dom} if dom else None,
        {"label": "Months of supply", "value": mos} if mos else None,
        {"label": "Active listings", "value": act} if act else None,
        {"label": "Median sold per sq ft", "value": ppsf} if ppsf else None,
    ] if m]
    chart = None
    hv = (hp.get("table") or {}).get("Median Estimated Home Value")
    if hv and sum(1 for x in hv if _num(x)) >= 3:
        chart = {"label": "Median home value, RPR estimate", "unit": "$",
                 "items": [{"label": c, "value": _num(v)} for c, v in zip(cols, hv) if _num(v)]}
    rows = []
    want = [("housing", "Median Estimated Home Value", "Median home value (RPR estimate)"), ("housing", "Est. Home Value 12-Mo. Change", "Home value, 12-month change"),
            ("housing", "Median List Price", "Median list price"), ("housing", "List Price 12-Month Change", "List price, 12-month change"),
            ("housing", "Own", "Owner-occupied"), ("housing", "Rent", "Renter-occupied"), ("housing", "Median Home Age", "Median home age, years"),
            ("people", "Population", "Population"), ("people", "Pop Change since 2020", "Population change since 2020"), ("people", "Median Age", "Median age"),
            ("economy", "Median Household Income", "Median household income"), ("economy", "Income Per Capita", "Income per person"),
            ("economy", "Unemployment Rate", "Unemployment rate")]
    for page, key, label in want:
        v = d["pages"].get(page, {}).get("table", {}).get(key)
        if v and any(x not in ("–", "") for x in v):
            rows.append([label] + list(v))
    tables = [{"title": f"{zip_} beside the county, state and country", "columns": ["", *cols], "numeric": [1, 2, 3, 4], "rows": rows}] if rows else []
    pts = []
    if act and act_p:
        pts.append(f"{act} homes are listed now at a median {act_p}" + (f", on the market a median {act_dom} days." if act_dom else "."))
    if est and est12:
        pts.append(f"RPR's median estimated value is {est} ({est_m}), {est12} over 12 months.")
    if mos12:
        pts.append(f"Months of supply changed {mos12} over the last 12 months.")
    if pend and n_sold:
        pts.append(f"{pend} homes were pending and {n_sold} sold in {month}.")
    pts.append("RPR draws on the MLS (listings, sales, days on market) and public records; demographic rows are Census estimates as RPR shows them.")
    src = [{"name": f"RPR {zip_} {p.title()}", "url": d["pages"][p]["url"], "asOf": read} for p in ("summary", "housing", "people", "economy") if p in d["pages"]]
    sec = {"status": "done", "headline": head, "summary": summary, "metrics": metrics, "tables": tables, "points": pts, "sources": src, "method": "atlas rpr"}
    if chart:
        sec["chart"] = chart
    return {SECTION: sec}


def cli(a):
    p = a.file or os.path.join(a.dir, "rpr.json")
    if not os.path.exists(p):
        print(f"No {p}. Collect it from the signed-in RPR tab first (see atlas/rpr.py).", file=sys.stderr)
        sys.exit(2)
    d = json.load(open(p))
    if d.get("signed_out"):
        print("RPR is signed out. Ask Ethan to sign in to RPR in the Claude app's browser, then collect again.", file=sys.stderr)
        sys.exit(3)
    out = to_research(d)
    op = os.path.join(a.dir, "research-rpr.json")
    json.dump(out, open(op, "w"), indent=1)
    print(json.dumps(out[SECTION]["metrics"], indent=1))
    print(f"wrote {op}. Merge with: python3 -m atlas merge {a.dir} {op}", file=sys.stderr)
