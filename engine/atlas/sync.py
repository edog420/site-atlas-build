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
import time
import urllib.request

from .core import key, now_iso

ROOT = os.environ.get("SYNC_ROOT") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATE = os.path.join(ROOT, ".sync.json")
REPO = os.environ.get("SYNC_REPO") or "edog420/site-atlas"
SKIP = {".git", ".cache", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules", ".sync.json", "sync.json", ".DS_Store", "proposed", ".sync.lock", ".shared"}
SKIP_GLOBS = ("*.pyc", "*.tmp", "*~", "*.synctmp")
DATA = ("reports/", "site/", "hub/hub.json", "hub/thumbs/", "hub/digest/", "hub/mapd/")  # private: only through a private repo
# Website keys travel through the private repo only, so any install (or Claude thread) can deploy the reports website.
SHARED_KEYS = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "SITE_ADMIN_KEY")
SHARED_FILE = ".shared/site-keys.env"
MAX_FILE = 95 * 1024 * 1024  # GitHub's hard limit is 100 MB
# Handoff zips were stamped with a branch commit that was then squash-merged; same tree, this main commit.
BUILD_ALIAS = {"42c6204": "cab540c", "fe6b68b": "b6211a1"}


def state() -> dict:
    """{} only when .sync.json does not exist. If it exists but cannot be read (network share hiccup), stop:
    guessing would give this install a new name and no base, and a base-less sync must never overwrite main."""
    if not os.path.exists(STATE):
        return {}
    for i in range(4):
        try:
            with open(STATE) as f:
                return json.load(f)
        except (OSError, ValueError):
            time.sleep(1 + i)
    raise SystemExit("sync: .sync.json exists but could not be read; not syncing (retry).")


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


# ---------------------------------------------------------------- verification: never push or land a damaged file

def _read_stable(path: str) -> bytes:
    """Read until two reads agree (a network share can return short or garbled reads)."""
    last = None
    for i in range(5):
        with open(path, "rb") as f:
            b = f.read()
        if b == last:
            return b
        if last is not None:
            time.sleep(0.5 + i)
        last = b
        with open(path, "rb") as f:
            b2 = f.read()
        if b2 == b:
            return b
        last = b2
    raise OSError(f"unstable reads: {path}")


def _problem(rel: str, data: bytes, old: bytes | None) -> str | None:
    if not data and old:
        return "empty"
    if old and len(old) > 2048 and len(data) < len(old) // 2 and os.environ.get("SYNC_ALLOW_SHRINK") != "1":
        return f"shrank {len(old)} -> {len(data)} bytes"
    if rel.endswith(".py"):
        try:
            compile(data, rel, "exec")
        except (SyntaxError, ValueError) as e:
            return f"does not compile: {e}"
    if rel.endswith(".json"):
        try:
            json.loads(data or b"null")
        except ValueError as e:
            return f"bad JSON: {e}"
    if rel.endswith(".html") and old and b"</html>" in old.lower() and b"</html>" not in data.lower():
        return "HTML cut off"
    return None


def _take(src_root: str, w: str, rel: str, held: list) -> None:
    """Copy one file of this install into the work tree, unless it looks damaged (then the committed copy stays)."""
    dst = os.path.join(w, rel)
    try:
        data = _read_stable(os.path.join(src_root, rel))
    except OSError as e:
        held.append(f"{rel}: unreadable ({e})")
        return
    old = open(dst, "rb").read() if os.path.isfile(dst) else None
    why = _problem(rel, data, old)
    if why:
        held.append(f"{rel}: {why}")
        return
    os.makedirs(os.path.dirname(dst) or w, exist_ok=True)
    with open(dst, "wb") as f:
        f.write(data)


