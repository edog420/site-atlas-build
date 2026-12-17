"""Shared plumbing: HTTP with retries and a disk cache, geometry, ArcGIS and Overpass helpers."""
from __future__ import annotations
import atexit

import gzip
import hashlib
import io
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable

UA = "SiteAtlas/1.0 (parcel site analysis; contact via project owner)"
CACHE = os.environ.get("ATLAS_CACHE", os.path.expanduser("~/.cache/site-atlas"))
os.makedirs(CACHE, exist_ok=True)
MI = 1609.344

# Private API keys live outside every repo and published page. First file found wins; real env vars win over files.
KEY_FILES = [os.environ.get("ATLAS_KEYS", ""), "/mnt/project-files/.private/site-atlas-keys.env",
             os.path.expanduser("~/.config/site-atlas/keys.env")]


KEY_NAMES = ("CENSUS_API_KEY", "FRED_API_KEY", "HUD_API_TOKEN", "BLS_API_KEY", "RPR_EMAIL", "CLOUDFLARE_API_TOKEN",
             "CLOUDFLARE_ACCOUNT_ID", "SITE_ADMIN_KEY", "GOOGLE_MAPS_API_KEY", "CANOPY_RESO_URL", "CANOPY_TOKEN",
             "BATCHDATA_API_KEY", "ENFORMION_AP_NAME", "ENFORMION_AP_PASSWORD", "OPENCORPORATES_API_TOKEN")


def _key_lines(path: str) -> dict:
    out = {}
    try:
        if os.path.getsize(path) > 65536:
            return out
        for line in open(path, errors="ignore"):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if re.fullmatch(r"[A-Z][A-Z0-9_]+", k) and v:
                    out[k] = v
    except OSError:
        pass
    return out


def import_keys() -> list[str]:
    """Merge a keys file the owner dropped into the project files (any name ending in keys.env, or an upload holding
    known key lines) into the private keys file. Existing values are kept; returns the names added."""
    dest = KEY_FILES[1]
    if not os.path.isdir("/mnt/project-files"):
        return []
    have = _key_lines(dest) if os.path.isfile(dest) else {}
    found: dict = {}
    for root, dirs, files in os.walk("/mnt/project-files"):
        dirs[:] = [d for d in dirs if d not in (".private", "site-atlas", "reports", "node_modules", ".git") and root.count(os.sep) < 5]
        for f in files:
            path = os.path.join(root, f)
            if f.endswith("keys.env") or "uploads" in root:
                got = _key_lines(path)
                if any(k in KEY_NAMES for k in got):
                    found.update({k: v for k, v in got.items() if k not in found})
    new = {k: v for k, v in found.items() if k not in have}
    if new:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        lines = open(dest).read().splitlines() if os.path.isfile(dest) else ["# Private API keys for Site Atlas. Never commit, publish or copy into site-atlas/."]
        with open(dest, "w") as fh:
            fh.write("\n".join(lines + [f"{k}={v}" for k, v in new.items()]) + "\n")
    return sorted(new)


def _load_keys() -> None:
    try:
        import_keys()
    except Exception:
        pass
    for path in KEY_FILES:
        if path and os.path.isfile(path):
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            return


_load_keys()


def key(name: str) -> str | None:
    """A private API key by env name, or None."""
    return os.environ.get(name) or None


class FetchError(Exception):
    pass


def _cache_path(key: str) -> str:
    return os.path.join(CACHE, hashlib.sha1(key.encode()).hexdigest())


def _write_atomic(path: str, data: bytes) -> None:
    """Write to a temp file, then rename: a reader on another thread or process never sees half a file."""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def save_json(path: str, obj: Any, **kw) -> None:
    """json.dump to a file without ever leaving it half written (report.json is rewritten by several commands)."""
    kw.setdefault("default", str)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, **kw)
    os.replace(tmp, path)


_DOWN: dict[str, tuple[int, float]] = {}  # host -> (failures, skip until): one dead server costs one wait per run, not one per call
_DOWN_LOCK = threading.Lock()
BLOCKED: set[str] = set()  # hosts the environment's network settings refuse (proxy 403/407): skipped at once for the rest of the run


