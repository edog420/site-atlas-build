"""Setup check for a new project: Python, packages, keys, network access to the data sources, registry.

  python3 -m atlas doctor          # everything
  python3 -m atlas doctor --quick  # skip the network test

Prints one line per check and what to do about each failure. Never prints a key's value.
"""
from __future__ import annotations

import importlib
import json
import os
import shutil
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from .core import KEY_FILES, UA, key

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# (host, what breaks without it, required). Required hosts stop a report; the rest leave one section empty.
HOSTS = [
    ("geocoding.geo.census.gov", "finding an address", True),
    ("geocode.arcgis.com", "finding an address", True),
    ("tigerweb.geo.census.gov", "county, tract and city lookups", True),
    ("api.census.gov", "demographics", True),
    ("services.nconemap.gov", "NC parcels", False),
    ("services1.arcgis.com", "parcels and county layers", True),
    ("hazards.fema.gov", "flood map", True),
    ("epqs.nationalmap.gov", "topography", True),
    ("basemap.nationalmap.gov", "base maps", True),
    ("hydro.nationalmap.gov", "streams", False),
    ("fwspublicservices.wim.usgs.gov", "wetlands", False),
    ("sdmdataaccess.sc.egov.usda.gov", "soils", False),
    ("server.arcgisonline.com", "aerial photos", True),
    ("overpass-api.de", "nearby places (stores, parks, schools)", False),
    ("router.project-osrm.org", "drive times", False),
    ("api.bls.gov", "jobs and wages", False),
    ("api.stlouisfed.org", "economy (FRED, needs a key)", False),
    ("www.huduser.gov", "HUD rents (needs a key)", False),
    ("en.wikipedia.org", "place descriptions", False),
    ("echogeo.epa.gov", "sewer plants and their flow (EPA)", False),
    ("services.arcgis.com", "hospitals and water systems", False),
    ("spatial.tdot.tn.gov", "TN road projects", False),
]
KEYS = [("CENSUS_API_KEY", "block-group demographics (tract-level without it)"), ("FRED_API_KEY", "economy section"),
        ("HUD_API_TOKEN", "HUD rents and income limits"), ("BLS_API_KEY", "higher BLS limits"),
        ("RPR_EMAIL", "RPR market data (owner's project only)"),
        ("GITHUB_SYNC_TOKEN", "keeps this install in sync with every other (atlas sync)"),
        ("CLOUDFLARE_API_TOKEN", "reports website (WEBSITE-SETUP.md)"), ("CLOUDFLARE_ACCOUNT_ID", "reports website"),
        ("BATCHDATA_API_KEY", "owner phones and emails (skip trace, paid per match; links only without it)"),
        ("ENFORMION_AP_NAME", "owner phones and emails (EnformionGO, paid per match; with ENFORMION_AP_PASSWORD)"),
        ("ENFORMION_AP_PASSWORD", "EnformionGO password for the access profile above"),
        ("OPENCORPORATES_API_TOKEN", "who is behind an owner LLC (officers, registered agent)")]


def _reach(host: str) -> tuple[str, str | None]:
    try:
        req = urllib.request.Request(f"https://{host}/", headers={"User-Agent": UA}, method="GET")
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read(64)
        return host, None
    except urllib.error.HTTPError as e:
        # The host answered. 403 from a network proxy means blocked; a 403/404 from the site itself is fine.
        blocked = e.code in (403, 407) and "proxy" in str(e.headers.get("Via", "") + str(e.headers.get("Server", ""))).lower()
        return host, f"blocked by the network policy (HTTP {e.code})" if blocked else None
    except Exception as e:
        return host, f"{type(e).__name__}: {str(e)[:80]}"


def main(argv=None) -> int:
    quick = "--quick" in (argv or sys.argv[1:])
    bad = 0

    def line(ok: bool | None, text: str, fix: str = ""):
        nonlocal bad
        mark = "ok  " if ok else "note" if ok is None else "FAIL"
        bad += ok is False
        print(f"  {mark}  {text}" + (f"\n        → {fix}" if fix and ok is not True else ""))

    print("Site Atlas setup check\n")
    v = sys.version_info
    line(v >= (3, 10), f"Python {v.major}.{v.minor}", "Python 3.10 or newer is needed.")
    for mod, pkg in (("PIL", "pillow"), ("openpyxl", "openpyxl")):
        try:
            importlib.import_module(mod)
            line(True, f"{pkg} installed")
        except ImportError:
            line(False, f"{pkg} missing", f"pip install {pkg}")
    line(True if shutil.which("node") else None, "Node.js (only for `atlas pdf`)", "Optional. Readers can still save a PDF from the report's own button.")
    from .core import import_keys
    added = import_keys()
    if added:
        line(True, f"imported keys from an uploaded keys file: {', '.join(added)}")
    kf = next((p for p in KEY_FILES if p and os.path.isfile(p)), None)
    line(True if kf else None, f"keys file: {kf or 'none found'}",
         "Optional. Put NAME=value lines in /mnt/project-files/.private/site-atlas-keys.env (see SETUP.md).")
    from .sync import state as sync_state
    ss = sync_state()
    line(True if ss.get("last") else False, f"sync: {'install ' + ss['install'] + ', last ' + ss['last'] if ss.get('last') else 'never synced'}",
         "Run `python3 -m atlas sync --name <owner>` and add the hourly sync task (PLAYBOOK, Every install stays connected).")
    for k, what in KEYS:
        line(True if key(k) else None, f"{k} {'set' if key(k) else 'not set'}: {what}")
    try:
        states = sorted(json.load(open(os.path.join(ROOT, "registry", "_state.json"))))
        counties = sorted(f[:-5] for f in os.listdir(os.path.join(ROOT, "registry")) if f.endswith(".json") and not f.startswith("_"))
        line(True, f"registry: states {', '.join(states)}; {len(counties)} counties with GIS layers")
    except Exception as e:
        line(False, f"registry unreadable ({e})", "Copy the whole site-atlas folder, including registry/.")
    for p in ("web/report/index.html", "PLAYBOOK.md"):
        line(os.path.exists(os.path.join(ROOT, p)), p, "The folder is incomplete. Download the build again (SETUP.md).")
    if not quick:
        print("\nNetwork (data sources)")
        with ThreadPoolExecutor(12) as ex:
            res = dict(ex.map(_reach, [h for h, _, _ in HOSTS]))
        for h, what, req in HOSTS:
            err = res[h]
            line(True if not err else (False if req else None), f"{h}: {what}" + (f" ({err})" if err else ""),
                 "Allow this host in the environment's network access (SETUP.md, step 4), or allow all domains.")
    print("\n" + ("Ready." if not bad else f"{bad} problem(s) to fix before the first report."))
    return 1 if bad else 0
