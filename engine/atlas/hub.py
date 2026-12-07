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
    card.update({"title": rep["meta"]["title"], "subtitle": rep["meta"].get("subtitle", ""), "type": rep["meta"].get("project_type", ""),
                 "created": rep["meta"]["created"], "updated": rep["meta"].get("updated") or rep["meta"]["created"],
                 "url": url or card.get("url"), "facts": facts,
                 "headline": story.get("headline") if story.get("status") == "done" else None,
                 "checks": (rep.get("checks") or {}).get("passed"),
                 "center": rep["site"]["center"]})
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
    if not _find(h, rid):
        h["reports"].insert(0, card)
    _save(h)


def views(rid: str, path: str):
    """views.json: a list of {name, opens, seconds, depth, last, first, pdf, sections:{id: seconds}} (names from db_profiles)."""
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
