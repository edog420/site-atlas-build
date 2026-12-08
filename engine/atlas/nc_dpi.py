"""NC DPI school grades: School Performance Grades (letter + score) and the latest
proficiency and growth, keyed by the state's six-digit school code.

Built once from two official DPI downloads and kept as a small table in the cache:
- the School Report Card researcher data set (rcd_acc_spg2: grades by year)
- the latest School Assessment and Other Indicator workbook (names, growth, proficiency)
Links are read from DPI's own pages so a new year is picked up without code changes.
"""
import json, os, re, shutil, tempfile, time, urllib.request, zipfile

from .core import CACHE, UA, fetch

DPI = "https://www.dpi.nc.gov"
SRC_PAGE = DPI + "/data-reports/school-report-cards/school-report-card-resources-researchers"
SETS_PAGE = DPI + "/districts-schools/accountability-and-testing/school-accountability-and-reporting/accountability-data-sets-and-reports"
TABLE = os.path.join(CACHE, "nc_dpi_grades_v1.json")
TTL = 60 * 86400


def _links(url):
    s = fetch(url, ttl=7 * 86400)
    out = []
    for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', s, re.S):
        out.append((m[1] if m[1].startswith("http") else DPI + m[1], re.sub("<[^>]+>", "", m[2]).strip()))
    return out


def _download(url, path):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=600) as r, open(path, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)


def _build():
    import openpyxl
    src = next((u for u, t in _links(SRC_PAGE) if re.search(r"SRC Data Set .*1 of 2", t)), None)
    sets = _links(SETS_PAGE)
    ind = next(((u, t) for u, t in sets if "School Assessment and Other Indicator Data" in t), None)
    if not src or not ind:
        raise RuntimeError("DPI data links not found")
    tmp = tempfile.mkdtemp(prefix="dpi-")
    try:
        table, names = {}, {}
        # Names, growth and proficiency from the newest indicator workbook.
        _download(ind[0], os.path.join(tmp, "ind.xlsx"))
        yr = re.search(r"(\d{4})-(\d{2})", ind[1])
        ind_year = f"{yr[1]}-{yr[2]}" if yr else None
        wb = openpyxl.load_workbook(os.path.join(tmp, "ind.xlsx"), read_only=True)
        for r in wb["School Growth"].iter_rows(values_only=True, min_row=4):
            if r[1] and r[5] == "All Students" and r[6] == "Overall":
                table.setdefault(str(r[1]), {}).update(name=r[2], lea=r[0], span=r[4], growth=r[7], growth_year=ind_year)
        for r in wb["Combined Test Results"].iter_rows(values_only=True, min_row=4):
            if r[1] and str(r[1]) in table and r[5] == "All Students" and r[6] == "All Subjects":
                table[str(r[1])].update(glp=r[7], glp_year=ind_year)
        wb.close()
        os.remove(os.path.join(tmp, "ind.xlsx"))
        # Letter grades by year from the report card data set.
        _download(src, os.path.join(tmp, "src.zip"))
        with zipfile.ZipFile(os.path.join(tmp, "src.zip")) as z:
            n = next(x for x in z.namelist() if x.endswith("rcd_acc_spg2.xlsx"))
            z.extract(n, tmp)
            spg = os.path.join(tmp, n)
        os.remove(os.path.join(tmp, "src.zip"))
        ws = openpyxl.load_workbook(spg, read_only=True).active
        hdr = None
        for r in ws.iter_rows(values_only=True):
            if hdr is None:
                hdr = {k: i for i, k in enumerate(r)}
                continue
            if r[hdr["subgroup"]] != "ALL" or not r[hdr["spg_grade"]]:
                continue
            code, y = str(r[hdr["agency_code"]]), int(r[hdr["year"]])
            t = table.setdefault(code, {})
            if y >= t.get("_y", 0):
                t.update(_y=y, grade=re.sub(r"NG$", "", str(r[hdr["spg_grade"]])), score=r[hdr["spg_score"]],
                         grade_year=f"{y - 1}-{str(y)[2:]}")
        for t in table.values():
            t.pop("_y", None)
        out = {"built": time.strftime("%Y-%m-%d"), "src": src, "ind": ind[0], "schools": table}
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
    s = re.sub(r"\b(school|the)\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def match(schools, lea_names):
    """Attach DPI grades to NC public schools. lea_names maps NCES id -> district name."""
    t = table()
    by = {}
    for code, x in t["schools"].items():
        if x.get("name"):
            by.setdefault((_norm(x.get("lea")), _norm(x["name"])), code)
    n = 0
    for s in schools:
        lea = lea_names.get(s.get("id"))
        if s.get("type") != "Public" or not lea:
            continue
        code = by.get((_norm(lea), _norm(s["name"])))
        if not code:
            continue
        x = t["schools"][code]
        s["dpi"] = {k: x.get(k) for k in ("grade", "score", "grade_year", "growth", "glp", "glp_year") if x.get(k) is not None}
        s["dpi"]["code"] = code
        n += 1
    return n, t
