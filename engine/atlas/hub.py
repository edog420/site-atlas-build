"""The owner's hub: one private page listing every report, who opened it, and which clients fit.

  python3 -m atlas hub add <report dir> --url <artifact url>         add or refresh a report card
  python3 -m atlas hub edition <report id> --client <name> --url <client copy url>   record a locked client copy
  python3 -m atlas hub views <report id> <views.json>                 who opened it (from db_query + db_profiles)
  python3 -m atlas hub matches <report id> <matches.json> [--picks picks.json]
Writes hub/hub.json and hub/thumbs/. Publish the hub/ folder with publish_files.
"""
from __future__ import annotations

import json
import os
import shutil
import sys

from .core import now_iso, save_json

HUB = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "hub")


def _load():
    p = os.path.join(HUB, "hub.json")
    if os.path.exists(p):
        return json.load(open(p))
    return {"updated": now_iso(), "reports": []}


def _save(h):
    h["updated"] = now_iso()
    h["building"] = building(h)
    os.makedirs(HUB, exist_ok=True)
    save_json(os.path.join(HUB, "hub.json"), h, indent=1)
    print(f"hub: {len(h['reports'])} reports → {HUB}/hub.json", file=sys.stderr)


BUILDING_DAYS = 3


def building(h: dict, by=None) -> list:
    """Reports started on any install (the engine has run, so reports/<id>/report.json exists) that have no hub card yet.
    The hub lists them as "Building" so a report started on another account shows the moment its first sync lands,
    not only once it is published. One entry per address (a re-run replaces the older one); older than 3 days drops off."""
    import datetime as _dt
    rd = os.path.join(os.path.dirname(HUB), "reports")
    have = {r["id"] for r in h.get("reports", [])}
    titles = {(r.get("title") or "").lower() for r in h.get("reports", [])}
    cut = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=BUILDING_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = {}
    for rid in sorted(os.listdir(rd)) if os.path.isdir(rd) else []:
        p = os.path.join(rd, rid, "report.json")
        if rid in have or not os.path.isfile(p):
            continue
        try:
            m = json.load(open(p)).get("meta") or {}
        except Exception:
            continue
        t, c = m.get("title") or rid, m.get("created") or ""
        if c < cut or t.lower() in titles:
            continue
        who = m.get("by") or (by(rid) if by else None)
        e = {"id": rid, "title": t, "subtitle": m.get("subtitle", ""), "type": m.get("project_type", ""), "created": c, "by": who}
        k = t.lower()
        if k not in out or c > out[k]["created"]:
            out[k] = e
    return sorted(out.values(), key=lambda e: e["created"], reverse=True)


def _find(h, rid):
    return next((r for r in h["reports"] if r["id"] == rid), None)


def _urls(card: dict, url: str | None) -> dict:
    """Each install (Claude account) keeps its own artifact link for a report; see sync.py."""
    urls = dict(card.get("urls") or {})
    if url:
        from .sync import install
        urls[install()] = url
    return urls


def add(dirp: str, url: str | None, slug: str | None = None):
    rep = json.load(open(os.path.join(dirp, "report.json")))
    h = _load()
    rid = rep["meta"]["id"]
    card = _find(h, rid) or {"id": rid, "views": [], "matches": []}
    S = rep["sections"]
    g = lambda *p: _dig(S, *p)
    d5 = g("demographics", "data", "rings", "5") or {}
    facts = [{"v": f"{g('overview', 'data', 'acres') or 0:g}", "l": "Acres"}]
    if g("zoning", "data", "district", "code"):
        facts.append({"v": g("zoning", "data", "district", "code"), "l": "Zoning"})
    if d5.get("population"):
        facts.append({"v": f"{d5['population']:,}", "l": "People, 5 mi"})
    if d5.get("median_income"):
        facts.append({"v": f"${d5['median_income'] / 1000:.0f}k", "l": "Income, 5 mi"})
    story = (rep.get("research", {}).get("story") or {})
    done = story.get("status") == "done"
    card.update({"title": rep["meta"]["title"], "subtitle": rep["meta"].get("subtitle", ""), "type": rep["meta"].get("project_type", ""),
                 "created": rep["meta"]["created"], "updated": rep["meta"].get("updated") or rep["meta"]["created"],
                 "url": url or card.get("url"), "urls": _urls(card, url), "slug": slug or card.get("slug"), "facts": facts,
                 "headline": story.get("headline") if story.get("status") == "done" else None,
                 "checks": (rep.get("checks") or {}).get("passed"),
                 "center": rep["site"]["center"],
                 "county": rep["site"].get("county") or rep["meta"].get("county"), "state": rep["site"].get("state") or rep["meta"].get("state"),
                 "scores": story.get("scores") if done else None,
                 "strengths": (story.get("strengths") or [])[:4] if done else None,
                 "watch": (story.get("watch") or [])[:4] if done else None})
    src = os.path.join(dirp, "maps", "site-0.jpg")
    if os.path.exists(src):
        os.makedirs(os.path.join(HUB, "thumbs"), exist_ok=True)
        try:
            from PIL import Image
            from .maps import outline_image
            spec = (rep.get("maps") or {}).get("site")
            im = None
            if spec:
                w = Image.open(src).size[0]
                im = outline_image(dirp, spec, rep["site"].get("rings"), width=max(3, round(w / 240)))
            im = im or Image.open(src).convert("RGB")
            im.thumbnail((720, 480))
            im.save(os.path.join(HUB, "thumbs", f"{rid}.jpg"), "JPEG", quality=80)
        except Exception:
            shutil.copy(src, os.path.join(HUB, "thumbs", f"{rid}.jpg"))
        card["thumb"] = f"thumbs/{rid}.jpg"
    write_digest(rep)
    card["digest"] = f"digest/{rid}.json"
    if not _find(h, rid):
        h["reports"].insert(0, card)
    overview_map(h)
    detail_maps(h)
    _save(h)


