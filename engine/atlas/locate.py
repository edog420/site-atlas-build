"""Find the site: parcel numbers or an address, plus county and state, to parcels, outline and Census areas."""
from __future__ import annotations

import json
import os
import re

from .core import FetchError, arc_query, centroid, get_json, qs, ring_area_acres

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REG_DIR = os.path.join(HERE, "registry")

STATES = {"NC": "North Carolina", "TN": "Tennessee", "SC": "South Carolina", "GA": "Georgia", "VA": "Virginia"}


def load_state(st: str) -> dict:
    with open(os.path.join(REG_DIR, "_state.json")) as f:
        return json.load(f).get(st.upper(), {})


def load_county(st: str, county: str) -> dict:
    name = f"{st.lower()}-{county.lower().replace(' county', '').replace(' ', '-')}.json"
    p = os.path.join(REG_DIR, name)
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return {}


def tidy(s):
    """OLD HAYWOOD RD -> Old Haywood Rd; keeps NC, US, SR and numbers as they are."""
    if not s:
        return s
    keep = {"NC", "US", "SR", "TN", "SC", "NE", "NW", "SE", "SW", "LLC", "II", "III"}
    return " ".join(w if w in keep or any(c.isdigit() for c in w) else w.capitalize() for w in re.sub(r"\s+", " ", str(s)).strip().split(" "))


