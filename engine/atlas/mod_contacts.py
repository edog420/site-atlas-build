"""Owner contact lookup: phones, emails and the people behind LLCs, for the site's owner and the largest neighbors.

Who to call is the next question after "who owns it" (the neighbors and holdings sections). This section answers it in
three layers, each one used when the one above it has nothing:

  1. Skip-trace and people-search APIs, when their keys are set (all paid per hit, all optional):
       BATCHDATA_API_KEY                          BatchData property skip trace (owner phones and emails, DNC and
                                                  TCPA litigator flags, reaches the people behind LLCs)
       ENFORMION_AP_NAME + ENFORMION_AP_PASSWORD  EnformionGO Contact Enrich (the data behind the big people-finder
                                                  sites: top phones, emails and current address for one person)
       OPENCORPORATES_API_TOKEN                   OpenCorporates (an LLC's officers, registered agent and address)
     Every paid answer is kept for 180 days in the private cache, so a report rebuilt or refreshed never pays twice.
  2. Manual finds (`atlas contacts <report> --manual found.json`): what Claude or the owner read off a people-finder
     page in the built-in browser, merged in with its source named.
  3. Links: every person gets one-click searches on Whitepages, TruePeopleSearch, FastPeopleSearch and That's Them
     (by name and city, and by mailing address); every company gets its Secretary of State search and OpenCorporates.

The section is internal: client copies (`atlas edition`, `atlas site add`) drop it unless asked to keep it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from . import core
from .core import FetchError, key, now_iso
from .mod_owners import full_mail

SECTION = "owner_contacts"
PRIVATE_CACHE = [os.environ.get("ATLAS_CONTACTS_CACHE", ""), "/mnt/project-files/.private/contacts-cache",
                 os.path.join(core.CACHE, "contacts")]
CACHE_DAYS = 180
DEFAULT_MAX = 12        # owners looked up per report per paid source (site owners always first)

# ---------------------------------------------------------------- names

GOV = re.compile(r"\b(STATE OF|CITY OF|TOWN OF|COUNTY OF|VILLAGE OF|COUNTY\b(?! (RD|ROAD|LINE))|UNITED STATES|USA\b|U S A|"
                 r"DEPT\b|DEPARTMENT|AUTHORITY|COMMISSION|BOARD OF|BD OF ED|SCHOOL DIST|PUBLIC SCHOOLS|NC DOT|DOT\b|"
                 r"HOUSING AUTH|WATER (AND|&) SEWER|METROPOLITAN SEWER|MSD\b|TVA\b|NATIONAL PARK|FOREST SERVICE|"
                 r"WILDLIFE RESOURCES|UNIVERSITY OF|COMMUNITY COLLEGE)", re.I)
JUNK = re.compile(r"^(UNKNOWN|NONE|N/?A|OWNER UNKNOWN|NOT LISTED|OWNER NOT LISTED|CEMETERY|HEIRS? UNKNOWN|NO OWNER)\b", re.I)
TRUST = re.compile(r"\b(REVOCABLE|IRREVOCABLE|LIVING|FAMILY|LAND|REV|IRREV|DECLARATION OF)?\s*TR(UST|ST|\.?)\b\.?(\s+(AGREEMENT|DTD|DATED|U/?A|UTD)\b.*)?", re.I)
TRUST_WORD = re.compile(r"\bTRUST\b|\bTRST\b|\bTR\b\.?$|\bTRUSTEES?\b|\bTTEES?\b|\bREV(OCABLE)? (LIV(ING)? )?TR", re.I)
ESTATE = re.compile(r"\bESTATE( OF)?\b|\bEST\b\.?$|\bEST OF\b|\bHEIRS?\b|\bDECEASED\b|\bDEC'?D\b", re.I)
CHURCH = re.compile(r"\b(CHURCH|MINISTR(Y|IES)|BAPTIST|METHODIST|PRESBYTERIAN|LUTHERAN|EPISCOPAL|CATHOLIC|DIOCESE|"
                    r"CONGREGATION|TEMPLE|SYNAGOGUE|MOSQUE|FELLOWSHIP|TABERNACLE|ASSEMBLY OF GOD)\b", re.I)
ASSOC = re.compile(r"\b(HOMEOWNERS?'?|PROPERTY OWNERS|HOA\b|POA\b|ASSOC(IATION)?\b|ASSN\b|CONDOMINIUM|CONDO\b|"
                   r"COMMUNITY ASSOC|CIVIC|CLUB\b|LODGE\b|VFW\b|AMERICAN LEGION|CEMETERY)\b", re.I)
COMPANY = re.compile(r"\b(L\.?L\.?C\.?|L\.?L\.?L\.?P\.?|L\.?L\.?P\.?|L\.?P\.?|INC\.?|INCORPORATED|CORP\.?|CORPORATION|CO\.?$|COMPANY|"
                     r"LTD\.?|LIMITED|PTN|PTNR?S(HIP)?|PARTNERS(HIP)?|PLLC|PC\b|PA\b|N\.?A\.?$|HOLDINGS?|PROPERTIES|PROPERTY\b|"
                     r"INVESTMENTS?|INVESTORS?|REALTY|REAL ESTATE|REAL PRO|DEVELOPMENT|DEVELOPERS?|BUILDERS?|HOMES\b|"
                     r"CONSTRUCTION|ENTERPRISES?|GROUP|VENTURES?|CAPITAL|FUND\b|EQUITIES|ASSETS|MANAGEMENT|MGMT|"
                     r"FARMS? INC|FOUNDATION|BANK\b|TRUST CO|CREDIT UNION|LAND CO|TIMBER|AGRICULTURAL|SERVICES|"
                     r"INDUSTRIES|ASSOCIATES|SOLUTIONS|RENTALS?|STORAGE|HOSPITAL|MEDICAL|HEALTH|ACQUISITIONS?|"
                     r"OPPORTUNITY|PARTNERS|RESIDENTIAL|COMMERCIAL|COMMUNITIES|ELECTRIC|EMC\b|TELEPHONE|RAILROAD|RAILWAY)\b",
                     re.I)
SUFFIX = {"JR", "SR", "II", "III", "IV", "V", "2ND", "3RD"}
TITLES = {"DR", "MR", "MRS", "MS", "REV", "HON"}
NOISE = re.compile(r"\b(ET\s?AL|ETAL|ET\s?UX|ETUX|ET\s?VIR|ETVIR|ET\s?CON|LIFE ESTATE|LIFE EST|L/E|LE\b|JTWROS|JT\b|JTRS|"
                   r"TEN(ANTS)? (IN|BY) (COMMON|ENTIRETY|THE ENTIRETY)|TIC\b|TBE\b|WROS|AS TRUSTEES?|TRUSTEES?|TTEES?|"
                   r"SUCC(ESSOR)?\s+TR(USTEE)?S?|CO-?TRUSTEES?|EXECUTORS?|EXECUTRIX|ADMINISTRAT(OR|RIX)|"
                   r"PERSONAL REPRESENTATIVE|C/O|ATTN:?|AKA|A/K/A|FKA|F/K/A|H/W|HUSBAND|WIFE|HEIRS?( OF)?|"
                   r"DECEASED|DEC'?D|ESTATE OF|EST OF|THE ESTATE|ESTATE|AND OTHERS|OTHERS)\b\.?", re.I)


def owner_kind(name: str) -> str:
    """person | trust | estate | company | association | church | government | unknown"""
    n = re.sub(r"\s+", " ", str(name or "").strip().upper())
    if not n or JUNK.match(n):
        return "unknown"
    if GOV.search(n) and not COMPANY.search(re.sub(r"\bCOUNTY\b", "", n)):
        return "government"
    if CHURCH.search(n):
        return "church"
    if ASSOC.search(n):
        return "association"
    if TRUST_WORD.search(n) and not re.search(r"\bTRUST CO|\bBANK\b|\bTRUST BANK", n):
        return "trust"
    if COMPANY.search(n):
        return "company"
    if ESTATE.search(n):
        return "estate"
    return "person"


def _tokens(s: str) -> list[str]:
    s = re.sub(r"[^A-Z0-9'& -]", " ", s.upper().replace("&", " & "))
    return [t.strip("'") for t in s.split() if t.strip("'")]


def _person(first: str, middle: str, last: str, suffix: str = "", order: str = "") -> dict | None:
    first, middle, last = first.strip().title(), middle.strip().title(), last.strip().title()
    if not first or not last or len(re.sub(r"[^A-Za-z]", "", last)) < 2:
        return None
    last = re.sub(r"\bMc([a-z])", lambda m: "Mc" + m.group(1).upper(), last)
    last = re.sub(r"-([a-z])", lambda m: "-" + m.group(1).upper(), last)
    suffix = suffix.upper() if suffix.upper() in ("II", "III", "IV", "V") else suffix.title()
    full = " ".join(x for x in (first, middle, last, suffix) if x)
    return {"first": first, "middle": middle, "last": last, "suffix": suffix, "full": full, "order": order}


def _strip(s: str) -> str:
    s = NOISE.sub(" ", s.upper())
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"\b\d+(/\d+)?%?\s*(INT|INTEREST|UND|UNDIV(IDED)?)?\b", " ", s)  # "1/2 INT", "50%"
    return re.sub(r"\s+", " ", s).strip(" ,&;")


def parse_people(raw: str) -> list[dict]:
    """People named in one owner record. County formats: "DIXON, DEANA C", "LOGAN SOLON E" (last first, no comma),
    "DUPONT JEFFREY M & NOREEN E", "SMITH JOHN AND MARY", "TOBY C COLE JR REVOCABLE TRUST" (natural order in a trust),
    "ESTATE OF JOHN SMITH", several owners joined by ";"."""
    out: list[dict] = []
    for part in re.split(r"\s*;\s*|\s*\n\s*", str(raw or "")):
        part = part.strip()
        if not part:
            continue
        kind = owner_kind(part)
        if kind in ("company", "association", "church", "government", "unknown"):
            continue
        natural = False
        up = part.upper()
        if kind == "trust":
            m = re.match(r"^(THE\s+)?(.*?)\s+(REVOCABLE|IRREVOCABLE|LIVING|FAMILY|LAND|REV|IRREV)?\s*(LIV(ING)?\s+)?(TRUST|TRST|TR)\b", up)
            if m and m.group(2) and "," not in m.group(2):
                up = m.group(2)
                natural = True  # "TOBY C COLE JR" in a trust name reads first to last
            else:
                up = re.sub(r"\b(REVOCABLE|IRREVOCABLE|LIVING|FAMILY|REV|IRREV|TRUST|TRST|TR)\b\.?", " ", up)
        if re.match(r"^\s*(THE\s+)?ESTATE OF\b", up):
            up = re.sub(r"^\s*(THE\s+)?ESTATE OF\s+", "", up)
            natural = "," not in up
        up = _strip(up)
        if not up:
            continue
        if "," in up:
            last, rest = up.split(",", 1)
            out += _given(rest, last, "last, first")
            continue
        toks = _tokens(up)
        toks = [t for t in toks if t not in TITLES]
        if len(toks) < 2:
            continue
        if natural:
            out += _natural(toks)
        else:
            out += _last_first(toks)
    seen, uniq = set(), []
    for p in out:
        if p and p["full"].upper() not in seen:
            seen.add(p["full"].upper())
            uniq.append(p)
    # "Robert Mabry" (from the trust's name) is the same person as "Robert A Mabry" (the trustee line): keep the fuller one
    fuller = {(p["first"], p["last"]) for p in uniq if p["middle"]}
    return [p for p in uniq if p["middle"] or (p["first"], p["last"]) not in fuller]


def _split_and(toks: list[str]) -> list[list[str]]:
    groups, cur = [], []
    for t in toks:
        if t in ("&", "AND"):
            if cur:
                groups.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        groups.append(cur)
    return groups


def _given(rest: str, last: str, order: str) -> list[dict]:
    """ "FIRST MIDDLE SUFFIX [& FIRST2 MIDDLE2]" after "LAST," """
    last_t = _tokens(last)
    last_s = " ".join(t for t in last_t if t not in SUFFIX)
    suf0 = next((t for t in last_t if t in SUFFIX), "")
    out = []
    for g in _split_and(_tokens(rest.replace("&", " & "))):
        g = [t for t in g if t not in TITLES]
        suf = next((t for t in g if t in SUFFIX), suf0)
        g = [t for t in g if t not in SUFFIX]
        if not g:
            continue
        out.append(_person(g[0], " ".join(g[1:2]), last_s, suf, order))
    return [p for p in out if p]


def _last_first(toks: list[str]) -> list[dict]:
    """ "SMITH JOHN A JR & MARY B" (assessor order: last name first). A later group shares the first owner's last name
    ("& MARY B") unless it repeats it ("& SMITH MARY")."""
    groups = _split_and(" ".join(toks).replace("&", " & ").split())
    out, last = [], None
    for i, g in enumerate(groups):
        suf = next((t for t in g if t in SUFFIX), "")
        g = [t for t in g if t not in SUFFIX]
        if not g:
            continue
        if i == 0 or (last and g[0] == last and len(g) >= 2):
            if len(g) < 2:
                continue
            last = g[0]
            out.append(_person(g[1], " ".join(g[2:3]), last, suf, "last first"))
        elif last:
            out.append(_person(g[0], " ".join(g[1:2]), last, suf, "last first"))
    return [p for p in out if p]


def _natural(toks: list[str]) -> list[dict]:
    """ "ROBERT AND BONNIE MABRY" (a trust's name): a lone first name shares the last name that follows it."""
    groups = []
    for g in _split_and(toks):
        suf = next((t for t in g if t in SUFFIX), "")
        groups.append(([t for t in g if t not in SUFFIX], suf))
    last_names = [g[-1] if len(g) >= 2 else None for g, _ in groups]
    out = []
    for i, (g, suf) in enumerate(groups):
        if not g:
            continue
        if len(g) >= 2:
            out.append(_person(g[0], " ".join(g[1:-1][:1]), g[-1], suf, "first last"))
        else:
            last = next((l for l in last_names[i + 1:] if l), None) or next((l for l in reversed(last_names[:i]) if l), None)
            if last:
                out.append(_person(g[0], "", last, suf, "first last"))
    return [p for p in out if p]


def entity_name(raw: str) -> str | None:
    """The company in an owner record, cleaned for a registry search: "RBI INVESTMENTS LLC A LL COMPANY" -> "RBI INVESTMENTS LLC"."""
    for part in re.split(r"\s*;\s*", str(raw or "")):
        if owner_kind(part) in ("company", "association", "church"):
            n = re.sub(r"\s+", " ", part.upper()).strip()
            n = re.sub(r"\b(A|AN)\s+(LL|LTD|LIMITED|[A-Z]{2})\s+(COMPANY|PTN|PARTNERSHIP|CORP(ORATION)?).*$", "", n).strip()
            n = re.sub(r"\b(C/O|ATTN)\b.*$", "", n).strip(" ,")
            return n
    return None


# ---------------------------------------------------------------- addresses

STREET_END = ("RD|ROAD|ST|STREET|DR|DRIVE|CT|COURT|LN|LANE|AVE|AVENUE|AV|HWY|HIGHWAY|TRL|TRAIL|BLVD|BOULEVARD|PT|POINT|CIR|"
              "CIRCLE|WAY|PL|PLACE|PKWY|PARKWAY|LOOP|PASS|RUN|TER|TERRACE|TRCE|TRACE|XING|CROSSING|SQ|SQUARE|PIKE|ROW|"
              "VW|VIEW|RDG|RIDGE|HOLW|HOLLOW|CV|COVE|BND|BEND|PATH|WALK|ALY|ALLEY|EXT|EXTENSION|FWY|EXPY|TPKE|TURNPIKE|"
              "MDWS|PLZ|PLAZA|KNL|KNOLL|BLF|BLUFF|MNR|NE|NW|SE|SW|N|S|E|W")  # no words that start town names (Green, Park, Springs)
UNIT = r"(?:APT|STE|SUITE|UNIT|BLDG|FL|FLOOR|RM|ROOM|LOT|SPC|#)\s*#?\s*(?:[A-Z]?-?\d[A-Z0-9-]*|[A-Z])|\d+(?:ST|ND|RD|TH)\s+(?:FL|FLOOR)"
ADDR = re.compile(r"^(?P<pre>.*?)[\s,]+(?P<st>[A-Z]{2})[\s,]+(?P<zip>\d{5})(?:-?\d{4})?\s*(?:USA?)?$")
CITY_FIX = {"HENDERSONVLLE": "HENDERSONVILLE", "HNDRSONVILLE": "HENDERSONVILLE", "MT PLEASANT": "MOUNT PLEASANT",
            "MT AIRY": "MOUNT AIRY", "MT HOLLY": "MOUNT HOLLY", "FT MILL": "FORT MILL", "ASHVL": "ASHEVILLE",
            "ASHEVLLE": "ASHEVILLE", "WAYNESVLLE": "WAYNESVILLE", "WEAVERVLLE": "WEAVERVILLE", "BREVRD": "BREVARD"}


def parse_address(raw: str) -> dict | None:
    """ "600 CAROLINA VILLAGE RD APT 411 HENDERSONVLLE NC 28792" -> street, unit, city, state, zip. None when it is
    not a US mailing address (blank, "UNKNOWN", foreign)."""
    s = re.sub(r"\s+", " ", str(raw or "").upper().replace("\n", " ")).strip(" ,")
    m = ADDR.match(s)
    if not m:
        return None
    pre, st, z = m.group("pre").strip(" ,"), m.group("st"), m.group("zip")
    if pre.startswith("UNKNOWN") or not pre:
        return None
    street, city = "", ""
    if "," in pre:  # "434 TERRACINA CT NAPLES, FL": the comma sits before the state; a comma inside is street, city
        a, b = pre.rsplit(",", 1)
        if re.search(r"\d", b) or re.search(rf"\b({STREET_END})$", b.strip()):
            pre = a + " " + b
        else:
            street, city = a.strip(), b.strip()
    if not city:
        po = re.match(r"^((?:P\.?\s?O\.?\s?)?BOX\s+\d+[A-Z]?|POB\s+\d+|(?:RR|RT|HC|ROUTE|RURAL ROUTE)\s*\d+\s+BOX\s+\d+[A-Z]?)\s+(.*)$", pre)
        if po:
            street, city = po.group(1), po.group(2)
        else:
            toks = pre.split()
            cut = None
            um = list(re.finditer(rf"(?:^|\s)({UNIT})(?=\s)", pre))  # a unit ("APT 4", "STE 100A") always ends the street
            if um:
                cut = len(pre[:um[-1].end()].split())
            for i in range(len(toks) - 1, 0, -1):  # the last street word or unit before the city
                tail = " ".join(toks[:i + 1])
                if cut is not None:
                    break
                if re.search(rf"(?:\b({STREET_END})|{UNIT})$", tail) and i < len(toks) - 1:
                    cut = i + 1
                    break
            if cut is None:  # no street word: the city is the last word (or two when the last is short)
                cut = len(toks) - 1
            street, city = " ".join(toks[:cut]), " ".join(toks[cut:])
    unit = ""
    um = re.search(rf"\s+({UNIT})$", street)
    if um:
        unit, street = um.group(1), street[:um.start()]
    city = CITY_FIX.get(city.strip(), city.strip())
    if not city:
        return None
    return {"street": street.strip(), "unit": unit.strip(), "city": city, "state": st, "zip": z,
            "po_box": bool(re.match(r"^(P\.?\s?O\.?\s?)?BOX|^POB\b", street)),
            "line": re.sub(r"(\d)(St|Nd|Rd|Th)\b", lambda m: m.group(1) + m.group(2).lower(),
                           ", ".join(x for x in (" ".join(x for x in (street, unit) if x), city) if x).title()).replace("Po Box", "PO Box") + f", {st} {z}"}


# ---------------------------------------------------------------- lookup links (free, always)

def _slug(s: str, sep: str = "-") -> str:
    return re.sub(r"[^A-Za-z0-9]+", sep, s).strip(sep)


def person_links(p: dict, addr: dict | None, state: str | None = None) -> list[dict]:
    name = f"{p['first']} {p['last']}"
    out = []
    if addr:
        city, st = addr["city"].title(), addr["state"]
        out += [
            {"site": "Whitepages", "url": f"https://www.whitepages.com/name/{_slug(name)}/{_slug(city)}-{st}"},
            {"site": "TruePeopleSearch", "url": "https://www.truepeoplesearch.com/results?" + urllib.parse.urlencode({"name": name, "citystatezip": f"{city}, {st}"})},
            {"site": "FastPeopleSearch", "url": f"https://www.fastpeoplesearch.com/name/{_slug(name).lower()}_{_slug(city).lower()}-{st.lower()}"},
            {"site": "That's Them", "url": f"https://thatsthem.com/name/{_slug(name)}/{_slug(city)}-{st}"},
        ]
    else:  # no mailing city on record: search the state
        out += [{"site": "Whitepages", "url": f"https://www.whitepages.com/name/{_slug(name)}" + (f"/{state}" if state else "")},
                {"site": "TruePeopleSearch", "url": "https://www.truepeoplesearch.com/results?" + urllib.parse.urlencode({"name": name, **({"citystatezip": state} if state else {})})},
                {"site": "FastPeopleSearch", "url": f"https://www.fastpeoplesearch.com/name/{_slug(name).lower()}" + (f"_{state.lower()}" if state else "")}]
    return out


def address_links(addr: dict | None) -> list[dict]:
    if not addr or addr.get("po_box") or not addr.get("street"):
        return []
    street, city, st = addr["street"].title(), addr["city"].title(), addr["state"]
    return [
        {"site": "Whitepages (address)", "url": f"https://www.whitepages.com/address/{_slug(street)}/{_slug(city)}-{st}"},
        {"site": "TruePeopleSearch (address)", "url": "https://www.truepeoplesearch.com/resultaddress?" + urllib.parse.urlencode({"streetaddress": street, "citystatezip": f"{city}, {st} {addr['zip']}"})},
        {"site": "FastPeopleSearch (address)", "url": f"https://www.fastpeoplesearch.com/address/{_slug(street).lower()}_{_slug(city).lower()}-{st.lower()}"},
    ]


SOS = {  # Secretary of State business search pages. Most need the name typed in; the ones that take it in the URL do.
    "NC": ("NC Secretary of State", "https://www.sosnc.gov/online_services/search/by_title/_Business_Registration", None),
    "SC": ("SC Secretary of State", "https://businessfilings.sc.gov/BusinessFiling/Entity/Search", None),
    "TN": ("TN Secretary of State", "https://tncab.tnsos.gov/business-entity-search", None),
    "GA": ("GA Secretary of State", "https://ecorp.sos.ga.gov/BusinessSearch", None),
    "VA": ("VA State Corporation Commission", "https://cis.scc.virginia.gov/EntitySearch/Index", None),
    "FL": ("Florida Sunbiz", "https://search.sunbiz.org/Inquiry/CorporationSearch/SearchResults", {"inquiryType": "EntityName", "searchTerm": "{q}"}),
    "TX": ("TX Comptroller", "https://comptroller.texas.gov/taxes/franchise/account-status/search", None),
    "NY": ("NY Department of State", "https://apps.dos.ny.gov/publicInquiry/", None),
    "DE": ("Delaware Division of Corporations", "https://icis.corp.delaware.gov/ecorp/entitysearch/namesearch.aspx", None),
    "AL": ("AL Secretary of State", "https://arc-sos.state.al.us/CGI/CORPNAME.MBR/INPUT", None),
    "KY": ("KY Secretary of State", "https://web.sos.ky.gov/bussearchnprofile/search.aspx", None),
    "WV": ("WV Secretary of State", "https://apps.wv.gov/SOS/BusinessEntitySearch/", None),
    "OH": ("OH Secretary of State", "https://businesssearch.ohiosos.gov/", None),
    "PA": ("PA Department of State", "https://file.dos.pa.gov/search/business", None),
    "CA": ("CA Secretary of State", "https://bizfileonline.sos.ca.gov/search/business", None),
}


def entity_links(name: str, states: list[str]) -> list[dict]:
    out, seen = [], set()
    for st in states + ["DE"]:  # Delaware: where many out-of-state LLCs are formed
        if not st or st in seen or st not in SOS:
            continue
        seen.add(st)
        label, url, q = SOS[st]
        if q:
            url += "?" + urllib.parse.urlencode({k: v.format(q=name) for k, v in q.items()})
        out.append({"site": label, "url": url, "copy": name if not q else None})
    out.append({"site": "OpenCorporates", "url": "https://opencorporates.com/companies?" + urllib.parse.urlencode({"q": name, "utf8": "✓"})})
    out.append({"site": "Google", "url": "https://www.google.com/search?" + urllib.parse.urlencode({"q": f'"{name}" owner OR manager OR member'})})
    return out


# ---------------------------------------------------------------- normalizing results

def norm_phone(v) -> str | None:
    d = re.sub(r"\D", "", str(v or ""))
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    if len(d) != 10 or d[0] in "01" or d[3] in "01" or (d[3:6] == "555" and d[6:8] == "01") or len(set(d)) == 1:
        return None  # not a NANP number, a fictional 555-01xx, or 000-000-0000 style filler
    return d


def fmt_phone(d: str) -> str:
    return f"({d[:3]}) {d[3:6]}-{d[6:]}"


FLAT_PHONE_KEYS = {"phone", "phonenumber", "phone_number", "mobile", "landline", "mobile_phone", "landline_phone", "mobilephone",
                   "landlinephone", "cell", "cellphone", "cell_phone", "wireless", "home_phone", "homephone", "work_phone"}
EMAIL = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def _truthy(v) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "yes", "y", "1", "dnc", "on dnc"):
            return True
        if s in ("false", "no", "n", "0", "", "none"):
            return False
    if isinstance(v, dict):
        for k in ("dnc", "isDnc", "onDnc", "national", "tcpa", "value", "status"):
            if k in v:
                return _truthy(v[k])
    return None


