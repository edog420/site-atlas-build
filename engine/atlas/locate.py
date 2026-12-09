"""Find the site: parcel numbers or an address, plus county and state, to parcels, outline and Census areas."""
from __future__ import annotations

import json
import os
import sys
import re
import time

from concurrent.futures import ThreadPoolExecutor

from . import parcel_cache
from .core import FetchError, arc_query, centroid, get_json, qs, rings_area_acres

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REG_DIR = os.path.join(HERE, "registry")

STATES = {"NC": "North Carolina", "TN": "Tennessee", "SC": "South Carolina", "GA": "Georgia", "VA": "Virginia"}


US_STATES = dict(x.split(" ", 1) for x in (
    "AL Alabama;AK Alaska;AZ Arizona;AR Arkansas;CA California;CO Colorado;CT Connecticut;DE Delaware;DC District of Columbia;FL Florida;GA Georgia;HI Hawaii;ID Idaho;IL Illinois;IN Indiana;IA Iowa;KS Kansas;KY Kentucky;LA Louisiana;ME Maine;MD Maryland;MA Massachusetts;MI Michigan;MN Minnesota;MS Mississippi;MO Missouri;MT Montana;NE Nebraska;NV Nevada;NH New Hampshire;NJ New Jersey;NM New Mexico;NY New York;NC North Carolina;ND North Dakota;OH Ohio;OK Oklahoma;OR Oregon;PA Pennsylvania;RI Rhode Island;SC South Carolina;SD South Dakota;TN Tennessee;TX Texas;UT Utah;VT Vermont;VA Virginia;WA Washington;WV West Virginia;WI Wisconsin;WY Wyoming").split(";"))


def supported_states() -> set[str]:
    """States with a parcel layer in registry/_state.json."""
    with open(os.path.join(REG_DIR, "_state.json")) as f:
        return set(json.load(f))


def load_state(st: str) -> dict:
    with open(os.path.join(REG_DIR, "_state.json")) as f:
        return json.load(f).get(st.upper(), {})


def load_county(st: str, county: str) -> dict:
    name = f"{st.lower()}-{county.lower().replace(' county', '').replace(' ', '-')}.json"
    p = os.path.join(REG_DIR, name)
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    # No hand-made registry: use (or build) an automatic one. Rebuilt after 60 days; ATLAS_NO_ONBOARD=1 turns this off.
    auto = os.path.join(REG_DIR, "auto", name)
    if os.path.exists(auto) and os.path.getmtime(auto) > time.time() - 60 * 86400:
        with open(auto) as f:
            return json.load(f)
    if os.environ.get("ATLAS_NO_ONBOARD") or st.upper() not in supported_states():
        return {}
    from .onboard import onboard
    try:
        reg, _ = onboard(st, county, REG_DIR, log=lambda m: print(m, file=sys.stderr))
    except Exception as e:  # discovery must never stop a report
        print(f"Automatic county setup failed ({e}); continuing with statewide data.", file=sys.stderr)
        return {}
    return reg


def tidy(s):
    """OLD HAYWOOD RD -> Old Haywood Rd; keeps NC, US, SR and numbers as they are."""
    if not s:
        return s
    keep = {"NC", "US", "SR", "TN", "SC", "NE", "NW", "SE", "SW", "LLC", "II", "III"}
    m = re.fullmatch(r"\s*([A-Za-z][A-Za-z .'-]*?)\s+(\d+[A-Za-z]?)\s*", str(s))
    if m and not re.search(r"\b(HWY|HIGHWAY|ROUTE|RT|SR|US|NC|TN|I)$", m.group(1).upper()):
        s = f"{m.group(2)} {m.group(1)}"  # assessor order "BESSEMER ST 252" -> "252 Bessemer St"
    return " ".join(w if w in keep or any(c.isdigit() for c in w) else w.capitalize() for w in re.sub(r"\s+", " ", str(s)).strip().split(" "))


