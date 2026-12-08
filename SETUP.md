# Set up Site Atlas in your Claude

Site Atlas runs inside a Claude project. No server, no domain.

1. **Make a project** in Claude Code on the web (claude.ai/code), and open it.
2. **Add the files.** Put this whole `site-atlas` folder in the project's files, so it sits at `/mnt/project-files/site-atlas/`.
3. **Paste the instructions** from `PROJECT-INSTRUCTIONS.md` into the project's instructions.
4. **Allow the data sources.** In the project's environment settings, set network access to allow these hosts (or allow all):
   api.bls.gov, data.bls.gov, www.bls.gov, api.census.gov, www2.census.gov, www.census.gov, tigerweb.geo.census.gov, geocoding.geo.census.gov,
   basemap.nationalmap.gov, carto.nationalmap.gov, epqs.nationalmap.gov, hydro.nationalmap.gov, hazards.fema.gov, msc.fema.gov,
   fwspublicservices.wim.usgs.gov, sdmdataaccess.sc.egov.usda.gov, geodata.epa.gov, www.epa.gov, geocode.arcgis.com, server.arcgisonline.com,
   services.arcgis.com, services1.arcgis.com, services2.arcgis.com, services6.arcgis.com, services.nconemap.gov, files.zillowstatic.com,
   en.wikipedia.org, overpass-api.de, overpass.kumi.systems, overpass.private.coffee, maps.mail.ru, router.project-osrm.org,
   api.stlouisfed.org, www.huduser.gov, lihtc.huduser.gov, www.hud.gov, services3.arcgis.com, services5.arcgis.com, services8.arcgis.com,
   www.arcgis.com, livingatlas.arcgis.com, imagery.geoplatform.gov, s3.amazonaws.com, maps.deq.nc.gov, www.dpi.nc.gov, screportcards.com,
   county GIS: gisweb.hendersoncountync.gov, www.hendersoncountync.gov, gis.buncombenc.gov, gis.buncombecounty.org, gis.ashevillenc.gov,
   maps.haywoodcountync.gov, gis.transylvaniacounty.org, greenvillecountysc.gov, www.gcgis.org, knoxplanning.org, gis.johnsoncitytn.org,
   services.mh-gis.com, and any county GIS Claude adds later. Allowing all domains is simplest.
   Python 3 with Pillow and openpyxl is needed (Claude installs them if missing: `pip install pillow openpyxl`).
5. **Check the setup.** In a new task, type: *Run atlas doctor.* It lists anything missing (a package, a blocked host, a key) and how to fix it.
6. **Start.** Type an address or parcel with its county and state, for example: *Run a site report for parcel 9632586584 in Henderson County, NC.* NC, SC and TN work out of the box; other states work once Claude adds the state's parcel layer.

Optional keys: put `NAME=value` lines in `/mnt/project-files/.private/site-atlas-keys.env` (outside the site-atlas folder, never shared), or in the environment's variables. `atlas doctor` shows which are set.
- `CENSUS_API_KEY` (free at api.census.gov/data/key_signup.html): block-group demographics instead of tract-level. Click the activation link in the email before it works.
- `FRED_API_KEY` (free at fred.stlouisfed.org): the economy section (listing prices, days on market, rates).
- `HUD_API_TOKEN` (free at huduser.gov): Fair Market Rents and income limits.
- `RPR_EMAIL`: only if you have an RPR (narrpr.com) account. With it, every report must include RPR market data; without it, that section is left out.
- Canopy MLS RESO Web API: `CANOPY_RESO_URL` and `CANOPY_TOKEN` (or `CANOPY_CLIENT_ID`, `CANOPY_CLIENT_SECRET`, `CANOPY_TOKEN_URL`).

## Share it

Easiest: send them `SECOND-USER.md`. Their project downloads the latest build at the start of every task, so they never need a zip or a GitHub account. Reports and the hub they publish are private to them until they share a link.

## What is in the folder

- `PLAYBOOK.md`: how Claude runs a report, start to finish.
- `engine/`: the data engine (`python3 -m atlas run | merge | check | mls | match | hub`).
- `registry/`: what the engine knows about each county's GIS. Claude adds counties as it goes.
- `web/report/index.html`: the report page template.
- `hub/`: the owner's private hub page (`hub/README.md`).
- `tests/`: `python3 tests/test_engine.py` (offline, seconds) and `python3 tests/check_real_parcels.py` (live, real parcels checked by hand). Lint with `ruff check engine tests`.
- `data-sources/` (in the project): the ranked catalog of sources and cross-checks.

## Sharing a report with a client

Customize the report on your own copy, then ask Claude for a locked copy for that client ("Make a locked client copy of this report for Acme"). Claude freezes your setup into a new link with no Customize button; later edits to your copy never reach it. Open the client copy, choose Share, and add the person by email. To record what they read (shown in the hub's Audience section), they must be signed in to Claude and able to write to the report: **Can interact** for someone in your Claude organization, **Editor** for someone outside it (Claude treats outside guests at Can interact as view-only). View-only access and public links work too, but those visits are not recorded, and your own opens never count.