def _first(d: dict, *names):
    low = {k.lower(): v for k, v in d.items()}
    for n in names:
        if n.lower() in low and low[n.lower()] not in (None, ""):
            return low[n.lower()]
    return None


def _phone_obj(d: dict, provider: str) -> dict | None:
    num = _first(d, "number", "phoneNumber", "phone", "phone_number", "fullPhone", "e164", "value")
    if isinstance(num, dict):
        return None
    n = norm_phone(num)
    if not n:
        return None
    typ = _first(d, "type", "phoneType", "lineType", "line_type", "phone_type")
    typ = str(typ).title() if typ else ""
    typ = {"Wireless": "Mobile", "Cell": "Mobile", "Cellular": "Mobile", "M": "Mobile", "Mobile": "Mobile", "L": "Landline",
           "Landline": "Landline", "Land Line": "Landline", "Fixed": "Landline", "Voip": "VoIP", "V": "VoIP"}.get(typ, typ)
    score = _first(d, "score", "rank", "confidence", "confidenceScore", "phoneRank", "probability")
    try:
        score = float(score) if score is not None else None
    except (TypeError, ValueError):
        score = None
    dnc = _truthy(_first(d, "dnc", "isDnc", "doNotCall", "dncStatus", "dnc_status", "onDnc"))
    tcpa = _truthy(_first(d, "tcpa", "litigator", "tcpaLitigator", "tcpa_litigator", "isLitigator"))
    live = _truthy(_first(d, "reachable", "isConnected", "connected", "active", "isActive", "tested"))
    return {"number": n, "display": fmt_phone(n), "type": typ, "score": score, "dnc": dnc, "litigator": tcpa,
            "connected": live, "carrier": _first(d, "carrier", "carrierName", "provider") or "",
            "last_seen": str(_first(d, "lastReportedDate", "lastSeen", "last_seen", "lastReported", "updated") or "")[:10],
            "sources": [provider]}