def _clean_pin(p: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", p)


def _pin_forms(raw: str) -> list[str]:
    """The PIN as typed (dashes kept: NC OneMap stores 8615-25-6364, P121-27), then with separators stripped."""
    typed = re.sub(r"[^0-9A-Za-z.\-]", "", raw.strip()).upper().replace("'", "")
    out = [typed, _clean_pin(raw).upper(), raw.strip().upper().replace("'", "")]  # last: TN GISLINK keeps its spaces ("045023E E 01500")
    return list(dict.fromkeys(f for f in out if f))


def _tn_where(raw: str) -> str | None:
    """TN Comptroller PINs: '049 026.00', '078 049 02600', '046F B 003.14', or the full PARCELID. Uses the CMAP, GP and PARCEL fields."""
    t = re.sub(r"\s+", " ", raw.strip().upper()).split(" ")
    if len(t) >= 5 and re.fullmatch(r"\d{4}", t[-1]):  # full PARCELID ends with '000 2027'
        t = t[:-2]
    if len(t) < 2:
        return None
    parcel = t[-1]
    if re.fullmatch(r"\d{5}", parcel):
        parcel = f"{parcel[:3]}.{parcel[3:]}"
    elif re.fullmatch(r"\d{1,3}(\.\d{1,2})?", parcel):
        a, _, b = parcel.partition(".")
        parcel = f"{int(a):03d}.{(b or '00').ljust(2, '0')}"
    else:
        return None
    rest = t[:-1]
    gp = rest.pop() if rest and re.fullmatch(r"[A-Z]", rest[-1]) else None
    if rest and re.fullmatch(r"\d{6}[A-Z]?", rest[-1]):  # GISLINK leads with the county number: 045 + 023E
        rest[-1] = rest[-1][3:]
    cmap = rest[-1] if rest and re.fullmatch(r"\d{3}[A-Z]?", rest[-1]) else None
    if not cmap:
        return None
    w = f"CMAP = '{cmap}' AND PARCEL = '{parcel}'"
    return w + (f" AND GP = '{gp}'" if gp else "")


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
    for k in ("sale_date", "updated", "deed_date"):  # epoch milliseconds (ArcGIS date fields) -> ISO date
        v = out.get(k)
        if isinstance(v, (int, float)) and v > 1e11:
            out[k] = time.strftime("%Y-%m-%d", time.gmtime(v / 1000))
    for k in ("sale_price", "total_value", "land_value", "acres"):  # some layers store numbers as text ("250,000", ".00")
        v = out.get(k)
        if isinstance(v, str):
            try:
                out[k] = float(v.replace(",", "").replace("$", "").strip())
            except ValueError:
                out[k] = None
            if out[k] is not None and out[k].is_integer() and k != "acres":
                out[k] = int(out[k])
    if out.get("acres") == 0:
        out["acres"] = None  # unrecorded, not zero
    for k in ("sale_date", "deed_date"):  # 19980827 -> 1998-08-27
        v = str(out.get(k) or "")
        if re.fullmatch(r"(19|20)\d{6}", v):
            out[k] = f"{v[:4]}-{v[4:6]}-{v[6:]}"
        elif mt := re.fullmatch(r"(\d{1,2})/(\d{1,2})/((?:19|20)\d\d)(?: .*)?", v):  # 06/25/1969 -> 1969-06-25
            out[k] = f"{mt[3]}-{int(mt[1]):02d}-{int(mt[2]):02d}"
        elif mt := re.fullmatch(r"(\d{1,2})/((?:19|20)\d\d)", v):  # 7/1975 -> 1975-07
            out[k] = f"{mt[2]}-{int(mt[1]):02d}"
        if k in out and out[k] is not None and not re.search(r"(18|19|20)\d\d", str(out[k])):
            out[k] = None  # 0, 0/0 and the like: no date recorded
    if isinstance(out.get("sale_price"), (int, float)) and out["sale_price"] < 100:
        out["sale_price"] = None  # $1 and similar: a nominal deed, not a sale price
    if "use_codes" in pmap and out.get("use") is not None:
        out["use_code"] = str(out["use"]).strip()
        out["use"] = pmap["use_codes"].get(out["use_code"])  # unpublished code table: keep the code, show no use
    sa = pmap.get("site_address")
    if sa and rings:  # the parcel layer carries only number + street name: take the full site address from the address points
        try:
            pts = arc_query(sa["url"], rings=rings[:1], fields="*", count=20)
            num = str(attrs.get(sa.get("match_number", "")) or "").strip()
            best = next((p for p in pts if num and str(p["attributes"].get(sa.get("number", "")) or "").strip() == num), pts[0] if pts else None)
            if best and best["attributes"].get(sa["field"]):
                out["address"] = str(best["attributes"][sa["field"]]).strip()
        except FetchError:
            pass
    if rings:
        out["gis_acres"] = round(rings_area_acres(rings), 2)
    return out


def _parcel_layers(st: str, county: str) -> list[tuple[dict, str]]:
    """County parcel layer first (fresher, more fields) when registered, then the statewide layer as fallback."""
    out = []
    cp = load_county(st, county).get("parcels") if county else None
    if cp and cp.get("url"):
        out.append((cp, cp.get("source") or f"{county.replace(' County', '').title()} County parcels"))
    sp = load_state(st).get("parcels")
    if sp:
        label = sp.get("source") or ("NC OneMap statewide parcels" if st.upper() == "NC" else "Tennessee Comptroller parcels")
        at = len(out) if not (cp or {}).get("auto") else 0  # a layer found automatically only fills in where the state's has nothing
        out.insert(at, (sp, label))
        # The saved copy of the statewide layer, right after the live one: used only when the live host is down.
        have = parcel_cache.info(st)
        cn = county.replace(" County", "").title() if county else ""
        if have and (not cn or cn in have):
            when = (have.get(cn) or max(have.values(), key=lambda v: v["fetched"]))["fetched"]
            out.insert(at + 1, ({**sp, "cache": st.upper()}, f"{label} (saved copy from {when})"))
    return out


def _query(pm: dict, st: str, *, point: tuple | None = None, miles: float | None = None, count: int = 1) -> list[dict]:
    """A point query against a live layer, or against the saved copy when the layer is the cache."""
    if pm.get("cache"):
        return parcel_cache.at_point(pm["cache"], point[0], point[1], miles or 0, count)
    return arc_query(pm["url"], point=point, miles=miles, geometry=True, count=count)


def _county_layers(st: str) -> list[tuple[str, dict]]:
    """(county, parcel layer) for every county in the registry for this state, hand-made files first."""
    seen, out = set(), []
    for d in (REG_DIR, os.path.join(REG_DIR, "auto")):
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if not fn.startswith(st.lower() + "-") or not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, fn)) as f:
                    reg = json.load(f)
            except (OSError, ValueError):
                continue
            pm = reg.get("parcels") or {}
            cn = reg.get("county") or fn[len(st) + 1:-5].replace("-", " ").title()
            if pm.get("url") and pm.get("pin") and cn not in seen:
                seen.add(cn)
                out.append((cn, pm))
    return out


