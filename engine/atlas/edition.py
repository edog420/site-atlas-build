"""Client copies: a locked snapshot of a report, made for one client, that never changes after it is sent.

  python3 -m atlas edition <report dir> --client "Acme Capital" [--custom custom.json] [--pdf]

The owner customizes the working report (the Customize button saves to its db doc custom/report).
Claude reads that doc with db_get, saves it as custom.json, and runs this. It writes
<report dir>/editions/<client-slug>/ with the layout and branding baked into report.json
(meta.custom, meta.locked). The page then never reads the db for its layout and shows no
Customize button to anyone, the owner included. Publish that folder as a new artifact,
one per client, and share it. Later edits to the working report do not reach it.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

from .core import now_iso

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TEMPLATE = os.path.join(ROOT, "web", "report")
KEYS = ("hidden", "order", "sorder", "notes", "client", "firm", "logo", "accent", "title", "headline", "cover_note", "preset", "text")
LOGO = re.compile(r"^data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:48] or "client"


def clean_custom(c: dict | None, client: str) -> dict:
    c = c or {}
    if isinstance(c.get("data"), dict):  # a db_get answer pasted whole
        c = c["data"]
    out = {k: c[k] for k in KEYS if k in c}
    out["hidden"] = [str(x) for x in out.get("hidden") or []]
    out["order"] = [str(x) for x in out.get("order") or []]
    out["sorder"] = {str(k): [str(x) for x in v] for k, v in (out.get("sorder") or {}).items() if isinstance(v, list)}
    out["notes"] = {str(k): str(v)[:1200] for k, v in (out.get("notes") or {}).items() if str(v).strip()}
    out["text"] = {str(k)[:200]: str(v)[:1500] for k, v in list((out.get("text") or {}).items())[:800] if isinstance(v, str) and v.strip()} if isinstance(out.get("text"), dict) else {}
    if out.get("logo") and not LOGO.match(out["logo"]):
        out["logo"] = ""
    if out.get("accent") and not re.match(r"^#[0-9a-fA-F]{6}$", out["accent"]):
        out["accent"] = ""
    if client:
        out["client"] = client
    return out


def make(dirp: str, client: str, custom_path: str | None, pdf: bool, name: str | None) -> str:
    rep = json.load(open(os.path.join(dirp, "report.json")))
    if rep["meta"].get("locked"):
        raise SystemExit("That folder is already a client copy. Point at the working report.")
    custom = clean_custom(json.load(open(custom_path)) if custom_path else rep["meta"].get("custom"), client)
    out = os.path.join(dirp, "editions", name or slug(client))
    if os.path.exists(out):
        shutil.rmtree(out)
    os.makedirs(out)
    rep["meta"]["custom"] = custom
    rep["meta"]["locked"] = True
    rep["meta"]["edition"] = {"client": client, "made": now_iso(), "from": rep["meta"]["id"]}
    json.dump(rep, open(os.path.join(out, "report.json"), "w"), separators=(",", ":"), default=str)
    shutil.copy(os.path.join(TEMPLATE, "index.html"), os.path.join(out, "index.html"))
    shutil.copytree(os.path.join(TEMPLATE, "lib"), os.path.join(out, "lib"))
    # the house logos (nav, hero, footer, PDF cover): without them a client copy shows broken images
    brand = os.path.join(dirp, "brand") if os.path.isdir(os.path.join(dirp, "brand")) else os.path.join(TEMPLATE, "brand")
    if os.path.isdir(brand):
        shutil.copytree(brand, os.path.join(out, "brand"))
    if os.path.isdir(os.path.join(dirp, "maps")):
        shutil.copytree(os.path.join(dirp, "maps"), os.path.join(out, "maps"))
    if os.path.exists(os.path.join(dirp, "thumb.jpg")):
        shutil.copy(os.path.join(dirp, "thumb.jpg"), os.path.join(out, "thumb.jpg"))
    if pdf:
        js = os.path.join(ROOT, "scripts", "render_pdf.js")
        if subprocess.call(["node", js, out]) != 0:
            print("edition: PDF not rendered; the page builds one when a reader asks", file=sys.stderr)
    files = sorted(os.path.relpath(os.path.join(r, f), out) for r, _, fs in os.walk(out) for f in fs)
    print(json.dumps({"dir": out, "client": client, "title": (custom.get("title") or rep["meta"]["title"]) + " for " + client, "files": files}, indent=1))
    return out


def cli(a):
    make(a.dir, a.client, a.custom, a.pdf, a.name)