def extract(j, provider: str) -> dict:
    """Phones, emails, names and flags from any provider's answer. The shapes differ (phoneNumbers vs phones, number vs
    phoneNumber, nested dnc objects), so this walks the whole answer and keeps anything that is clearly one of them."""
    phones, emails, names, flags, ages, addrs = {}, {}, [], set(), [], {}

    def walk(x, parent=""):
        if isinstance(x, dict):
            pk = parent.lower()
            if "phone" in pk or any(k.lower() in ("phonenumber", "phonetype", "linetype") for k in x):
                p = _phone_obj(x, provider)
                if p:
                    old = phones.get(p["number"])
                    phones[p["number"]] = _merge_phone(old, p) if old else p
            nm = x.get("name") if isinstance(x.get("name"), dict) else x if {"firstName", "lastName"} <= set(x) or {"first", "last"} <= set(x) else None
            if isinstance(nm, dict):
                f, l = _first(nm, "first", "firstName", "first_name"), _first(nm, "last", "lastName", "last_name")
                if f and l and isinstance(f, str) and isinstance(l, str):
                    names.append(f"{f} {l}".title())
            ad = _addr_obj(x)
            if ad and "propertyaddress" not in pk.replace("_", ""):
                addrs.setdefault(ad["line"].upper(), ad)
            for k, v in x.items():
                kl = k.lower()
                if kl == "age" and isinstance(v, (int, float, str)) and str(v).strip().isdigit() and 18 <= int(str(v).strip()) <= 110:
                    ages.append(int(str(v).strip()))
                if kl in ("deceased", "isdeceased") and _truthy(v):
                    flags.add("deceased")
                if kl in ("litigator", "tcpalitigator", "istcpalitigator") and _truthy(v):
                    flags.add("litigator")
                if kl == "death" and isinstance(v, dict) and _truthy(v.get("deceased")):
                    flags.add("deceased")
                if isinstance(v, str) and "email" in kl and EMAIL.match(v.strip()):
                    e = v.strip().lower()
                    emails.setdefault(e, {"email": e, "sources": [provider], "tested": _truthy(_first(x, "tested", "isValidated", "verified", "valid"))})
                elif isinstance(v, str) and kl in FLAT_PHONE_KEYS:  # flat answers: {"mobile_phone": "...", "dnc_status": ...}
                    n = norm_phone(v)
                    if n and n not in phones:
                        typ = "Mobile" if "mobile" in kl else "Landline" if "landline" in kl else ""
                        phones[n] = {"number": n, "display": fmt_phone(n), "type": typ, "score": None,
                                     "dnc": _truthy(_first(x, "dnc_status", "dnc")), "litigator": _truthy(_first(x, "tcpa_litigator", "tcpa")),
                                     "connected": None, "carrier": "", "last_seen": "", "sources": [provider]}
                elif isinstance(v, list) and all(isinstance(i, str) for i in v) and "email" in kl:
                    for e in v:
                        if EMAIL.match(e.strip()):
                            emails.setdefault(e.strip().lower(), {"email": e.strip().lower(), "sources": [provider], "tested": None})
                else:
                    walk(v, k)
        elif isinstance(x, list):
            for i in x:
                walk(i, parent)
    walk(j)
    return {"phones": list(phones.values()), "emails": list(emails.values()), "names": list(dict.fromkeys(names)), "flags": sorted(flags),
            "age": ages[0] if ages else None, "addresses": list(addrs.values())[:4]}