def _pin_everywhere(raw: str, st: str, skip: set[str]) -> tuple[dict, dict, str, str] | None:
    """Ask every county parcel layer in the registry for this exact parcel number at once.
    Used when the statewide layer is down or the county given was wrong. Only a single county's match is taken."""
    forms = _pin_forms(raw)
    layers = [(cn, pm) for cn, pm in _county_layers(st) if pm["url"] not in skip]
    if not layers:
        return None

    def ask(item):
        cn, pm = item
        exact = " OR ".join(f"{f} = '{p}'" for f in pm["pin"] for p in forms)
        try:
            feats = arc_query(pm["url"], where=f"({exact})", geometry=True, count=2, timeout=30)
        except FetchError:
            return None
        return (cn, pm, feats) if feats else None

    with ThreadPoolExecutor(max_workers=min(12, len(layers))) as ex:
        hits = [h for h in ex.map(ask, layers) if h]
    if len(hits) != 1 or len(hits[0][2]) != 1:
        return None  # nowhere, or in more than one county: never guess
    cn, pm, feats = hits[0]
    return feats[0], pm, pm.get("source") or f"{cn} County parcels", cn


def parcels_by_pin(pins: list[str], county: str, st: str) -> list[dict]:
    layers = _parcel_layers(st, county)
    if not layers:
        raise FetchError(f"No statewide parcel layer registered for {st}")
    found = []
    for raw in pins:
        forms = _pin_forms(raw)
        hit = None
        for pm, label in layers:
            if pm.get("cache"):
                feats = parcel_cache.by_pin(pm["cache"], forms, county)  # exact numbers only
                if feats:
                    hit = (feats[0], pm, label)
                    break
                continue
            ors = " OR ".join(f"{f} = '{p}' OR {f} LIKE '{p}%'" for f in pm["pin"] for p in forms)
            if st.upper() == "TN" and "CMAP" not in str(pm.get("pin")) and _tn_where(raw) and "Tennessee" in pm.get("url", "") + label:
                ors += f" OR ({_tn_where(raw)})"
            where = f"({ors})"
            cf = pm.get("county_field")
            exact = " OR ".join(f"{f} = '{p}'" for f in pm["pin"] for p in forms)
            try:
                feats = []
                if county and cf:
                    feats = arc_query(pm["url"], where=where + f" AND UPPER({cf}) LIKE '{county.upper().replace(' COUNTY', '')}%'", geometry=True, count=5)
                if not feats:  # no county field, or its spelling differs: only an exact PIN match counts, never a prefix
                    feats = arc_query(pm["url"], where=f"({exact})", geometry=True, count=5)
            except FetchError as e:
                feats = []
                if "403" in str(e):  # some county firewalls refuse OR'd clauses as SQL injection: ask one exact number at a time
                    for f in pm["pin"]:
                        for p in forms:
                            try:
                                feats = arc_query(pm["url"], where=f"{f} = '{p}'", geometry=True, count=5)
                            except FetchError:
                                feats = []
                            if feats:
                                break
                        if feats:
                            break
                if not feats:
                    if label not in DOWN:
                        DOWN.append(label)
                    continue  # host down or blocked: fall back to the next layer
            if feats:
                pinv = lambda ft: {str(ft["attributes"].get(f) or "").upper() for f in pm["pin"]}
                same = [ft for ft in feats if pinv(ft) & set(forms)]
                if not same and len(feats) > 1:  # only prefix matches, and more than one: never pick one silently
                    cands = sorted({v for ft in feats for v in pinv(ft) if v})[:5]
                    raise FetchError(f"Parcel {raw} matches more than one parcel ({', '.join(cands)}). Give the full parcel number.")
                hit = ((same or feats)[0], pm, label)
                break
        if not hit:
            far = _pin_everywhere(raw, st, {pm["url"] for pm, _ in layers if not pm.get("cache")})
            if far:
                f, pm, label, cn = far
                found.append(_parcel_from(f["attributes"], f.get("geometry"), pm, cn, st.upper(), label))
                found[-1]["matched_by"] = f"parcel number found in the {cn} County layer"
                continue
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