def _report_blocked() -> None:
    if BLOCKED:
        print("not reachable, blocked by this environment's network settings: " + ", ".join(sorted(BLOCKED))
              + ". Those sections are marked not reachable; the rest of the report is complete. Ship it and list these hosts.",
              file=sys.stderr)


atexit.register(_report_blocked)


def _proxy_refused(e: Exception) -> bool:
    """True when an outbound proxy refused the host (a network setting), not when the server itself failed."""
    t = str(getattr(e, "reason", "") or e)
    return "Tunnel connection failed" in t and ("403" in t or "407" in t)


def fetch(url: str, *, data: bytes | None = None, headers: dict | None = None, timeout: int = 45,
          retries: int = 2, ttl: int = 6 * 3600, binary: bool = False) -> Any:
    """GET (or POST when data is given). Cached on disk for ttl seconds. Returns text or bytes."""
    key = url + (hashlib.sha1(data).hexdigest() if data else "")
    path = _cache_path(key)
    if ttl and os.path.exists(path) and time.time() - os.path.getmtime(path) < ttl:
        with open(path, "rb") as f:
            raw = f.read()
        return raw if binary else raw.decode("utf-8", "replace")
    host = urllib.parse.urlsplit(url).netloc
    if host in BLOCKED:  # never wait on a host the network settings refuse, and never stop to ask: mark it and move on
        raise FetchError(f"{host}: not reachable (blocked by this environment's network settings)")
    if _DOWN.get(host, (0, 0))[1] > time.time():  # failed twice already this run: don't wait on it again
        raise FetchError(f"{host}: not responding (skipped after repeated failures)")
    h = {"User-Agent": UA, "Accept-Encoding": "gzip"}
    if headers:
        h.update(headers)
    if os.environ.get("ATLAS_TRACE"):  # ATLAS_TRACE=1: log every network call that takes over 3 s, to find slow sources
        t0 = time.time()
        try:
            return _fetch_net(url, host, data, h, timeout, retries, ttl, binary, path)
        finally:
            if time.time() - t0 > 3:
                print(f"[trace] {time.time() - t0:5.1f}s {url[:140]}", file=sys.stderr, flush=True)
    return _fetch_net(url, host, data, h, timeout, retries, ttl, binary, path)


def _fetch_net(url, host, data, h, timeout, retries, ttl, binary, path):
    last: Exception | None = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
            if ttl:
                _write_atomic(path, raw)
            return raw if binary else raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (400, 401, 403, 404, 504):  # 504: the server's own backend timed out; asking again waits just as long
                break
            if e.code == 429 and i < retries:  # rate limited (Wikipedia, Overpass): wait as long as the server asks, up to 20 s
                try:
                    wait = float(e.headers.get("Retry-After") or 0)
                except (TypeError, ValueError):
                    wait = 0
                time.sleep(min(20.0, max(wait, 2.0 * (2 ** i))))
                continue
        except Exception as e:  # timeouts, resets
            last = e
            if _proxy_refused(e):
                with _DOWN_LOCK:
                    BLOCKED.add(host)
                raise FetchError(f"{host}: not reachable (blocked by this environment's network settings)") from e
        if i < retries:
            time.sleep(0.8 * (2 ** i))
    if not isinstance(last, urllib.error.HTTPError) or last.code in (502, 503, 504):  # gateway errors, timeouts, resets
        with _DOWN_LOCK:
            n = _DOWN.get(host, (0, 0))[0] + 1
            gw = isinstance(last, urllib.error.HTTPError) and last.code == 504
            _DOWN[host] = (n, time.time() + 600 if n >= 2 or gw else 0)
    raise FetchError(f"{host}: {last}")