def _addr_obj(d: dict) -> dict | None:
    """A postal address in a provider's answer ({street, city, state, zip} or {addressLine1, addressLine2})."""
    street = _first(d, "street", "streetAddress", "addressLine1", "fullStreet", "line1", "address1")
    city = _first(d, "city")
    st = _first(d, "state", "stateCode")
    z = _first(d, "zip", "zipCode", "postalCode", "zip5")
    if isinstance(street, str) and street.strip() and not city and isinstance(_first(d, "addressLine2"), str):
        m = re.match(r"^\s*(.*?),\s*([A-Za-z]{2})\s*(\d{5})?", _first(d, "addressLine2"))
        if m:
            city, st, z = m.group(1), m.group(2), m.group(3)
    if not (isinstance(street, str) and isinstance(city, str) and isinstance(st, str) and street.strip() and city.strip()):
        return None
    unit = _first(d, "unit", "apt")
    unit = unit if isinstance(unit, str) and len(unit) < 20 else ""
    line = " ".join(x for x in (street.strip(), unit.strip()) if x).title() + f", {city.strip().title()}, {st.strip().upper()}" + (f" {str(z)[:5]}" if z else "")
    seen = str(_first(d, "lastReportedDate", "lastSeen", "lastReported", "last_seen") or "")[:10]
    return {"line": line, "last_seen": seen}


