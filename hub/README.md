# The hub

The owner's private page: every report, who opened what, and which clients fit. Never write `hub.json` by hand; use the engine:

```
python3 -m atlas hub add reports/<id> --url <report artifact url>     # add or refresh a report card (also writes thumbs/ and digest/)
python3 -m atlas hub views <id> views.json                            # who opened it (from db_query on "views" + db_profiles)
python3 -m atlas hub matches <id> matches.json [--picks picks.json]   # client fits from `atlas match`
```

Then publish this folder with `publish_files` (index.html, hub.json, overview-light.jpg, overview-dark.jpg, lib/*, thumbs/*, digest/*), as a republish of the same hub artifact once it exists.

## hub.json

```
{
  "updated": "ISO time",
  "map": {"bbox": [xmin, ymin, xmax, ymax], "w": 2400, "h": 1500, "v": 2, "light": "overview-light.jpg", "dark": "overview-dark.jpg"},
  "reports": [{
    "id", "title", "subtitle", "type", "county", "state", "center": {"lon", "lat"},
    "created", "updated", "url",                      // url: the published report artifact
    "headline", "scores": [{"label", "score", "note"}], "strengths": [...], "watch": [...],
    "facts": [{"v": "40.7", "l": "Acres"}, ...],     // the four numbers on the card
    "checks": true,                                   // atlas check passed
    "thumb": "thumbs/<id>.jpg", "digest": "digest/<id>.json",
    "views": [{"name", "first", "last", "count", "sections": {...}}],
    "matches": [{"client", "score", "why", "confirm"}]
  }]
}
```

A new project has no hub.json until the first `hub add` creates it; the hub shows "No sites yet" until the first `hub add`.