def get_json(url: str, **kw) -> Any:
    t = fetch(url, **kw)

    def _forget():  # never keep an error answer in the cache: the next run should ask again
        d = kw.get("data")
        try:
            os.remove(_cache_path(url + (hashlib.sha1(d).hexdigest() if d else "")))
        except OSError:
            pass
    try:
        j = json.loads(t)
    except json.JSONDecodeError:
        _forget()
        raise FetchError(f"{urllib.parse.urlsplit(url).netloc}: not JSON ({t[:80]!r})")
    if isinstance(j, dict) and isinstance(j.get("error"), dict):
        _forget()  # ArcGIS reports a failed query (timeout, busy server) as HTTP 200 with an error body (Cabarrus NC)
    return j


def qs(params: dict) -> str:
    return urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})


# ---------- geometry ----------

def hav_mi(lat1, lon1, lat2, lon2) -> float:
    r = 3958.7613
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def merc(lon: float, lat: float) -> tuple[float, float]:
    x = lon * 20037508.34 / 180
    y = math.log(math.tan((90 + lat) * math.pi / 360)) / (math.pi / 180) * 20037508.34 / 180
    return x, y


def unmerc(x: float, y: float) -> tuple[float, float]:
    lon = x / 20037508.34 * 180
    lat = 180 / math.pi * (2 * math.atan(math.exp(y / 20037508.34 * math.pi)) - math.pi / 2)
    return lon, lat


def ring_area_acres(ring: list) -> float:
    """Planar area of a lon/lat ring, in acres (local equirectangular; fine at parcel scale)."""
    if len(ring) < 3:
        return 0.0
    lat0 = sum(p[1] for p in ring) / len(ring)
    kx, ky = 111320 * math.cos(math.radians(lat0)), 110540
    s = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        s += (x1 * kx) * (y2 * ky) - (x2 * kx) * (y1 * ky)
    return abs(s) / 2 / 4046.856


def _signed_area(ring: list) -> float:
    return sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1])) / 2


def rings_area_acres(rings: list) -> float:
    """Area of one parcel's rings in acres: outer rings add, holes subtract.
    A ring is a hole when it winds the other way from the largest ring and sits inside another ring
    (ArcGIS writes outer rings clockwise and holes counter-clockwise; the containment test guards odd sources)."""
    rings = [r for r in rings or [] if len(r) >= 3]
    if not rings:
        return 0.0
    big = max(rings, key=lambda r: abs(_signed_area(r)))
    sign = _signed_area(big) >= 0
    total = 0.0
    for r in rings:
        a = ring_area_acres(r)
        hole = r is not big and (_signed_area(r) >= 0) != sign and any(point_in_ring(r[0][0], r[0][1], o) for o in rings if o is not r)
        total += -a if hole else a
    return max(total, 0.0)


def bbox_of(rings: Iterable[list]) -> list[float]:
    xs, ys = [], []
    for r in rings:
        for x, y in r:
            xs.append(x); ys.append(y)
    return [min(xs), min(ys), max(xs), max(ys)]


def point_in_ring(x: float, y: float, ring: list) -> bool:
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]; xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi + 1e-15) + xi:
            inside = not inside
        j = i
    return inside


def point_in_rings(x: float, y: float, rings: list) -> bool:
    """Even-odd over all rings (holes handled)."""
    c = 0
    for r in rings:
        if point_in_ring(x, y, r):
            c += 1
    return c % 2 == 1


def grid_in(rings: list, n: int = 7) -> list[tuple[float, float]]:
    """About n*n sample points inside the polygon, always at least the centroid."""
    x0, y0, x1, y1 = bbox_of(rings)
    pts = []
    for i in range(n):
        for j in range(n):
            x = x0 + (x1 - x0) * (i + 0.5) / n
            y = y0 + (y1 - y0) * (j + 0.5) / n
            if point_in_rings(x, y, rings):
                pts.append((x, y))
    if not pts:
        pts.append(((x0 + x1) / 2, (y0 + y1) / 2))
    return pts


