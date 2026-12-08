"""Map frames: one Web Mercator box per map, raster layers exported to files, vector features in lon/lat."""
from __future__ import annotations

import math
import os

from .core import compress_image, envelope, fetch, merc, png_bytes_ok, qs

ESRI = "https://server.arcgisonline.com/ArcGIS/rest/services"
BASES = {
    "imagery": f"{ESRI}/World_Imagery/MapServer",
    "light": f"{ESRI}/Canvas/World_Light_Gray_Base/MapServer",
    "dark": f"{ESRI}/Canvas/World_Dark_Gray_Base/MapServer",
    "streets": f"{ESRI}/World_Street_Map/MapServer",
    "topo": "https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer",
    "hillshade": "https://basemap.nationalmap.gov/arcgis/rest/services/USGSShadedReliefOnly/MapServer",
    "light_ref": f"{ESRI}/Canvas/World_Light_Gray_Reference/MapServer",
    "dark_ref": f"{ESRI}/Canvas/World_Dark_Gray_Reference/MapServer",
    "transport": f"{ESRI}/Reference/World_Transportation/MapServer",
}

W, H = 1440, 960


def frame(lon: float, lat: float, miles: float, aspect: float = W / H) -> list[float]:
    """Mercator bbox centered on the site, `miles` from center to the top edge."""
    x0, y0, x1, y1 = envelope(lon, lat, miles)
    mx0, my0 = merc(x0, y0)
    mx1, my1 = merc(x1, y1)
    cx, cy = merc(lon, lat)
    hh = (my1 - my0) / 2
    hw = hh * aspect
    return [cx - hw, cy - hh, cx + hw, cy + hh]


def frame_for_rings(rings: list, pad: float = 0.35, min_miles: float = 0.18) -> list[float]:
    xs, ys = [], []
    for r in rings:
        for x, y in r:
            mx, my = merc(x, y)
            xs.append(mx); ys.append(my)
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    hw, hh = (max(xs) - min(xs)) / 2 * (1 + pad * 2), (max(ys) - min(ys)) / 2 * (1 + pad * 2)
    lat = sum(y for r in rings for _, y in r) / sum(len(r) for r in rings)
    min_h = min_miles * 1609.344 / math.cos(math.radians(lat))  # mercator meters stretch with latitude
    hh = max(hh, hw / (W / H), min_h)
    hw = hh * (W / H)
    return [cx - hw, cy - hh, cx + hw, cy + hh]


def export(service: str, bbox: list[float], *, layers: str | None = None, transparent: bool = False,
           image_server: bool = False, size=(W, H), timeout: int = 90) -> bytes | None:
    p = {
        "bbox": ",".join(f"{v:.2f}" for v in bbox), "bboxSR": 3857, "imageSR": 3857,
        "size": f"{size[0]},{size[1]}", "f": "image",
        "format": "png32" if transparent else "jpg", "transparent": "true" if transparent else None,
        "layers": layers, "dpi": 120,
    }
    if "tiles.arcgis.com/tiles/" in service:  # a tile-only cache: stitch its tiles
        return export_tiles(service, bbox, size=size, timeout=timeout)
    if image_server:
        p = {"bbox": p["bbox"], "bboxSR": 3857, "imageSR": 3857, "size": p["size"], "f": "image", "format": "jpgpng"}
    url = f"{service}/{'exportImage' if image_server else 'export'}?{qs(p)}"
    try:
        b = fetch(url, binary=True, timeout=timeout, retries=2, ttl=7 * 86400)
        return b if png_bytes_ok(b) else None
    except Exception:
        return None


