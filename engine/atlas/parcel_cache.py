"""Local copy of the statewide parcel layer for the counties we work in, so one outage of NC OneMap does not stop a report.

Build or refresh (monthly; the doctor flags a copy older than 35 days):
    python3 -m atlas parcels-cache NC Buncombe Henderson Haywood ...
With no counties named, every county that has a registry file is cached.

Lookups mirror what locate.py asks of a live layer: features by parcel number, and features at or near a point.
Each feature comes back as {"attributes": ..., "geometry": {"rings": ...}}, so _parcel_from reads it unchanged.
"""
from __future__ import annotations

import gzip
import json
import math
import os
import shutil
import sqlite3
import sys
import time

from .core import FetchError, arc_query, get_json

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# The shared project folder is a network mount: SQLite cannot work on it and it refuses files over 1 GB. So the database
# lives on local disk, and the share keeps one gzip copy per state that every session unpacks on first use.
SHARED = "/mnt/project-files/site-atlas/cache/parcels"


def cache_dir() -> str:
    d = os.environ.get("ATLAS_PARCEL_CACHE") or os.path.join(os.path.expanduser("~"), ".cache", "site-atlas", "parcels")
    os.makedirs(d, exist_ok=True)
    return d


def db_path(st: str) -> str:
    return os.path.join(cache_dir(), f"{st.lower()}.sqlite")


def shared_path(st: str) -> str:
    return os.path.join(SHARED, f"{st.lower()}.sqlite.gz")


def _unpack(st: str) -> None:
    """Copy the shared gzip to local disk when there is no local copy or the shared one is newer."""
    src, dst = shared_path(st), db_path(st)
    try:
        if not os.path.exists(src) or (os.path.exists(dst) and os.path.getmtime(dst) >= os.path.getmtime(src)):
            return
        tmp = f"{dst}.{os.getpid()}.part"
        with gzip.open(src, "rb") as fi, open(tmp, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1 << 22)
        os.replace(tmp, dst)
        os.utime(dst, (time.time(), os.path.getmtime(src) + 1))
    except (OSError, EOFError) as e:
        print(f"Saved parcel copy could not be unpacked ({e}); continuing without it.", file=sys.stderr)


def share(st: str) -> str | None:
    """gzip the local database to the project share (written aside, then renamed). Returns the shared path."""
    src = db_path(st)
    if not os.path.exists(src) or not os.path.isdir(os.path.dirname(SHARED)):
        return None
    os.makedirs(SHARED, exist_ok=True)
    dst = shared_path(st)
    tmp = f"{dst}.{os.getpid()}.part"
    with open(src, "rb") as fi, gzip.open(tmp, "wb", compresslevel=6) as fo:
        shutil.copyfileobj(fi, fo, 1 << 22)
    os.replace(tmp, dst)
    return dst


def _open(st: str, create: bool = False) -> sqlite3.Connection | None:
    _unpack(st)
    p = db_path(st)
    if not create and not os.path.exists(p):
        return None
    c = sqlite3.connect(p, timeout=30)
    c.execute("CREATE TABLE IF NOT EXISTS parcel (county TEXT, pins TEXT, attrs TEXT, geom TEXT, x0 REAL, y0 REAL, x1 REAL, y1 REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS meta (county TEXT PRIMARY KEY, fetched TEXT, n INTEGER, source TEXT)")
    c.execute("CREATE INDEX IF NOT EXISTS parcel_box ON parcel (x0, x1, y0, y1)")
    c.execute("CREATE INDEX IF NOT EXISTS parcel_pins ON parcel (pins)")
    return c


def info(st: str) -> dict:
    """{county: {"fetched": iso, "n": count}} for what is cached."""
    c = _open(st)
    if not c:
        return {}
    with c:
        return {r[0]: {"fetched": r[1], "n": r[2]} for r in c.execute("SELECT county, fetched, n FROM meta")}


def _pin_key(attrs: dict, pin_fields: list[str]) -> str:
    vals = [str(attrs.get(f) or "").strip().upper() for f in pin_fields]
    return "|" + "|".join(v for v in vals if v) + "|"


