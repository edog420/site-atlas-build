"""Keep every install of Site Atlas a one-to-one copy: code, templates, counties, reports, hub and website links.

  python3 -m atlas sync                 pull what other installs changed, push what this one changed
  python3 -m atlas sync --name client   name this install once (shown in commit messages and hub links)
  python3 -m atlas sync --status        what would change, without pushing

The shared copy is the `main` branch of SYNC_REPO (default github.com/edog420/site-atlas, which must be private:
reports, the hub and client links travel through it). Each install keeps its last synced commit in `.sync.json`
(never synced), so a file deleted on one side is deleted on the other. When both sides edit the same lines, this
install's version wins; hub.json is merged card by card (newest `updated` wins, reads and client links are unioned).

Access: GITHUB_SYNC_TOKEN in the private keys file (a fine-grained token with Contents read and write on the repo),
or the session's own GitHub access when the project has the repo attached.

Artifacts belong to one Claude account, so each install keeps its own link per report in `urls[<install>]`;
`url` in the local hub.json is always this install's link. `sync` prints the reports this install has not published
yet, and whether the hub page or report template changed, so Claude republishes what is needed.
"""
from __future__ import annotations

import fnmatch
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.request

from .core import key, now_iso

ROOT = os.environ.get("SYNC_ROOT") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATE = os.path.join(ROOT, ".sync.json")
REPO = os.environ.get("SYNC_REPO") or "edog420/site-atlas"
SKIP = {".git", ".cache", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules", ".sync.json", "sync.json", ".DS_Store", "proposed"}
SKIP_GLOBS = ("*.pyc", "*.tmp", "*~")
DATA = ("reports/", "site/", "hub/hub.json", "hub/thumbs/", "hub/digest/")  # private: only through a private repo
MAX_FILE = 95 * 1024 * 1024  # GitHub's hard limit is 100 MB
# Handoff zips were stamped with a branch commit that was then squash-merged; same tree, this main commit.
BUILD_ALIAS = {"42c6204": "cab540c", "fe6b68b": "b6211a1"}


def state() -> dict:
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def _save_state(s: dict) -> None:
    with open(STATE + ".tmp", "w") as f:
        json.dump(s, f, indent=1)
    os.replace(STATE + ".tmp", STATE)


def install() -> str:
    s = state()
    if not s.get("install"):
        s["install"] = "install-" + secrets.token_hex(3)
        _save_state(s)
    return s["install"]


def _git(args: list[str], cwd: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=cwd, text=True, capture_output=True)
    if check and r.returncode:
        raise SystemExit(f"git {' '.join(a for a in args if 'x-access-token' not in a)} failed:\n{r.stdout}{r.stderr}".replace(key("GITHUB_SYNC_TOKEN") or "\0", "***"))
    return r.stdout


def _remote() -> str:
    if os.environ.get("SYNC_REMOTE"):  # tests: a local bare repo
        return os.environ["SYNC_REMOTE"]
    tok = key("GITHUB_SYNC_TOKEN")
    return f"https://x-access-token:{tok}@github.com/{REPO}.git" if tok else f"https://github.com/{REPO}.git"


def repo_private() -> bool | None:
    """True or False from GitHub; None when it cannot tell (then data is not pushed)."""
    if os.environ.get("SYNC_PRIVATE") in ("0", "1"):
        return os.environ["SYNC_PRIVATE"] == "1"
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}", headers={"accept": "application/vnd.github+json"})
    if key("GITHUB_SYNC_TOKEN"):
        req.add_header("authorization", "Bearer " + key("GITHUB_SYNC_TOKEN"))
    try:
        return bool(json.load(urllib.request.urlopen(req, timeout=30)).get("private"))
    except Exception:
        try:
            out = subprocess.run(["gh", "api", f"repos/{REPO}", "--jq", ".private"], text=True, capture_output=True, timeout=60).stdout.strip()
            return {"true": True, "false": False}.get(out)
        except Exception:
            return None


def _skip(rel: str) -> bool:
    parts = rel.split("/")
    return any(p in SKIP for p in parts) or any(fnmatch.fnmatch(parts[-1], g) for g in SKIP_GLOBS)


def _is_data(rel: str) -> bool:
    return any(rel == d or rel.startswith(d) for d in DATA)