def export_tiles(service: str, bbox: list[float], *, size=(W, H), timeout: int = 90) -> bytes | None:
    """Render bbox (Web Mercator) from a tiled map service's cache, at the deepest level it holds, as PNG bytes."""
    import io
    from PIL import Image
    try:
        info = fetch(f"{service}?f=json", ttl=30 * 86400, timeout=timeout, retries=1)
        import json as _j
        ti = _j.loads(info)["tileInfo"]
        ts, ox, oy = ti["rows"], ti["origin"]["x"], ti["origin"]["y"]
        x0, y0, x1, y1 = bbox
        want = (x1 - x0) / size[0]
        lods = sorted(ti["lods"], key=lambda l: l["level"])
        for lod in reversed(lods):  # deepest level whose tile at the centre exists
            if lod["resolution"] < want / 4:
                continue
            res, z = lod["resolution"], lod["level"]
            span = ts * res
            cx, cy = int(((x0 + x1) / 2 - ox) // span), int((oy - (y0 + y1) / 2) // span)
            try:
                fetch(f"{service}/tile/{z}/{cy}/{cx}", binary=True, timeout=timeout, retries=0, ttl=30 * 86400)
                break
            except Exception:
                continue
        else:
            return None
        c0, c1 = int((x0 - ox) // span), int((x1 - ox) // span)
        r0, r1 = int((oy - y1) // span), int((oy - y0) // span)
        if (c1 - c0 + 1) * (r1 - r0 + 1) > 64:
            return None
        canvas = Image.new("RGBA", ((c1 - c0 + 1) * ts, (r1 - r0 + 1) * ts), (0, 0, 0, 0))
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                try:
                    b = fetch(f"{service}/tile/{z}/{r}/{c}", binary=True, timeout=timeout, retries=1, ttl=30 * 86400)
                    canvas.paste(Image.open(io.BytesIO(b)).convert("RGBA"), ((c - c0) * ts, (r - r0) * ts))
                except Exception:
                    continue
        left, top = (x0 - (ox + c0 * span)) / res, ((oy - r0 * span) - y1) / res
        im = canvas.crop((round(left), round(top), round(left + (x1 - x0) / res), round(top + (y1 - y0) / res)))
        im = im.resize(size, Image.NEAREST)
        out = io.BytesIO(); im.save(out, "PNG")
        return out.getvalue()
    except Exception:
        return None


class MapSet:
    def __init__(self, out_dir: str):
        self.dir = os.path.join(out_dir, "maps")
        os.makedirs(self.dir, exist_ok=True)
        self.maps: dict[str, dict] = {}

    def new(self, mid: str, title: str, bbox: list[float], base: str = "light", *, base_url: str | None = None,
            image_server: bool = False) -> dict:
        m = {"id": mid, "title": title, "bbox": [round(v, 2) for v in bbox], "w": W, "h": H, "layers": [], "features": [], "legend": []}
        self.maps[mid] = m
        self.raster(mid, "Base", base_url or BASES[base], base=True, image_server=image_server)
        return m

    def raster(self, mid: str, name: str, service: str, *, layers: str | None = None, base: bool = False,
               opacity: float = 1.0, on: bool = True, image_server: bool = False, blend: str | None = None) -> bool:
        m = self.maps[mid]
        b = export(service, m["bbox"], layers=layers, transparent=not base, image_server=image_server)
        if not b:
            m.setdefault("missing", []).append(name)
            return False
        b, ext = compress_image(b)
        fn = f"{mid}-{len(m['layers'])}.{ext}"
        with open(os.path.join(self.dir, fn), "wb") as f:
            f.write(b)
        m["layers"].append({"name": name, "file": f"maps/{fn}", "opacity": opacity, "on": on, "base": base, "blend": blend})
        return True

    def add(self, mid: str, kind: str, coords, *, style: str, label: str | None = None, props: dict | None = None):
        """kind: point (lon,lat) | line (paths) | polygon (rings). style names a look the page knows."""
        self.maps[mid]["features"].append({"k": kind, "c": coords, "s": style, "l": label, "p": props or {}})

    def legend(self, mid: str, label: str, style: str):
        lg = self.maps[mid]["legend"]
        if not any(x["l"] == label for x in lg):
            lg.append({"l": label, "s": style})


def outline_image(out_dir: str, spec: dict, rings: list, width: int = 5):
    """The site map's aerial (PIL image) with the parcel drawn in, or None."""
    from PIL import Image, ImageDraw
    from .core import merc
    base = next((l for l in spec.get("layers", []) if l.get("base")), None)
    if not base or not os.path.exists(os.path.join(out_dir, base["file"])):
        return None
    im = Image.open(os.path.join(out_dir, base["file"])).convert("RGB")
    W, H = im.size
    x0, y0, x1, y1 = spec["bbox"]
    dr = ImageDraw.Draw(im, "RGBA")
    for r in rings or []:
        pts = []
        for lon, lat in r:
            x, y = merc(lon, lat)
            pts.append(((x - x0) / (x1 - x0) * W, (y1 - y) / (y1 - y0) * H))
        if len(pts) > 2:
            dr.polygon(pts, fill=(255, 214, 10, 28))
            dr.line(pts + [pts[0]], fill=(255, 214, 10, 255), width=width, joint="curve")
    return im


def make_thumb(out_dir: str, spec: dict, rings: list, path: str = "thumb.jpg") -> str | None:
    """A 1200×630 link-preview picture: the site map's aerial with the parcel drawn in."""
    try:
        im = outline_image(out_dir, spec, rings)
        if im is None:
            return None
        W, H = im.size
        tw, th = 1200, 630
        s = max(tw / W, th / H)
        im = im.resize((round(W * s), round(H * s)))
        L, T = (im.width - tw) // 2, (im.height - th) // 2
        im.crop((L, T, L + tw, T + th)).save(os.path.join(out_dir, path), "JPEG", quality=84)
        return path
    except Exception:
        return None