DROP = {"z", "parcel", "geometry", "rings", "paths", "coords", "polygon", "polygons", "geom", "c", "map", "maps", "ms"}


def _slim(v, depth=0):
    if isinstance(v, dict):
        return {k: _slim(x, depth + 1) for k, x in v.items() if k not in DROP}
    if isinstance(v, list):
        return [_slim(x, depth + 1) for x in v[:12]] + ([f"... {len(v) - 12} more"] if len(v) > 12 else [])
    if isinstance(v, float):
        return round(v, 4)
    return v


def write_digest(rep):
    """A compact, figure-complete copy of the report for the hub's Ask Claude panel."""
    d = {"meta": rep["meta"], "site": _slim(rep["site"]),
         "sections": {k: {"status": v.get("status"), "data": _slim(v.get("data")),
                          "sources": [{"name": s.get("name"), "asOf": s.get("asOf"), "reliability": (s.get("reliability") or {}).get("score")} for s in (v.get("sources") or [])][:4]}
                      for k, v in rep["sections"].items() if isinstance(v, dict)},
         "research": {k: {kk: vv for kk, vv in v.items() if kk != "sources"} for k, v in (rep.get("research") or {}).items()},
         "insights": [{k: i.get(k) for k in ("label", "value", "unit", "formula")} for i in rep.get("insights") or []]}
    os.makedirs(os.path.join(HUB, "digest"), exist_ok=True)
    save_json(os.path.join(HUB, "digest", f"{rep['meta']['id']}.json"), d, separators=(",", ":"))


REGION = (-85.2, 34.6, -81.6, 36.7)  # WNC + East TN, lon/lat


def overview_map(h):
    """One light basemap covering the home region and every report, so the hub can pin all sites."""
    try:
        from .core import merc
        from .maps import export, BASES
        xs = [REGION[0], REGION[2]] + [r["center"]["lon"] for r in h["reports"] if r.get("center")]
        ys = [REGION[1], REGION[3]] + [r["center"]["lat"] for r in h["reports"] if r.get("center")]
        x0, y0 = merc(min(xs) - .1, min(ys) - .1); x1, y1 = merc(max(xs) + .1, max(ys) + .1)
        w, hh = 3200, 2000
        cx, cy, half_w, half_h = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2, (y1 - y0) / 2
        if half_w / half_h < w / hh: half_w = half_h * w / hh
        else: half_h = half_w * hh / w
        bbox = [cx - half_w, cy - half_h, cx + half_w, cy + half_h]
        if (h.get("map") or {}).get("v") == 3 and (h.get("map") or {}).get("bbox") == [round(v, 1) for v in bbox] and os.path.exists(os.path.join(HUB, h["map"]["light"])):
            return
        out = {"bbox": [round(v, 1) for v in bbox], "w": w, "h": hh, "v": 3}
        for k in ("light", "dark"):
            b = export(BASES["streets" if k == "light" else k], bbox, size=(w, hh))  # light: roads, towns and terrain
            if not b:
                return
            ref = export(BASES[k + "_ref"], bbox, size=(w, hh), transparent=True) if k == "dark" else None
            from PIL import Image
            import io
            im = Image.open(io.BytesIO(b)).convert("RGB")
            if ref:
                lab = Image.open(io.BytesIO(ref)).convert("RGBA")
                im.paste(lab, (0, 0), lab)
            fn = f"overview-{k}.jpg"
            im.save(os.path.join(HUB, fn), "JPEG", quality=84, optimize=True, progressive=True)
            out[k] = fn
        h["map"] = out
    except Exception as e:
        print(f"hub: overview map skipped ({e})", file=sys.stderr)


