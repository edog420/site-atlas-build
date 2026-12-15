"""The zoning ordinance's own charts in the report: the allowed-use table and the density (dimensional) table.

  python3 -m atlas ordinance reports/<id> --pdf <url or file> [--uses 33-39] [--density 40-43] [--district R-2]
  python3 -m atlas ordinance reports/<id> --none "why"      # looked, the ordinance has no such charts

Many counties and towns publish these tables in their zoning ordinance (Buncombe County: Table 1, Permitted Use Table,
and Table 2, Dimensional Requirements). When the pages are not given they are found by reading the PDF's text. Each
page is drawn as a picture into the report's maps/ folder, with the site's district column (use table) or row
(density table) shaded, and listed in report.json under "ordinance". The report shows them as their own section next
to Zoning. An HTML code page (Municode, American Legal) works too: it is printed to PDF first, then read the same way.
Not every ordinance has these charts; when none are found the report leaves the section out.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile

from .core import fetch, now_iso, save_json

MAX_PAGES = 14  # per chart
DPI = 150

USE_HEAD = re.compile(r"(?i)\b((permitted|allowed|principal|land)[\s-]+uses?[\s-]+(table|chart|matrix|schedule))\b|\b(table|schedule|matrix)\s+of\s+(permitted\s+|allowed\s+|principal\s+)?uses\b|\buse\s+(table|matrix|chart)\b|\btable\s+[\d.:-]+\s*[-–:,]?\s*(permitted\s+uses|uses\s+permitted|uses\b)")
DEN_HEAD = re.compile(r"(?i)\b(dimensional|density|densities|lot|bulk|area|intensity|setback|height|yard)((\s+and\s+|\s*/\s*)\w+)?[\s,-]+(requirements|standards|regulations|table|chart|schedule)\b|\btable\s+of\s+(dimensional|density|area)\b|\bpermitted\s+densities\b")
TOC = re.compile(r"\.{6,}\s*\d+\s*$", re.M)  # table of contents leaders
CELL = re.compile(r"(?<![\w-])(P|C|S|SR|SE|SU|PS|CU|PC|A|X|L|N)(?![\w-])")


def _pages(spec: str | None) -> list[int]:
    out = []
    for part in re.split(r"\s*,\s*", spec or ""):
        if not part:
            continue
        a, _, b = part.partition("-")
        out += list(range(int(a), int(b or a) + 1))
    return out


def _norm(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())


def get_pdf(src: str, work: str) -> str:
    """A local PDF from a file path, a PDF URL, or an HTML code page (printed to PDF in the browser)."""
    if os.path.exists(src):
        return src
    out = os.path.join(work, "ordinance.pdf")
    b = fetch(src, binary=True, timeout=120, ttl=7 * 86400)
    if b[:5] == b"%PDF-":
        open(out, "wb").write(b)
        return out
    from playwright.sync_api import sync_playwright  # an HTML ordinance page: print it
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page()
        pg.goto(src, wait_until="networkidle", timeout=90000)
        pg.wait_for_timeout(2500)
        pg.pdf(path=out, format="Letter", print_background=True, landscape=False)
        br.close()
    return out


def page_texts(pdf: str) -> list[str]:
    import pdfplumber
    with pdfplumber.open(pdf) as d:
        return [(pg.extract_text() or "") for pg in d.pages]


def _cells(t: str) -> int:
    return len(CELL.findall(t))


def _rows(t: str) -> int:
    """Lines that read like a table row of figures (three or more numbers), not prose that quotes a number."""
    n = 0
    for ln in t.splitlines():
        if re.search(r"(?i)\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4}|\bpage\s+\d+\s+of\b|\d{4}-\d\d-\d\d", ln):
            continue  # dates and page footers
        nums, toks = len(re.findall(r"(?<![\w.\-/§])\d[\d,.]*(?![\w\-/(])", ln)), len(ln.split())
        n += nums >= 2 and nums >= 0.35 * toks
    return n


def find(texts: list[str]) -> dict:
    """1-based page runs for the use table and the density table, read from the text. {} for a kind not found."""
    found = {}
    for kind, head in (("uses", USE_HEAD), ("density", DEN_HEAD)):
        best, skip = None, set()
        for i, t in enumerate(texts):
            if i in skip:
                continue
            if TOC.search(t) and len(TOC.findall(t)) > 3:
                continue
            m = head.search(t)
            if not m:
                continue
            # a real table page, not text that mentions one: many short cells (uses) or many numbers (density)
            ok = _cells(t) >= 25 if kind == "uses" else _rows(t) >= 5
            if not ok:
                continue
            run = [i]
            label = m.group(0).lower()
            codes = lambda ln: [c for c in re.findall(r"(?<![\w-])[A-Z]{1,4}-?\d{0,3}[A-Z]?(?![\w-])", ln) if not CELL.fullmatch(c)]
            lines = [ln for ln in t.splitlines() if len(codes(ln)) >= 5]
            hdr = max(lines, key=lambda ln: len(codes(ln))).strip() if kind == "uses" and lines else None  # the row of district codes, repeated on each page
            for j in range(i + 1, min(len(texts), i + MAX_PAGES)):
                u = texts[j]
                if (label in u.lower() or head.search(u)) and (_cells(u) >= 15 if kind == "uses" else _rows(u) >= 3):
                    run.append(j)
                elif hdr and hdr in u and _cells(u) >= 10:
                    run.append(j)  # the same district header row: the table goes on
                elif kind == "density" and _rows(u) >= 8 and not re.match(r"(?i)\s*(sec(tion)?\.?\s+[\d:.]+|article)", u[:40]):
                    run.append(j)  # more rows of the same table
                elif kind == "uses" and _cells(u) >= 40 and not re.search(r"(?i)\bsec(tion)?\.?\s+\d", u[:200]):
                    run.append(j)  # a continuation page without the repeated title
                elif re.match(r"(?i)\s*(foot\s*notes?\b|notes?\s*(to\s+table|[:\d])|\*)", u[:80]):
                    run.append(j)  # the table's footnotes run onto the next page
                else:
                    break
            skip.update(run)
            # the longest table wins (the base district table, not an overlay's short one); the first on a tie
            titled = any(head.search(ln) for ln in t.splitlines() if re.match(r"(?i)\s*table\s+[\w.:-]+", ln))
            score = len(run) + (4 if titled else 0) - (0.5 if re.search(r"(?i)overlay", t[:300]) else 0)
            if best is None or score > best[0]:
                best = (score, run)
        if best:
            found[kind] = [p + 1 for p in best[1]]
    return found


def _shade(pdf: str, n: int, img: str, district: str, kind: str) -> str | None:
    """Shade the district's column (use table) or row (density table) on the drawn page. Returns how it was marked."""
    if not district:
        return None
    import pdfplumber
    from PIL import Image, ImageDraw
    key = _norm(district)
    with pdfplumber.open(pdf) as d:
        pg = d.pages[n - 1]
        W, H = float(pg.width), float(pg.height)
        words = pg.extract_words(keep_blank_chars=False, use_text_flow=False, x_tolerance=1.5)
        hz = [e for e in pg.edges if e["orientation"] == "h" and e["x1"] - e["x0"] > 20]  # table rules
        vt = [e for e in pg.edges if e["orientation"] == "v" and e["bottom"] - e["top"] > 8]
    hits = [w for w in words if _norm(w["text"]) == key]
    if not hits and kind == "uses":
        hits = _range_hits(words, district)  # a column headed by a range, like "R-20 - R-6" for R-12
    if not hits:
        return None
    codeish = re.compile(r"^[A-Z]{1,4}-?\d{0,3}[A-Z]?$")
    im = Image.open(img).convert("RGB")
    sx, sy = im.width / W, im.height / H
    ov = Image.new("RGBA", im.size, (0, 0, 0, 0))
    g = ImageDraw.Draw(ov)
    how = None
    for w in hits:
        same_line = [o for o in words if abs((o["top"] + o["bottom"]) - (w["top"] + w["bottom"])) < 16 and o is not w and codeish.match(o["text"])]
        if kind == "uses" or len(same_line) >= 3:  # a header row of district codes: shade the column below it
            if len(same_line) < 2:
                continue
            xs = sorted([o["x0"] for o in same_line] + [w["x0"]])
            i = xs.index(w["x0"])
            gap = min([b - a for a, b in zip(xs, xs[1:])] or [30])
            x0 = w["x0"] - min(gap * 0.45, (w["x0"] - xs[i - 1]) * 0.5 if i else gap * 0.45)
            x1 = w["x1"] + min(gap * 0.45, (xs[i + 1] - w["x1"]) * 0.5 if i + 1 < len(xs) else gap * 0.45)
            body = [o for o in words if o["top"] > w["bottom"] and re.fullmatch(r"\d{1,3}", o["text"]) is None]
            rules = [e["top"] for e in hz if e["top"] > w["bottom"] and e["x0"] <= x0 + 2 and e["x1"] >= x1 - 2]
            bottom = max(rules) if rules else max([o["bottom"] for o in body if o["bottom"] < H - 50] or [H - 60])  # the table's last rule
            cx, cy = (w["x0"] + w["x1"]) / 2, (w["top"] + w["bottom"]) / 2
            down = [e for e in vt if e["top"] <= cy + 2 and e["bottom"] > w["bottom"]]  # ruled column edges through the header
            lefts, rights = [e for e in down if e["x0"] < cx - 1], [e for e in down if e["x0"] > cx + 1]
            if lefts and rights:
                le, ri = max(lefts, key=lambda e: e["x0"]), min(rights, key=lambda e: e["x0"])
                x0, x1 = le["x0"], ri["x0"]
                low = [e["bottom"] for e in vt if abs(e["x0"] - x0) < 1.5 or abs(e["x0"] - x1) < 1.5]
                bottom = max(low)
                head_top = min(e["top"] for e in vt if (abs(e["x0"] - x0) < 1.5 or abs(e["x0"] - x1) < 1.5) and e["bottom"] > w["top"])
                w = {**w, "top": max(head_top, w["top"] - 30) + 4}
            g.rectangle([x0 * sx, (w["top"] - 4) * sy, x1 * sx, (bottom + 4) * sy], fill=(255, 196, 0, 70), outline=(214, 140, 0, 200), width=3)
            how = "column"
            break
        if w["x0"] < W * 0.25:  # a district row label at the left: shade the row to the next label below it
            across = [e for e in hz if e["x0"] <= w["x0"] + 2 and e["x1"] >= w["x1"]]
            above = [e["top"] for e in across if e["top"] <= w["top"] + 1]
            below = [e["top"] for e in across if e["top"] >= w["bottom"] - 1]
            if above and below:  # the ruled cell the label sits in, across the whole table
                y0, y1 = max(above), min(below)
                row = [e for e in hz if abs(e["top"] - y0) < 1.5 or abs(e["top"] - y1) < 1.5]
                x0, x1 = min(e["x0"] for e in row), max(e["x1"] for e in row)
            else:
                labels = sorted(o["top"] for o in words if o["x0"] < W * 0.2 and o["top"] > w["top"] + 6 and codeish.match(o["text"]) and _norm(o["text"]) != key)
                y0, y1, x0, x1 = w["top"] - 6, (labels[0] if labels else min(w["top"] + 90, H - 60)) - 4, w["x0"] - 6, W - 30
            g.rectangle([x0 * sx, y0 * sy, x1 * sx, y1 * sy], fill=(255, 196, 0, 70), outline=(214, 140, 0, 200), width=3)
            how = "row"
            break
    if how:
        Image.alpha_composite(im.convert("RGBA"), ov).convert("RGB").save(img, quality=84)
    return how


