// RPR neighborhood reader. Run with the browser pane's javascript tool, in the signed-in RPR tab, on any page of
// https://www.narrpr.com/neighborhoods/details/<page>/700<ZIP>. It walks the four tabs inside the app (Summary,
// Housing, People, Economy) without reloading, reads what the page shows the signed-in user, and returns one JSON
// string. It never submits or changes anything. If RPR is signed out it returns {"signed_out": true}.
// Paste the whole file prefixed with "await " (top-level await).
(async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  if (/auth\.narrpr\.com|sign-in/i.test(location.href) || /Sign-In Form/.test(document.body.innerText)) return JSON.stringify({ signed_out: true });
  const MONTH = /^(January|February|March|April|May|June|July|August|September|October|November|December) \d{4}$/;
  const NUM = /^[$]?-?[\d,.]+[KMB%]?$/;
  function read() {
    const t = (document.querySelector("main") || document.body).innerText;
    const out = { table: {}, cols: null, cards: [] };
    const hm = t.match(/Facts and Stats\n\n\t\n([^\n]+)\n\t\n([^\n]+)\n\t\n([^\n]+)\n\t\n([^\n]+)/);
    if (hm) out.cols = hm.slice(1, 5);
    for (const m of t.matchAll(/\n([^\n\t]+?)\t\n([^\n\t]+)\n\t\n([^\n\t]+)\n\t\n([^\n\t]+)\n\t\n([^\n\t]+)/g)) out.table[m[1].trim()] = m.slice(2, 6).map(s => s.trim());
    const blocks = t.split(/\nSource:\n/);
    for (let i = 0; i < blocks.length - 1; i++) {
      const src = (blocks[i + 1].split("\n")[0] || "").trim();
      const lines = blocks[i].split("\n").map(s => s.trim()).filter(Boolean);
      if (i > 0) lines.splice(0, 1);                     // first line is the previous block's source name
      const pi = lines.indexOf("Property Type");
      const mi = lines.findIndex(l => MONTH.test(l));
      const hi = [pi, mi].filter(x => x > 0);
      const title = hi.length ? lines[Math.min(...hi) - 1] === "Share" ? lines[Math.min(...hi) - 2] : lines[Math.min(...hi) - 1] : lines[0];
      const stats = {};
      for (let j = 0; j < lines.length - 1; j++) {
        const a = lines[j], b = lines[j + 1];
        if (/[A-Za-z]/.test(a) && !NUM.test(a) && a.length < 40 && NUM.test(b) && b !== "$0" && b !== "0" && !MONTH.test(a)) {
          let ch = null;
          if (/^-?[\d.]+%$/.test(lines[j + 2] || "") && /Month|Year/.test(lines[j + 3] || "")) ch = lines[j + 2] + " " + lines[j + 3];
          else if (/Change$/.test(lines[j + 2] || "") && NUM.test(lines[j + 3] || "")) ch = null;
          if (!(a in stats)) stats[a] = ch ? [b, ch] : [b];
        }
      }
      const empty = /There is not enough market activity/.test(blocks[i]);
      if (Object.keys(stats).length && !empty) out.cards.push({ title, month: mi >= 0 ? lines[mi] : null, ptype: pi >= 0 ? lines[pi + 1] : null, source: src, stats });
    }
    return out;
  }
  async function settle(name) {
    // wait for the tab's heading, its comparison table (not on Summary) and for the text to stop growing
    // charts load as they scroll into view, so step down the page first
    for (let y = 0; y < document.body.scrollHeight; y += 600) { window.scrollTo(0, y); await sleep(250); }
    window.scrollTo(0, 0);
    let last = -1, same = 0;
    for (let i = 0; i < 60 && same < 3; i++) {
      await sleep(500);
      const t = document.body.innerText;
      const ready = new RegExp("Neighborhood " + name).test(t) && /Source:/.test(t) && (name === "Summary" || /Facts and Stats\n\n\t/.test(t));
      same = ready && t.length === last ? same + 1 : 0;
      last = t.length;
    }
  }
  const zip = (location.pathname.match(/\/700(\d{5})/) || [])[1];
  await settle("Summary");
  const area = ((document.body.innerText.match(/\n([^\n]+, [A-Z]{2} \d{5})\n/) || [])[1]) || zip;
  const res = { source: "RPR (Realtors Property Resource)", area, zip, read: new Date().toISOString().slice(0, 10), pages: {} };
  for (const [key, label, name] of [["summary", "Summary", "Summary"], ["housing", "Housing", "Housing"], ["people", "People", "People"], ["economy", "Economy", "Economy"]]) {
    const a = [...document.querySelectorAll("a")].find(x => x.textContent.trim() === label && /neighborhoods\/details/.test(x.href));
    if (a && !location.pathname.includes("/" + key + "/")) { a.click(); }
    await settle(name);
    res.pages[key] = { url: "https://www.narrpr.com/neighborhoods/details/" + key + "/700" + zip, ...read() };
  }
  const keep = /^(Months of Inventory|Sold to List Price %|Median Days in RPR|Median Sold Price|Median Estimated Value|12 Month Change|Last Month Change|Median List Price|# of Properties|Median \$\/Sqft|Median Living Area Sqft|Months Supply of Inv\.)$/;
  for (const p of Object.values(res.pages)) p.cards = p.cards.map(c => ({ ...c, stats: Object.fromEntries(Object.entries(c.stats).filter(([k]) => keep.test(k))) })).filter(c => Object.keys(c.stats).length);
  return JSON.stringify(res);
})()