DETAIL_MILES, DETAIL_SIZE = 6, (1600, 1000)  # each site's close-up: 6 mi from center to top edge, about 20 m a pixel


def detail_maps(h, force: bool = False):
    """A sharp close-up basemap per site (light: streets and terrain; dark: dark canvas), which the hub's map fades in as you zoom toward a site."""
    from .maps import export, BASES, frame
    from PIL import Image
    import io
    os.makedirs(os.path.join(HUB, "mapd"), exist_ok=True)
    for r in h["reports"]:
        c = r.get("center")
        if not c:
            continue
        bbox = [round(v, 1) for v in frame(c["lon"], c["lat"], DETAIL_MILES, DETAIL_SIZE[0] / DETAIL_SIZE[1])]
        old = r.get("mapd") or {}
        if not force and old.get("bbox") == bbox and all(os.path.exists(os.path.join(HUB, old.get(k) or "-")) for k in ("light", "dark")):
            continue
        out = {"bbox": bbox}
        try:
            for k, layers in (("light", ("streets",)), ("dark", ("dark", "dark_ref"))):
                base = export(BASES[layers[0]], bbox, size=DETAIL_SIZE)
                if not base:
                    raise RuntimeError(f"{k} basemap did not load")
                im = Image.open(io.BytesIO(base)).convert("RGB")
                for lay in layers[1:]:
                    b = export(BASES[lay], bbox, size=DETAIL_SIZE, transparent=True)
                    if b:
                        ov = Image.open(io.BytesIO(b)).convert("RGBA")
                        im.paste(ov, (0, 0), ov)
                fn = f"mapd/{r['id']}-{k}.jpg"
                im.save(os.path.join(HUB, fn), "JPEG", quality=82, optimize=True, progressive=True)
                out[k] = fn
            r["mapd"] = out
        except Exception as e:
            print(f"hub: close-up map for {r['id']} skipped ({e})", file=sys.stderr)


def refresh_map(force: bool = False):
    """Redraw the region map and every site's close-up."""
    h = _load()
    if force:
        h.pop("map", None)
    overview_map(h)
    detail_maps(h, force)
    _save(h)
    print(json.dumps({"map": h.get("map"), "close_ups": sum(1 for r in h["reports"] if r.get("mapd"))}, indent=1))


def edition(rid: str, client: str, url: str, slug: str | None = None, web: bool = False):
    """Record a locked client copy on its report's card (one per client; a rebuilt copy keeps its first sent date)."""
    h = _load()
    card = _find(h, rid)
    if not card:
        raise SystemExit(f"No report {rid} in the hub. Add it first.")
    old = next((e for e in card.get("editions") or [] if e.get("client") == client), {})
    eds = [e for e in card.get("editions") or [] if e.get("client") != client]
    e = {"client": client, "url": url, "slug": slug or old.get("slug"), "made": old.get("made") or now_iso(), "updated": now_iso()}
    if web:  # a link on the reports website (atlas site): reads come from `atlas site views`, not an artifact db
        e["web"] = True
        e.pop("slug")
    eds.insert(0, e)
    card["editions"] = eds
    _save(h)


def views(rid: str, path: str, copy: str | None = None):
    """views.json: a list of {id, name, opens, seconds, depth, last, first, pdf, ua, sections:{id: seconds}, chapters:{id: seconds},
    clicks:{what: n}, visits:[{at, s, depth, dev, ch}]} (each views/<uid> doc from one artifact's db as is, plus name from db_profiles).
    --copy <client> files them under that client's locked copy; without it they are the working copy's (the owner's own shares).
    Only that copy's reads are replaced, so run it once per artifact."""
    h = _load()
    card = _find(h, rid)
    if not card:
        raise SystemExit(f"No report {rid} in the hub. Add it first.")
    v = json.load(open(path))
    if isinstance(v, dict):
        v = v.get("views") or v.get("docs") or []
    for x in v:
        if isinstance(x.get("data"), dict):  # a db_query row pasted whole
            x.update({k: y for k, y in x.pop("data").items() if k not in x})
        x["copy"] = copy or ""
        x.pop("ua_raw", None)
    # Say who is new or came back since the last sync, so the scheduled sync can notify the owner.
    before = {x.get("id"): x for x in card.get("views") or [] if (x.get("copy") or "") == (copy or "")}
    where = f"{card.get('title') or rid}" + (f" ({copy} copy)" if copy else "")
    for x in v:
        old = before.get(x.get("id"))
        who = x.get("name") or "Someone"
        if not old:
            print(f"NEW READER: {who} opened {where}")
        elif (x.get("opens") or 0) > (old.get("opens") or 0):
            print(f"CAME BACK: {who} opened {where} again ({x.get('opens')} visits)")
        elif (x.get("seconds") or 0) > (old.get("seconds") or 0) + 60:
            print(f"READING: {who} read more of {where}")
    keep = [x for x in card.get("views") or [] if (x.get("copy") or "") != (copy or "")]
    card["views"] = sorted(keep + v, key=lambda x: str(x.get("last", "")), reverse=True)
    for e in card.get("editions") or []:
        if e.get("client") == copy:
            e["synced"] = now_iso()
    card["synced"] = now_iso()
    h["synced"] = now_iso()
    _save(h)


