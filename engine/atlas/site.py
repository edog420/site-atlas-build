"""The reports website: each client gets their own link at reports.<firm domain>, opens with no sign-in, and every visit counts.

  python3 -m atlas site setup --domain reports.example.com     once: Cloudflare project, visit store, admin key, custom domain
  python3 -m atlas site add <report dir> --client "Mike Ross" [--custom custom.json]   a client copy and its link (republish: same link)
  python3 -m atlas site off <link or client>                    turn a link off (the copy stays on disk; `add` turns it back on)
  python3 -m atlas site deploy                                  publish the site (run after add / off)
  python3 -m atlas site views                                   copy every reader's visits into the hub
  python3 -m atlas site list                                    every link
  python3 -m atlas site live                                    rebuild stale copies, deploy if the live site differs, verify

`atlas sync` runs `site live` on every install that has the website keys, so a report or template change reaches every
client link within the same step, from whichever install or thread made it.

The site is static files on Cloudflare Pages plus three small functions (web/site/functions): /r/<link>/ serves the
client's copy and tells the page who it is for, /api/v/<link> stores that reader's visits in D1, /api/views hands
them all to the hub with the admin key. Report files are reachable only through a link.

Data (never in git): <root>/site/config.json, links.json and public/e/<copy id>/. Keys (in the private keys file):
CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID, SITE_ADMIN_KEY.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import urllib.request

from . import edition as ed
from . import hub
from .core import KEY_FILES, key, now_iso

ROOT = ed.ROOT
CODE = os.path.join(ROOT, "web", "site")
DATA = os.environ.get("ATLAS_SITE", os.path.join(ROOT, "site"))
WRANGLER = ["npx", "-y", "wrangler@4"]
ABC = string.ascii_lowercase + string.digits


def _rand(n: int) -> str:
    return "".join(secrets.choice(ABC) for _ in range(n))


def _load(name: str, default):
    p = os.path.join(DATA, name)
    return json.load(open(p)) if os.path.exists(p) else default


def _save(name: str, d) -> None:
    os.makedirs(DATA, exist_ok=True)
    p = os.path.join(DATA, name)
    with open(p + ".tmp", "w") as f:
        json.dump(d, f, indent=1)
    os.replace(p + ".tmp", p)


def config() -> dict:
    return _load("config.json", {})


def base_url() -> str:
    c = config()
    if c.get("domain"):
        return "https://" + c["domain"]
    if c.get("pages_url"):
        return c["pages_url"].rstrip("/")
    raise SystemExit("The reports site is not set up yet: run `atlas site setup` first.")


def _env() -> dict:
    tok, acct = key("CLOUDFLARE_API_TOKEN"), key("CLOUDFLARE_ACCOUNT_ID") or config().get("account_id")
    if not tok or not acct:
        raise SystemExit("Missing CLOUDFLARE_API_TOKEN or CLOUDFLARE_ACCOUNT_ID in the private keys file.")
    return {**os.environ, "CLOUDFLARE_API_TOKEN": tok, "CLOUDFLARE_ACCOUNT_ID": acct, "WRANGLER_SEND_METRICS": "false", "CI": "1"}


def _wr(args: list[str], cwd: str | None = None, inp: str | None = None, check: bool = True) -> str:
    r = subprocess.run(WRANGLER + args, cwd=cwd, env=_env(), input=inp, text=True, capture_output=True)
    if check and r.returncode:
        raise SystemExit(f"wrangler {' '.join(args)} failed:\n{r.stdout}\n{r.stderr}")
    return r.stdout + r.stderr


def _cf(method: str, path: str, body: dict | None = None) -> dict:
    env = _env()
    req = urllib.request.Request("https://api.cloudflare.com/client/v4/accounts/" + env["CLOUDFLARE_ACCOUNT_ID"] + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"authorization": "Bearer " + env["CLOUDFLARE_API_TOKEN"], "content-type": "application/json"})
    try:
        return json.load(urllib.request.urlopen(req, timeout=60))
    except urllib.error.HTTPError as e:
        return json.loads(e.read() or b"{}")


def _save_key(name: str, value: str) -> None:
    path = next((p for p in KEY_FILES if p and os.path.isfile(p)), None) or KEY_FILES[1]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = open(path).read().splitlines() if os.path.exists(path) else []
    lines = [x for x in lines if not x.startswith(name + "=")] + [f"{name}={value}"]
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.environ[name] = value


def setup(domain: str | None, project: str) -> None:
    c = config()
    c.setdefault("project", project)
    c["account_id"] = _env()["CLOUDFLARE_ACCOUNT_ID"]
    if not _cf("GET", f"/pages/projects/{c['project']}").get("success"):
        # Create through the API: newer wrangler sends `pages project create` to Workers and fails.
        r = _cf("POST", "/pages/projects", {"name": c["project"], "production_branch": "main"})
        if not r.get("success"):
            raise SystemExit(f"Could not create the Pages project: {r.get('errors')}")
    c["pages_url"] = f"https://{c['project']}.pages.dev"
    if not c.get("d1_id"):
        dbs = _cf("GET", "/d1/database?name=atlas-views").get("result") or []
        db = next((d for d in dbs if d.get("name") == "atlas-views"), None) or _cf("POST", "/d1/database", {"name": "atlas-views"}).get("result")
        if not db:
            raise SystemExit("Could not create the visit store (D1). Check the token has D1 edit rights.")
        c["d1_id"] = db.get("uuid") or db.get("id")
    _wr(["d1", "execute", "atlas-views", "--remote", "--file", os.path.join(CODE, "schema.sql"), "-y"], cwd=_build_dir(c, links={}))
    if not key("SITE_ADMIN_KEY"):
        _save_key("SITE_ADMIN_KEY", secrets.token_urlsafe(32))
    _save("config.json", c)
    deploy()  # the project needs a first deployment before it takes secrets and a domain
    _wr(["pages", "secret", "put", "ADMIN_KEY", "--project-name", c["project"]], inp=key("SITE_ADMIN_KEY"))
    if domain:
        r = _cf("POST", f"/pages/projects/{c['project']}/domains", {"name": domain})
        if not r.get("success") and "already" not in json.dumps(r.get("errors")):
            print("Custom domain not added yet:", r.get("errors"), file=sys.stderr)
        c["domain"] = domain
        _save("config.json", c)
        print(f"Add this DNS record where the domain is managed: CNAME  {domain.split('.')[0]}  →  {c['project']}.pages.dev")
    deploy()
    print(json.dumps(c, indent=1))


def add(dirp: str, client: str, custom: str | None) -> str:
    rep = json.load(open(os.path.join(dirp, "report.json")))
    rid = rep["meta"]["id"]
    links = _load("links.json", {})
    t = next((k for k, v in links.items() if v["report"] == rid and v["client"] == client), None)
    l = links.get(t) or {"report": rid, "client": client, "e": _rand(20), "made": now_iso()}
    t = t or _rand(10)
    out = ed.make(dirp, client, custom, pdf=True, name=ed.slug(client))
    if not os.path.exists(os.path.join(out, "report.pdf")) and os.path.exists(os.path.join(dirp, "report.pdf")):
        shutil.copy(os.path.join(dirp, "report.pdf"), os.path.join(out, "report.pdf"))
    dst = os.path.join(DATA, "public", "e", l["e"])
    if os.path.exists(dst):
        shutil.rmtree(dst)
    shutil.copytree(out, dst)
    l.update({"title": rep["meta"].get("title", rid), "updated": now_iso()})
    l.pop("off", None)
    links[t] = l
    _save("links.json", links)
    try:
        url = f"{base_url()}/r/{t}/"
    except SystemExit:
        url = f"/r/{t}/"  # before setup: the path only
    try:
        hub.edition(rid, client, url, web=True)
    except SystemExit as e:
        print(f"hub: {e}", file=sys.stderr)
    print(json.dumps({"link": url, "client": client, "report": rid, "token": t}, indent=1))
    return url


def off(which: str) -> None:
    links = _load("links.json", {})
    hits = [k for k, v in links.items() if k == which or v["client"].lower() == which.lower()]
    if not hits:
        raise SystemExit(f"No link {which}.")
    for k in hits:
        links[k]["off"] = now_iso()
        print(f"off: {links[k]['client']} · {links[k]['title']}")
    _save("links.json", links)


def _build_dir(c: dict, links: dict | None = None) -> str:
    """The deployable site: the code from web/site, the client copies, the link table and the bindings."""
    b = tempfile.mkdtemp(prefix="atlas-site-")
    shutil.copytree(CODE, b, dirs_exist_ok=True)
    links = _load("links.json", {}) if links is None else links
    live = {k: v for k, v in links.items() if not v.get("off")}
    pub = os.path.join(DATA, "public", "e")
    for v in live.values():
        src = os.path.join(pub, v["e"])
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(b, "public", "e", v["e"]))
    with open(os.path.join(b, "functions", "_links.js"), "w") as f:
        f.write("export default " + json.dumps({k: {"e": v["e"], "report": v["report"], "client": v["client"]} for k, v in live.items()}) + ";\n")
    os.makedirs(os.path.join(b, "public"), exist_ok=True)
    with open(os.path.join(b, "public", "atlas-build.txt"), "w") as f:  # what `site live` compares with the live site
        f.write(build_hash(links))
    with open(os.path.join(b, "wrangler.toml"), "w") as f:
        f.write(f'name = "{c["project"]}"\npages_build_output_dir = "public"\ncompatibility_date = "2026-11-01"\n\n'
                f'[[d1_databases]]\nbinding = "DB"\ndatabase_name = "atlas-views"\ndatabase_id = "{c.get("d1_id", "local")}"\n')
    return b


def _tree_hash(paths: list[str]) -> str:
    import hashlib
    h = hashlib.sha256()
    for top in paths:
        if os.path.isfile(top):
            h.update(os.path.relpath(top, ROOT).encode() + b"\0" + open(top, "rb").read())
            continue
        for d, dirs, files in os.walk(top):
            dirs.sort()
            for f in sorted(files):
                if f.endswith((".pyc", ".tmp", ".synctmp")) or f == ".DS_Store":
                    continue
                p = os.path.join(d, f)
                h.update(os.path.relpath(p, top).encode() + b"\0" + open(p, "rb").read())
    return h.hexdigest()[:20]


def build_hash(links: dict | None = None) -> str:
    """One fingerprint of everything the website serves: its code, the live link table and every live client copy."""
    import hashlib
    links = _load("links.json", {}) if links is None else links
    live = {k: v for k, v in sorted(links.items()) if not v.get("off")}
    pub = os.path.join(DATA, "public", "e")
    paths = [CODE] + [os.path.join(pub, v["e"]) for v in live.values() if os.path.isdir(os.path.join(pub, v["e"]))]
    table = hashlib.sha256(json.dumps({k: [v["e"], v["report"], v["client"]] for k, v in live.items()}, sort_keys=True).encode())
    return _tree_hash(paths) + "-" + table.hexdigest()[:8]


def _live_build() -> str | None:
    try:
        req = urllib.request.Request(f"{base_url()}/atlas-build.txt?t={secrets.token_hex(4)}",
                                     headers={"cache-control": "no-cache", "user-agent": "SiteAtlas"})
        return urllib.request.urlopen(req, timeout=30).read().decode().strip()
    except Exception:
        return None


def _sent_layout(l: dict) -> str | None:
    """The layout a client copy was sent with (hidden sections, sources off, notes, branding), as a file for add().
    A rebuild must keep it, or anything the owner turned off would come back."""
    try:
        with open(os.path.join(DATA, "public", "e", l["e"], "report.json")) as f:
            custom = json.load(f)["meta"].get("custom")
    except (OSError, ValueError, KeyError):
        return None
    if not custom:
        return None
    fd, path = tempfile.mkstemp(prefix="atlas-layout-", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(custom, f)
    return path


def live() -> dict:
    """Keep every client link showing the latest: rebuild a copy whose report or report design changed, deploy when the
    live site's fingerprint differs from this build, then check the live site serves it."""
    c = config() if os.path.exists(os.path.join(DATA, "config.json")) else {}
    if not c.get("project"):
        return {"site": "not set up here"}
    if not (key("CLOUDFLARE_API_TOKEN") and key("CLOUDFLARE_ACCOUNT_ID")):
        return {"site": "no website keys on this install yet (they arrive with the next sync from an install that has them)"}
    tpl = _tree_hash([os.path.join(ROOT, "web", "report"), os.path.join(ROOT, "web", "shared")])
    links = _load("links.json", {})
    before = json.dumps(links, sort_keys=True)
    rebuilt = []
    for t in list(links):
        l = links[t]
        rdir = os.path.join(ROOT, "reports", l["report"])
        if l.get("off") or not os.path.isfile(os.path.join(rdir, "report.json")):
            continue
        src = _tree_hash([os.path.join(rdir, "report.json")])
        if l.get("tpl") is None:  # copies made before fingerprints: take them as current
            l.update({"tpl": tpl, "src": src})
        elif l.get("tpl") != tpl or l.get("src") != src:
            _save("links.json", links)
            add(rdir, l["client"], _sent_layout(l))
            links = _load("links.json", {})
            links[t].update({"tpl": tpl, "src": src})
            rebuilt.append(f'{l["client"]}: {l.get("title", l["report"])}')
    if json.dumps(links, sort_keys=True) != before:  # untouched otherwise, so a running sync never sees it change
        _save("links.json", links)
    want, have = build_hash(), _live_build()
    out = {"site": "live", "build": want, "rebuilt": rebuilt, "deployed": False}
    if have != want:
        deploy()
        out["deployed"] = True
        import time
        for i in range(8):
            have = _live_build()
            if have == want:
                break
            time.sleep(5 + 5 * i)
        if have != want:
            out["site"] = f"deployed, but the live site still reports build {have}; run `atlas site live` again"
    return out


