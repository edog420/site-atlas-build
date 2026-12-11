"""Saved copies of every registry zoning layer, so one town's GIS outage does not leave a report without its zoning district.

Build or refresh (weekly; a copy keeps its fetch date and the report shows it):
    python3 -m atlas zoning-cache                 every zoning layer in every registry file
    python3 -m atlas zoning-cache nc-buncombe      only these registry files

Each layer is one gzip JSON file in the project share, named by a hash of its URL: the district field, the ordinance link
and name fields, and the polygons (simplified to about a meter). A layer that fails to download keeps its old copy.
mod_site.zoning reads a copy only when the live layer does not answer, and says so in the report.
"""
from __future__ import annotations

import glob
import gzip
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone

from .core import FetchError, arc_query, get_json, point_in_rings

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SHARED = os.environ.get("ATLAS_ZONING_CACHE") or "/mnt/project-files/site-atlas/cache/zoning"
_MEM: dict[str, dict | None] = {}


def path(url: str) -> str:
    return os.path.join(SHARED, hashlib.sha1(url.rstrip("/").encode()).hexdigest()[:16] + ".json.gz")


def load(url: str) -> dict | None:
    """{"url", "name", "fetched", "features": [{"a": attrs, "r": rings, "b": [x0, y0, x1, y1]}]} or None."""
    p = path(url)
    if p not in _MEM:
        try:
            with gzip.open(p, "rt") as f:
                _MEM[p] = json.load(f)
        except (OSError, ValueError, EOFError):
            _MEM[p] = None
    return _MEM[p]


def fetched(url: str) -> str | None:
    c = load(url)
    return (c or {}).get("fetched")


def _hit_ring(rings: list, b: list, q: list) -> bool:
    """Does polygon q (site rings) overlap feature rings with box b? Box test, then a vertex of either inside the other."""
    xs = [p[0] for r in q for p in r]; ys = [p[1] for r in q for p in r]
    if not xs or b[0] > max(xs) or b[2] < min(xs) or b[1] > max(ys) or b[3] < min(ys):
        return False
    return any(point_in_rings(x, y, rings) for r in q for x, y in r) or any(point_in_rings(x, y, q) for r in rings for x, y in r)


def query(url: str, *, point: tuple | None = None, rings: list | None = None, env: list | None = None, miles: float | None = None,
          count: int | None = None) -> list[dict]:
    """Features in the live layer's shape ({"attributes", "geometry": {"rings"}}), or raise FetchError when there is no copy."""
    c = load(url)
    if not c:
        raise FetchError("no saved copy of this zoning layer")
    out = []
    pad = (miles or 0) / 69.0 * 1.4  # degrees, generous: callers measure the true distance themselves
    for f in c["features"]:
        b = f["b"]
        if point:
            x, y = point
            if not (b[0] - pad <= x <= b[2] + pad and b[1] - pad <= y <= b[3] + pad):
                continue
            if not pad and not point_in_rings(x, y, f["r"]):
                continue
        elif rings and not _hit_ring(f["r"], b, rings):
            continue
        elif env and (b[0] > env[2] or b[2] < env[0] or b[1] > env[3] or b[3] < env[1]):
            continue
        out.append({"attributes": f["a"], "geometry": {"rings": f["r"]}})
        if count and len(out) >= count:
            break
    return out


def build(z: dict, log=lambda m: print(m, file=sys.stderr), page: int = 1000) -> int:
    """Download one zoning layer (paged by OBJECTID) and write its copy. Returns the feature count."""
    url = z["url"]
    meta = get_json(url.rstrip("/") + "?f=json", ttl=0, timeout=60)
    if isinstance(meta, dict) and meta.get("error"):
        raise FetchError(str(meta["error"].get("message")))
    oid = meta.get("objectIdField") or next((f["name"] for f in meta.get("fields", []) if f.get("type") == "esriFieldTypeOID"), "OBJECTID")
    page = min(page, int(meta.get("maxRecordCount") or page))
    names = {f["name"] for f in meta.get("fields", [])}
    want = {oid, z.get("field"), z.get("link_field"), z.get("name_field")} - {None}
    if not z.get("field"):  # the engine guesses the district field from these names
        want |= {n for n in names if n.upper() in ("ZONING", "ZONE", "ZONE_CODE", "CLASSIFICA", "DISTRICT", "DISTRICTS", "ZONINGCODE")}
    keep = ",".join(sorted(f for f in want if f in names)) or "*"
    base = z.get("where", "1=1")
    feats, off = [], -1
    while True:
        for tries in range(4):
            try:
                got = arc_query(url, where=f"({base}) AND {oid} > {off}", geometry=True, order=oid, count=page, ttl=0, timeout=120,
                                offset=0.00001, fields=keep)
                break
            except FetchError as e:
                if tries == 3:
                    raise
                log(f"  {z['name']}: {e}; retrying")
                time.sleep(8 * (tries + 1))
        if not got:
            break
        for f in got:
            r = (f.get("geometry") or {}).get("rings") or []
            xs = [p[0] for q in r for p in q]; ys = [p[1] for q in r for p in q]
            if xs:
                feats.append({"a": f.get("attributes", {}), "r": r, "b": [min(xs), min(ys), max(xs), max(ys)]})
        off = max(int(f["attributes"].get(oid) or 0) for f in got)
    if not feats:
        raise FetchError("the layer returned no polygons")
    os.makedirs(SHARED, exist_ok=True)
    p = path(url)
    tmp = f"{p}.{os.getpid()}.part"
    with gzip.open(tmp, "wt", compresslevel=6) as f:
        json.dump({"url": url, "name": z["name"], "fetched": datetime.now(timezone.utc).date().isoformat(), "features": feats}, f, separators=(",", ":"))
    os.replace(tmp, p)
    _MEM.pop(p, None)
    return len(feats)


def build_all(only: list[str] | None = None, log=lambda m: print(m, file=sys.stderr)) -> dict:
    """Every zoning layer in the registry (or the named registry files). {url: count or error}."""
    seen, res = set(), {}
    for fp in sorted(glob.glob(os.path.join(HERE, "registry", "*.json"))):
        key = os.path.basename(fp)[:-5]
        if only and key not in only:
            continue
        try:
            reg = json.load(open(fp))
        except ValueError:
            continue
        for z in reg.get("zoning", []) or []:
            u = z.get("url")
            if not u or u in seen:
                continue
            seen.add(u)
            try:
                n = build(z, log)
                res[u] = n
                log(f"{key}: {z['name']}: {n} districts")
            except Exception as e:  # noqa: BLE001 - one town down must not stop the rest; its old copy stays
                res[u] = f"failed: {e}"
                old = fetched(u)
                log(f"{key}: {z['name']}: failed ({e}); {'keeping copy from ' + old if old else 'no saved copy yet'}")
    return res
