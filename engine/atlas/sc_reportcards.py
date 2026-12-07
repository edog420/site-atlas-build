"""SC School Report Card ratings: Overall rating (Excellent to Unsatisfactory), the 0 to 100 points behind it,
and the Academic Achievement and Student Progress ratings, keyed by the state's seven-digit school id.

Built once from the SC Department of Education "Report Card Data for Researchers" workbook on screportcards.com
and kept as a small table in the cache. The newest year's link is read from the site's own data page, so a new
year is picked up without code changes.
"""
import json, os, re, shutil, tempfile, time, urllib.request, zipfile
import xml.etree.ElementTree as ET

from .core import CACHE, UA, fetch

SITE = "https://screportcards.com"
TABLE = os.path.join(CACHE, "sc_reportcards_v1.json")
TTL = 60 * 86400
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
LEVEL = {"E": "Elementary", "M": "Middle", "H": "High"}


def _latest():
    """(year, workbook url) for the newest 'report card data for researchers' file."""
    for y in range(int(time.strftime("%Y")) + 1, 2021, -1):
        try:
            s = fetch(f"{SITE}/files/{y}//data-files/", ttl=7 * 86400)
        except Exception:
            continue
        m = re.search(r'href="(/files/%d/data-files/report-card-data-for-researchers[^"]*)"' % y, s)
        if m:
            return y, SITE + m[1]
    raise RuntimeError("SC report card data link not found")


def _sheet(z, name):
    """Rows of one sheet as lists of strings. Read straight from the XML: the state file has numeric cells
    padded with whitespace that strict readers reject."""
    wb = z.read("xl/workbook.xml").decode()
    rid = re.search(r'<sheet [^>]*name="%s"[^>]*r:id="([^"]+)"' % re.escape(name), wb)[1]
    rels = z.read("xl/_rels/workbook.xml.rels").decode()
    tgt = re.search(r'<Relationship [^>]*Id="%s"[^>]*Target="([^"]+)"' % rid, rels) or \
        re.search(r'<Relationship [^>]*Target="([^"]+)"[^>]*Id="%s"' % rid, rels)
    path = "xl/" + tgt[1].lstrip("/").replace("xl/", "")
    ss = []
    if "xl/sharedStrings.xml" in z.namelist():
        ss = ["".join(t.text or "" for t in si.iter(NS + "t")) for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(NS + "si")]
    rows = []
    for row in ET.fromstring(z.read(path)).find(NS + "sheetData"):
        r = {}
        for c in row:
            col = re.match(r"[A-Z]+", c.get("r") or "")
            v = c.find(NS + "v")
            if v is not None:
                val = ss[int(v.text)] if c.get("t") == "s" else v.text
            else:
                i = c.find(NS + "is")
                val = "".join(x.text or "" for x in i.iter(NS + "t")) if i is not None else None
            r[col[0] if col else len(r)] = (re.sub(r"\s+", " ", val).strip() if isinstance(val, str) else val) or None
        rows.append(r)
    return rows


def _build():
    year, url = _latest()
    tmp = tempfile.mkdtemp(prefix="screp-")
    try:
        p = os.path.join(tmp, "rc.xlsx")
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=600) as r, open(p, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        with zipfile.ZipFile(p) as z:
            rows = _sheet(z, "REPORT_CARD_RATINGS")
        hdr = {v: k for k, v in rows[0].items()}
        g = lambda r, k: r.get(hdr.get(k))
        table = {}
        for r in rows[1:]:
            sid = g(r, "SCHOOLID")
            if not sid or not g(r, "RATE_OVERALL"):
                continue
            def num(k):
                try:
                    return round(float(g(r, k)), 1)
                except (TypeError, ValueError):
                    return None
            table.setdefault(str(sid), {"name": g(r, "SchoolNm"), "district": g(r, "DistrictNm"), "rows": []})["rows"].append({
                "level": LEVEL.get(g(r, "SCHOOLTYPECD"), g(r, "SCHOOLTYPECD")), "span": g(r, "SPAN"),
                "grade": g(r, "RATE_OVERALL"), "score": num("PCT_OVERALL"),
                "achievement": g(r, "RATE_ACHIEVE"), "progress": g(r, "RATE_PROGRESS")})
        ry = int(g(rows[1], "ReportCardYear") or year)
        out = {"built": time.strftime("%Y-%m-%d"), "url": url, "year": f"{ry - 1}-{str(ry)[2:]}", "schools": table}
        with open(TABLE + ".tmp", "w") as f:
            json.dump(out, f)
        os.replace(TABLE + ".tmp", TABLE)
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def table():
    if os.path.exists(TABLE) and time.time() - os.path.getmtime(TABLE) < TTL:
        with open(TABLE) as f:
            return json.load(f)
    try:
        return _build()
    except Exception:
        if os.path.exists(TABLE):  # stale beats nothing
            with open(TABLE) as f:
                return json.load(f)
        raise


def _norm(s):
    s = (s or "").lower().replace("&", "and")
    s = re.sub(r"\b(school|the|of|elem|elementary|middle|high|academy|center|for|and)\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def match(schools, st_leaids):
    """Attach SC ratings to public schools. st_leaids maps NCES id -> state district id ('SC-2301')."""
    t = table()
    by = {}
    for sid, x in t["schools"].items():
        by.setdefault((sid[:4], _norm(x["name"])), sid)
    n = 0
    for s in schools:
        lea = re.sub(r"\D", "", st_leaids.get(s.get("id")) or "")
        if s.get("type") != "Public" or not lea:
            continue
        sid = by.get((lea, _norm(s["name"])))
        if not sid:
            continue
        rows = t["schools"][sid]["rows"]
        r = next((x for x in rows if x["level"] == s.get("level")), rows[0])
        s["dpi"] = {"grade": r["grade"], "score": r["score"], "grade_year": t["year"], "glp": r.get("achievement"), "glp_year": t["year"],
                    "growth": r.get("progress"), "code": sid}
        n += 1
    return n, t