def _stat(p: str):
    try:
        st = os.stat(p)
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _put(w: str, rel: str) -> None:
    """Land a file in this install atomically and check it reads back identical."""
    src, dst = os.path.join(w, rel), os.path.join(ROOT, rel)
    data = open(src, "rb").read()
    os.makedirs(os.path.dirname(dst) or ROOT, exist_ok=True)
    tmp = dst + ".synctmp"
    for i in range(4):
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dst)
        try:
            if _read_stable(dst) == data:
                return
        except OSError:
            pass
        time.sleep(1 + i)
    raise SystemExit(f"sync: could not write {rel} intact; run `atlas sync` again.")


def _check_tree(w: str, since: str) -> list[str]:
    """Check what this sync would change in the shared copy (files already there are not this sync's doing)."""
    bad = []
    for rel in _git(["diff", "--name-only", "--diff-filter=AM", since, "HEAD"], w).splitlines():
        if rel.endswith((".py", ".json")):
            why = _problem(rel, open(os.path.join(w, rel), "rb").read(), None)
            if why:
                bad.append(f"{rel}: {why}")
    return bad


class _Lock:
    """One sync at a time per install (hourly task, hub button and autosync can fire together)."""
    path = os.path.join(ROOT, ".sync.lock")

    def __init__(self, wait: float = 120):
        self.wait, self.ok = wait, False

    def __enter__(self):
        end = time.time() + self.wait
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()} {now_iso()}".encode())
                os.close(fd)
                self.ok = True
                return self
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.path) > 20 * 60:  # stale: its sync died
                        os.remove(self.path)
                        continue
                except OSError:
                    continue
                if time.time() > end:
                    return self
                time.sleep(2)

    def __exit__(self, *a):
        if self.ok:
            try:
                os.remove(self.path)
            except OSError:
                pass


def _local_keys_file() -> str:
    from .core import KEY_FILES
    for p in KEY_FILES:
        if p and os.path.isfile(p):
            return p
    return KEY_FILES[1]


def _share_keys(w: str) -> None:
    """Write this install's website keys, merged with the shared ones (this install's values win), into the work tree."""
    from .core import _key_lines
    shared = _key_lines(os.path.join(w, SHARED_FILE)) if os.path.isfile(os.path.join(w, SHARED_FILE)) else {}
    mine = _key_lines(_local_keys_file())
    merged = {k: (mine.get(k) or shared.get(k)) for k in SHARED_KEYS if mine.get(k) or shared.get(k)}
    if not merged:
        return
    os.makedirs(os.path.join(w, ".shared"), exist_ok=True)
    with open(os.path.join(w, SHARED_FILE), "w") as f:
        f.write("# Website keys shared by every Site Atlas install through the private repo. Never publish.\n"
                + "".join(f"{k}={merged[k]}\n" for k in SHARED_KEYS if k in merged))