def _merge_phone(a: dict, b: dict) -> dict:
    out = dict(a)
    for k in ("type", "carrier", "last_seen"):
        out[k] = a.get(k) or b.get(k)
    for k in ("dnc", "litigator"):  # any source saying yes wins: never call a number one source flags
        vals = [x for x in (a.get(k), b.get(k)) if x is not None]
        out[k] = any(vals) if vals else None
    out["connected"] = a.get("connected") if a.get("connected") is not None else b.get("connected")
    sa, sb = a.get("score"), b.get("score")
    out["score"] = max(x for x in (sa, sb) if x is not None) if (sa is not None or sb is not None) else None
    out["sources"] = list(dict.fromkeys((a.get("sources") or []) + (b.get("sources") or [])))
    return out


def merge_found(into: dict, got: dict) -> None:
    ph = {p["number"]: p for p in into.setdefault("phones", [])}
    for p in got.get("phones") or []:
        ph[p["number"]] = _merge_phone(ph[p["number"]], p) if p["number"] in ph else p
    em = {e["email"]: e for e in into.setdefault("emails", [])}
    for e in got.get("emails") or []:
        if e["email"] in em:
            em[e["email"]]["sources"] = list(dict.fromkeys(em[e["email"]]["sources"] + e["sources"]))
        else:
            em[e["email"]] = e
    into["phones"] = sorted(ph.values(), key=_phone_rank)
    into["emails"] = sorted(em.values(), key=lambda e: (-len(e["sources"]), not e.get("tested"), e["email"]))
    into["flags"] = sorted(set(into.get("flags") or []) | set(got.get("flags") or []))
    into["matched_names"] = list(dict.fromkeys((into.get("matched_names") or []) + (got.get("names") or [])))[:6]
    if got.get("age") and not into.get("age"):
        into["age"] = got["age"]
    have = {a["line"].upper() for a in into.get("addresses") or []}
    into["addresses"] = (into.get("addresses") or []) + [a for a in got.get("addresses") or [] if a["line"].upper() not in have]


def _phone_rank(p: dict):
    """Best number first: more sources agree, connected, mobile, higher provider score; DNC and litigator numbers last."""
    return (bool(p.get("litigator")), bool(p.get("dnc")), -len(p.get("sources") or []), p.get("connected") is False,
            p.get("type") != "Mobile", -(p.get("score") or 0), p["number"])


# ---------------------------------------------------------------- paid sources (keys optional)

def _cache_dir() -> str:
    for d in PRIVATE_CACHE:
        if not d:
            continue
        try:
            os.makedirs(d, exist_ok=True)
            if os.access(d, os.W_OK):
                return d
        except OSError:
            continue
    return core.CACHE


def _cached(provider: str, req: dict, call, days: int = CACHE_DAYS):
    """A paid lookup answered once: the answer (hits and empty answers alike) is kept for `days` in the private cache."""
    h = hashlib.sha1((provider + json.dumps(req, sort_keys=True)).encode()).hexdigest()
    path = os.path.join(_cache_dir(), f"{provider}-{h}.json")
    try:
        if time.time() - os.path.getmtime(path) < days * 86400:
            with open(path) as f:
                return json.load(f), True
    except (OSError, ValueError):
        pass
    j = call()
    try:
        tmp = path + f".{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(j, f)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError:
        pass
    return j, False


def _post(url: str, body: dict, headers: dict, timeout: int = 40):
    h = {"Content-Type": "application/json", "Accept": "application/json"}
    h.update(headers)
    t = core.fetch(url, data=json.dumps(body).encode(), headers=h, timeout=timeout, retries=2, ttl=0)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        raise FetchError(f"{urllib.parse.urlsplit(url).netloc}: not JSON ({t[:80]!r})")


class Provider:
    id = ""
    label = ""
    url = ""
    cost = ""

    def ready(self) -> bool:
        return False

    def person(self, p: dict, addr: dict | None, prop: dict | None) -> dict | None:
        return None

    def entity(self, name: str, addr: dict | None, prop: dict | None) -> dict | None:
        return None


