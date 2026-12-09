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

# A figure, with an optional scale. The scale must end the word: "10 kids", "5 km" and "3 Main St" are plain 10, 5 and 3.
NUM = re.compile(r"(?<![\w.])(?<!§ )(?<!§)\$?\d[\d,]*(?:\.\d+)?(?:\s*(?:%|(?:k|K|M|million|billion)(?![A-Za-z])))?")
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
    errors += _consistency(rep)
    # RPR is required on every report in the owner's project (the owner's rule). A project whose private keys file has
    # RPR_EMAIL (or that sets ATLAS_RPR=required) has an RPR account; there a missing RPR is an error. Elsewhere it is a note.
    from .core import key
    mn = res.get("market_now") or {}
    rpr_required = bool(key("RPR_EMAIL")) or (key("ATLAS_RPR") or "").lower() == "required"
    if mn.get("status") != "done" and not mn.get("waived_by_owner"):
        if rpr_required:
            errors.append({"where": "market_now", "issue": "RPR data is missing. Check the RPR sign-in in the Claude app's browser; if it lapsed, ask the "
                           "owner to sign in again (every time), then collect with atlas/rpr_extract.js and run `atlas rpr`. See PLAYBOOK.md, RPR."})
        else:
            warnings.append({"where": "market_now", "issue": "No RPR market data (this project has no RPR account set up). The report goes out "
                             "without the \"Housing market now\" section. To add it, see PLAYBOOK.md, RPR."})
    # Street view photos go in every report (the owner's rule). "partial" means not captured yet; "unavailable" means Google
    # has no imagery on the roads by the site, which is a fine answer.
    sv = (rep.get("sections") or {}).get("streetview")
    if "overview" in (rep.get("sections") or {}) and (sv is None or sv.get("status") in ("partial", "error")):
        errors.append({"where": "streetview", "issue": "Street view photos are missing. Capture them in the Claude app's browser "
                       "(`atlas streetview plan`, then `faces` and `import`). See PLAYBOOK.md, Street view."})
    elif sv and sv.get("status") == "done" and not ((sv.get("data") or {}).get("qa") or {}).get("ok"):
        errors.append({"where": "streetview", "issue": "Street view photos did not pass the visual check. Capture them again."})
    return {"errors": errors, "warnings": warnings, "checked": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "passed": not errors}


def _prose(rep: dict):
    """Every sentence of written prose, with the section it sits in."""
    for k, r in (rep.get("research") or {}).items():
        if not isinstance(r, dict) or r.get("status") != "done":
            continue
        parts = [r.get("headline", ""), r.get("summary", "")] + list(r.get("points", []) or []) + list(r.get("paragraphs", []) or []) \
            + list(r.get("strengths", []) or []) + list(r.get("watch", []) or []) + [x.get("note", "") for x in r.get("scores", []) or []]
        for t in parts:
            for sent in re.split(r"(?<=[.!?])\s+", t or ""):
                if sent:
                    yield k, sent
    for ins in rep.get("insights") or []:
        for f in ("headline", "read", "text"):
            if isinstance(ins, dict) and isinstance(ins.get(f), str):
                yield "insights", ins[f]


def _close(a: float, b: float, tol: float = 0.03) -> bool:
    return abs(a - b) <= tol * max(abs(a), abs(b), 1)


def _consistency(rep: dict) -> list[dict]:
    """The same metric must not show two values across sections (land $/ac, front traffic, stream on site, sewer distance)."""
    out, sec, res = [], rep.get("sections") or {}, rep.get("research") or {}
    d = lambda k: ((sec.get(k) or {}).get("data") or {})
    front = (d("traffic").get("front") or {}).get("aadt")
    on_site = d("water").get("stream_on_site")
    sewers = [l["nearest_ft"] for l in d("utilities").get("lines") or [] if l.get("kind") == "sewer" and l.get("nearest_ft")]
    sewer_ft = min(sewers) if sewers else None
    comps_ac = (res.get("land_comps") or {}).get("indicated_per_acre") if (res.get("land_comps") or {}).get("status") == "done" else None
    def bad(where, sent, why):
        out.append({"where": where, "issue": f"Conflicts with the report's own data: {why}", "text": sent[:160]})
    for k, t in _prose(rep):
        low = t.lower()
        if front:
            for m in re.finditer(r"([\d,]{3,}) cars a day", t):
                v = float(m.group(1).replace(",", ""))
                if re.search(r"front|pass|out front|on (nc|us|sr|i-)", low) and not _close(v, front, 0.01):
                    bad(k, t, f"{m.group(1)} cars a day, but the count in front of the site is {front:,}.")
        if on_site is True and re.search(r"stream runs (along|beside|near|next to)|stream (borders|edges)", low):
            bad(k, t, "says a stream runs along the site, but a mapped stream crosses it.")
        if on_site is True and re.search(r"\bno (mapped )?streams?\b|stream-free|no water features", low):
            bad(k, t, "says no stream, but a mapped stream crosses the site.")
        if on_site is False and re.search(r"stream (crosses|runs through|on) (the )?(site|parcel|property)", low):
            bad(k, t, "says a stream crosses the site, but none is mapped on it.")
        if sewer_ft:
            for m in re.finditer(r"(?<![\d,.])(\d[\d,]*(?:\.\d+)?)\s*(mi|miles?|ft|feet)\b[^.]{0,40}sewer|sewer[^.]{0,40}?(?<![\d,.])(\d[\d,]*(?:\.\d+)?)\s*(mi|miles?|ft|feet)\b", low):
                num_, unit = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
                v = float(num_.replace(",", "")) * (5280 if unit.startswith("mi") else 1)
                if "plant" not in low and not _close(v, sewer_ft, 0.12 if unit.startswith("mi") else 0.03):
                    bad(k, t, f"sewer {num_} {unit}, but the nearest public sewer main is {sewer_ft:,} ft ({sewer_ft / 5280:.1f} mi).")
        if comps_ac and k == "story":
            for m in re.finditer(r"\$([\d,]+(?:\.\d+)?)\s*(k)?\s*(an acre|/ac|per acre)", t):
                v = float(m.group(1).replace(",", "")) * (1000 if m.group(2) else 1)
                if not _close(v, comps_ac, 0.05) and not re.search(r"broad|every|all (larger|recorded|land)|market|assess|tracts", low):
                    bad(k, t, f"${v:,.0f} an acre, but the land comps indicate ${comps_ac:,.0f}. Say which measure it is.")
    return out


def main(path: str) -> int:
    p = os.path.join(path, "report.json") if os.path.isdir(path) else path
    rep = json.load(open(p))
    out = run_checks(rep)
    print(json.dumps(out, indent=1))
    return 0 if out["passed"] else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