def deploy() -> None:
    c = config()
    if not c.get("project"):
        raise SystemExit("Run `atlas site setup` first.")
    b = _build_dir(c)
    out = _wr(["pages", "deploy", "public", "--project-name", c["project"], "--branch", "main", "--commit-dirty=true"], cwd=b)
    shutil.rmtree(b, ignore_errors=True)
    m = re.findall(r"https://[\w.-]+\.pages\.dev\S*", out)
    print(f"deployed: {base_url()}" + (f" (build {m[-1]})" if m else ""))


def views() -> None:
    k = key("SITE_ADMIN_KEY")
    if not k:
        raise SystemExit("Missing SITE_ADMIN_KEY.")
    req = urllib.request.Request(base_url() + "/api/views", headers={"authorization": "Bearer " + k, "user-agent": "SiteAtlas/1.0"})
    d = json.load(urllib.request.urlopen(req, timeout=60))
    links = _load("links.json", {})
    by = {}
    for v in d.get("views") or []:
        l = links.get(v["token"]) or (d.get("links") or {}).get(v["token"])
        if not l:
            continue
        v = {**v, "id": "web:" + v.pop("token"), "name": l["client"]}
        by.setdefault((l["report"], l["client"]), []).append(v)
    for (rid, client), vs in by.items():
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(vs, f)
        try:
            hub.views(rid, f.name, copy=client)
        except SystemExit as e:
            print(f"hub: {e}", file=sys.stderr)
        os.unlink(f.name)
    print(f"site: {sum(len(x) for x in by.values())} readers across {len(by)} links")


def list_links() -> None:
    links = _load("links.json", {})
    try:
        b = base_url()
    except SystemExit:
        b = ""
    print(json.dumps([{"link": f"{b}/r/{k}/", "client": v["client"], "report": v["report"], "off": bool(v.get("off"))} for k, v in links.items()], indent=1))


def cli(a):
    if a.site_cmd == "setup":
        return setup(a.domain, a.project)
    if a.site_cmd == "add":
        return add(a.dir, a.client, a.custom)
    if a.site_cmd == "off":
        return off(a.which)
    if a.site_cmd == "deploy":
        return deploy()
    if a.site_cmd == "views":
        return views()
    if a.site_cmd == "list":
        return list_links()
    if a.site_cmd == "live":
        print(json.dumps(live(), indent=1))
        return 0
