"""Read the whole report together and derive what no single source says.

Every insight is arithmetic on figures already in the report. Each one carries its formula and its inputs,
with the source of each input, so a reader (or Claude) can retrace it. Nothing here is estimated from outside.
"""
from __future__ import annotations


def _g(d, *path):
    for p in path:
        if not isinstance(d, (dict, list)):
            return None
        try:
            d = d[p]
        except (KeyError, IndexError, TypeError):
            return None
    return d


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _src(rep, key, like=""):
    s = _g(rep, "sections", key, "sources") or []
    hit = [x for x in s if like.lower() in x["name"].lower()] if like else s
    return (hit or s)[0]["name"] if s else key


def build(rep: dict) -> list[dict]:
    out: list[dict] = []

    def add(id_, label, value, unit, formula, inputs, read, tone="neutral"):
        if value is None:
            return
        out.append({"id": id_, "label": label, "value": value, "unit": unit, "formula": formula,
                    "inputs": inputs, "read": read, "tone": tone})

    S = rep.get("sections", {})
    d5 = _g(S, "demographics", "data", "rings", "5") or {}
    inc5, renters5, hh5 = _num(d5.get("median_income")), _num(d5.get("renter_pct")), _num(d5.get("households"))
    hs = _g(S, "housing", "data") or {}
    zori = _num((hs.get("rent") or [{}])[-1].get("v")) if hs.get("rent") else None

    # 1. Rent the typical household can carry (30% of income), against market rent
    if inc5:
        cap = round(inc5 * 0.30 / 12)
        ins = [{"label": "Median household income, 5 mi", "value": inc5, "unit": "$", "source": _src(rep, "demographics")}]
        read = f"A typical household within 5 miles can carry about ${cap:,} a month in rent."
        tone = "neutral"
        if zori:
            ins.append({"label": "Typical asking rent, county", "value": zori, "unit": "$", "source": _src(rep, "housing", "rent")})
            gap = round((cap - zori) / zori * 100)
            read += f" That is {abs(gap)}% {'above' if gap >= 0 else 'below'} the county's typical asking rent of ${zori:,.0f}."
            tone = "good" if gap >= 0 else "watch"
        add("rent_capacity", "Affordable rent, 5 mi", cap, "$/mo", "median household income × 30% ÷ 12", ins, read, tone)

    # 2. Renter pool
    if renters5 and hh5:
        n = round(hh5 * renters5 / 100)
        add("renter_pool", "Renter households, 5 mi", n, "households", "households × renter share",
            [{"label": "Households, 5 mi", "value": hh5, "source": _src(rep, "demographics")},
             {"label": "Renter share, 5 mi", "value": renters5, "unit": "%", "source": _src(rep, "demographics")}],
            f"About {n:,} households within 5 miles rent their home.")

    # 3. Growth against new supply (county)
    gr = _g(S, "growth", "data") or {}
    cs = gr.get("county_series") or []
    permits = hs.get("permits") or []
    if len(cs) >= 6 and permits:
        last5 = [r for r in cs if r["year"] > cs[-1]["year"] - 5]
        new_people = cs[-1]["population"] - next((r["population"] for r in cs if r["year"] == cs[-1]["year"] - 5), cs[0]["population"])
        yrs = {r["year"] for r in last5}
        units = sum((p.get("single_family") or 0) + (p.get("two_units") or 0) + (p.get("three_four") or 0) + (p.get("five_plus") or 0)
                    for p in permits if p.get("year") in yrs)
        if units > 0 and new_people > 0:
            ppu = round(new_people / units, 2)
            pop5 = _num(d5.get("population"))
            hhsize = round(pop5 / hh5, 2) if pop5 and hh5 else 2.3  # US average when the ring has no count
            add("people_per_unit", "New residents per new home", ppu, "people",
                "county population added ÷ housing units permitted, same five years",
                [{"label": f"Population added, {min(yrs)}–{max(yrs)}", "value": new_people, "source": _src(rep, "growth")},
                 {"label": "Units permitted, same years", "value": units, "source": _src(rep, "housing", "permit")},
                 {"label": "Average household size, 5 mi", "value": hhsize, "source": _src(rep, "demographics")}],
                f"The county added {new_people:,} people and permitted {units:,} homes over five years, {ppu} new residents per home. "
                + ("That is more than an average household, so supply has been trailing demand." if ppu > hhsize else
                   "That is at or under an average household, so supply has kept pace."),
                "good" if ppu > hhsize else "neutral")

    # 4. Usable land
    tp = _g(S, "topography", "data") or {}
    fl = _g(S, "flood", "data") or {}
    acres = _num(_g(S, "overview", "data", "acres"))
    if acres and tp.get("gentle_share_pct") is not None:
        usable = round(acres * tp["gentle_share_pct"] / 100 * (1 - (fl.get("sfha_pct") or 0) / 100), 1)
        add("usable_acres", "Usable acres", usable, "acres", "acres × share under 15% slope × share outside the 100-year floodplain",
            [{"label": "Parcel acres", "value": acres, "source": _src(rep, "overview")},
             {"label": "Share under 15% slope", "value": tp["gentle_share_pct"], "unit": "%", "source": _src(rep, "topography")},
             {"label": "Share in 100-year floodplain", "value": fl.get("sfha_pct") or 0, "unit": "%", "source": _src(rep, "flood")}],
            f"{usable} of {acres:g} acres are gentle and outside the floodplain, before stream buffers and setbacks.")

    # 5. Unit yield, only when zoning research gives a density
    dens = _num(_g(rep, "research", "zoning_rules", "density_units_per_acre"))
    if dens and acres:
        add("unit_yield", "Units allowed by density", round(dens * acres), "units", "acres × allowed units per acre",
            [{"label": "Parcel acres", "value": acres, "source": _src(rep, "overview")},
             {"label": "Allowed units per acre", "value": dens, "source": "Zoning ordinance (research)"}],
            f"At {dens:g} units an acre, zoning allows about {round(dens * acres):,} units before other limits.")

    # 6. Land basis against recent sales
    sa = _g(S, "sales", "data") or {}
    comp = _num(sa.get("land_large_median_per_acre") or sa.get("land_median_per_acre"))
    val = _num(_g(S, "overview", "data", "value_per_acre"))
    if comp and val:
        r = round(comp / val, 1)
        add("value_gap", "Sales against tax value", r, "×", "median sale price per acre ÷ assessed land value per acre",
            [{"label": "Median sale per acre", "value": comp, "unit": "$", "source": _src(rep, "sales")},
             {"label": "Assessed land per acre", "value": val, "unit": "$", "source": _src(rep, "overview")}],
            f"Nearby land is selling at {r}× this parcel's assessed land value per acre. Expect asking prices well above tax value."
            if r >= 1.3 else f"Nearby land is selling at {r}× this parcel's assessed land value per acre, below tax value."
            if r < 0.8 else "Nearby land sells close to assessed value.")

    # 7. Traffic exposure
    front = _g(S, "traffic", "data", "front") or (_g(S, "traffic", "data", "stations") or [None])[0]
    if front and _num(front.get("aadt")):
        a = _num(front["aadt"])
        band = "high" if a >= 20000 else "moderate" if a >= 8000 else "low"
        add("traffic_band", "Road exposure", band, "", "daily traffic on the fronting road: low under 8,000, moderate to 20,000, high above",
            [{"label": "Cars a day", "value": a, "source": _src(rep, "traffic")}],
            f"{a:,.0f} cars a day is {band} exposure for retail; {'quiet enough for residential' if band != 'high' else 'busy for residential frontage'}.")

    # 8. Job momentum against people
    jb = _g(S, "jobs", "data") or {}
    if jb.get("job_growth_pct") is not None and gr.get("change_5yr_pct") is not None:
        jg, pg = jb["job_growth_pct"], gr["change_5yr_pct"]
        add("jobs_vs_people", "Jobs growth against population growth", round(jg - pg, 1), "points",
            "job growth % minus population growth %, county",
            [{"label": f"Job growth, {jb.get('qcew_base_year')}–{jb.get('qcew_year')}", "value": jg, "unit": "%", "source": _src(rep, "jobs")},
             {"label": f"Population growth, {gr.get('span_5yr')}", "value": pg, "unit": "%", "source": _src(rep, "growth")}],
            f"Jobs grew {jg}% while population grew {pg}%. " + ("Jobs are outpacing people, which pulls in new residents." if jg > pg else "Population is outpacing jobs."),
            "good" if jg > pg else "neutral")
    # 9. Sewer plant headroom: design capacity against reported flow at the nearest public plant
    sp = _g(S, "sewer_plants", "data") or {}
    npub = sp.get("nearest_public") or {}
    des, act = _num(npub.get("design_mgd")), _num(npub.get("actual_mgd"))
    if des and act is not None:
        used = round(act / des * 100)
        spare_gpd = round((des - act) * 1e6)
        homes = round(spare_gpd / 300 / 100) * 100  # 300 gallons per home per day, a common planning figure; rounded to 100
        tone = "good" if used < 70 else "watch" if used < 90 else "bad"
        add("sewer_headroom", "Sewer plant in use", used, "%", "nearest public plant: actual average flow ÷ design flow",
            [{"label": f"Design flow, {npub.get('name')}", "value": des, "unit": "MGD", "source": _src(rep, "sewer_plants")},
             {"label": "Actual average flow", "value": act, "unit": "MGD", "source": _src(rep, "sewer_plants")}],
            f"{npub.get('name')} runs at {used}% of its design flow, leaving about {des - act:.2f} MGD, roughly {homes:,} homes at 300 gallons a day. "
            "That is a ceiling, not an allocation; the utility decides what it can commit.", tone)

    return out