def sync_list():
    """Every artifact whose reads the hub collects: one line per working report and client copy."""
    h = _load()
    out = []
    for r in h["reports"]:
        out.append({"report": r["id"], "copy": "", "slug": r.get("slug"), "url": r.get("url")})
        for e in r.get("editions") or []:
            if e.get("web"):
                continue  # website links: `atlas site views` collects their reads
            out.append({"report": r["id"], "copy": e["client"], "slug": e.get("slug"), "url": e.get("url")})
    for o in out:
        if not o["slug"]:
            print(f"hub: no slug for {o['report']} {o['copy']}: run get_artifact on {o['url']} and store it with --slug, or its reads are skipped",
                  file=sys.stderr)
    print(json.dumps(out, indent=1))


def matches(rid: str, path: str, picks: str | None):
    h = _load()
    card = _find(h, rid)
    if not card:
        raise SystemExit(f"No report {rid} in the hub. Add it first.")
    m = json.load(open(path))
    top = [x for x in m.get("matches", []) if not x.get("inactive") and x.get("score") is not None][:10]
    card["matches"] = [{k: x.get(k) for k in ("name", "company", "score", "confidence", "reasons", "gaps", "unknown")} for x in top]
    if picks:
        card["picks"] = json.load(open(picks))  # Claude's final picks: [{name, company, why, confirm}]
    card["clients_checked"] = m.get("clients")
    _save(h)


def _dig(d, *p):
    for k in p:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def cli(a):
    if a.hub_cmd == "add":
        add(a.dir, a.url, a.slug)
    elif a.hub_cmd == "edition":
        edition(a.id, a.client, a.url, a.slug)
    elif a.hub_cmd == "views":
        views(a.id, a.file, a.copy)
    elif a.hub_cmd == "sync-list":
        sync_list()
    elif a.hub_cmd == "matches":
        matches(a.id, a.file, a.picks)
    elif a.hub_cmd == "map":
        refresh_map(a.force)


def _logo_data_url(path: str) -> str:
    """The logo as a data URL small enough for every report's db: at most 480 x 160, under 200 KB."""
    import base64
    import io
    from PIL import Image
    im = Image.open(path)
    im = im.convert("RGBA") if im.mode not in ("RGB", "RGBA") else im
    k = min(1.0, 480 / im.width, 160 / im.height)
    if k < 1:
        im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
    for fmt, kw, mime in (("PNG", {"optimize": True}, "png"), ("WEBP", {"quality": 90}, "webp")):  # noqa: B007 (mime is read after the loop)
        b = io.BytesIO(); im.save(b, fmt, **kw)
        if b.tell() < 140_000 or fmt == "WEBP":
            break
    if b.tell() > 200_000:
        raise SystemExit("brand: that logo is still over 200 KB after resizing; use a simpler image")
    return f"data:image/{mime};base64," + base64.b64encode(b.getvalue()).decode()


def brand_cli(a):
    """Write hub/brand.json. Open reports (owner view) and the hub read it every 20 s and apply it live;
    the owner's view of each report saves it into that report, so clients' open views update too."""
    import re
    p = os.path.join(HUB, "brand.json")
    b = json.load(open(p)) if os.path.exists(p) else {}
    if a.logo:
        b["logo"] = _logo_data_url(a.logo)
    if a.clear_logo:
        b["logo"] = ""
    if a.firm is not None:
        b["firm"] = a.firm.strip()[:120]
    if a.accent is not None:
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", a.accent):
            raise SystemExit("brand: --accent must look like #1f3a5f")
        b["accent"] = a.accent
    b["updated"] = now_iso()
    json.dump(b, open(p, "w"), separators=(",", ":"))
    print(json.dumps({"brand": p, "firm": b.get("firm", ""), "logo_kb": len(b.get("logo", "")) // 1024, "accent": b.get("accent", ""), "updated": b["updated"]}))