class BatchData(Provider):
    id, label, url = "batchdata", "BatchData skip trace", "https://batchdata.io/skip-tracing-api"
    cost = "about $0.07 to $0.20 a match"
    ENDPOINT = "https://api.batchdata.com/api/v1/property/skip-trace"

    def ready(self):
        return bool(key("BATCHDATA_API_KEY"))

    def _req(self, name: dict | None, addr: dict | None, prop: dict | None) -> dict | None:
        target = prop if prop and prop.get("street") and not prop.get("po_box") else addr
        if not target or not target.get("street") or target.get("po_box"):
            return None
        r = {"propertyAddress": {"street": target["street"].title(), "city": target["city"].title(), "state": target["state"], "zip": target["zip"]}}
        if name:
            r["name"] = name
        if addr and addr is not target:
            r["mailingAddress"] = {"street": " ".join(x for x in (addr["street"], addr.get("unit") or "") if x).title(),
                                   "city": addr["city"].title(), "state": addr["state"], "zip": addr["zip"]}
        return r

    def _run(self, req: dict) -> dict:
        j, _ = _cached(self.id, req, lambda: _post(self.ENDPOINT, {"requests": [req]}, {"Authorization": f"Bearer {key('BATCHDATA_API_KEY')}"}))
        if isinstance(j, dict) and isinstance(j.get("status"), dict) and int(j["status"].get("code") or 200) >= 400:
            raise FetchError(f"BatchData: {j['status'].get('text') or j['status']}")
        return extract(j.get("results", j) if isinstance(j, dict) else j, self.label)

    def person(self, p, addr, prop):
        req = self._req({"first": p["first"], "last": p["last"]}, addr, prop)
        return self._run(req) if req else None

    def entity(self, name, addr, prop):  # BatchData reaches the people behind an LLC from the property it owns
        req = self._req(None, addr, prop)
        return self._run(req) if req else None


class Enformion(Provider):
    id, label, url = "enformion", "EnformionGO Contact Enrich", "https://www.enformion.com/enformiongo/"
    cost = "about $0.10 to $0.25 a match"
    ENDPOINT = "https://devapi.enformion.com/Contact/Enrich"

    def ready(self):
        return bool(key("ENFORMION_AP_NAME") and key("ENFORMION_AP_PASSWORD"))

    def person(self, p, addr, prop):
        body = {"FirstName": p["first"], "MiddleName": (p.get("middle") or "")[:1], "LastName": p["last"]}
        if addr:
            body["Address"] = {"addressLine1": " ".join(x for x in (addr["street"], addr.get("unit") or "") if x).title(),
                               "addressLine2": f"{addr['city'].title()}, {addr['state']} {addr['zip']}"}
        elif prop and prop.get("city"):
            body["Address"] = {"addressLine1": prop.get("street", "").title(), "addressLine2": f"{prop['city'].title()}, {prop['state']}"}
        else:
            return None
        hdr = {"galaxy-ap-name": key("ENFORMION_AP_NAME"), "galaxy-ap-password": key("ENFORMION_AP_PASSWORD"),
               "galaxy-search-type": "DevAPIContactEnrich", "galaxy-client-type": "Python"}
        j, _ = _cached(self.id, body, lambda: _post(self.ENDPOINT, body, hdr))
        if isinstance(j, dict) and j.get("isError"):
            err = j.get("error") or {}
            msg = err.get("message") or err.get("code") or "error"
            if re.search(r"no (match|record|result)", str(msg), re.I):
                return {"phones": [], "emails": [], "names": [], "flags": []}
            raise FetchError(f"EnformionGO: {msg}")
        got = extract(j.get("person", j) if isinstance(j, dict) else j, self.label)
        if isinstance(j, dict) and j.get("identityScore") is not None:
            got["identity_score"] = j.get("identityScore")
        return got


class OpenCorporates(Provider):
    id, label, url = "opencorporates", "OpenCorporates", "https://opencorporates.com/api_accounts/new"
    cost = "free for public-benefit use, paid plans otherwise"
    BASE = "https://api.opencorporates.com/v0.4"

    def ready(self):
        return bool(key("OPENCORPORATES_API_TOKEN"))

    def entity(self, name, addr, prop):
        tok = key("OPENCORPORATES_API_TOKEN")
        states = [s for s in dict.fromkeys([(addr or {}).get("state"), (prop or {}).get("state")]) if s]
        q = re.sub(r"[^A-Z0-9& ]", " ", name.upper())

        def search(jur):
            u = f"{self.BASE}/companies/search?" + urllib.parse.urlencode({"q": q, "jurisdiction_code": jur, "per_page": 5, "api_token": tok})
            return _cached(self.id, {"s": q, "j": jur}, lambda: core.get_json(u, ttl=0, timeout=30))[0]
        best = None
        for st in states + ["DE"]:
            res = ((search(f"us_{st.lower()}") or {}).get("results") or {}).get("companies") or []
            cos = [c.get("company") or {} for c in res]
            want = _co_key(name)
            best = next((c for c in cos if _co_key(c.get("name")) == want and not c.get("inactive")), None) or next((c for c in cos if _co_key(c.get("name")) == want), None)
            if best:
                break
        if not best:
            return {"company": None}
        u = f"{self.BASE}/companies/{best['jurisdiction_code']}/{best['company_number']}?" + urllib.parse.urlencode({"api_token": tok})
        full = (_cached(self.id, {"c": best["jurisdiction_code"], "n": best["company_number"]}, lambda: core.get_json(u, ttl=0, timeout=30))[0] or {}).get("results", {}).get("company") or best
        officers = []
        for o in full.get("officers") or []:
            o = o.get("officer") or o
            if o.get("end_date") or o.get("inactive"):
                continue
            officers.append({"name": str(o.get("name") or "").title(), "role": str(o.get("position") or "").title(), "address": o.get("address")})
        return {"company": {"name": full.get("name"), "number": full.get("company_number"), "jurisdiction": full.get("jurisdiction_code"),
                            "status": full.get("current_status"), "formed": full.get("incorporation_date"),
                            "address": full.get("registered_address_in_full"), "agent": (full.get("agent_name") or "").title() or None,
                            "agent_address": full.get("agent_address"), "url": full.get("opencorporates_url"),
                            "officers": officers[:10]}}


def _co_key(s) -> str:
    k = re.sub(r"[^A-Z0-9 ]", "", str(s or "").upper())
    k = re.sub(r"\b(THE|L ?L ?C|INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LIMITED|LP|LLP|PLLC)\b", " ", k)
    return re.sub(r"\s+", " ", k).strip()


PROVIDERS = [BatchData(), Enformion(), OpenCorporates()]


# ---------------------------------------------------------------- who to look up