def centroid(rings: list) -> tuple[float, float]:
    pts = grid_in(rings, 9)
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def dist_point_seg_mi(px, py, ax, ay, bx, by) -> float:
    kx = math.cos(math.radians(py))
    ax2, bx2, px2 = ax * kx, bx * kx, px * kx
    dx, dy = bx2 - ax2, by - ay
    t = 0 if dx == dy == 0 else max(0, min(1, ((px2 - ax2) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    qx, qy = (ax2 + t * dx) / kx, ay + t * dy
    return hav_mi(py, px, qy, qx)


def dist_to_paths_mi(lon, lat, paths: list) -> float:
    best = 1e9
    for p in paths:
        for a, b in zip(p, p[1:]):
            best = min(best, dist_point_seg_mi(lon, lat, a[0], a[1], b[0], b[1]))
    return best


def dist_to_rings_mi(lon, lat, rings: list) -> float:
    if point_in_rings(lon, lat, rings):
        return 0.0
    return dist_to_paths_mi(lon, lat, rings)


def envelope(lon, lat, miles: float) -> list[float]:
    dlat = miles / 69.0
    dlon = miles / (69.172 * math.cos(math.radians(lat)))
    return [lon - dlon, lat - dlat, lon + dlon, lat + dlat]


def simplify(path: list, tol: float) -> list:
    """Douglas-Peucker in degrees; keeps files small."""
    if len(path) < 3:
        return path
    keep = [False] * len(path)
    keep[0] = keep[-1] = True
    stack = [(0, len(path) - 1)]
    while stack:
        s, e = stack.pop()
        ax, ay = path[s]; bx, by = path[e]
        dmax, idx = 0.0, -1
        for i in range(s + 1, e):
            px, py = path[i]
            dx, dy = bx - ax, by - ay
            if dx == dy == 0:
                d = math.hypot(px - ax, py - ay)
            else:
                t = max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > dmax:
                dmax, idx = d, i
        if dmax > tol and idx > 0:
            keep[idx] = True
            stack += [(s, idx), (idx, e)]
    return [[round(p[0], 6), round(p[1], 6)] for p, k in zip(path, keep) if k]


# ---------- ArcGIS REST ----------

def arc_query(layer: str, *, where: str = "1=1", point: tuple | None = None, rings: list | None = None,
              env: list | None = None, miles: float | None = None, fields: str = "*", geometry: bool = False,
              order: str | None = None, count: int | None = None, rel: str = "esriSpatialRelIntersects",
              ttl: int = 3 * 86400, timeout: int = 60, centroid_: bool = False, offset: float | None = None) -> list[dict]:
    p: dict[str, Any] = {
        "f": "json", "where": where, "outFields": fields, "returnGeometry": str(geometry).lower(),
        "outSR": 4326, "inSR": 4326, "geometryPrecision": 6, "spatialRel": rel,
        "orderByFields": order, "resultRecordCount": count,
    }
    if centroid_:
        p["returnCentroid"] = "true"
    if offset:
        p["maxAllowableOffset"] = offset
    if point:
        p["geometry"] = json.dumps({"x": point[0], "y": point[1]})
        p["geometryType"] = "esriGeometryPoint"
    elif rings:
        p["geometry"] = json.dumps({"rings": rings})
        p["geometryType"] = "esriGeometryPolygon"
    elif env:
        p["geometry"] = ",".join(str(round(v, 6)) for v in env)
        p["geometryType"] = "esriGeometryEnvelope"
    if miles:
        p["distance"] = miles
        p["units"] = "esriSRUnit_StatuteMile"
    body = qs(p)
    url = layer.rstrip("/") + "/query"
    if len(body) > 1800:
        j = get_json(url, data=body.encode(), headers={"Content-Type": "application/x-www-form-urlencoded"}, ttl=ttl, timeout=timeout)
    else:
        j = get_json(url + "?" + body, ttl=ttl, timeout=timeout)
    if isinstance(j, dict) and j.get("error"):
        raise FetchError(f"{urllib.parse.urlsplit(layer).netloc}: {j['error'].get('message')}")
    return j.get("features", [])


def arc_paths(geom: dict | None) -> list:
    if not geom:
        return []
    return geom.get("paths") or geom.get("rings") or []


# ---------- Overpass (OpenStreetMap) ----------

OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]


def overpass(q: str, timeout: int = 90) -> list[dict]:
    """Ask two mirrors at once and take the first good answer (cached a week: OSM features change slowly)."""
    body = ("data=" + urllib.parse.quote(q)).encode()

    def one(m):
        t = fetch(m, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=timeout, retries=1, ttl=7 * 86400)
        if not t.lstrip().startswith("{"):
            raise FetchError("mirror error")
        return json.loads(t).get("elements", [])

    # Hedged: ask two mirrors; if neither has answered in 12 s, ask the other two as well; take the first good answer.
    from concurrent.futures import FIRST_COMPLETED, wait
    ex = ThreadPoolExecutor(max_workers=len(OVERPASS))
    last: Exception | None = None
    try:
        pending = {ex.submit(one, m) for m in OVERPASS[:2]}
        queued = list(OVERPASS[2:])
        deadline = time.time() + 12
        while pending:
            done, pending = wait(pending, timeout=max(0.1, deadline - time.time()) if queued else None, return_when=FIRST_COMPLETED)
            for f in done:
                try:
                    return f.result()
                except Exception as e:
                    last = e
            if queued and (not pending or time.time() >= deadline):  # slow or failed: bring in the other mirrors
                pending |= {ex.submit(one, m) for m in queued}
                queued = []
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    raise FetchError(f"OpenStreetMap: {last}")


def osm_point(el: dict) -> tuple[float, float] | None:
    if "lat" in el:
        return el["lon"], el["lat"]
    c = el.get("center")
    return (c["lon"], c["lat"]) if c else None


# ---------- drive times (OSRM) ----------

def drive_table(origin: tuple[float, float], dests: list[tuple[float, float]]) -> list[tuple[float | None, float | None]]:
    """Road miles and minutes from origin to each destination."""
    if not dests:
        return []
    out: list[tuple[float | None, float | None]] = []
    for chunk_start in range(0, len(dests), 60):
        chunk = dests[chunk_start:chunk_start + 60]
        coords = ";".join(f"{x:.6f},{y:.6f}" for x, y in [origin] + chunk)
        try:
            j = get_json(f"https://router.project-osrm.org/table/v1/driving/{coords}?sources=0&annotations=distance,duration",
                         ttl=7 * 86400, timeout=40)
            d, t = j["distances"][0][1:], j["durations"][0][1:]
            out += [(None if a is None else a / MI, None if b is None else b / 60) for a, b in zip(d, t)]
        except Exception:
            out += [(None, None)] * len(chunk)
    return out


def pmap(fn, items, workers: int = 8):
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(fn, items))


def png_bytes_ok(b: bytes) -> bool:
    return b[:4] == b"\x89PNG" or b[:3] == b"\xff\xd8\xff"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def compress_image(b: bytes, quality: int = 82) -> tuple[bytes, str]:
    """Re-encode big PNG basemaps as JPEG; keep transparent overlays as PNG."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(b))
        if im.mode in ("RGBA", "LA", "P"):
            out = io.BytesIO(); im.save(out, "PNG", optimize=True); png = out.getvalue()
            if len(png) > 60_000:  # big transparent overlays (contours, highways) are far smaller as WebP with alpha
                w = io.BytesIO(); im.convert("RGBA").save(w, "WEBP", quality=86, method=6)
                if len(w.getvalue()) < len(png) * 0.8:
                    return w.getvalue(), "webp"
            return png, "png"
        out = io.BytesIO(); im.convert("RGB").save(out, "JPEG", quality=quality, optimize=True, progressive=True)
        return out.getvalue(), "jpg"
    except Exception:
        return b, "png" if b[:4] == b"\x89PNG" else "jpg"


def sale_price(v, cfg: dict):
    """A sale price as stored. Some county layers (Spartanburg CAMA) hold the 32-bit float's bit pattern in an integer
    field ($10.00 is 1092616192): registry 'price_encoding': 'float32_bits' decodes it."""
    import struct
    if v in (None, "", " "):
        return None
    try:
        n = float(str(v).replace(",", ""))
    except ValueError:
        return None
    if cfg.get("price_encoding") == "float32_bits" and n >= 2 ** 24:
        n = struct.unpack("<f", struct.pack("<i", int(n)))[0]
    return n