def _files(top: str, data: bool) -> set[str]:
    out = set()
    for d, dirs, files in os.walk(top):
        rd = os.path.relpath(d, top).replace(os.sep, "/")
        rd = "" if rd == "." else rd + "/"
        dirs[:] = [x for x in dirs if not _skip(rd + x)]
        for f in files:
            rel = rd + f
            p = os.path.join(d, f)
            if _skip(rel) or os.path.islink(p) or os.path.getsize(p) > MAX_FILE:
                continue
            if _is_data(rel) and not data:
                continue
            out.add(rel)
    return out


def _tracked(cwd: str, rev: str = "HEAD") -> set[str]:
    return {x for x in _git(["ls-tree", "-r", "--name-only", rev], cwd).splitlines() if x}


def _copy(src: str, dst: str, rel: str) -> None:
    os.makedirs(os.path.dirname(os.path.join(dst, rel)) or dst, exist_ok=True)
    shutil.copy2(os.path.join(src, rel), os.path.join(dst, rel))


# ---------------------------------------------------------------- hub.json, card by card

def _merge_list(a: list, b: list, k: str) -> list:
    seen, out = set(), []
    for x in (b or []) + (a or []):  # a (local) wins on equal keys: added last, replaces
        kk = x.get(k) if isinstance(x, dict) else json.dumps(x, sort_keys=True)
        if kk in seen:
            out = [y for y in out if not (isinstance(y, dict) and y.get(k) == kk)]
        seen.add(kk)
        out.append(x)
    return out


def merge_hub(local: dict, remote: dict, base: dict | None, me: str) -> dict:
    theirs = {u for r in remote.get("reports", []) for u in (r.get("urls") or {}).values()}
    for r in local.get("reports", []):  # a card made before per-install links: its url is this install's, unless another install owns it
        if r.get("url") and not r.get("urls") and r["url"] not in theirs:
            r["urls"] = {me: r["url"]}
    base_ids = {r["id"] for r in (base or {}).get("reports", [])}
    L = {r["id"]: r for r in local.get("reports", [])}
    R = {r["id"]: r for r in remote.get("reports", [])}
    out = []
    for rid in list(R) + [x for x in L if x not in R]:
        lr, rr = L.get(rid), R.get(rid)
        if lr is None or rr is None:
            one = lr or rr
            if rid in base_ids:  # it was in both before, and one side removed it
                continue
            out.append(one)
            continue
        newer, older = (lr, rr) if (lr.get("updated") or "") >= (rr.get("updated") or "") else (rr, lr)
        card = {**older, **newer}
        card["urls"] = {**(rr.get("urls") or {}), **(lr.get("urls") or {})}
        card["views"] = _merge_list(lr.get("views"), rr.get("views"), "name")
        card["matches"] = _merge_list(lr.get("matches"), rr.get("matches"), "client")
        if lr.get("editions") or rr.get("editions"):
            card["editions"] = _merge_list(lr.get("editions"), rr.get("editions"), "client")
        out.append(card)
    for c in out:
        c["url"] = c.setdefault("urls", {}).get(me)  # this install's own artifact, or none yet
    h = {**remote, **local}
    h["reports"] = out
    h["updated"] = max(local.get("updated") or "", remote.get("updated") or "")
    return h


def _read_json_rev(cwd: str, rev: str, path: str) -> dict | None:
    r = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=cwd, text=True, capture_output=True)
    try:
        return json.loads(r.stdout) if r.returncode == 0 else None
    except ValueError:
        return None


# ---------------------------------------------------------------- sync