def _owner_list(ctx) -> list[dict]:
    """Site owners first, then adjoining owners by acres. Each: raw name, role, mailing address, one property address."""
    site = ctx["site"]
    res = ctx.get("results") or {}
    out, seen = [], set()

    def add(raw, role, mail, prop, acres=None, parcels=None, value=None, since=None):
        k = re.sub(r"[^A-Z0-9]", "", str(raw or "").upper())[:60] + "@" + re.sub(r"[^A-Z0-9]", "", str(mail or "").upper())[:20]
        if not raw or k in seen:
            return
        seen.add(k)
        out.append({"raw": raw, "role": role, "mail": mail, "prop": prop, "acres": acres, "parcels": parcels, "total_value": value,
                    "since": since})
    site_city = site.get("city") or site.get("municipality") or ""
    for p in site.get("parcels") or []:
        if p.get("owner"):
            prop = p.get("address")
            add(p["owner"], "Site owner", full_mail(p), _prop(prop, p.get("city") or site_city, site), p.get("acres") or p.get("gis_acres"), 1, p.get("total_value"),
                _date(p.get("sale_date")))
    nb = (res.get("neighbors") or {}).get("data") or {}
    by_owner_addr, since = {}, {}
    for r in nb.get("parcels") or []:
        k = str(r.get("owner") or "").upper()
        by_owner_addr.setdefault(k, r.get("address"))
        d = _date(r.get("sale_date"))
        if d and (k not in since or d < since[k]):
            since[k] = d
    for o in nb.get("owners") or []:
        if o.get("same_owner"):
            continue
        add(o.get("owner"), "Neighbor", o.get("mail_full") or o.get("mail"), _prop(by_owner_addr.get(str(o.get("owner") or "").upper()), site_city, site),
            o.get("acres"), o.get("parcels"), o.get("total_value"), since.get(str(o.get("owner") or "").upper()))
    return out


def _date(v) -> str | None:
    m = re.match(r"^((19|20)\d\d)-(\d\d)-(\d\d)", str(v or ""))
    return m.group(0) if m and m.group(1) > "1900" else None


def _prop(street, city, site) -> dict | None:
    """A parcel's site address as a lookup address (BatchData traces the owner of a property)."""
    s = re.sub(r"\s+", " ", str(street or "").upper()).strip(" ,")
    if not s or not re.match(r"^\d", s) or re.match(r"^0+\s", s):
        return None
    z = site.get("zip") or ""
    m = re.search(r"\b(\d{5})\b", str(site.get("label") or "")) if not z else None
    z = z or (m.group(1) if m else "")
    return {"street": s, "unit": "", "city": str(city or "").upper(), "state": site.get("state") or "", "zip": z, "po_box": False}


def _skip_reason(kind: str) -> str | None:
    return {"government": "Public owner: call the agency's real estate or property office.",
            "unknown": "No owner on record."}.get(kind)


def contacts(ctx, max_lookups: int | None = None, paid: bool = True, manual: dict | None = None) -> dict:
    site = ctx["site"]
    if manual is None and ctx.get("dir") and os.path.exists(os.path.join(ctx["dir"], "contacts_manual.json")):
        try:
            with open(os.path.join(ctx["dir"], "contacts_manual.json")) as f:
                manual = json.load(f)
        except (OSError, ValueError):
            manual = None
    owners = _owner_list(ctx)
    if not owners:
        return {"status": "error", "data": {}, "sources": [], "note": "No owner on record for the site or its neighbors."}
    try:
        max_lookups = int(max_lookups if max_lookups is not None else (os.environ.get("ATLAS_CONTACTS_MAX") or DEFAULT_MAX))
    except ValueError:
        max_lookups = DEFAULT_MAX
    ready = [p for p in PROVIDERS if paid and p.ready()]
    errors: dict[str, str] = {}
    rows = []
    for i, o in enumerate(owners):
        kind = owner_kind(str(o["raw"]).split(";")[0])
        if kind == "person" and owner_kind(o["raw"]) != "person":  # "SMITH JOHN;SMITH FAMILY TRUST": any person wins
            kind = "person"
        addr = parse_address(o["mail"])
        people = parse_people(o["raw"])
        ent = entity_name(o["raw"]) if kind in ("company", "association", "church") else None
        yrs = None
        if o.get("since"):
            yrs = max(0, int(now_iso()[:4]) - int(o["since"][:4]))
        row = {"owner": o["raw"], "kind": kind, "role": o["role"], "acres": o.get("acres"), "parcels": o.get("parcels"),
               "owned_since": o.get("since"), "years_owned": yrs,
               "total_value": o.get("total_value"), "mail": addr["line"] if addr else (o["mail"] or None),
               "out_of_state": bool(addr and site.get("state") and addr["state"] != site.get("state")),
               "people": [{"name": p["full"], "first": p["first"], "last": p["last"], "links": person_links(p, addr, site.get("state"))} for p in people[:4]],
               "entity": None, "phones": [], "emails": [], "flags": [], "matched_names": [], "address_links": address_links(addr),
               "note": _skip_reason(kind), "searched": []}
        if ent:
            states = [s for s in dict.fromkeys([addr["state"] if addr else None, site.get("state")]) if s]
            row["entity"] = {"name": ent, "links": entity_links(ent.title(), states)}
        if kind == "estate":
            row["note"] = "Estate: reach the executor or heirs (the county's estate file names them)."
        if kind == "trust" and people:
            row["note"] = "Trust: the people named are likely the grantor or trustee."
        rows.append((o, row, addr, people, ent, kind))

    # Paid lookups: site owners always, then neighbors by acres, up to max_lookups owners per source. In parallel per owner.
    def lookup(item):
        o, row, addr, people, ent, kind = item
        if kind in ("government", "unknown"):
            return
        prop = o.get("prop")
        company = ent and kind in ("company", "association", "church")
        officers: list[dict] = []
        for pv in [p for p in ready if p.id == "opencorporates"] if company else []:  # who is behind the LLC, first
            try:
                got = pv.entity(ent, addr, prop) or {}
                reg = got.get("company")
                row["entity"]["registry"] = reg
                row["searched"].append(pv.label)
                for off in (reg or {}).get("officers") or []:
                    ps = parse_people(off["name"]) if owner_kind(off["name"]) == "person" else []
                    off["kind"] = "person" if ps else owner_kind(off["name"])
                    off["links"] = person_links(ps[0], addr, site.get("state")) if ps else entity_links(off["name"], [addr["state"]] if addr else [])
                    if ps and re.search(r"MANAG|MEMBER|PRESIDENT|OWNER|PRINCIPAL|ORGANIZER|DIRECTOR|PARTNER|CEO|AGENT", off.get("role", "").upper() or "AGENT"):
                        officers.append(ps[0])
                agent = (reg or {}).get("agent")
                if agent and owner_kind(agent) == "person":
                    officers += parse_people(agent)[:1]
            except FetchError as e:
                errors[pv.label] = str(e)[:200]
            except Exception as e:
                errors[pv.label] = f"{type(e).__name__}: {e}"[:200]
        targets = people[:2] + [p for p in officers if p["full"] not in {q["full"] for q in people}][:2]
        for pv in [p for p in ready if p.id != "opencorporates"]:
            try:
                got_any = False
                for p in targets:  # the first two names on the record (a couple, a trust's grantors), then the LLC's managers
                    got = pv.person(p, addr, prop)
                    if got is not None:
                        merge_found(row, got)
                        got_any = True
                if company and not people:  # BatchData traces the people behind an LLC from the property it owns
                    got = pv.entity(ent, addr, prop)
                    if got is not None:
                        merge_found(row, got)
                        got_any = True
                if got_any:
                    row["searched"].append(pv.label)
            except FetchError as e:
                errors[pv.label] = str(e)[:200]
            except Exception as e:  # one provider's odd answer never stops the section
                errors[pv.label] = f"{type(e).__name__}: {e}"[:200]
        if officers:
            row["traced"] = [p["full"] for p in officers[:2]]
    if ready and max_lookups > 0:
        todo = [it for it in rows if it[1]["role"] == "Site owner"] + [it for it in rows if it[1]["role"] != "Site owner"][:max(0, max_lookups - sum(1 for it in rows if it[1]["role"] == "Site owner"))]
        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(lookup, todo))
    out_rows = []
    for o, row, addr, people, ent, kind in rows:
        for k in [k for k in list(row) if row[k] in (None, [], "") and k not in ("phones", "emails", "people", "flags", "searched")]:
            row.pop(k)
        out_rows.append(row)
    if manual:
        apply_manual(out_rows, manual)
    for r in out_rows:
        r["phones"] = sorted(r.get("phones") or [], key=_phone_rank)[:6]
        r["emails"] = (r.get("emails") or [])[:5]
        mail_u = re.sub(r"[^A-Z0-9]", "", str(r.get("mail") or "").upper())[:12]
        r["addresses"] = [a for a in (r.get("addresses") or []) if re.sub(r"[^A-Z0-9]", "", a["line"].upper())[:12] != mail_u][:3]
        r["best_phone"] = next((p["display"] for p in r["phones"] if not p.get("dnc") and not p.get("litigator")), None)
    if all(r["kind"] == "unknown" for r in out_rows):
        return {"status": "error", "data": {}, "sources": [], "note": "No owner names on record for the site or its neighbors."}
    with_phone = sum(1 for r in out_rows if r["phones"])
    with_email = sum(1 for r in out_rows if r["emails"])
    dnc = sum(1 for r in out_rows for p in r["phones"] if p.get("dnc"))
    entities = sum(1 for r in out_rows if r.get("entity"))
    data = {
        "owners": out_rows, "count": len(out_rows), "with_phone": with_phone, "with_email": with_email, "dnc_numbers": dnc,
        "entities": entities, "out_of_state": sum(1 for r in out_rows if r.get("out_of_state")),
        "providers": [{"id": p.id, "label": p.label, "ready": p.ready()} for p in PROVIDERS],
        "searched_with": [p.label for p in ready], "max_lookups": max_lookups, "errors": errors,
        "updated": now_iso(), "internal": True,
        "note": ("Phones and emails come from consumer data sources and can be out of date: confirm before relying on them. "
                 "Numbers marked DNC are on the National Do Not Call Registry and numbers marked litigator belong to people "
                 "known to file TCPA suits: no cold calls or texts to those for solicitation. Use this for outreach about this "
                 "site only, never for credit, employment, insurance or tenant decisions (FCRA). Internal: left out of client copies."),
    }
    if not ready:
        data["setup"] = ("No skip-trace key is set, so this section lists one-click searches instead of numbers. "
                         "Add BATCHDATA_API_KEY (or ENFORMION_AP_NAME and ENFORMION_AP_PASSWORD) to the private keys file to "
                         "fill phones and emails on every report; add OPENCORPORATES_API_TOKEN for LLC officers.")
    status = "partial" if errors and not (with_phone or with_email) else "done"
    note = "; ".join(f"{k}: {v}" for k, v in errors.items()) or (None if ready else "Links only (no skip-trace key set).")
    sources = [{"name": p.label, "url": p.url, "asOf": now_iso()[:10]} for p in ready]
    sources += [{"name": "County tax records (owner names and mailing addresses)", "url": None, "asOf": None}]
    return {"status": status, "data": data, "sources": sources, "note": note}


