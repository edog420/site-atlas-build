"""Guardrails against made-up facts.

Runs on every merge, and on demand: `python3 -m atlas check <report dir>`.
- Every research section must cite sources with a working https link and the date it was read.
- Every figure written in the story, headlines and summaries must appear in the report's data
  (engine sections, research tables, or insights). A figure that appears nowhere is flagged.
- Old sources are flagged so they get refreshed or labelled.
Errors block publishing (the playbook says so); warnings are shown to the owner.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys

NUM = re.compile(r"(?<![\w.])\$?\d[\d,]*(?:\.\d+)?\s*(?:%|k|K|M|million|billion)?")
SKIP_KEYS = {"sources", "url", "lon", "lat", "geometry", "id", "pin", "alt_pin", "geoid", "maps", "c"}


def _norm_forms(v: float) -> set[str]:
    """Every way a known value could be written: at 0, 1 or 2 decimals, plainly or in thousands (k) or millions (m)."""
    out = set()
    for d in (0, 1, 2):
        out.add(f"{v:.{d}f}")
        out.add("k" + f"{v / 1e3:.{d}f}")
        out.add("m" + f"{v / 1e6:.{d}f}")
    return out


def _token_form(tok: str):
    """The one canonical form of a written figure, at the precision it was written."""
    t = tok.strip().lower().replace("$", "").replace(",", "").strip()
    scale = ""
    for suf, sc in (("million", "m"), ("billion", "b"), ("k", "k"), ("m", "m"), ("%", "")):
        if t.endswith(suf):
            t, scale = t[: -len(suf)].strip(), sc
            break
    try:
        float(t)
    except ValueError:
        return None
    d = len(t.split(".")[1]) if "." in t else 0
    if scale == "b":
        return "m" + f"{float(t) * 1000:.{d}f}"
    return scale + f"{float(t):.{d}f}"


def _collect(obj, bag: set[str], key: str = ""):
    if key in SKIP_KEYS:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            _collect(v, bag, k)
    elif isinstance(obj, list):
        for v in obj:
            _collect(v, bag, key)
    elif isinstance(obj, bool):
        return
    elif isinstance(obj, (int, float)):
        bag |= _norm_forms(float(obj))
    elif isinstance(obj, str):
        for m in NUM.finditer(obj):
            f = _parse(m.group(0))
            if f is not None:
                bag |= _norm_forms(f)


def _parse(tok: str):
    t = tok.strip().lower().replace("$", "").replace(",", "")
    mult = 1.0
    for suf, m in (("million", 1e6), ("billion", 1e9), ("k", 1e3), ("m", 1e6), ("%", 1)):
        if t.endswith(suf):
            t, mult = t[: -len(suf)].strip(), m
            break
    try:
        return float(t) * mult
    except ValueError:
        return None


def _is_trivial(v: float, tok: str) -> bool:
    # years, small counts and ring distances are not claims that need tracing
    if 1900 <= v <= 2100 and "." not in tok and "$" not in tok and "%" not in tok:
        return True
    return v in (0, 1, 2, 3, 4, 5, 10, 15, 20, 30, 100) and "$" not in tok


def run_checks(rep: dict) -> dict:
    errors, warnings = [], []
    today = dt.date.today()
    known: set[str] = set()
    _collect(rep.get("sections", {}), known)
    _collect(rep.get("insights", []), known)
    res = rep.get("research", {})
    for k, r in res.items():
        if k != "story" and r.get("status") == "done":
            _collect({kk: vv for kk, vv in r.items() if kk not in ("headline", "summary")}, known)

    for k, r in res.items():
        if r.get("status") != "done":
            continue
        srcs = r.get("sources") or []
        if not srcs:
            errors.append({"where": k, "issue": "No sources. Every research section needs at least one."})
        for s in srcs:
            if not str(s.get("url", "")).startswith("https://"):
                errors.append({"where": k, "issue": f"Source '{s.get('name')}' has no https link."})
            a = s.get("asOf") or s.get("accessed")
            if not a:
                warnings.append({"where": k, "issue": f"Source '{s.get('name')}' has no date read."})
            else:
                try:
                    d = dt.date.fromisoformat(str(a)[:10])
                    if (today - d).days > 730:
                        warnings.append({"where": k, "issue": f"Source '{s.get('name')}' is from {d}, over two years old."})
                except ValueError:
                    pass
        # figures in prose must trace to data
        texts = []
        if k == "story":
            texts = [r.get("headline", "")] + list(r.get("paragraphs", [])) + list(r.get("strengths", [])) + list(r.get("watch", [])) + [x.get("note", "") for x in r.get("scores", [])]
        else:
            texts = [r.get("headline", ""), r.get("summary", "")] + list(r.get("points", []))
        for t in texts:
            for m in NUM.finditer(t or ""):
                tok = m.group(0).strip()
                v = _parse(tok)
                if v is None or _is_trivial(v, tok):
                    continue
                form = _token_form(tok)
                if form is not None and form not in known:
                    errors.append({"where": k, "issue": f"The figure '{tok}' is not found anywhere in the report's data. Add it to a sourced table or remove it.",
                                   "text": t[:160]})
    return {"errors": errors, "warnings": warnings, "checked": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "passed": not errors}


def main(path: str) -> int:
    p = os.path.join(path, "report.json") if os.path.isdir(path) else path
    rep = json.load(open(p))
    out = run_checks(rep)
    print(json.dumps(out, indent=1))
    return 0 if out["passed"] else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
