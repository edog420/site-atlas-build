// Render a report folder to a vector PDF (selectable, searchable text) from its print styles.
//   node scripts/render_pdf.js <report dir> [out.pdf]
// Serves the folder on a private local port, opens it in headless Chromium, waits for every map and chart,
// then prints with page.pdf(). Writes <report dir>/report.pdf by default.
const http = require("node:http"), fs = require("node:fs"), path = require("node:path");
const { chromium } = require("playwright");

const dir = path.resolve(process.argv[2] || "."), out = path.resolve(process.argv[3] || path.join(dir, "report.pdf"));
const TYPES = { ".html": "text/html", ".json": "application/json", ".js": "text/javascript", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".svg": "image/svg+xml", ".css": "text/css" };

const server = http.createServer((req, res) => {
  const rel = decodeURIComponent(new URL(req.url, "http://x").pathname).replace(/^\/+/, "") || "index.html";
  const f = path.resolve(dir, rel);
  if (!f.startsWith(dir + path.sep) && f !== dir) { res.writeHead(403); return res.end(); }
  fs.readFile(f, (e, b) => { if (e) { res.writeHead(404); return res.end(); } res.writeHead(200, { "Content-Type": TYPES[path.extname(f).toLowerCase()] || "application/octet-stream" }); res.end(b); });
});

(async () => {
  await new Promise(r => server.listen(0, "127.0.0.1", r));
  const port = server.address().port;
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ viewport: { width: 1100, height: 1400 } });
    page.on("pageerror", e => console.error("page error:", String(e).slice(0, 300)));
    await page.goto(`http://127.0.0.1:${port}/index.html`, { waitUntil: "networkidle", timeout: 120000 });
    await page.waitForSelector("#app footer", { timeout: 60000 });
    // Show everything: reveal animations, closed details, lazy images.
    await page.evaluate(async () => {
      document.querySelectorAll(".reveal").forEach(e => e.classList.add("in"));
      document.querySelectorAll("img[loading=lazy]").forEach(i => { i.loading = "eager"; });
      for (let y = 0; y < document.body.scrollHeight; y += 900) { scrollTo(0, y); await new Promise(r => setTimeout(r, 40)); }
      scrollTo(0, 0);
      await Promise.all([...document.images].map(i => i.complete ? 0 : new Promise(r => { i.onload = i.onerror = r; })));
      await document.fonts?.ready;
    });
    await page.waitForTimeout(800);
    // Street view photos must all be there before printing: a missing photo is a failed print, not a blank box.
    const sv = await page.evaluate(() => { const im = [...document.querySelectorAll(".svph img")];
      return {photos: im.length, loaded: im.filter(i => i.complete && i.naturalWidth > 100).length}; });
    if (sv.loaded < sv.photos) throw new Error(`street view: only ${sv.loaded} of ${sv.photos} photos loaded`);
    const title = await page.evaluate(() => document.title.replace(/\s*\|.*$/, ""));
    await page.emulateMedia({ media: "print", colorScheme: "light" });
    // Charts are drawn to their box's width: lay the page out at the printable width (Letter less .45in margins)
    // and let every chart redraw there before printing, or they overflow their panels.
    await page.setViewportSize({ width: 730, height: 1400 });
    await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
    await page.waitForTimeout(600);
    await page.pdf({
      path: out, format: "Letter", printBackground: true, preferCSSPageSize: true,
      displayHeaderFooter: true,
      headerTemplate: "<span></span>",
      footerTemplate: `<div style="font:8px -apple-system,Helvetica,Arial,sans-serif;color:#86868b;width:100%;padding:0 .45in;display:flex;justify-content:space-between"><span>${title.replace(/[<&>]/g, "")}</span><span><span class="pageNumber"></span> of <span class="totalPages"></span></span></div>`,
    });
    const kb = Math.round(fs.statSync(out).size / 1024);
    console.log(JSON.stringify({ pdf: out, kb, streetview_photos: sv.photos }));
  } finally {
    await browser.close();
    server.close();
  }
})().catch(e => { console.error(e); process.exit(1); });
