"""The owner's hub: one private page listing every report, who opened it, and which clients fit.

  python3 -m atlas hub add <report dir> --url <artifact url>         add or refresh a report card
  python3 -m atlas hub views <report id> <views.json>                 who opened it (from db_query + db_profiles)
  python3 -m atlas hub matches <report id> <matches.json> [--picks picks.json]
Writes hub/hub.json and hub/thumbs/. Publish the hub/ folder with publish_files.
"""
from __future__ import annotations

import json
import os
import shutil
import sys

from .core import now_iso

HUB = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "hub")


def _load():
    p = os.path.join(HUB, "hub.json")
    if os.path.exists(p):
        return json.load(open(p))
    return {"updated": now_iso(), "reports": []}


def _save(h):
    h["updated"] = now_iso()
    os.makedirs(HUB, exist_ok=True)
    json.dump(h, open(os.path.join(HUB, "hub.json"), "w"), indent=1, default=str)
    print(f"hub: {len(h['reports'])} reports → {HUB}/hub.json", file=sys.stderr)


def _find(h, rid):
    return next((r for r in h["reports"] if r["id"] == rid), None)


def add(dirp: str, url: str | None):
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
                 "url": url or card.get("url"), "facts": facts,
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
            im = Image.open(src).convert("RGB")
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
    json.dump(d, open(os.path.join(HUB, "digest", f"{rep['meta']['id']}.json"), "w"), separators=(",", ":"), default=str)


REGION = (-85.2, 34.6, -81.6, 36.7)  # WNC + East TN, lon/lat


def overview_map(h):
    """One light basemap covering the home region and every report, so the hub can pin all sites."""
    try:
        from .core import merc
        from .maps import export, BASES
        xs = [REGION[0], REGION[2]] + [r["center"]["lon"] for r in h["reports"] if r.get("center")]
        ys = [REGION[1], REGION[3]] + [r["center"]["lat"] for r in h["reports"] if r.get("center")]
        x0, y0 = merc(min(xs) - .1, min(ys) - .1); x1, y1 = merc(max(xs) + .1, max(ys) + .1)
        w, hh = 2400, 1500
        cx, cy, half_w, half_h = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2, (y1 - y0) / 2
        if half_w / half_h < w / hh: half_w = half_h * w / hh
        else: half_h = half_w * hh / w
        bbox = [cx - half_w, cy - half_h, cx + half_w, cy + half_h]
        if (h.get("map") or {}).get("v") == 2 and (h.get("map") or {}).get("bbox") == [round(v, 1) for v in bbox] and os.path.exists(os.path.join(HUB, h["map"]["light"])):
            return
        out = {"bbox": [round(v, 1) for v in bbox], "w": w, "h": hh, "v": 2}
        for k in ("light", "dark"):
            b = export(BASES[k], bbox, size=(w, hh))
            if not b:
                return
            ref = export(BASES[k + "_ref"], bbox, size=(w, hh), transparent=True)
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


def views(rid: str, path: str):
    """views.json: a list of {name, opens, seconds, depth, last, first, pdf, ua, sections:{id: seconds}, chapters:{id: seconds}, visits:[{at, s, depth, dev}]}
    (copy each views/<uid> doc from the report db as is; names from db_profiles)."""
    h = _load()
    card = _find(h, rid)
    if not card:
        raise SystemExit(f"No report {rid} in the hub. Add it first.")
    v = json.load(open(path))
    card["views"] = sorted(v, key=lambda x: str(x.get("last", "")), reverse=True)
    _save(h)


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
        add(a.dir, a.url)
    elif a.hub_cmd == "views":
        views(a.id, a.file)
    elif a.hub_cmd == "matches":
        matches(a.id, a.file, a.picks)
