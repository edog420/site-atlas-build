"""How much to trust each source. 5 = official record, measured and current; 1 = unverified.

Scores are about the source, not the single figure: a 5 can still be out of date, so pages show the date too.
Claude adds new rules here when it brings in a new source.
"""
from __future__ import annotations

import re

RULES: list[tuple[str, int, str]] = [
    # pattern (case-insensitive), score, why
    (r"npdes|non-discharge permit|wastewater discharge", 5, "Official state permit records (NC DWR)"),
    (r"probability of sliding|debris flow model", 3, "State geological survey model; flags many places that never slide"),
    (r"distributed generation locational guidance|duke energy", 3, "Utility guidance map from Feb 2023; not a capacity commitment"),
    (r"rail network", 4, "Federal rail map (FRA/BTS); track status can lag"),
    (r"\bstip\b", 4, "Adopted state program; schedules and costs change each update"),
    (r"snap retailer", 5, "Official USDA list of authorized food retailers"),
    (r"broadband data collection|\bfcc\b", 4, "Provider-reported FCC filings, by census block"),
    (r"nc broadband office|broadband.*status", 4, "State broadband office location status"),
    (r"nlcd|land cover", 4, "USGS 30 m satellite classification"),
    (r"national register|historic places", 5, "Official federal register (NPS)"),
    (r"recorded sales|register of deeds", 5, "Official recorded deeds"),
    (r"ordinance|unified development (code|ordinance)|land development code", 5, "The local government's adopted ordinance"),
    (r"zoning|municipal|jurisdiction|land use plan|rezoning|fire district", 5, "Official local government map"),
    (r"onemap|property boundaries|parcel", 5, "Official county tax parcels"),
    (r"sewer|water main|hydrant|manhole|utilit|\bmsd\b", 4, "Utility map; new lines can lag"),
    (r"street view", 4, "Google's own street-level photos; the capture date is shown and can be a few years old"),
    (r"terrain tiles", 4, "Open elevation tiles built from USGS 3DEP; smoothed at about 5 m"),
    (r"world imagery", 4, "Esri aerial imagery; capture date varies by area"),
    (r"contour|lidar|3dep|epqs|elevation|hillshade|slope", 5, "Measured lidar elevation"),
    (r"national map topo|usgs topo", 5, "USGS base map"),
    (r"nfhl|flood", 5, "FEMA regulatory flood map"),
    (r"national risk index|\bnri\b", 4, "FEMA model, tract level"),
    (r"landslide", 4, "State geological survey inventory"),
    (r"hydrography|\bnhd\b|stream", 4, "Federal stream map; small streams can be missed"),
    (r"wetland", 3, "Mapped from aerial photos; a field delineation governs"),
    (r"ssurgo|soil", 4, "USDA soil survey, mapped at county scale"),
    (r"facility registry|\bfrs\b|epa facilit", 4, "EPA registry; some locations approximate"),
    (r"opportunity zone|qualified census tract|difficult development|hard-to-build|\bhud\b", 5, "Official federal designation"),
    (r"population estimates", 5, "Official Census estimates"),
    (r"american community survey|\bacs\b", 4, "Census survey estimate with a margin of error"),
    (r"tigerweb|census geograph", 5, "Official Census geography"),
    (r"laus|qcew|labor statistics", 5, "Official federal labor data"),
    (r"building permits", 4, "Official permits; not all get built"),
    (r"realtor\.com", 4, "Listing-site counts and prices; covers listed homes only"),
    (r"fhfa|house price index", 5, "Official federal index from mortgage records"),
    (r"bea regional|county income and gdp", 5, "Official federal accounts; about a year behind"),
    (r"freddie mac|federal reserve", 5, "Official published rates"),
    (r"fair market rents|income limits", 5, "Official HUD figures for the fiscal year"),
    (r"zillow", 4, "Modeled market index, updated monthly"),
    (r"ncdot|tdot|aadt|traffic count", 5, "State DOT traffic counts"),
    (r"nces|school locations", 5, "Official school directory"),
    (r"walkability", 3, "EPA model from 2021 inputs"),
    (r"osrm|routing", 4, "Typical drive time without traffic"),
    (r"esri world imagery|imagery|orthos", 5, "Aerial photography"),
    (r"esri.*places|places api", 3, "Commercial places list; can lag openings and closings"),
    (r"openstreetmap|\bosm\b", 3, "Community map; can miss or misplace places"),
    (r"wikipedia", 2, "Crowd-written"),
    (r"canopy mls|\bmls\b", 5, "Listing service records from agents"),
    (r"costar|yardi|realpage|apartments\.com|rentcafe", 4, "Commercial data service"),
    (r"property website|leasing", 3, "Owner-published; can be promotional"),
    (r"news|times|journal|citizen|wlos|blue ridge", 3, "Published reporting"),
    (r"greatschools|niche", 4, "Ratings built from state test data"),
    (r"nc dpi|school report card|tn department of education", 5, "Official state school data"),
]


def rate(name: str, url: str | None = None) -> dict:
    text = f"{name} {url or ''}".lower()
    for pat, score, why in RULES:
        if re.search(pat, text):
            return {"score": score, "why": why}
    return {"score": 3, "why": "Not yet rated"}


def annotate(obj) -> None:
    """Add a reliability rating to every source list found in a report (modules and research)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "sources" and isinstance(v, list):
                for s in v:
                    if isinstance(s, dict) and s.get("name") and "reliability" not in s:
                        s["reliability"] = rate(s["name"], s.get("url"))
            else:
                annotate(v)
    elif isinstance(obj, list):
        for v in obj:
            annotate(v)
