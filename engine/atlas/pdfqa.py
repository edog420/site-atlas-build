"""Look at the printed PDF the way a person would: is the street view page there, and does it show the right photos?

After report.pdf is printed, this finds the page with the street view section, draws it to an image, and checks:
  - the page shows photos (a good share of it is photo-like detail, not blank boxes),
  - every street view photo in the report appears on that page (each photo file is matched, by eye, to an image
    pulled out of the PDF), and
  - none of the pictures on the page is blank or the grey "no imagery" tile.
It writes qa/streetview-pdf.png (the page as printed, for Claude to look at) and qa/pdf-qa.json. Not published.
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import tempfile

MARK = "Google Street View photos taken"  # the street view section's lede, printed on its page only


def _pages(pdf: str) -> int:
    out = subprocess.run(["pdfinfo", pdf], capture_output=True, text=True).stdout
    for ln in out.splitlines():
        if ln.startswith("Pages:"):
            return int(ln.split()[1])
    return 0


def _text(pdf: str, i: int) -> str:
    return subprocess.run(["pdftotext", "-f", str(i), "-l", str(i), "-layout", pdf, "-"], capture_output=True, text=True).stdout


def _thumb(a, n=48):
    import numpy as np
    from PIL import Image
    im = Image.fromarray(a.astype("uint8")).convert("L").resize((n, n))
    t = np.asarray(im, dtype=np.float32)
    return (t - t.mean()) / (t.std() or 1)


def check(d: str) -> dict:
    import numpy as np
    from PIL import Image

    from .mod_streetview import _arr, check_photo
    rep = json.load(open(os.path.join(d, "report.json")))
    sv = (rep.get("sections", {}).get("streetview") or {})
    photos = (sv.get("data") or {}).get("photos") or []
    pdf = os.path.join(d, "report.pdf")
    res: dict = {"ok": True, "checks": [], "page": None}
    if not photos:
        res["checks"].append({"what": "Street view in the PDF", "ok": True, "issues": ["this report has no street view photos (nothing to check)"]})
        return res
    if not shutil.which("pdftoppm") or not os.path.exists(pdf):
        return {"ok": False, "checks": [{"what": "PDF tools", "ok": False, "issues": ["pdftoppm or report.pdf missing"]}], "page": None}
    page = next((i for i in range(1, _pages(pdf) + 1) if MARK in _text(pdf, i)), None)
    res["page"] = page
    if not page:
        res["ok"] = False
        res["checks"].append({"what": "Street view page", "ok": False, "issues": ["no page of the PDF has the street view section"]})
        return res
    qa = os.path.join(d, "qa")
    os.makedirs(qa, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["pdftoppm", "-r", "80", "-f", str(page), "-l", str(page), "-png", pdf, os.path.join(tmp, "p")], check=True)
        png = sorted(glob.glob(os.path.join(tmp, "p*.png")))[0]
        shutil.copy(png, os.path.join(qa, "streetview-pdf.png"))
        a = np.asarray(Image.open(png).convert("RGB"), dtype=np.float32)
        # photo-like share of the page: 8x8 blocks with real texture and colour that isn't paper white
        lum = a.mean(axis=2)
        h, w = (lum.shape[0] // 8) * 8, (lum.shape[1] // 8) * 8
        blocks = lum[:h, :w].reshape(h // 8, 8, w // 8, 8)
        busy = (blocks.std(axis=(1, 3)) > 10) & (blocks.mean(axis=(1, 3)) < 235)
        share = float(busy.mean())
        ok = share > 0.08
        res["checks"].append({"what": "Photos visible on the page", "ok": ok, "share": round(share, 3),
                              "issues": [] if ok else [f"only {share:.0%} of the page looks like photos"]})
        # pull the pictures out of the PDF page and match each street view photo to one of them
        subprocess.run(["pdfimages", "-f", str(page), "-l", str(page), "-png", pdf, os.path.join(tmp, "img")], check=True)
        imgs = []
        for f in sorted(glob.glob(os.path.join(tmp, "img*"))):
            try:
                im = np.asarray(Image.open(f).convert("RGB"), dtype=np.float32)
            except Exception:
                continue
            if min(im.shape[:2]) >= 120:
                imgs.append(im)
        thumbs = [_thumb(im) for im in imgs]
        for p in photos:
            src = _thumb(_arr(open(os.path.join(d, p["file"]), "rb").read()))
            best = max((float((src * t).mean()) for t in thumbs), default=0.0)  # correlation, 1 = same picture
            # the printed copy may be cropped to fill its frame, so also try the centre of the source
            if best < 0.8:
                a0 = _arr(open(os.path.join(d, p["file"]), "rb").read())
                s0 = a0.shape[0]
                for crop in (0.8, 0.66):
                    m = int(s0 * (1 - crop) / 2)
                    c = _thumb(a0[m:s0 - m, :]) if crop else src
                    best = max([best] + [float((c * t).mean()) for t in thumbs])
            good = best >= 0.8
            if good:  # the printed copy itself must look like a real photo, not a blank or grey box
                i_best = max(range(len(thumbs)), key=lambda j: float((src * thumbs[j]).mean()))
                if check_photo(imgs[i_best]):
                    good = False
            res["checks"].append({"what": f"Photo in PDF: {p['label']}", "ok": good, "match": round(best, 3),
                                  "issues": [] if good else ["not found on the street view page"]})
    res["ok"] = all(c["ok"] for c in res["checks"])
    with open(os.path.join(qa, "pdf-qa.json"), "w") as fh:
        json.dump(res, fh, indent=1)
    return res


def report(d: str) -> int:
    r = check(d)
    for c in r["checks"]:
        print(f"  {'ok  ' if c['ok'] else 'FAIL'} {c['what']}" + (f": {'; '.join(c['issues'])}" if c["issues"] else ""))
    if r.get("page"):
        print(f"  street view is on page {r['page']}; the page as printed: {os.path.join(d, 'qa', 'streetview-pdf.png')}")
    return 0 if r["ok"] else 4


if __name__ == "__main__":
    import sys
    sys.exit(report(sys.argv[1]))