def build(st: str, counties: list[str], layer: dict, log=lambda m: print(m, file=sys.stderr), page: int = 1000) -> dict:
    """Page through the statewide layer one county at a time and replace that county's rows. Returns {county: rows}."""
    url, cf, pins = layer["url"], layer.get("county_field"), layer.get("pin", [])
    if not cf:
        raise FetchError("The statewide layer has no county field, so it cannot be cached county by county")
    meta = get_json(url.rstrip("/") + "?f=json", ttl=0, timeout=60)
    oid = meta.get("objectIdField") or next((f["name"] for f in meta.get("fields", []) if f.get("type") == "esriFieldTypeOID"), "OBJECTID")
    page = min(page, int(meta.get("maxRecordCount") or page))
    # Only the fields the engine reads (the layer's map, parcel numbers, county): a third of the size of every field
    names = {f["name"] for f in meta.get("fields", [])}
    want = {oid, cf, *pins} | {f for v in layer.get("map", {}).values() for f in (v if isinstance(v, list) else [v])}
    keep = ",".join(sorted(f for f in want if f in names)) or "*"
    c = _open(st, create=True)
    done = {}
    for county in counties:
        name = county.upper().replace(" COUNTY", "").strip()
        rows, off, failed = [], 0, ""
        while True:
            # Page by OBJECTID rather than resultOffset: cheaper on large layers and stable if the server reorders.
            for tries in range(4):  # one 504 from the state server should not end the run
                try:
                    feats = arc_query(url, where=f"UPPER({cf}) = '{name}' AND {oid} > {off}", geometry=True, order=oid,
                                      count=page, ttl=0, timeout=120, offset=0.000005, fields=keep)
                    break
                except FetchError as e:
                    if tries == 3:
                        feats, failed = None, str(e)
                        break
                    log(f"  {name.title()}: {e}; retrying")
                    time.sleep(10 * (tries + 1))
            if not feats:
                break
            for f in feats:
                a = f.get("attributes", {})
                rings = (f.get("geometry") or {}).get("rings") or []
                xs = [p[0] for r in rings for p in r]
                ys = [p[1] for r in rings for p in r]
                if not xs:
                    continue
                rows.append((name.title(), _pin_key(a, pins), json.dumps(a, separators=(",", ":")),
                             json.dumps(rings, separators=(",", ":")), min(xs), min(ys), max(xs), max(ys)))
            off = max(int(f["attributes"].get(oid) or 0) for f in feats)
            log(f"  {name.title()}: {len(rows):,} parcels")
            if len(feats) < page:
                break
        if failed or not rows:
            log(f"  {name.title()}: {'state server failed (' + failed + ')' if failed else 'nothing returned'}, kept the old copy")
            continue
        with c:
            c.execute("DELETE FROM parcel WHERE county = ?", (name.title(),))
            c.executemany("INSERT INTO parcel VALUES (?,?,?,?,?,?,?,?)", rows)
            c.execute("INSERT OR REPLACE INTO meta VALUES (?,?,?,?)", (name.title(), time.strftime("%Y-%m-%d"), len(rows), url))
        done[name.title()] = len(rows)
    c.close()
    if done:
        share(st)
    return done


def _feat(row) -> dict:
    return {"attributes": json.loads(row[0]), "geometry": {"rings": json.loads(row[1])}}


def by_pin(st: str, forms: list[str], county: str = "") -> list[dict]:
    c = _open(st)
    if not c:
        return []
    out = []
    with c:
        for p in forms:
            q = "SELECT attrs, geom FROM parcel WHERE pins LIKE ?" + (" AND county = ?" if county else "")
            args = [f"%|{p.upper()}|%"] + ([county.replace(" County", "").title()] if county else [])
            out += [_feat(r) for r in c.execute(q + " LIMIT 5", args)]
            if out:
                break
    return out


def _inside(x: float, y: float, rings: list) -> bool:
    hit = False
    for r in rings:  # even-odd rule across all rings handles holes
        for i in range(len(r)):
            (x1, y1), (x2, y2) = r[i - 1][:2], r[i][:2]
            if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / ((y2 - y1) or 1e-12) + x1:
                hit = not hit
    return hit


def at_point(st: str, lon: float, lat: float, miles: float = 0, count: int = 60) -> list[dict]:
    """Parcels containing the point, or (with miles) whose box lies within that distance, nearest first."""
    c = _open(st)
    if not c:
        return []
    dy = miles / 69.0
    dx = miles / (69.0 * max(0.2, math.cos(math.radians(lat))))
    with c:
        rows = list(c.execute("SELECT attrs, geom, x0, y0, x1, y1 FROM parcel WHERE x0 <= ? AND x1 >= ? AND y0 <= ? AND y1 >= ? LIMIT 400",
                              (lon + dx, lon - dx, lat + dy, lat - dy)))
    if not miles:
        return [_feat(r) for r in rows if _inside(lon, lat, json.loads(r[1]))][:count]
    rows.sort(key=lambda r: ((max(r[2] - lon, 0, lon - r[4])) ** 2 + (max(r[3] - lat, 0, lat - r[5])) ** 2))
    return [_feat(r) for r in rows[:count]]