def _addr_key(a: str) -> tuple[str, str] | None:
    """(house number, first word of the street name) for matching a geocoded address to a parcel's site address."""
    a = (a or "").upper()
    m = re.match(r"\s*(\d+)\s+(?:(?:N|S|E|W|NE|NW|SE|SW|NORTH|SOUTH|EAST|WEST)\.?\s+)?([A-Z0-9]+)", a)
    if m:
        return (m[1].lstrip("0") or "0", m[2])  # McDowell pads house numbers: "000136 LOGAN  ST"
    m = re.match(r"\s*(?:(?:N|S|E|W|NE|NW|SE|SW)\.?\s+)?([A-Z][A-Z0-9]*)\b.*?\s(\d+)\s*$", a)  # TN style: "MAIN ST W 104"
    return (m[2].lstrip("0") or "0", m[1]) if m else None


def parcel_near(lon: float, lat: float, st: str, county: str, address: str, feet: int = 250, approx: bool = False) -> dict | None:
    """When the geocoded point lands in the street (common for interpolated addresses), take the nearby parcel whose
    own site address has the same house number and street. Only an exact address match is accepted."""
    want = _addr_key(address)
    if not want:
        return None
    for pm, label in _parcel_layers(st, county):
        try:
            feats = _query(pm, st, point=(lon, lat), miles=feet / 5280, count=60)
        except FetchError:
            continue
        hits = []
        for f in feats:
            p = _parcel_from(f["attributes"], f.get("geometry"), pm, county, st.upper(), label)
            if p.get("address") and _addr_key(p["address"]) == want:
                hits.append(p)
        if len(hits) == 1:
            cn = hits[0]["county"] or county
            hits[0]["county"] = str(cn).title()
            hits[0]["matched_by"] = "site address near the geocoded point"
            return hits[0]
        if approx and not hits:
            # No parcel carries the exact number (a storefront inside a larger building's parcel): take the nearest
            # number on the same street and side, within 10, and say so.
            n0 = int(want[0])
            near = []
            for f in feats:
                p = _parcel_from(f["attributes"], f.get("geometry"), pm, county, st.upper(), label)
                k = _addr_key(p.get("address") or "")
                if k and k[1] == want[1] and k[0].isdigit() and int(k[0]) % 2 == n0 % 2 and abs(int(k[0]) - n0) <= 10 and p.get("rings"):
                    near.append((abs(int(k[0]) - n0), p))
            if near:
                near.sort(key=lambda t: t[0])
                p = near[0][1]
                p["county"] = str(p["county"] or county).title()
                p["matched_by"] = f"nearest parcel on the same block ({p['address'].title()}); no parcel carries {address.split(',')[0]} itself"
                return p
    return None


