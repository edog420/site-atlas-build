"""Who owns the land around the site, and what else the site's owner holds. The assemblage view LandVision and Reonomy sell."""
from __future__ import annotations

import re

from .core import FetchError, arc_query, get_json
from .locate import _parcel_from, _parcel_layers
from .maps import frame_for_rings
from .mod_site import R, S, add_parcel, site_rings

TOUCH_MILES = 60 / 5280  # 60 ft: catches parcels across a road or a sliver strip, not the next lot over
OWNER_JUNK = re.compile(r"^(UNKNOWN|NONE|N/?A|OWNER UNKNOWN|STATE OF|CITY OF|COUNTY OF|UNITED STATES|USA\b)", re.I)


def _layer(ctx):
    """The parcel layer the site came from (county first, statewide fallback), minus the per-parcel address lookup."""
    for pm, label in _parcel_layers(ctx["site"]["state"], ctx["site"]["county"]):
        if pm.get("url") and (pm.get("map") or {}).get("owner"):
            try:  # a layer that now wants a login (NC OneMap since late 2026) or is down falls through to the next
                j = get_json(pm["url"] + "?f=json", ttl=3600, timeout=20)
                if isinstance(j, dict) and j.get("error"):
                    continue
            except FetchError:
                continue
            return {k: v for k, v in pm.items() if k != "site_address"}, label
    return None, None


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def full_mail(p: dict) -> str | None:
    """The tax bill's mailing address in one line. Layers that split it (NC OneMap: mailadd, munit, mcity, mstate, mzip)
    are joined; a line that already ends in a state and ZIP is kept as is."""
    m = re.sub(r"\s+", " ", str(p.get("mail") or "")).strip(" ,")
    if not m:
        return None
    if re.search(r"\b[A-Z]{2}[\s,]+\d{5}(-?\d{4})?$", m.upper()):
        return m
    tail = " ".join(str(p.get(k) or "").strip() for k in ("mail_unit", "mail_city", "mail_state", "mail_zip") if str(p.get(k) or "").strip())
    return f"{m} {tail}".strip() if tail else m


def _row(p: dict) -> dict:
    acres = _num(p.get("acres")) or _num(p.get("deed_acres")) or p.get("gis_acres")
    return {"pin": p.get("pin"), "owner": p.get("owner"), "address": p.get("address"), "use": p.get("use"),
            "acres": round(acres, 2) if acres else None, "total_value": _num(p.get("total_value")),
            "land_value": _num(p.get("land_value")), "sale_date": p.get("sale_date"), "mail": p.get("mail"), "mail_full": full_mail(p)}


def _owner_key(o) -> str:
    k = re.sub(r"[^A-Z0-9& ]", "", str(o or "").upper())
    k = re.sub(r"\s*&\s*$", "", k)  # assessor names cut off after "&"
    return re.sub(r"\s+(LLC|INC|LP|LLP|CORP|CO)$", "", re.sub(r"\s+", " ", k)).strip()


def _group_key(r: dict) -> str:
    """One owner can be recorded two ways ("DIXON, DEANA C" and "DIXON, DEANA CAMP"): the same mailing address joins them."""
    return ("@" + _owner_key(r["mail"])) if r.get("mail") else (_owner_key(str(r.get("owner") or "").split(";")[0]) or "Owner not listed")


