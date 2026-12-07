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
   gisweb.hendersoncountync.gov, gis.buncombenc.gov, gis.ashevillenc.gov, and any county GIS Claude adds later.
   Python 3 with Pillow and openpyxl is needed (Claude installs them if missing: `pip install pillow openpyxl`).
5. **Start.** In a new task, type: *Run a site report for parcel 9632586584 in Henderson County, NC.*

Optional keys (put them in the environment's variables):
- `CENSUS_API_KEY` (free at api.census.gov/data/key_signup.html): block-group demographics instead of tract-level.
- Canopy MLS RESO Web API: `CANOPY_RESO_URL` and `CANOPY_TOKEN` (or `CANOPY_CLIENT_ID`, `CANOPY_CLIENT_SECRET`, `CANOPY_TOKEN_URL`).

## Share it

Send someone this folder (zip it) and this page. They make their own project the same way and start working right away. Reports and the hub they publish are private to them until they share a link.

## What is in the folder

- `PLAYBOOK.md`: how Claude runs a report, start to finish.
- `engine/`: the data engine (`python3 -m atlas run | merge | check | mls | match | hub`).
- `registry/`: what the engine knows about each county's GIS. Claude adds counties as it goes.
- `web/report/index.html`: the report page template.
- `hub/`: the owner's private hub page.
- `data-sources/` (in the project): the ranked catalog of sources and cross-checks.

## Sharing a report with a client

Open the report, choose Share, and add the person with **Can interact** access. That lets the report record what they read (shown in Insights and in the hub). View-only access works too, but those visits are not recorded.