def sync(name: str | None = None, dry: bool = False) -> dict:
    s = state()
    if name:
        s["install"] = name
        _save_state(s)
    me = install()
    s = state()
    private = repo_private()
    data = private is True
    work = tempfile.mkdtemp(prefix="atlas-sync-")
    w = os.path.join(work, "r")
    _git(["clone", "-q", "--no-tags", "--single-branch", "-b", "main", _remote(), w], work)
    for k_, v_ in (("user.name", f"Site Atlas ({me})"), ("user.email", "sync@site-atlas.invalid")):
        _git(["config", k_, v_], w)
    base = s.get("base")
    if not base and os.path.exists(os.path.join(ROOT, "BUILD")):  # first sync of a copy made from a build or handoff zip
        b = (open(os.path.join(ROOT, "BUILD")).read().split() or [""])[0]
        base = BUILD_ALIAS.get(b[:7], b) or None
        if base:
            _git(["fetch", "-q", "--unshallow"], w, check=False)
    if base and subprocess.run(["git", "cat-file", "-e", base + "^{commit}"], cwd=w).returncode:
        base = None  # history rewritten upstream: treat as first sync
    remote_head = _git(["rev-parse", "HEAD"], w).strip()

    # 1. This install's tree as a commit on top of the last synced commit.
    _git(["checkout", "-q", "-b", "local", base or remote_head], w)
    before = _tracked(w)
    mine = _files(ROOT, data)
    if base:  # deletions count only after a first sync
        for rel in before - mine:
            if data or not _is_data(rel):
                os.remove(os.path.join(w, rel))
    for rel in mine:
        _copy(ROOT, w, rel)
    _git(["add", "-A"], w)
    changed_local = bool(_git(["status", "--porcelain"], w).strip())
    if changed_local:
        _git(["commit", "-qm", f"Sync from {me}"], w)

    # 2. Merge with what the others pushed; this install wins only where both edited the same lines.
    _git(["checkout", "-q", "main"], w)
    pulled = _git(["diff", "--name-only", base, remote_head], w).split() if base else []
    subprocess.run(["git", "merge", "--no-edit", "-q", "-X", "theirs", "local"], cwd=w, text=True, capture_output=True)
    stuck = _git(["diff", "--name-only", "--diff-filter=U"], w).split("\n")
    for rel in [x for x in stuck if x]:  # modify/delete: keep this install's side
        if subprocess.run(["git", "cat-file", "-e", f"local:{rel}"], cwd=w).returncode == 0:
            _git(["checkout", "local", "--", rel], w)
            _git(["add", "--", rel], w)
        else:
            _git(["rm", "-q", "--", rel], w)
    if any(stuck):
        _git(["commit", "-qm", f"Sync from {me} (merge)"], w)
    if data:
        lh = _read_json_rev(w, "local", "hub/hub.json")
        rh = _read_json_rev(w, remote_head, "hub/hub.json")
        bh = _read_json_rev(w, base, "hub/hub.json") if base else None
        if lh is not None or rh is not None:
            h = merge_hub(lh or {"reports": []}, rh or {"reports": []}, bh, me)
            # the shared copy keeps every install's links; `url` there is the last writer's
            shared = json.loads(json.dumps(h))
            for c in shared["reports"]:
                c["url"] = c["urls"].get(me) or next(iter(c["urls"].values()), None)
            with open(os.path.join(w, "hub/hub.json"), "w") as f:
                json.dump(shared, f, indent=1)
            _git(["add", "hub/hub.json"], w)
            if _git(["status", "--porcelain"], w).strip():
                _git(["commit", "-qm", f"Sync hub from {me}"], w)
    merged = _git(["rev-parse", "HEAD"], w).strip()

    # 3. Push, unless nothing to push or only looking.
    pushed = False
    if not dry and merged != remote_head:
        r = subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=w, text=True, capture_output=True)
        if r.returncode and shutil.which("gh"):
            # Claude sessions whose GitHub access (the project's connected GitHub) may not push to main directly:
            # push a branch through the session's own access and merge it through the API.
            br = f"sync/{me}"
            r = subprocess.run(["git", "push", "-q", "-f", "origin", f"HEAD:refs/heads/{br}"], cwd=w, text=True, capture_output=True)
            if r.returncode:
                _git(["remote", "set-url", "origin", f"https://github.com/{REPO}.git"], w)
                r = subprocess.run(["git", "push", "-q", "-f", "origin", f"HEAD:refs/heads/{br}"], cwd=w, text=True, capture_output=True)
            if not r.returncode:
                m = subprocess.run(["gh", "api", "-X", "POST", f"repos/{REPO}/merges", "-f", "base=main", "-f", f"head={br}",
                                    "-f", f"commit_message=Sync from {me}"], text=True, capture_output=True)
                if m.returncode:
                    r = m
                else:
                    merged = (json.loads(m.stdout or "{}").get("sha") or merged)
                    subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=w, capture_output=True)
                    _git(["reset", "-q", "--hard", "FETCH_HEAD"], w, check=False)
                    merged = _git(["rev-parse", "HEAD"], w).strip()
        if r.returncode:
            shutil.rmtree(work, ignore_errors=True)
            raise SystemExit("sync: could not push (another install may have pushed at the same moment: run `atlas sync` again).\n"
                             + (r.stderr or r.stdout).replace(key("GITHUB_SYNC_TOKEN") or "\0", "***"))
        pushed = True

    # 4. Bring the merged copy into this install.
    after = _tracked(w)
    incoming = []
    if not dry:
        for rel in sorted(after):
            if _skip(rel) or (_is_data(rel) and not data):
                continue
            src, dst = os.path.join(w, rel), os.path.join(ROOT, rel)
            if not os.path.exists(dst) or open(src, "rb").read() != open(dst, "rb").read():
                _copy(w, ROOT, rel)
                incoming.append(rel)
        if base:
            for rel in _tracked(w, base) - after:
                p = os.path.join(ROOT, rel)
                if os.path.isfile(p) and (data or not _is_data(rel)):
                    os.remove(p)
                    incoming.append(rel + " (deleted)")
        if data:
            local_hub = os.path.join(ROOT, "hub/hub.json")
            if os.path.exists(local_hub):
                h = json.load(open(local_hub))
                for c in h.get("reports", []):
                    c["url"] = (c.get("urls") or {}).get(me)
                with open(local_hub, "w") as f:
                    json.dump(h, f, indent=1)
        s.update({"base": merged, "last": now_iso(), "repo": REPO})
        _save_state(s)

    hubj = os.path.join(ROOT, "hub/hub.json")
    need = [c["id"] for c in (json.load(open(hubj)).get("reports", []) if os.path.exists(hubj) else []) if not c.get("url")]
    touched = pulled + incoming
    out = {
        "install": me, "repo": REPO, "private": private, "data_synced": data, "pushed": pushed,
        "pulled": sorted(set(x for x in touched if not x.endswith("(deleted)")))[:200],
        "deleted": sorted(x[:-10] for x in touched if x.endswith("(deleted)")),
        "publish_reports": need,
        "republish_hub": data and any(x.startswith("hub/") for x in touched) or bool(need),
        "template_changed": any(x.startswith(("web/report/", "web/shared/")) for x in touched),
        "engine_changed": any(x.startswith("engine/") for x in touched),
        "site_changed": any(x.startswith(("site/", "web/site/")) for x in touched),
    }
    shutil.rmtree(work, ignore_errors=True)
    return out