def neighbors(ctx):
    site, ms = ctx["site"], ctx["maps"]
    rings = site_rings(ctx)
    pm, label = _layer(ctx)
    if not pm or not rings:
        return R("error", {}, note="No parcel layer with owners for this county.")
    county, st = site["county"], site["state"]
    site_pins = {str(p.get("pin") or "").upper() for p in site.get("parcels", [])}
    site_owners = {_owner_key(o) for p in site.get("parcels", []) for o in str(p.get("owner") or "").split(";") if o.strip()}
    feats = []
    for r in rings[:4]:
        feats += arc_query(pm["url"], rings=[r], miles=TOUCH_MILES, geometry=True, count=80, timeout=90)
    seen, adj = set(), []
    for f in feats:
        p = _parcel_from(f["attributes"], f.get("geometry"), pm, county, st, label)
        pin = str(p.get("pin") or "").upper()
        if not pin or pin in site_pins or pin in seen:
            continue
        seen.add(pin)
        p["_rings"] = p.pop("rings", [])
        adj.append(p)
    rows = [dict(_row(p), same_owner=bool({_owner_key(o) for o in str(p.get("owner") or "").split(";")} & site_owners)) for p in adj]
    rows.sort(key=lambda x: -(x["acres"] or 0))
    # Owners around the site, largest holding first: who to call to grow the site
    by_owner: dict[str, dict] = {}
    for r in rows:
        k = _group_key(r)
        o = by_owner.setdefault(k, {"_key": k, "owner": r["owner"] or "Owner not listed", "parcels": 0, "acres": 0.0, "total_value": 0.0, "mail": r["mail"], "mail_full": r.get("mail_full"), "same_owner": r["same_owner"]})
        o["parcels"] += 1
        o["acres"] += r["acres"] or 0
        o["total_value"] += r["total_value"] or 0
    owners = sorted(by_owner.values(), key=lambda o: -o["acres"])
    for o in owners:
        o["acres"] = round(o["acres"], 2)
        o["total_value"] = round(o["total_value"]) or None
    site_acres = site.get("acres_recorded") or site.get("acres_gis") or 0
    adj_acres = round(sum(r["acres"] or 0 for r in rows), 2)
    # Map: the site plus every adjoining parcel, one colour per owner (the six largest), the rest grey
    style_of = {}
    for i, o in enumerate(owners):
        o["style"] = f"neighbor-{i}" if i < 6 else "neighbor-x"
        style_of[o["_key"]] = o["style"]
    all_rings = rings + [rr for p in adj for rr in p["_rings"]]
    if all_rings:
        ms.new("neighbors", "Adjoining owners", frame_for_rings(all_rings, pad=0.12), "imagery")
        for p in adj:
            r = _row(p)
            props = {"n": r["owner"] or "Owner not listed", "Parcel": r["pin"], "Acres": r["acres"], "Use": r["use"]}
            if r["total_value"]:
                props["Tax value"] = f"${r['total_value']:,.0f}"
            ms.add("neighbors", "polygon", p["_rings"], style=style_of.get(_group_key(r), "neighbor-x"), props={k: v for k, v in props.items() if v not in (None, "")})
        add_parcel(ms, "neighbors", ctx)
    for o in owners:
        o.pop("_key", None)
    data = {"count": len(rows), "acres": adj_acres, "owners_count": len(owners),
            "assemblage_acres": round(site_acres + adj_acres, 2) if site_acres else None,
            "parcels": rows[:40], "owners": owners[:15],
            "note": "Parcels touching the site or across a road or strip within 60 ft. Owners and values are the county's records."}
    return R(data=data, sources=[S(label, pm.get("url"))])


def holdings(ctx):
    site = ctx["site"]
    pm, label = _layer(ctx)
    owners = [p.get("owner") for p in site.get("parcels", []) if p.get("owner")]
    if not pm or not owners:
        return R("error", {}, note="No owner on record for the site.")
    owner = owners[0].split(";")[0].strip()  # several owners on one record: search the first
    if OWNER_JUNK.match(owner.strip()):
        return R(data={"owner": owner, "count": 0, "parcels": [], "note": "Public or unlisted owner; holdings not searched."}, sources=[S(label, pm.get("url"))])
    of = pm["map"]["owner"]
    if isinstance(of, list):
        of = of[0]
    name = re.sub(r"\s+", " ", owner.strip().upper())
    cut = name.endswith("&")  # the assessor cut the name short: match the part that is there
    esc = re.sub(r"\s*&$", "", name).replace("'", "''")
    where = f"UPPER({of}) LIKE '{esc}%'" if cut else f"UPPER({of}) = '{esc}'"
    cf = pm.get("county_field")
    if cf:
        where += f" AND UPPER({cf}) LIKE '{site['county'].upper().replace(' COUNTY', '').replace(chr(39), chr(39) * 2)}%'"
    mail = next((p.get("mail") for p in site.get("parcels", []) if p.get("mail")), None)
    mf = pm["map"].get("mail")
    try:
        feats = [dict(f, how="name") for f in arc_query(pm["url"], where=where, geometry=True, offset=0.00005, count=200, timeout=90)]
        if mail and isinstance(mf, str) and len(str(mail).strip()) > 6:
            mw = f"UPPER({mf}) = '{str(mail).strip().upper().replace(chr(39), chr(39) * 2)}'"
            if cf:
                mw += where[where.index(" AND UPPER(" + cf):]
            feats += [dict(f, how="mail") for f in arc_query(pm["url"], where=mw, geometry=True, offset=0.00005, count=200, timeout=90)]
    except FetchError as e:
        return R("error", {"owner": owner}, note=str(e))
    site_pins = {str(p.get("pin") or "").upper() for p in site.get("parcels", [])}
    rows, seen = [], set()
    for f in feats:
        p = _parcel_from(f["attributes"], f.get("geometry"), pm, site["county"], site["state"], label)
        pin = str(p.get("pin") or "").upper()
        if not pin or pin in seen:
            continue
        seen.add(pin)
        rows.append(dict(_row(p), is_site=pin in site_pins, matched_by="same owner name" if f["how"] == "name" else "same mailing address"))
    rows.sort(key=lambda x: (not x["is_site"], -(x["acres"] or 0)))
    others = [r for r in rows if not r["is_site"]]
    data = {"owner": owner, "mail": mail,
            "count": len(others), "acres": round(sum(r["acres"] or 0 for r in others), 2),
            "total_value": round(sum(r["total_value"] or 0 for r in others)) or None,
            "parcels": others[:40], "capped": len(feats) >= 200,
            "by_mail": sum(1 for r in others if r["matched_by"] == "same mailing address"),
            "note": f"Other parcels in {site['county']} County recorded to the same owner name or mailed to the same address as the site's tax bill."}
    return R(data=data, sources=[S(label, pm.get("url"))])
