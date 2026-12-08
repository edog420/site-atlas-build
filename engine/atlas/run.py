"""Run a report: resolve the site, run the chosen modules in parallel, write report.json and map images."""
from __future__ import annotations

import argparse
import json
from .reliability import annotate
from .insights import build as build_insights
from .check import run_checks, main as check_main
import os
import shutil
import re
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import mod_area, mod_extra, mod_more, mod_site, mod_terrain, mod_econ
from .core import now_iso
from .locate import load_county, load_state, resolve
from .maps import MapSet

VERSION = "1.0"

# id: (group, title, function, which project types get it by default)
ALL = "multifamily single-family mixed-use commercial land industrial".split()
CATALOG = {
    "overview":     ("Site", "Parcel and ownership", mod_site.overview, ALL),
    "jurisdiction": ("Site", "Jurisdiction", mod_site.jurisdiction, ALL),
    "zoning":       ("Site", "Zoning and overlays", mod_site.zoning, ALL),
    "topography":   ("Site", "Topography and slope", mod_site.topography, ALL),
    "terrain":      ("Site", "3D terrain", mod_terrain.terrain, ALL),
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
    "road_projects": ("Location", "Planned road projects (STIP)", mod_extra.road_projects, ALL),
}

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


def default_modules(ptype: str) -> list[str]:
    return [k for k, v in CATALOG.items() if ptype in v[3]]


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60]


def run(args) -> str:
    t0 = time.time()
    site = resolve(pins=args.pin, address=args.address, county=args.county or "", state=args.state)
    rid = args.id or f"{slug(site['label'])}-{time.strftime('%Y%m%d')}"
    out = os.path.join(args.out, rid)
    os.makedirs(out, exist_ok=True)
    mods = default_modules(args.type) if args.modules in (None, "", "default") else list(CATALOG) if args.modules == "all" else args.modules.split(",")
    mods = [m for m in mods if m in CATALOG]
    if "overview" not in mods:
        mods.insert(0, "overview")
    ctx = {"site": site, "reg": load_county(site["state"], site["county"]), "st": load_state(site["state"]), "maps": MapSet(out), "type": args.type}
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
    futs = {ex.submit(go, m): m for m in mods}
    try:
        for f in as_completed(futs, timeout=budget):
            m, r = f.result()
            results[m] = r
            print(f"  {r['status']:<11} {m:<13} {r['ms'] / 1000:5.1f}s  {r.get('note') or ''}", file=sys.stderr)
    except TimeoutError:
        for f, m in futs.items():
            if m not in results:
                results[m] = {"status": "error", "data": {}, "sources": [], "ms": budget * 1000,
                              "note": f"The source did not answer within {budget // 60} minutes. Run `atlas refresh` with this module later."}
                print(f"  timed out   {m}", file=sys.stderr)
    ex.shutdown(wait=False, cancel_futures=True)
    research = {k: {"group": g, "title": t, "status": "todo"} for k, (g, t, types) in RESEARCH.items() if args.type in types}
    report = {
        "meta": {"id": rid, "engine": VERSION, "created": now_iso(), "project_type": args.type, "title": args.title or site["label"],
                 "subtitle": f"{site['county']} County, {site['state']}", "seconds": round(time.time() - t0)},
        "site": {k: v for k, v in site.items() if k != "parcels"},
        "catalog": {k: {"group": v[0], "title": v[1]} for k, v in CATALOG.items() if k in mods},
        "sections": {m: results[m] for m in mods if m in results},
        "research": research,
        "maps": ctx["maps"].maps,
        "registry": {"county_known": bool(ctx["reg"]), "county": site["county"], "state": site["state"]},
    }
    from .maps import make_thumb
    if "site" in ctx["maps"].maps:
        make_thumb(out, ctx["maps"].maps["site"], site.get("rings"))
    report["insights"] = build_insights(report)
    annotate(report)
    with open(os.path.join(out, "report.json"), "w") as f:
        json.dump(report, f, separators=(",", ":"), default=str)
    print(f"Done in {time.time() - t0:.0f}s → {out}/report.json", file=sys.stderr)
    return out