def _range_hits(words: list, district: str) -> list:
    """A header cell that spans a range of districts ("R-20 -" over "R-6") and takes in this one: one merged word box."""
    m = re.fullmatch(r"([A-Z]+)-?(\d+(?:\.\d+)?)", str(district).upper().replace(" ", ""))
    if not m:
        return []
    pre, num = m.group(1), float(m.group(2))
    rx = re.compile(r"^" + pre + r"-?(\d+(?:\.\d+)?)-?$")
    cand = [w for w in words if rx.match(w["text"].upper())]
    for a in cand:
        for b in cand:
            if b is a or not (0 < b["top"] - a["top"] < 24) or min(a["x1"], b["x1"]) - max(a["x0"], b["x0"]) < 2:
                continue
            lo, hi = sorted(float(rx.match(w["text"].upper()).group(1)) for w in (a, b))
            if lo < num < hi or num in (lo, hi):
                return [{**a, "x0": min(a["x0"], b["x0"]), "x1": max(a["x1"], b["x1"]), "bottom": b["bottom"]}]
    return []


def draw(pdf: str, n: int, out: str) -> tuple[int, int]:
    base = out[:-4]
    subprocess.run(["pdftoppm", "-jpeg", "-jpegopt", "quality=84", "-r", str(DPI), "-f", str(n), "-l", str(n), "-singlefile", pdf, base], check=True)
    from PIL import Image
    with Image.open(out) as im:
        return im.size


