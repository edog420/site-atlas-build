"""Run a report: resolve the site, run the chosen modules in parallel, write report.json and map images."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout, as_completed

from . import mod_area, mod_buildable, mod_contacts, mod_dev, mod_econ, mod_extra, mod_more, mod_owners, mod_site, mod_streetview, mod_terrain
from .derive import DERIVED, derive
from .check import main as check_main, run_checks
from .core import FetchError, now_iso, save_json
from .insights import build as build_insights
from .locate import US_STATES, load_county, load_state, resolve, supported_states
from .maps import MapSet, make_thumb
from .reliability import annotate

VERSION = "1.0"

# id: (group, title, function, which project types get it by default)
ALL = "multifamily single-family mixed-use commercial land industrial".split()
CATALOG = {
    "overview":     ("Site", "Parcel and ownership", mod_site.overview, ALL),
    "jurisdiction": ("Site", "Jurisdiction", mod_site.jurisdiction, ALL),
    "zoning":       ("Site", "Zoning and overlays", mod_site.zoning, ALL),
    "topography":   ("Site", "Topography and slope", mod_site.topography, ALL),
    "streetview":   ("Site", "Street view", mod_streetview.streetview, ALL),
    "terrain":      ("Site", "3D terrain", mod_terrain.terrain, ALL),
    "buildable":    ("Site", "Where to build", mod_buildable.buildable, ALL),
    "flood":        ("Site", "Flood zones", mod_site.flood, ALL),
    "water":        ("Site", "Streams and wetlands", mod_site.water, ALL),
    "soils":        ("Site", "Soils", mod_site.soils, ALL),
    "utilities":    ("Site", "Water and sewer", mod_site.utilities, ALL),
    "hazards":      ("Site", "Natural hazard risk", mod_site.hazards, ALL),
    "environment":  ("Site", "Environmental sites", mod_site.environment, ALL),
    "watershed":    ("Site", "Water supply watershed", mod_site.watershed, ALL),
    "power":        ("Site", "Electric service and power lines", mod_site.power, ALL),
    "habitat":      ("Site", "Critical habitat", mod_site.habitat, ALL),
    "incentives":   ("Site", "Opportunity Zone, QCT and DDA", mod_site.incentives, ALL),
    "neighbors":    ("Site", "Adjoining owners", mod_owners.neighbors, ALL),
    "holdings":     ("Site", "Owner's other land", mod_owners.holdings, ALL),
    "owner_contacts": ("Site", "Owner contacts", mod_contacts.contacts, ALL),
    "sales":        ("Market", "Recorded sales nearby", mod_site.sales, ALL),
    "demographics": ("People", "Demographics (2, 5, 10 miles)", mod_area.demographics, ALL),
    "growth":       ("People", "Growth and migration", mod_area.growth, ALL),
    "housing":      ("Market", "Home values, rents and permits", mod_area.housing_market, ALL),
    "jobs":         ("Market", "Jobs and industries", mod_area.jobs, ALL),
    "economy":      ("Market", "Listings, prices, income and rates", mod_econ.economy, ALL),
    "hud_rents":    ("Market", "Fair Market Rents and income limits", mod_econ.hud_rents, ALL),
    "traffic":      ("Location", "Traffic counts (AADT)", mod_area.traffic, ALL),
    "nearby":       ("Location", "Shops, groceries and restaurants", mod_area.nearby, ALL),
    "access":       ("Location", "Hospitals, airports and cities", mod_area.access, ALL),
    "schools":      ("Location", "Schools", mod_area.schools, "multifamily single-family mixed-use land".split()),
    "outdoors":     ("Location", "Parks, greenways and places", mod_area.outdoors, ALL),
    "walkability":  ("Location", "Walkability", mod_area.walkability, ALL),
    "grocery":      ("Location", "Grocery stores", mod_more.grocery, ALL),
    "broadband":    ("Site", "Broadband internet", mod_more.broadband, ALL),
    "landcover":    ("Site", "Land cover and change", mod_more.landcover, ALL),
    "historic":     ("Site", "Historic places", mod_more.historic, ALL),
    "sewer_plants": ("Site", "Sewer treatment plants", mod_extra.sewer_plants, ALL),
    "slide_risk":   ("Site", "Landslide and debris-flow models", mod_extra.slide_risk, ALL),
    "grid_capacity": ("Site", "Grid capacity for new generation", mod_extra.grid_capacity, ALL),
    "rail":         ("Location", "Rail lines", mod_extra.rail, ALL),
    "road_projects": ("Location", "Planned road projects (state DOT)", mod_extra.road_projects, ALL),
    "rezonings":    ("Site", "Rezonings and hearings nearby", mod_dev.rezonings, ALL),
    "permits":      ("Market", "Building permits nearby", mod_dev.permits, ALL),
    "apt_trends":   ("Market", "Apartment vacancy and absorption", mod_dev.apt_trends, ["multifamily", "mixed-use", "land"]),
}

# Modules that read other modules' results (ctx["results"]): run after the parallel pass, in this order.
AFTER = ["buildable", "owner_contacts"]  # buildable reads the flood, water and power answers from the cache

# Research sections Claude completes with the web (see PLAYBOOK.md). Listed here so the page knows the order.
RESEARCH = {
    "zoning_rules":  ("Site", "Allowed uses, density, height and setbacks", ALL),
    "utilities_providers": ("Site", "Utility providers and capacity", ALL),
    "apartment_comps": ("Market", "Apartment comps: rent, vacancy, class", ["multifamily", "mixed-use"]),
    "home_comps":    ("Market", "New home communities: prices", ["single-family", "mixed-use", "land"]),
    "market_now":    ("Market", "Housing market now (RPR)", ALL),
    "absorption":    ("Market", "Absorption", ["multifamily", "single-family", "mixed-use"]),
    "pipeline":      ("Market", "New and planned developments", ALL),
    "land_comps":    ("Market", "Land sales", ALL),
    "employers":     ("Market", "Top employers", ALL),
    "school_ratings": ("Location", "School ratings", ["multifamily", "single-family", "mixed-use"]),
    "news":          ("Story", "News and rankings", ALL),
    "story":         ("Story", "Why this site works", ALL),
}


TYPE_ALIASES = {
    "multifamily": "multifamily", "apartments": "multifamily", "apartment": "multifamily", "mf": "multifamily",
    "build-to-rent": "multifamily", "btr": "multifamily", "senior-housing": "multifamily",
    "single-family": "single-family", "single-family-lots": "single-family", "sfr": "single-family", "sf": "single-family",
    "lots": "single-family", "subdivision": "single-family", "townhomes": "single-family", "townhouses": "single-family",
    "mixed-use": "mixed-use", "mixed": "mixed-use",
    "commercial": "commercial", "retail": "commercial", "office": "commercial", "hospitality": "commercial", "hotel": "commercial",
    "self-storage": "commercial", "storage": "commercial", "medical-office": "commercial",
    "industrial": "industrial", "flex": "industrial", "warehouse": "industrial", "logistics": "industrial",
    "land": "land",
}


def norm_type(t: str) -> str:
    """Any project type a person or the hub sends (single_family, "mixed use", retail, townhomes...) -> one the engine runs."""
    k = re.sub(r"[\s_]+", "-", (t or "multifamily").strip().lower())
    if k not in TYPE_ALIASES:
        raise SystemExit(f"atlas run: unknown --type '{t}'. Use one of: {', '.join(ALL)} "
                         f"(also accepted: {', '.join(sorted(k for k in TYPE_ALIASES if k not in ALL))}).")
    return TYPE_ALIASES[k]


def default_modules(ptype: str) -> list[str]:
    return [k for k, v in CATALOG.items() if ptype in v[3]]


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60]


def run(args) -> str:
    t0 = time.time()
    args.type_asked = (args.type or "multifamily").strip().lower().replace("_", "-")
    args.type = norm_type(args.type)
    st = (args.state or "").strip().upper()
    if st in US_STATES.values():
        st = next(k for k, v in US_STATES.items() if v == st)
    if len(st) > 2:
        st = next((k for k, v in US_STATES.items() if v.upper() == st), st)
    if st not in US_STATES:
        raise SystemExit(f"atlas run: '{args.state}' is not a US state. Use the two-letter code, like NC, SC or TN.")
    if st not in supported_states():
        print(f"Note: {US_STATES[st]} has no state registry yet ({', '.join(sorted(supported_states()))} do). Parcel lookup may fail; "
              "add the state's parcel layer to registry/_state.json (see PLAYBOOK.md, step 3).", file=sys.stderr)
    args.state = st
    if args.pin and not args.county:
        raise SystemExit("atlas run: a parcel number needs its county too, like --county Henderson.")
    if not args.pin and not args.address:
        raise SystemExit("atlas run: give --pin (with --county) or --address.")
    print(f"Finding the site in {US_STATES[st]}…", file=sys.stderr)
    try:
        site = resolve(pins=args.pin, address=args.address, county=args.county or "", state=args.state)
    except FetchError as e:
        raise SystemExit(f"atlas run: {e}")
    rid = args.id or f"{slug(site['label'])}-{time.strftime('%Y%m%d')}"
    out = os.path.join(args.out, rid)
    os.makedirs(out, exist_ok=True)
    mods = default_modules(args.type) if args.modules in (None, "", "default") else list(CATALOG) if args.modules == "all" else args.modules.split(",")
    mods = [m for m in mods if m in CATALOG]
    if "overview" not in mods:
        mods.insert(0, "overview")
    ctx = {"site": site, "reg": load_county(site["state"], site["county"]), "st": load_state(site["state"]), "maps": MapSet(out), "type": args.type, "dir": out,
           "buildable_rules": getattr(args, "buildable", None)}
    results = {}
    def go(m):
        s = time.time()
        try:
            r = CATALOG[m][2](ctx)
        except Exception as e:
            r = {"status": "error", "data": {}, "sources": [], "note": f"{type(e).__name__}: {e}"}
            if args.verbose:
                traceback.print_exc()
        r["ms"] = round((time.time() - s) * 1000)
        return m, r
    print(f"Site: {site['label']} ({site['county']} County, {site['state']}), {site.get('acres_gis')} ac. Running {len(mods)} modules…", file=sys.stderr)
    # Start the slowest modules first so they never wait in the queue.
    SLOW = ["access", "outdoors", "water", "flood", "topography", "nearby", "utilities", "schools", "demographics", "traffic", "overview"]
    mods.sort(key=lambda m: SLOW.index(m) if m in SLOW else len(SLOW))
    # A slow federal server must never hold the whole report: modules still running after the budget are marked and skipped.
    budget = getattr(args, "budget", None) or 300
    ex = ThreadPoolExecutor(max_workers=args.workers)
    futs = {ex.submit(go, m): m for m in mods if m not in AFTER}
    try:
        for f in as_completed(futs, timeout=budget):
            m, r = f.result()
            results[m] = r
            print(f"  {r['status']:<11} {m:<13} {r['ms'] / 1000:5.1f}s  {r.get('note') or ''}", file=sys.stderr)
    except FuturesTimeout:
        for m in futs.values():
            if m not in results:
                results[m] = {"status": "error", "data": {}, "sources": [], "ms": budget * 1000,
                              "note": f"The source did not answer within {budget // 60} minutes. Run `atlas refresh` with this module later."}
                print(f"  timed out   {m}", file=sys.stderr)
    ex.shutdown(wait=False, cancel_futures=True)
    ctx["results"] = results
    for m in [m for m in AFTER if m in mods]:
        m, r = go(m)
        results[m] = r
        print(f"  {r['status']:<11} {m:<13} {r['ms'] / 1000:5.1f}s  {r.get('note') or ''}", file=sys.stderr)
    def _by():
        try:
            from .sync import install
            return install()
        except Exception:
            return None
    research = {k: {"group": g, "title": t, "status": "todo"} for k, (g, t, types) in RESEARCH.items() if args.type in types}
    report = {
        "meta": {"id": rid, "engine": VERSION, "created": now_iso(), "project_type": args.type, "project_type_asked": args.type_asked, "title": args.title or site["label"],
                 "subtitle": f"{site['county']} County, {site['state']}", "seconds": round(time.time() - t0), "by": _by()},
        "site": {k: v for k, v in site.items() if k != "parcels"},
        "catalog": {k: {"group": v[0], "title": v[1]} for k, v in CATALOG.items() if k in mods},
        "sections": {m: results[m] for m in mods if m in results},
        "research": research,
        "maps": ctx["maps"].maps,
        "registry": {"county_known": bool(ctx["reg"]) and not ctx["reg"].get("auto"), "auto": ctx["reg"].get("auto"), "county": site["county"], "state": site["state"]},
    }
    derive(report)  # yield and land budget, from the sections above
    if "site" in ctx["maps"].maps:
        make_thumb(out, ctx["maps"].maps["site"], site.get("rings"))
    report["insights"] = build_insights(report)
    annotate(report)
    save_json(os.path.join(out, "report.json"), report, separators=(",", ":"))
    zd = ((report["sections"].get("zoning") or {}).get("data") or {}).get("district") or {}
    if zd.get("ordinance_pdf"):  # the ordinance's own allowed-use and density charts, when the registry knows where they are
        try:
            from . import ordinance
            pg = zd.get("ordinance_pages") or {}
            ordinance.build(out, zd["ordinance_pdf"], pg.get("uses"), pg.get("density"), None, zd.get("ordinance_title"))
        except Exception as e:
            print(f"  ordinance charts: {type(e).__name__}: {e} (run `atlas ordinance` in the research step)", file=sys.stderr)
    print(f"Done in {time.time() - t0:.0f}s → {out}/report.json", file=sys.stderr)
    return out


def merge(args):
    """Merge research JSON (from Claude) into report.json. Keys match RESEARCH; each value {status, data, sources, note}."""
    p = os.path.join(args.dir, "report.json")
    with open(p) as f:
        rep = json.load(f)
    with open(args.file) as f:
        add = json.load(f)
    for k, v in add.items():
        if k in ("story",) or k in rep.get("research", {}) or k in RESEARCH:
            base = rep.setdefault("research", {}).get(k, {"group": RESEARCH.get(k, ("Story", k))[0], "title": RESEARCH.get(k, ("", k))[1]})
            base.update(v)
            base.setdefault("status", "done")
            rep["research"][k] = base
        elif k == "sections_patch":  # owner edits to engine sections
            for sk, sv in v.items():
                rep["sections"].setdefault(sk, {}).setdefault("data", {}).update(sv)
        elif k == "meta":
            rep["meta"].update(v)
    rep["meta"]["updated"] = now_iso()
    derive(rep)
    rep["insights"] = build_insights(rep)
    annotate(rep)
    rep["checks"] = run_checks(rep)
    save_json(p, rep, separators=(",", ":"))
    print("merged", list(add), file=sys.stderr)
    c = rep["checks"]
    print(f"checks: {len(c['errors'])} errors, {len(c['warnings'])} warnings", file=sys.stderr)
    for e in c["errors"]:
        print("  ERROR", e["where"], e["issue"], file=sys.stderr)
    for w in c["warnings"]:
        print("  warn ", w["where"], w["issue"], file=sys.stderr)


def refresh(args):
    """Re-run some engine modules on an existing report (keeps research and the story)."""
    p = os.path.join(args.dir, "report.json")
    with open(p) as f:
        rep = json.load(f)
    site = dict(rep["site"]); site.setdefault("parcels", (rep.get("sections", {}).get("overview", {}).get("data") or {}).get("parcels") or [])
    mods = [m for m in args.modules.split(",") if m in CATALOG and m != "overview"]
    mods.sort(key=lambda m: AFTER.index(m) + 1 if m in AFTER else 0)  # contacts last: it reads the fresh neighbors
    ms = MapSet(args.dir); ms.maps = rep.get("maps", {})
    ctx = {"site": site, "reg": load_county(site["state"], site["county"]), "st": load_state(site["state"]), "maps": ms, "type": rep["meta"].get("project_type", "multifamily"),
           "results": rep["sections"], "dir": args.dir, "research": rep.get("research"),
           # keep the rules this report was run with unless new ones are given
           "buildable_rules": getattr(args, "buildable", None) or ((rep["sections"].get("buildable") or {}).get("data") or {}).get("rules")}
    for m in mods:
        s = time.time()
        old = [x["file"] for x in ms.maps.get(m, {}).get("layers", [])]
        try:
            r = CATALOG[m][2](ctx)
        except Exception as e:
            r = {"status": "error", "data": {}, "sources": [], "note": f"{type(e).__name__}: {e}"}
        r["ms"] = round((time.time() - s) * 1000)
        if (r["status"] == "error" or (m == "streetview" and r["status"] != "done")) and rep["sections"].get(m, {}).get("status") == "done":
            print(f"  kept old   {m:<13} ({r['note']})", file=sys.stderr)
            continue
        rep["sections"][m] = r
        rep.setdefault("catalog", {})[m] = {"group": CATALOG[m][0], "title": CATALOG[m][1]}
        new = {x["file"] for x in ms.maps.get(m, {}).get("layers", [])}
        for f in old:
            if f not in new and os.path.exists(os.path.join(args.dir, f)):
                os.remove(os.path.join(args.dir, f))
        print(f"  {r['status']:<11} {m:<13} {r['ms'] / 1000:5.1f}s  {r.get('note') or ''}", file=sys.stderr)
    rep["maps"] = ms.maps
    rep["meta"]["updated"] = now_iso()
    derive(rep)
    rep["insights"] = build_insights(rep)
    annotate(rep)
    rep["checks"] = run_checks(rep)
    save_json(p, rep, separators=(",", ":"))
    c = rep["checks"]
    print(f"checks: {len(c['errors'])} errors, {len(c['warnings'])} warnings", file=sys.stderr)
    # the published PDF must match the page: re-print it (and bring the page up to the current template)
    if not getattr(args, "no_pdf", False) and os.path.exists(os.path.join(args.dir, "report.pdf")):
        code = render_pdf(args.dir)
        print("pdf: " + ("updated report.pdf" if code == 0 else f"render failed (exit {code}); run `atlas pdf` again"), file=sys.stderr)


def render_pdf(d):
    """Copy the current report template into d and print report.pdf from it. Returns the renderer's exit code."""
    import subprocess
    tpl = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "web", "report", "index.html")
    if os.path.exists(tpl):
        shutil.copy(tpl, os.path.join(d, "index.html"))  # print from the current template
        shutil.copytree(os.path.join(os.path.dirname(tpl), "lib"), os.path.join(d, "lib"), dirs_exist_ok=True)  # PDF button and Files tab libraries
    js = os.path.join(os.path.dirname(tpl), "..", "..", "scripts", "render_pdf.js")
    code = subprocess.call(["node", os.path.normpath(js), d])
    if code:
        return code
    from .pdfqa import report as pdf_qa  # look at the printed street view page and match every photo
    print("pdf check:", file=sys.stderr)
    return pdf_qa(d)