def _stamp(r: dict) -> None:
    """hub/sync.json (this install only): the hub shows "Synced 3 min ago" and asks Claude to sync when it is stale."""
    try:
        with open(os.path.join(ROOT, "hub", "sync.json"), "w") as f:
            json.dump({"last": state().get("last"), "install": r.get("install"), "pending": r.get("publish_reports", []),
                       "private": r.get("private")}, f)
    except OSError:
        pass


def sync_retry(name: str | None = None, dry: bool = False, tries: int = 4) -> dict:
    """sync(), retried: another install pushing at the same moment, or a network blip, heals on the next pass."""
    import time
    err = None
    for i in range(tries):
        try:
            r = sync(name, dry)
            if not dry:
                _stamp(r)
            return r
        except SystemExit as e:
            err = e
            time.sleep(2 + 3 * i)
    raise err


def cli(a) -> int:
    r = sync_retry(a.name, a.status)
    print(json.dumps(r, indent=1))
    if r["private"] is not True:
        print("\nsync: the repo is not private (or its visibility could not be read), so reports, the hub and client links stayed on "
              "this install. Code, templates and counties synced. Make the repo private to sync everything.", file=sys.stderr)
    if r["publish_reports"]:
        print("sync: publish these reports on this account, then `atlas hub add reports/<id> --url <link>`: " + ", ".join(r["publish_reports"]), file=sys.stderr)
    if r["republish_hub"]:
        print("sync: republish the hub page.", file=sys.stderr)
    if r["template_changed"]:
        print("sync: the report design changed; republish this install's report artifacts so they show it.", file=sys.stderr)
    if r["site_changed"]:
        print("sync: the reports website changed; run `atlas site deploy` if this install deploys it.", file=sys.stderr)
    return 0