def build(d: str, src: str, uses: str | None = None, density: str | None = None, district: str | None = None,
          title: str | None = None, quiet: bool = False) -> dict:
    """Find, draw and list the charts in d/report.json. Returns the "ordinance" entry."""
    import json
    p = os.path.join(d, "report.json")
    rep = json.load(open(p))
    zd = ((rep.get("sections", {}).get("zoning") or {}).get("data") or {}).get("district") or {}
    district = district or zd.get("code") or ""
    work = tempfile.mkdtemp(prefix="ord-")
    try:
        pdf = get_pdf(src, work)
        texts = page_texts(pdf)
        auto = find(texts)
        runs = {"uses": _pages(uses) or auto.get("uses") or [], "density": _pages(density) or auto.get("density") or []}
        os.makedirs(os.path.join(d, "maps"), exist_ok=True)
        for f in os.listdir(os.path.join(d, "maps")):
            if f.startswith("ord-"):
                os.remove(os.path.join(d, "maps", f))
        charts = []
        for kind, label in (("uses", "Allowed uses by district"), ("density", "Density and dimensional rules")):
            pages = [n for n in runs[kind] if 1 <= n <= len(texts)][:MAX_PAGES]
            if not pages:
                continue
            tok = re.compile(r"(?<![\w-])" + re.escape(district).replace(r"\-", r"[-\s]?") + r"(?![\w-])", re.I) if district else None
            if tok and kind == "density" and not _pages(density) and not any(tok.search(texts[n - 1]) for n in pages):
                print(f"ordinance: {kind} table on pages {pages[0]}-{pages[-1]} does not list {district}; left out", file=sys.stderr)
                continue  # a table for other districts (another zone's own table), not this site's
            head = USE_HEAD if kind == "uses" else DEN_HEAD
            name = next((ln.strip()[:90] for ln in texts[pages[0] - 1].splitlines() if re.match(r"(?i)\s*table\s+[\w.:-]+", ln) and head.search(ln)), None)
            pg = []
            for n in pages:
                f = f"maps/ord-{kind}-{n}.jpg"
                w, h = draw(pdf, n, os.path.join(d, f))
                mark = _shade(pdf, n, os.path.join(d, f), district, kind)
                pg.append({"n": n, "file": f, "w": w, "h": h, **({"mark": mark} if mark else {})})
            charts.append({"kind": kind, "title": label, "table": name, "pages": pg})
        entry = {"status": "done" if charts else "none", "url": src if not os.path.exists(src) else None, "title": title,
                 "district": district or None, "jurisdiction": zd.get("jurisdiction"), "charts": charts, "read": now_iso()[:10],
                 "pages_total": len(texts)}
        if charts and entry["url"]:
            from .reliability import rate
            nm = title or ((zd.get("jurisdiction") + " zoning ordinance") if zd.get("jurisdiction") else "Zoning ordinance")
            entry["sources"] = [{"name": nm, "url": entry["url"], "asOf": entry["read"], "reliability": rate(nm, entry["url"])}]
        if not charts:
            entry["note"] = "The ordinance was read, but no allowed-use or density table was found in it."
        rep["ordinance"] = {k: v for k, v in entry.items() if v is not None}
        save_json(p, rep, separators=(",", ":"))
        if not quiet:
            for c in charts:
                print(f"ordinance: {c['kind']:<8} pages {c['pages'][0]['n']}-{c['pages'][-1]['n']}  {c.get('table') or ''}  "
                      f"district {district or '-'} marked on {sum(1 for x in c['pages'] if x.get('mark'))} of {len(c['pages'])}", file=sys.stderr)
            if not charts:
                print("ordinance: no use or density table found; pass --uses / --density pages if they are there", file=sys.stderr)
        return rep["ordinance"]
    finally:
        shutil.rmtree(work, ignore_errors=True)


def none(d: str, why: str) -> None:
    import json
    p = os.path.join(d, "report.json")
    rep = json.load(open(p))
    for f in os.listdir(os.path.join(d, "maps")) if os.path.isdir(os.path.join(d, "maps")) else []:
        if f.startswith("ord-"):
            os.remove(os.path.join(d, "maps", f))
    rep["ordinance"] = {"status": "none", "note": why, "read": now_iso()[:10], "charts": []}
    save_json(p, rep, separators=(",", ":"))
    print("ordinance: marked as no charts:", why, file=sys.stderr)