def catalog(_args):
    print(json.dumps({"engine": {k: {"group": g, "title": t, "default_for": d} for k, (g, t, _, d) in CATALOG.items()},
                      "derived": {k: {"group": g, "title": t} for k, (g, t, _) in DERIVED.items()},
                      "research": {k: {"group": g, "title": t, "default_for": d} for k, (g, t, d) in RESEARCH.items()}}, indent=1))


def _main(argv=None):
    global _ARGS
    ap = argparse.ArgumentParser(prog="atlas")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="build a report")
    r.add_argument("--pin", nargs="*", help="one or more parcel numbers")
    r.add_argument("--address")
    r.add_argument("--county", default="")
    r.add_argument("--state", required=True)
    r.add_argument("--type", default="multifamily", help=f"{', '.join(ALL)}; also single_family, retail, office, townhomes, self-storage and more")
    r.add_argument("--modules", default="default", help="default, all, or comma list")
    r.add_argument("--title")
    r.add_argument("--id")
    r.add_argument("--out", default="reports")
    r.add_argument("--workers", type=int, default=12)
    r.add_argument("--budget", type=int, default=300, help="seconds to wait for all modules before skipping stragglers")
    r.add_argument("--buildable", help='where-to-build rules over the defaults, e.g. "setback=40,buffer=50,slope=20,steep=25,width=40,pad=0.25"')
    r.add_argument("-v", "--verbose", action="store_true")
    m = sub.add_parser("merge", help="merge research JSON into a report")
    m.add_argument("dir"); m.add_argument("file")
    sub.add_parser("catalog", help="list modules")
    rf = sub.add_parser("refresh", help="re-run engine modules on an existing report")
    rf.add_argument("dir"); rf.add_argument("--modules", required=True, help="comma list")
    rf.add_argument("--no-pdf", action="store_true", help="skip re-printing report.pdf")
    rf.add_argument("--buildable", help="where-to-build rules, as for run")
    oc = sub.add_parser("contacts", help="look up phones and emails for the site owner and the largest neighbors")
    oc.add_argument("dir")
    oc.add_argument("--manual", help="JSON of contacts read off a people-finder page: {owner or person: {phones, emails, source}}")
    oc.add_argument("--max", type=int, default=None, help="owners looked up per paid source (default 12, or ATLAS_CONTACTS_MAX)")
    oc.add_argument("--no-paid", action="store_true", help="links and manual finds only: no paid lookups")
    c = sub.add_parser("check", help="verify sources and figures in a report")
    c.add_argument("dir")
    mm = sub.add_parser("mls", help="read an MLS export (CSV or Excel) into comps for a report")
    mm.add_argument("dir"); mm.add_argument("file"); mm.add_argument("--map", help="JSON column mapping to override the guess")
    mm.add_argument("--miles", type=float, default=5.0)
    rp = sub.add_parser("rpr", help="turn RPR neighborhood data (read from the signed-in RPR tab) into a research section")
    rp.add_argument("dir"); rp.add_argument("file", nargs="?", help="rpr.json (default: <dir>/rpr.json)")
    cp = sub.add_parser("comps", help="find and score apartment, new-home and land comps for a report")
    cp.add_argument("dir"); cp.add_argument("--obs", help="observations JSON from web research (see atlas/comps.py)")
    cp.add_argument("--miles", type=float, default=7.0, help="search radius for apartments and communities")
    cp.add_argument("--land-miles", type=float, default=10.0, help="search radius for land sales")
    cp.add_argument("--months", type=int, default=36, help="how far back to take land sales")
    cp.add_argument("--units", type=float, help="planned units (default: unit yield from the report)")
    cp.add_argument("--class", dest="klass", help="target class A, B or C (default A, new construction)")
    cp.add_argument("--product", help="garden, midrise, townhome, btr or senior (default garden)")
    cl = sub.add_parser("match", help="rank clients from any spreadsheet against a report")
    cl.add_argument("dir"); cl.add_argument("file"); cl.add_argument("--map", help="JSON column mapping to override the guess")
    cl.add_argument("--out", help="where to write matches.json (default: next to the clients file)")
    sl = sub.add_parser("slim", help="re-encode a report's large map overlays as WebP and update report.json")
    sl.add_argument("dir")
    pd = sub.add_parser("pdf", help="render the report to a vector PDF (report.pdf) from its print styles, then check the street view page by eye")
    pd.add_argument("dir")
    sv = sub.add_parser("streetview", help="capture Google Street View in the Claude app's browser: plan, faces, import (see PLAYBOOK.md)")
    sv.add_argument("step", choices=["plan", "faces", "import"]); sv.add_argument("dir")
    sv.add_argument("--pano"); sv.add_argument("--at", help="LAT,LON of the panorama (from the Google Maps address bar)")
    sv.add_argument("--road"); sv.add_argument("--captured", default="", help="capture date as Google shows it, like Feb 2026")
    sv.add_argument("files", nargs="*", help="import: the four screenshots, in the order faces printed")
    ed = sub.add_parser("edition", help="make a locked client copy of a report, with the owner's customization baked in")
    ed.add_argument("dir"); ed.add_argument("--client", required=True)
    ed.add_argument("--custom", help="the working report's custom/report db doc, saved as JSON")
    ed.add_argument("--name", help="folder name under editions/ (default: from the client name)")
    ed.add_argument("--pdf", action="store_true", help="also render report.pdf from the locked layout")
    ed.add_argument("--keep-contacts", action="store_true", help="keep the owner contacts section (left out of client copies by default)")
    ob = sub.add_parser("onboard", help="find a new county's open GIS layers (zoning, sales, utilities) and write registry/auto/<st>-<county>.json")
    ob.add_argument("--county", required=True); ob.add_argument("--state", required=True); ob.add_argument("--budget", type=float, default=150)
    pc = sub.add_parser("parcels-cache", help="save a local copy of the statewide parcel layer for our counties (used when the state host is down); refresh monthly")
    pc.add_argument("state"); pc.add_argument("counties", nargs="*", help="default: every county with a registry file")
    zc = sub.add_parser("zoning-cache", help="save a copy of every registry zoning layer (used when a town's GIS is down); refresh weekly")
    zc.add_argument("files", nargs="*", help="registry files like nc-buncombe (default: all)")
    od = sub.add_parser("ordinance", help="put the zoning ordinance's allowed-use and density charts in a report (see engine/atlas/ordinance.py)")
    od.add_argument("dir"); od.add_argument("--pdf", help="the ordinance: a PDF URL or file, or an HTML code page")
    od.add_argument("--uses", help="pages of the allowed-use table, like 33-39 (found from the text when left out)")
    od.add_argument("--density", help="pages of the density / dimensional table, like 40-43")
    od.add_argument("--district", help="district to shade (default: the report's zoning district)")
    od.add_argument("--title", help="the ordinance's name, like 'Buncombe County Zoning Ordinance'")
    od.add_argument("--none", metavar="WHY", help="record that the ordinance has no such charts")
    dr = sub.add_parser("doctor", help="check this project's setup: Python, packages, keys, network access")
    dr.add_argument("--quick", action="store_true", help="skip the network test")
    br = sub.add_parser("brand", help="set the firm branding every open report and the hub follow live (hub/brand.json)")
    br.add_argument("--logo", help="logo image (PNG, JPEG or WebP)"); br.add_argument("--firm"); br.add_argument("--accent", help="#rrggbb")
    br.add_argument("--clear-logo", action="store_true")
    hb = sub.add_parser("hub", help="update the owner's hub")
    hs = hb.add_subparsers(dest="hub_cmd", required=True)
    x = hs.add_parser("add"); x.add_argument("dir"); x.add_argument("--url"); x.add_argument("--slug")
    x = hs.add_parser("edition"); x.add_argument("id"); x.add_argument("--client", required=True); x.add_argument("--url", required=True); x.add_argument("--slug")
    x = hs.add_parser("views"); x.add_argument("id"); x.add_argument("file"); x.add_argument("--copy", help="client name of the locked copy these reads came from")
    hs.add_parser("sync-list", help="list every report and client copy artifact to read views from")
    hm = hs.add_parser("map", help="redraw the region map and each site's close-up map")
    hm.add_argument("--force", action="store_true", help="redraw even when nothing moved")
    x = hs.add_parser("matches"); x.add_argument("id"); x.add_argument("file"); x.add_argument("--picks")
    x = sub.add_parser("sync", help="keep every install a one-to-one copy through the shared private repo (see engine/atlas/sync.py)")
    x.add_argument("--name", help="name this install once, e.g. ethan or client"); x.add_argument("--status", action="store_true", help="merge and report, push nothing")
    st = sub.add_parser("site", help="the reports website: one link per client, every visit counted (see engine/atlas/site.py)")
    ss = st.add_subparsers(dest="site_cmd", required=True)
    x = ss.add_parser("setup"); x.add_argument("--domain"); x.add_argument("--project", default="impact-site-reports")
    x = ss.add_parser("add"); x.add_argument("dir"); x.add_argument("--client", required=True); x.add_argument("--custom")
    x = ss.add_parser("off"); x.add_argument("which", help="a link token or a client name")
    ss.add_parser("deploy"); ss.add_parser("views"); ss.add_parser("list"); ss.add_parser("live")
    a = _ARGS = ap.parse_args(argv)
    d = getattr(a, "dir", None)
    if d and a.cmd != "run" and not os.path.exists(os.path.join(d, "report.json")):
        near = sorted(x for x in os.listdir(os.path.dirname(os.path.abspath(d)) or ".") if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(d)), x, "report.json"))) \
            if os.path.isdir(os.path.dirname(os.path.abspath(d))) else []
        hint = f" Reports here: {', '.join(near[:8])}." if near else " Build one first with `python3 -m atlas run ...`."
        raise SystemExit(f"atlas {a.cmd}: no report at {d} (looked for {os.path.join(d, 'report.json')}).{hint}")
    for f in (getattr(a, "file", None), getattr(a, "obs", None)):
        if f and f != "live" and not os.path.exists(f):
            raise SystemExit(f"atlas {a.cmd}: file not found: {f}")
    if a.cmd == "zoning-cache":
        from . import zoning_cache
        res = zoning_cache.build_all(a.files or None)
        bad = [u for u, v in res.items() if isinstance(v, str)]
        print(json.dumps({"layers": len(res), "saved": len(res) - len(bad), "failed": bad}, indent=1))
        return
    if a.cmd == "parcels-cache":
        from . import parcel_cache
        from .locate import REG_DIR, load_state
        st = a.state.upper()
        names = a.counties or sorted({f[len(st) + 1:-5].replace("-", " ").title() for f in os.listdir(REG_DIR) if f.startswith(st.lower() + "-") and f.endswith(".json")})
        sp = load_state(st).get("parcels")
        if not sp:
            sys.exit(f"No statewide parcel layer for {st}")
        print(json.dumps(parcel_cache.build(st, names, sp), indent=1))
        print(f"Saved to {parcel_cache.db_path(st)}")
        return
    if a.cmd == "onboard":
        from .locate import REG_DIR
        from .onboard import onboard
        reg, path = onboard(a.state.upper(), a.county, REG_DIR, budget=a.budget)
        print(f"Wrote {path}" if reg else "County not found.")
        return 0 if reg else 1
    if a.cmd == "doctor":
        from .doctor import main as doctor_main
        sys.exit(doctor_main(["--quick"] if a.quick else []))
    if a.cmd == "hub":
        from .hub import cli as hub_cli
        return hub_cli(a)
    if a.cmd == "sync":
        from .sync import cli as sync_cli
        return sync_cli(a)
    if a.cmd == "site":
        from .site import cli as site_cli
        return site_cli(a)
    if a.cmd == "edition":
        from .edition import cli as edition_cli
        return edition_cli(a)
    if a.cmd == "brand":
        from .hub import brand_cli
        return brand_cli(a)
    if a.cmd == "slim":
        from .core import compress_image
        rp = os.path.join(a.dir, "report.json")
        with open(rp) as f:
            rep = json.load(f)
        saved = 0
        for m in (rep.get("maps") or {}).values():
            for layer in m.get("layers", []):
                f = os.path.join(a.dir, layer.get("file", ""))
                if f.endswith(".png") and os.path.exists(f):
                    with open(f, "rb") as fh:
                        b = fh.read()
                    nb, ext = compress_image(b)
                    if ext == "webp":
                        with open(f[:-4] + ".webp", "wb") as fh:
                            fh.write(nb)
                        layer["file"] = layer["file"][:-4] + ".webp"
                        saved += len(b) - len(nb)
        save_json(rp, rep, separators=(",", ":"))
        print(f"slim: saved {saved // 1024} KB")
        sys.exit(0)
    if a.cmd == "pdf":
        sys.exit(render_pdf(a.dir))
    if a.cmd == "check":
        sys.exit(check_main(a.dir))
    if a.cmd == "streetview":
        from . import mod_streetview as msv
        if a.step == "plan":
            msv.cli_plan(a.dir); sys.exit(0)
        if not a.pano or not a.at:
            raise SystemExit("atlas streetview: --pano and --at are needed")
        if a.step == "faces":
            msv.cli_faces(a.dir, a.pano, a.at); sys.exit(0)
        if len(a.files) != 4 or not a.road:
            raise SystemExit("atlas streetview import: give --road and the four screenshots")
        sys.exit(msv.cli_import(a.dir, a.pano, a.at, a.road, a.captured, a.files))
    if a.cmd == "rpr":
        from .rpr import cli as rpr_cli
        return rpr_cli(a)
    if a.cmd == "ordinance":
        from . import ordinance
        if a.none:
            ordinance.none(a.dir, a.none); return
        if not a.pdf:
            raise SystemExit("atlas ordinance: give --pdf <url or file>, or --none \"why\"")
        e = ordinance.build(a.dir, a.pdf, a.uses, a.density, a.district, a.title)
        sys.exit(0 if e.get("charts") else 3)
    if a.cmd == "contacts":
        from .mod_contacts import cli as contacts_cli
        return contacts_cli(a)
    if a.cmd == "mls":
        from .mls import cli as mls_cli
        return mls_cli(a)
    if a.cmd == "comps":
        from .comps import cli as comps_cli
        return comps_cli(a)
    if a.cmd == "match":
        from .match import cli as match_cli
        return match_cli(a)
    {"run": run, "merge": merge, "catalog": catalog, "refresh": refresh}[a.cmd](a)
    return _HARD_EXIT