def merge(args):
    """Merge research JSON (from Claude) into report.json. Keys match RESEARCH; each value {status, data, sources, note}."""
    p = os.path.join(args.dir, "report.json")
    rep = json.load(open(p))
    add = json.load(open(args.file))
    for k, v in add.items():
        if k in ("story",) or k in rep.get("research", {}) or k in RESEARCH:
            base = rep["research"].get(k, {"group": RESEARCH.get(k, ("Story", k))[0], "title": RESEARCH.get(k, ("", k))[1]})
            base.update(v)
            base.setdefault("status", "done")
            rep["research"][k] = base
        elif k == "sections_patch":  # owner edits to engine sections
            for sk, sv in v.items():
                rep["sections"].setdefault(sk, {}).setdefault("data", {}).update(sv)
        elif k == "meta":
            rep["meta"].update(v)
    rep["meta"]["updated"] = now_iso()
    rep["insights"] = build_insights(rep)
    annotate(rep)
    rep["checks"] = run_checks(rep)
    json.dump(rep, open(p, "w"), separators=(",", ":"), default=str)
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
    rep = json.load(open(p))
    site = dict(rep["site"]); site.setdefault("parcels", [])
    mods = [m for m in args.modules.split(",") if m in CATALOG and m != "overview"]
    ms = MapSet(args.dir); ms.maps = rep.get("maps", {})
    ctx = {"site": site, "reg": load_county(site["state"], site["county"]), "st": load_state(site["state"]), "maps": ms, "type": rep["meta"].get("project_type", "multifamily")}
    for m in mods:
        s = time.time()
        old = [x["file"] for x in ms.maps.get(m, {}).get("layers", [])]
        try:
            r = CATALOG[m][2](ctx)
        except Exception as e:
            r = {"status": "error", "data": {}, "sources": [], "note": f"{type(e).__name__}: {e}"}
        r["ms"] = round((time.time() - s) * 1000)
        if r["status"] == "error" and rep["sections"].get(m, {}).get("status") == "done":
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
    rep["insights"] = build_insights(rep)
    annotate(rep)
    rep["checks"] = run_checks(rep)
    json.dump(rep, open(p, "w"), separators=(",", ":"), default=str)
    c = rep["checks"]
    print(f"checks: {len(c['errors'])} errors, {len(c['warnings'])} warnings", file=sys.stderr)


def catalog(_args):
    print(json.dumps({"engine": {k: {"group": g, "title": t, "default_for": d} for k, (g, t, _, d) in CATALOG.items()},
                      "research": {k: {"group": g, "title": t, "default_for": d} for k, (g, t, d) in RESEARCH.items()}}, indent=1))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="atlas")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="build a report")
    r.add_argument("--pin", nargs="*", help="one or more parcel numbers")
    r.add_argument("--address")
    r.add_argument("--county", default="")
    r.add_argument("--state", required=True)
    r.add_argument("--type", default="multifamily", choices=ALL)
    r.add_argument("--modules", default="default", help="default, all, or comma list")
    r.add_argument("--title")
    r.add_argument("--id")
    r.add_argument("--out", default="reports")
    r.add_argument("--workers", type=int, default=12)
    r.add_argument("--budget", type=int, default=300, help="seconds to wait for all modules before skipping stragglers")
    r.add_argument("-v", "--verbose", action="store_true")
    m = sub.add_parser("merge", help="merge research JSON into a report")
    m.add_argument("dir"); m.add_argument("file")
    sub.add_parser("catalog", help="list modules")
    rf = sub.add_parser("refresh", help="re-run engine modules on an existing report")
    rf.add_argument("dir"); rf.add_argument("--modules", required=True, help="comma list")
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
    pd = sub.add_parser("pdf", help="render the report to a vector PDF (report.pdf) from its print styles")
    pd.add_argument("dir")
    hb = sub.add_parser("hub", help="update the owner's hub")
    hs = hb.add_subparsers(dest="hub_cmd", required=True)
    x = hs.add_parser("add"); x.add_argument("dir"); x.add_argument("--url")
    x = hs.add_parser("views"); x.add_argument("id"); x.add_argument("file")
    x = hs.add_parser("matches"); x.add_argument("id"); x.add_argument("file"); x.add_argument("--picks")
    a = ap.parse_args(argv)
    if a.cmd == "hub":
        from .hub import cli as hub_cli
        return hub_cli(a)
    if a.cmd == "slim":
        from .core import compress_image
        rp = os.path.join(a.dir, "report.json"); rep = json.load(open(rp)); saved = 0
        for m in (rep.get("maps") or {}).values():
            for l in m.get("layers", []):
                f = os.path.join(a.dir, l.get("file", ""))
                if f.endswith(".png") and os.path.exists(f):
                    b = open(f, "rb").read(); nb, ext = compress_image(b)
                    if ext == "webp":
                        nf = f[:-4] + ".webp"; open(nf, "wb").write(nb); l["file"] = l["file"][:-4] + ".webp"; saved += len(b) - len(nb)
        json.dump(rep, open(rp, "w"), separators=(",", ":"), default=str)
        print(f"slim: saved {saved // 1024} KB")
        sys.exit(0)
    if a.cmd == "pdf":
        import subprocess
        tpl = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "web", "report", "index.html")
        if os.path.exists(tpl):
            shutil.copy(tpl, os.path.join(a.dir, "index.html"))  # print from the current template
        js = os.path.join(os.path.dirname(tpl), "..", "..", "scripts", "render_pdf.js")
        sys.exit(subprocess.call(["node", os.path.normpath(js), a.dir]))
    if a.cmd == "check":
        sys.exit(check_main(a.dir))
    if a.cmd == "rpr":
        from .rpr import cli as rpr_cli
        return rpr_cli(a)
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
    sys.stdout.flush(); sys.stderr.flush()
    os._exit(0)  # do not wait on a straggling request thread once the report is written


if __name__ == "__main__":
    main()