def _take_keys(w: str) -> list[str]:
    """Add website keys this install lacks from the shared copy to its private keys file. Returns names added."""
    from .core import _key_lines
    src = os.path.join(w, SHARED_FILE)
    if not os.path.isfile(src):
        return []
    dest = _local_keys_file()
    have = _key_lines(dest) if os.path.isfile(dest) else {}
    new = {k: v for k, v in _key_lines(src).items() if k in SHARED_KEYS and not have.get(k)}
    if new:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        old = open(dest).read() if os.path.isfile(dest) else ""
        with open(dest, "w") as f:
            f.write(old + ("" if not old or old.endswith("\n") else "\n") + "".join(f"{k}={v}\n" for k, v in new.items()))
        for k, v in new.items():
            os.environ.setdefault(k, v)
    return sorted(new)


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
    held: list[str] = []
    snap = {rel: _stat(os.path.join(ROOT, rel)) for rel in mine}  # a file edited while this sync runs is never overwritten
    if base:  # deletions count only after a first sync
        gone = [rel for rel in before - mine if (data or not _is_data(rel)) and not _skip(rel) and not os.path.exists(os.path.join(ROOT, rel))]
        cap = max(25, len(before) // 10)
        if len(gone) > cap and os.environ.get("SYNC_ALLOW_MASS_DELETE") != "1":
            held += [f"{rel}: deletion held ({len(gone)} files missing here; over {cap})" for rel in gone]
            gone = []
        for rel in gone:
            os.remove(os.path.join(w, rel))
    for rel in mine:
        if not base and rel in before:
            continue  # no shared history (a new or unnamed copy): never overwrite the shared copy, only add new files
        _take(ROOT, w, rel, held)
    if data:
        _share_keys(w)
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
            shared.pop("building", None)  # worked out per install from reports/ (hub.building), never shared
            for c in shared["reports"]:
                c["url"] = c["urls"].get(me) or next(iter(c["urls"].values()), None)
            with open(os.path.join(w, "hub/hub.json"), "w") as f:
                json.dump(shared, f, indent=1)
            _git(["add", "hub/hub.json"], w)
            if _git(["status", "--porcelain"], w).strip():
                _git(["commit", "-qm", f"Sync hub from {me}"], w)
    merged = _git(["rev-parse", "HEAD"], w).strip()
    keys_added = _take_keys(w) if data and not dry else []
    bad = _check_tree(w, remote_head)
    if bad:
        shutil.rmtree(work, ignore_errors=True)
        raise SystemExit("sync: the merged copy has damaged files; not pushing:\n  " + "\n  ".join(bad[:20]))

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
    incoming, busy = [], []
    if not dry:
        for rel in sorted(after):
            if _skip(rel) or (_is_data(rel) and not data):
                continue
            src, dst = os.path.join(w, rel), os.path.join(ROOT, rel)
            if _stat(dst) != snap.get(rel):  # edited (or made) here while this sync ran: keep it; the next sync sends it
                busy.append(rel)
                continue
            if not os.path.exists(dst) or open(src, "rb").read() != _read_stable(dst):
                _put(w, rel)
                incoming.append(rel)
        if base:
            for rel in _tracked(w, base) - after:
                p = os.path.join(ROOT, rel)
                if os.path.isfile(p) and (data or not _is_data(rel)) and not any(h.startswith(rel + ":") for h in held) \
                        and _stat(p) == snap.get(rel):
                    os.remove(p)
                    incoming.append(rel + " (deleted)")
        if data:
            local_hub = os.path.join(ROOT, "hub/hub.json")
            if os.path.exists(local_hub):
                h = json.load(open(local_hub))
                for c in h.get("reports", []):
                    c["url"] = (c.get("urls") or {}).get(me)
                h["building"] = _building(h, w)
                with open(local_hub, "w") as f:
                    json.dump(h, f, indent=1)
        s.update({"base": merged, "last": now_iso(), "repo": REPO})
        _save_state(s)

    hubj = os.path.join(ROOT, "hub/hub.json")
    need = [c["id"] for c in (json.load(open(hubj)).get("reports", []) if os.path.exists(hubj) else []) if not c.get("url")]
    touched = pulled + incoming
    out = {
        "install": me, "repo": REPO, "private": private, "data_synced": data, "pushed": pushed, "held": held, "kept_newer": busy[:50], "keys_added": keys_added,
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


def _building(h: dict, w: str) -> list:
    """Reports started on any install but not yet in the hub (see hub.building); the install that started one is
    read from its meta, or from who first synced its report.json."""
    from .hub import building

    def by(rid: str):
        a = _git(["log", "--diff-filter=A", "--format=%an", "--", f"reports/{rid}/report.json"], w, check=False).strip().splitlines()
        m = a[-1] if a else ""
        return m[m.find("(") + 1:m.rfind(")")] if "(" in m else None
    try:
        return building(h, by)
    except Exception:
        return h.get("building") or []


def _stamp(r: dict) -> None:
    """hub/sync.json (this install only): the hub shows "Synced 3 min ago" and asks Claude to sync when it is stale."""
    try:
        with open(os.path.join(ROOT, "hub", "sync.json"), "w") as f:
            json.dump({"last": state().get("last"), "install": r.get("install"), "pending": r.get("publish_reports", []),
                       "private": r.get("private")}, f)
    except OSError:
        pass


def _site_live() -> dict:
    """Every install with the website keys keeps the client links current (rebuild, deploy, verify) as part of sync."""
    if os.environ.get("SYNC_SITE") == "0" or os.environ.get("SYNC_REMOTE"):
        return {"site": "skipped"}
    try:
        from .site import live
        return live()
    except (Exception, SystemExit) as e:
        return {"site": f"error: {str(e).splitlines()[0] if str(e) else type(e).__name__}"}


def sync_retry(name: str | None = None, dry: bool = False, tries: int = 4) -> dict:
    """sync(), retried: another install pushing at the same moment, or a network blip, heals on the next pass."""
    err = None
    if os.path.isdir(os.path.join(ROOT, ".git")) and not os.environ.get("SYNC_REMOTE") and not os.environ.get("SYNC_ROOT"):
        # A git checkout of the repo (a coding session's clone) is not an install: it has no .sync.json and would push
        # as a nameless copy. Installs live in the project files; commit code there or sync from there.
        return {"install": None, "skipped": "this folder is a git checkout, not an install (sync from the project files copy)",
                "private": None, "pushed": False, "held": [], "pulled": [], "deleted": [], "publish_reports": [],
                "republish_hub": False, "template_changed": False, "engine_changed": False, "site_changed": False}
    with _Lock() as lk:
        if not lk.ok:
            return {"install": state().get("install"), "skipped": "another sync is running", "private": None, "pushed": False,
                    "held": [], "pulled": [], "deleted": [], "publish_reports": [], "republish_hub": False,
                    "template_changed": False, "engine_changed": False, "site_changed": False}
        for i in range(tries):
            try:
                r = sync(name, dry)
                if not dry:
                    r["site"] = _site_live()
                    if r["site"].get("rebuilt"):  # rebuilt client copies go to the other installs at once
                        r["pushed"] = sync(name, dry)["pushed"] or r["pushed"]
                    _stamp(r)
                return r
            except (SystemExit, OSError) as e:
                err = e if isinstance(e, SystemExit) else SystemExit(f"sync: file error: {e}")
                time.sleep(2 + 3 * i)
    raise err


def cli(a) -> int:
    r = sync_retry(a.name, a.status)
    print(json.dumps(r, indent=1))
    if r.get("skipped"):
        print("sync: " + r["skipped"] + "; it will bring everything in.", file=sys.stderr)
        return 0
    if r.get("held"):
        print("sync: held back (looked damaged or unreadable here; the shared copy was kept): " + "; ".join(r["held"][:20]), file=sys.stderr)
    if r["private"] is not True:
        print("\nsync: the repo is not private (or its visibility could not be read), so reports, the hub and client links stayed on "
              "this install. Code, templates and counties synced. Make the repo private to sync everything.", file=sys.stderr)
    if r["publish_reports"]:
        print("sync: publish these reports on this account, then `atlas hub add reports/<id> --url <link>`: " + ", ".join(r["publish_reports"]), file=sys.stderr)
    if r["republish_hub"]:
        print("sync: republish the hub page.", file=sys.stderr)
    if r["template_changed"]:
        print("sync: the report design changed; republish this install's report artifacts so they show it.", file=sys.stderr)
    site = r.get("site") or {}
    if site.get("deployed"):
        print("sync: the reports website was redeployed and checked live.", file=sys.stderr)
    if str(site.get("site", "")).startswith(("error", "deployed, but")):
        print("sync: reports website: " + site["site"], file=sys.stderr)
    if r["site_changed"]:
        print("sync: the reports website changed; run `atlas site deploy` if this install deploys it.", file=sys.stderr)
    return 0