_ARGS = None
_HARD_EXIT = object()
# Commands that only read: everything else changes files, so it syncs right after (PLAYBOOK, "Sync right after every change").
_READ_ONLY = {"catalog", "check", "doctor", "sync", ("hub", "sync-list"), ("site", "list")}


def _autosync(a) -> None:
    """Push a change to the other installs the moment it is made. Off with ATLAS_AUTOSYNC=0 (tests set it)."""
    if a is None or os.environ.get("ATLAS_AUTOSYNC", "1") == "0":
        return
    sub = getattr(a, "hub_cmd", None) or getattr(a, "site_cmd", None)
    if a.cmd in _READ_ONLY or (a.cmd, sub) in _READ_ONLY:
        return
    try:
        from .sync import sync_retry
        r = sync_retry()
        print(f"sync: pushed={r['pushed']} pulled={len(r['pulled'])}"
              + (f"; publish: {', '.join(r['publish_reports'])}" if r["publish_reports"] else "")
              + ("; republish the hub page" if r["republish_hub"] else "")
              + ("; report design changed: republish report artifacts" if r["template_changed"] else ""), file=sys.stderr)
    except (Exception, SystemExit) as e:  # never fail the change itself; the hourly run retries
        print(f"sync: not done ({str(e).splitlines()[0] if str(e) else type(e).__name__}); run `atlas sync` again", file=sys.stderr)


def main(argv=None):
    rc = _main(argv)
    _autosync(_ARGS)
    if rc is _HARD_EXIT:
        sys.stdout.flush(); sys.stderr.flush()
        os._exit(0)  # do not wait on a straggling request thread once the report is written
    return rc


if __name__ == "__main__":
    main()