DOWN: list[str] = []  # parcel sources that errored during this run (shown in the report, so a gap is not mistaken for "no parcel")


def parcel_at(lon: float, lat: float, st: str, county: str) -> dict | None:
    for pm, label in _parcel_layers(st, county):
        try:
            feats = _query(pm, st, point=(lon, lat), count=1)
        except FetchError:
            if label not in DOWN:
                DOWN.append(label)
            continue  # host down or blocked: fall back to the next layer
        if not feats:
            continue
        a = feats[0]["attributes"]
        cn = (a.get(pm["county_field"]) if pm.get("county_field") else None) or county
        return _parcel_from(a, feats[0].get("geometry"), pm, str(cn).title(), st.upper(), label)
    return None


def _fill_from_state(parcels: list[dict], st: str) -> None:
    """A county layer can lack fields the statewide layer has (Madison: no site address or value, TACRES = 0).
    Fill only the blanks from the statewide parcel at the same spot, and say so in fill_source."""
    sp = load_state(st).get("parcels")
    if not sp:
        return
    for p in parcels:
        if p.get("source_url") == sp.get("url"):
            continue
        blanks = [k for k in sp.get("map", {}) if p.get(k) in (None, "", 0, 0.0, "0")]
        if not blanks or not p.get("rings"):
            continue
        x, y = centroid(p["rings"][:1])
        try:
            f = arc_query(sp["url"], point=(x, y), count=1)
        except Exception:
            f = parcel_cache.at_point(st, x, y)[:1]  # statewide host down: the saved copy
        if not f:
            continue
        q = _parcel_from(f[0]["attributes"], None, sp, p.get("county") or "", st.upper(), "state")
        got = [k for k in blanks if q.get(k) not in (None, "", 0, 0.0, "0")]
        for k in got:
            p[k] = q[k]
        if got:
            p["fill_source"] = {"fields": got, "source": sp.get("source") or ("NC OneMap statewide parcels" if st.upper() == "NC" else "Tennessee Comptroller parcels"), "url": sp.get("url")}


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
        if p and p.get("address") and _addr_key(address) and _addr_key(p["address"]) and _addr_key(p["address"]) != _addr_key(address):
            p = parcel_near(g["lon"], g["lat"], st, county, address) or p  # the point fell on a neighbor; prefer the exact address
        elif not p:
            p = parcel_near(g["lon"], g["lat"], st, county, address) or parcel_near(g["lon"], g["lat"], st, county, address, approx=True)
        parcels = [p] if p else [{"pin": None, "county": county, "state": st, "point": [g["lon"], g["lat"]],
                                  **({"unavailable": list(DOWN)} if DOWN else {})}]
    good = [p for p in parcels if p.get("rings")]
    _fill_from_state(good, st)
    if not good and not any(p.get("point") for p in parcels):
        raise FetchError("Parcel not found. Check the number, county and state.")
    rings = [r for p in good for r in p["rings"]]
    if rings:
        cx, cy = centroid(rings)
    else:
        cx, cy = parcels[0]["point"]
    county = county or (good[0]["county"] if good else "")
    acres = round(sum(rings_area_acres(p["rings"]) for p in good), 2) if rings else None  # per parcel: holes subtract
    recorded = sum(float(p.get("acres") or 0) for p in good) or None
    if not label and good:
        g0 = good[0]
        label = ", ".join(x for x in [tidy(g0.get("address")), tidy(g0.get("city"))] if x) or f"Parcel {g0.get('pin')}"
    areas = census_areas(cx, cy)
    cfips = (areas.get("county") or {}).get("geoid")
    found_county = re.sub(r"\s+(County|Parish)$", "", str((areas.get("county") or {}).get("name") or ""), flags=re.I)
    asked = re.sub(r"\s+county$", "", county.strip(), flags=re.I)
    if asked and found_county and asked.lower() != found_county.lower():
        raise FetchError(f"That site is in {found_county} County, {st}, not {asked} County. Check the county (and the parcel number), then run again.")
    county = found_county or county
    return {
        "label": label.title() if label.isupper() else label,
        "center": {"lon": round(cx, 6), "lat": round(cy, 6)},
        "county": county.replace(" County", "").title(), "state": st,
        "county_fips": cfips, "census": areas,
        "parcels": parcels, "rings": rings,
        "acres_gis": acres, "acres_recorded": round(recorded, 2) if recorded else None,
    }