def apply_manual(rows: list[dict], manual: dict) -> int:
    """Merge contacts read off a people-finder page by hand. manual: {"<owner as recorded, or a person's name>":
    {"phones": ["828-555-0101", {"number": "...", "type": "Mobile", "dnc": false}], "emails": ["a@b.com"],
     "source": "TruePeopleSearch (built-in browser)", "note": "..."}}. Returns how many owners it matched."""
    hit = 0
    for who, v in (manual or {}).items():
        if not isinstance(v, dict):
            continue
        wk = re.sub(r"[^A-Z0-9]", "", who.upper())
        row = next((r for r in rows if re.sub(r"[^A-Z0-9]", "", str(r.get("owner")).upper()) == wk), None) or \
            next((r for r in rows if any(re.sub(r"[^A-Z0-9]", "", p["name"].upper()) == wk for p in r.get("people") or [])), None) or \
            next((r for r in rows if wk and wk in re.sub(r"[^A-Z0-9]", "", str(r.get("owner")).upper())), None)
        if not row:
            continue
        src = str(v.get("source") or "Manual lookup")[:80]
        phones = []
        for p in v.get("phones") or []:
            p = p if isinstance(p, dict) else {"number": p}
            got = _phone_obj(p, src)
            if got:
                phones.append(got)
        emails = [{"email": e.strip().lower(), "sources": [src], "tested": None} for e in v.get("emails") or [] if isinstance(e, str) and EMAIL.match(e.strip())]
        merge_found(row, {"phones": phones, "emails": emails, "names": [], "flags": []})
        row.setdefault("searched", [])
        if src not in row["searched"]:
            row["searched"].append(src)
        if v.get("note"):
            row["note"] = (str(row.get("note") or "") + " " + str(v["note"])[:300]).strip()
        hit += 1
    return hit


# ---------------------------------------------------------------- CLI: atlas contacts <report dir>

def cli(a) -> None:
    """Fill (or refresh) the owner contacts section of an existing report, optionally merging manual finds."""
    from .check import run_checks
    from .insights import build as build_insights
    from .locate import load_county, load_state
    from .reliability import annotate
    p = os.path.join(a.dir, "report.json")
    with open(p) as f:
        rep = json.load(f)
    site = dict(rep["site"])
    site.setdefault("parcels", (rep.get("sections", {}).get("overview", {}).get("data") or {}).get("parcels") or [])
    ctx = {"dir": a.dir, "site": site, "results": rep.get("sections") or {}, "reg": load_county(site["state"], site["county"]), "st": load_state(site["state"])}
    manual = None
    if a.manual:
        with open(a.manual) as f:
            manual = json.load(f)
        mp = os.path.join(a.dir, "contacts_manual.json")  # kept with the report, so a later refresh keeps the finds
        old = {}
        if os.path.exists(mp):
            with open(mp) as f:
                old = json.load(f)
        old.update(manual)
        core.save_json(mp, old, indent=1)
        manual = old
    elif os.path.exists(os.path.join(a.dir, "contacts_manual.json")):
        with open(os.path.join(a.dir, "contacts_manual.json")) as f:
            manual = json.load(f)
    s = time.time()
    r = contacts(ctx, max_lookups=a.max, paid=not a.no_paid, manual=manual)
    r["ms"] = round((time.time() - s) * 1000)
    rep.setdefault("sections", {})[SECTION] = r
    rep.setdefault("catalog", {})[SECTION] = {"group": "Site", "title": "Owner contacts"}
    rep["meta"]["updated"] = now_iso()
    rep["insights"] = build_insights(rep)
    annotate(rep)
    rep["checks"] = run_checks(rep)
    core.save_json(p, rep, separators=(",", ":"))
    d = r["data"]
    print(json.dumps({"status": r["status"], "owners": d.get("count"), "with_phone": d.get("with_phone"), "with_email": d.get("with_email"),
                      "dnc_numbers": d.get("dnc_numbers"), "searched_with": d.get("searched_with"), "errors": d.get("errors"),
                      "setup": d.get("setup")}, indent=1))
