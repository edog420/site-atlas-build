"""Read any spreadsheet (CSV, TSV, Excel) and guess what each column means.

The guess is a starting point. Claude looks at the mapping it prints, fixes anything wrong with --map,
and says what it assumed. Nothing is silently dropped: unmapped columns are listed.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime


def read_table(path: str) -> tuple[list[str], list[dict]]:
    p = path.lower()
    if p.endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        best = None
        for ws in wb.worksheets:  # the sheet with the most filled rows wins
            rows = [r for r in ws.iter_rows(values_only=True) if any(v not in (None, "") for v in r)]
            if rows and (best is None or len(rows) > len(best)):
                best = rows
        if not best:
            return [], []
        hi = _header_row(best)
        head = [str(h).strip() if h is not None else f"Column {i + 1}" for i, h in enumerate(best[hi])]
        return head, [dict(zip(head, r)) for r in best[hi + 1:]]
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    dialect = csv.Sniffer().sniff(text[:5000], delimiters=",\t;|") if text.strip() else csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    if not rows:
        return [], []
    hi = _header_row(rows)
    head = [h.strip() or f"Column {i + 1}" for i, h in enumerate(rows[hi])]
    return head, [dict(zip(head, r)) for r in rows[hi + 1:]]


def _header_row(rows) -> int:
    """The first row that is mostly text is the header (exports often start with a title line)."""
    for i, r in enumerate(rows[:10]):
        cells = [c for c in r if c not in (None, "")]
        if len(cells) >= max(2, len(r) * 0.5) and sum(1 for c in cells if isinstance(c, str) and not _looks_num(c)) >= len(cells) * 0.7:
            return i
    return 0


def _looks_num(s) -> bool:
    return bool(re.fullmatch(r"[\s$€£]*-?[\d,]+(\.\d+)?\s*%?\s*", str(s)))


def key(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip()


def guess(head: list[str], fields: dict[str, list[str]]) -> dict[str, str]:
    """fields: our name -> list of patterns (regex on normalized header). Best, unique match per field."""
    out, used = {}, set()
    for f, pats in fields.items():
        for pat in pats:
            hit = next((h for h in head if h not in used and re.search(pat, key(h))), None)
            if hit:
                out[f] = hit
                used.add(hit)
                break
    return out


def num(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("$", "")
    m = re.match(r"^-?\d+(\.\d+)?", s)
    if not m:
        return None
    x = float(m.group(0))
    if re.search(r"\d\s*[kK]\b", s):
        x *= 1e3
    elif re.search(r"\d\s*(m|mm|million)\b", s, re.I):
        x *= 1e6
    return x


def to_date(v):
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()[:19]
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%m-%d-%Y", "%d-%b-%Y", "%b %d, %Y"):
        for cand in (s, s[:10], s.split(" ")[0]):
            try:
                return datetime.strptime(cand, fmt).date()
            except ValueError:
                continue
    return None