def _clean_pin(p: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", p)


def _parcel_from(attrs: dict, geom: dict | None, pmap: dict, county: str, st: str, source: str) -> dict:
    m = pmap.get("map", {})
    rings = [[[round(x, 6), round(y, 6)] for x, y in r] for r in (geom or {}).get("rings", [])]
    # a map value may be a list of fields joined with spaces (e.g. house number + street); 99999 is a "no number" placeholder
    out = {k: (" ".join(str(attrs.get(f)).strip() for f in v if str(attrs.get(f) or "").strip() not in ("", "99999")) or None)
           if isinstance(v, list) else attrs.get(v) for k, v in m.items()}
    for k in ("owner", "address", "city", "use", "subdivision", "mail"):
        if isinstance(out.get(k), str):
            out[k] = re.sub(r"\s+", " ", out[k]).strip()
    pin = next((attrs.get(f) for f in pmap.get("pin", []) if attrs.get(f)), None)
    out.update({"pin": pin, "alt_pin": attrs.get(pmap.get("pin", [None, None])[1]) if len(pmap.get("pin", [])) > 1 else None,
                "county": county, "state": st, "rings": rings, "source": source, "source_url": pmap.get("url")})
    if rings:
        out["gis_acres"] = round(sum(ring_area_acres(r) for r in rings[:1]) + sum(0 for _ in rings[1:]), 2)
    return out


def _parcel_layers(st: str, county: str) -> list[tuple[dict, str]]:
    """County parcel layer first (fresher, more fields) when registered, then the statewide layer as fallback."""
    out = []
    cp = load_county(st, county).get("parcels") if county else None
    if cp and cp.get("url"):
        out.append((cp, cp.get("source") or f"{county.replace(' County', '').title()} County parcels"))
    sp = load_state(st).get("parcels")
    if sp:
        out.append((sp, sp.get("source") or ("NC OneMap statewide parcels" if st.upper() == "NC" else "Tennessee Comptroller parcels")))
    return out


def parcels_by_pin(pins: list[str], county: str, st: str) -> list[dict]:
    layers = _parcel_layers(st, county)
    if not layers:
        raise FetchError(f"No statewide parcel layer registered for {st}")
    found = []
    for raw in pins:
        p = _clean_pin(raw)
        hit = None
        for pm, label in layers:
            ors = " OR ".join(f"{f} = '{p}' OR {f} LIKE '{p}%'" for f in pm["pin"])
            where = f"({ors})"
            cf = pm.get("county_field")
            try:
                feats = []
                if county and cf:
                    feats = arc_query(pm["url"], where=where + f" AND UPPER({cf}) LIKE '{county.upper().replace(' COUNTY', '')}%'", geometry=True, count=5)
                if not feats:  # no county field, or its spelling differs
                    feats = arc_query(pm["url"], where=where, geometry=True, count=5)
            except FetchError:
                continue  # host down or blocked: fall back to the next layer
            if feats:
                hit = (feats[0], pm, label)
                break
        if hit:
            f, pm, label = hit
            a = f["attributes"]
            cn = (a.get(pm["county_field"]) if pm.get("county_field") else None) or county
            found.append(_parcel_from(a, f.get("geometry"), pm, str(cn).title(), st.upper(), label))
        else:
            found.append({"pin": raw, "county": county, "state": st, "missing": True})
    return found


def geocode(address: str) -> dict | None:
    """Esri World geocoder (free for single, non-stored lookups). Falls back to the Census geocoder."""
    try:
        j = get_json("https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates?" + qs({
            "f": "json", "SingleLine": address, "maxLocations": 1, "outFields": "Match_addr,Subregion,RegionAbbr,Score", "countryCode": "USA"}))
        c = (j.get("candidates") or [None])[0]
        if c and c.get("score", 0) >= 80:
            a = c["attributes"]
            return {"lon": c["location"]["x"], "lat": c["location"]["y"], "label": a.get("Match_addr") or c["address"],
                    "county": (a.get("Subregion") or "").replace(" County", ""), "state": a.get("RegionAbbr"), "source": "Esri World Geocoder"}
    except Exception:
        pass
    try:
        j = get_json("https://geocoding.geo.census.gov/geocoder/locations/onelineaddress?" + qs({
            "address": address, "benchmark": "Public_AR_Current", "format": "json"}))
        m = j["result"]["addressMatches"][0]
        return {"lon": m["coordinates"]["x"], "lat": m["coordinates"]["y"], "label": m["matchedAddress"], "county": "", "state": "", "source": "US Census Geocoder"}
    except Exception:
        return None


def parcel_at(lon: float, lat: float, st: str, county: str) -> dict | None:
    for pm, label in _parcel_layers(st, county):
        try:
            feats = arc_query(pm["url"], point=(lon, lat), geometry=True, count=1)
        except FetchError:
            continue  # host down or blocked: fall back to the next layer
        if not feats:
            continue
        a = feats[0]["attributes"]
        cn = (a.get(pm["county_field"]) if pm.get("county_field") else None) or county
        return _parcel_from(a, feats[0].get("geometry"), pm, str(cn).title(), st.upper(), label)
    return None


def census_areas(lon: float, lat: float) -> dict:
    """Tract, block group, place and county from TIGERweb (current vintage)."""
    base = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/tigerWMS_Current/MapServer"
    out: dict = {}
    for lid, key in ((8, "tract"), (10, "block_group"), (82, "county"), (28, "place")):
        try:
            f = arc_query(f"{base}/{lid}", point=(lon, lat), fields="GEOID,NAME,BASENAME", ttl=30 * 86400)
            if f:
                out[key] = {"geoid": f[0]["attributes"].get("GEOID"), "name": f[0]["attributes"].get("NAME") or f[0]["attributes"].get("BASENAME")}
        except Exception:
            pass
    return out


def resolve(*, pins: list[str] | None, address: str | None, county: str, state: str) -> dict:
    st = state.upper()[:2]
    parcels: list[dict] = []
    label = ""
    if pins:
        parcels = parcels_by_pin(pins, county, st)
    if address and not [p for p in parcels if not p.get("missing")]:
        g = geocode(f"{address}, {county + ' County, ' if county else ''}{STATES.get(st, st)}")
        if not g:
            raise FetchError("Address not found")
        label = g["label"]
        county = county or g.get("county") or ""
        p = parcel_at(g["lon"], g["lat"], st, county)
        parcels = [p] if p else [{"pin": None, "county": county, "state": st, "point": [g["lon"], g["lat"]]}]
    good = [p for p in parcels if p.get("rings")]
    if not good and not any(p.get("point") for p in parcels):
        raise FetchError("Parcel not found. Check the number, county and state.")
    rings = [r for p in good for r in p["rings"]]
    if rings:
        cx, cy = centroid(rings)
    else:
        cx, cy = parcels[0]["point"]
    county = county or (good[0]["county"] if good else "")
    acres = round(sum(ring_area_acres(r) for r in rings), 2) if rings else None
    recorded = sum(float(p.get("acres") or 0) for p in good) or None
    if not label and good:
        g0 = good[0]
        label = ", ".join(x for x in [tidy(g0.get("address")), tidy(g0.get("city"))] if x) or f"Parcel {g0.get('pin')}"
    areas = census_areas(cx, cy)
    cfips = (areas.get("county") or {}).get("geoid")
    return {
        "label": label.title() if label.isupper() else label,
        "center": {"lon": round(cx, 6), "lat": round(cy, 6)},
        "county": county.replace(" County", "").title(), "state": st,
        "county_fips": cfips, "census": areas,
        "parcels": parcels, "rings": rings,
        "acres_gis": acres, "acres_recorded": round(recorded, 2) if recorded else None,
    }
