/* SF Symbols on Apple devices. Any <svg data-sf="name"> is redrawn with the real
   SF Symbols glyph from the system's SF Pro font when that font can draw it;
   everywhere else the drawn lookalike stays. No Apple files are shipped. */
const SF = {paintbrush: 0x100391, "square.grid.2x2": 0x1001f7, "list.bullet": 0x1002f2, map: 0x10064a, "mappin.and.ellipse": 0x1003ab, eye: 0x1002ed,
  "person.2": 0x10026b, mappin: 0x1003aa, xmark: 0x100184, "chevron.left": 0x100189, "chevron.right": 0x10018a, "chevron.down": 0x100188,
  "arrow.up.right.square": 0x100114, link: 0x100263, checkmark: 0x100185, "exclamationmark.triangle": 0x1001fe, sparkles: 0x1001bf,
  "arrow.clockwise": 0x100148, "bubble.left.and.bubble.right": 0x1004a4, paperplane: 0x10021f, "square.and.arrow.up": 0x100202,
  "square.and.arrow.down": 0x100204, table: 0x1003e3, plus: 0x10017c, minus: 0x10017d, location: 0x1002d1, magnifyingglass: 0x1002ab,
  "slider.horizontal.3": 0x100306, "doc.on.doc": 0x100241, "checkmark.circle.fill": 0x100063, "exclamationmark.triangle.fill": 0x1001ff,
  "arrow.down.doc": 0x10023d, "doc.text": 0x10023f, "plus.circle": 0x10004c, "location.fill": 0x1002d2, "arrow.down.circle": 0x100078, "checkmark.circle": 0x100062, "arrow.up": 0x100128, house: 0x10039e, "arrow.down": 0x100129, "arrow.up.left.and.arrow.down.right": 0x10014a, "mappin.circle.fill": 0x100708, "xmark.circle.fill": 0x100061, "map.fill": 0x10064b};
const SF_FONT = '"SF Pro", "SF Pro Text", -apple-system, system-ui';
let SF_OK = false, SF_WHY = {};
function sfDetect() {
  // Canvas readback can be blocked inside a sandboxed frame, so ask layout too: a font that has
  // the symbol gives it its own width; a missing glyph has the same width as any other missing one.
  try {
    const box = document.createElement("div"); box.setAttribute("aria-hidden", "true");
    box.style.cssText = "position:absolute;left:-9999px;top:0;visibility:hidden;white-space:nowrap;font-size:40px;line-height:1;font-family:" + SF_FONT;
    const ws = [0x10fffd, 0x10fffc, 0x10017c, 0x1002ab, 0x10064a, 0x100184].map(cp => { const e = document.createElement("span"); e.textContent = String.fromCodePoint(cp); box.appendChild(e); return e; });
    (document.body || document.documentElement).appendChild(box);
    const w = ws.map(e => e.getBoundingClientRect().width); box.remove();
    SF_WHY.dom = w.map(v => Math.round(v * 10) / 10);
    const miss = w[0];
    SF_WHY.domOk = w[0] === w[1] && w.slice(2).filter(v => Math.abs(v - miss) > 0.5).length >= 2 && new Set(w.slice(2).map(v => Math.round(v))).size >= 2;
  } catch (e) { SF_WHY.domErr = String(e); }
  try {
    const c = document.createElement("canvas"); c.width = c.height = 40; const x = c.getContext("2d", { willReadFrequently: true });
    const ink = cp => { x.clearRect(0, 0, 40, 40); x.font = "28px " + SF_FONT; x.fillText(String.fromCodePoint(cp), 4, 30); return Array.from(x.getImageData(0, 0, 40, 40).data.filter((v, i) => i % 4 === 3 && v > 128)).length + ":" + Math.round(x.measureText(String.fromCodePoint(cp)).width); };
    const none = ink(0x10fffd);
    SF_WHY.canvasOk = [0x10017c, 0x1002ab, 0x10064a].every(cp => ink(cp) !== none);
  } catch (e) { SF_WHY.canvasErr = String(e); }
  SF_WHY.ua = navigator.userAgent.slice(0, 160);
  return !!(SF_WHY.domOk || SF_WHY.canvasOk);
}
let SF_CTX = null;
function sfUp(root) {
  if (!SF_OK) return;
  SF_CTX ||= document.createElement("canvas").getContext("2d");
  for (const s of (root.querySelectorAll ? root.querySelectorAll("svg[data-sf]:not([data-sfd])") : [])) {
    const cp = SF[s.dataset.sf]; if (!cp) continue;
    const vb = (s.getAttribute("viewBox") || "0 0 24 24").split(/[\s,]+/).map(Number), cx = vb[0] + vb[2] / 2, cy = vb[1] + vb[3] / 2;
    const sw = parseFloat(getComputedStyle(s).strokeWidth) || 1.6, w = +s.dataset.sfWeight || (sw <= 1.45 ? 300 : sw <= 1.95 ? 400 : sw <= 2.3 ? 500 : 600);
    const ch = String.fromCodePoint(cp);
    // Size like Apple does: the symbol's point size tracks the icon box, then the ink is centered
    // exactly (from the glyph's measured ink, not the font's line box) and wide symbols may run a
    // little past the box instead of shrinking, the way SF Symbols sit beside text.
    let sz = +(s.dataset.sfSize || Math.min(vb[2], vb[3]) * 0.74);
    const ink = n => { SF_CTX.font = `${w} ${n}px ${SF_FONT}`; const m = SF_CTX.measureText(ch); return {l: m.actualBoundingBoxLeft, r: m.actualBoundingBoxRight, a: m.actualBoundingBoxAscent, d: m.actualBoundingBoxDescent}; };
    let m = ink(sz);
    const iw = m.l + m.r, ih = m.a + m.d, k = Math.min(1, (vb[2] * 1.3) / iw, (vb[3] * 1.0) / ih);
    if (k < 1) { sz *= k; m = ink(sz); }
    const x = cx - (m.r - m.l) / 2, y = cy + (m.a - m.d) / 2;
    s.setAttribute("data-sfd", "");
    s.style.overflow = "visible";
    s.innerHTML = `<text x="${x.toFixed(2)}" y="${y.toFixed(2)}" font-family='${SF_FONT}' font-size="${sz.toFixed(2)}" font-weight="${w}" fill="currentColor" stroke="none">${ch}</text>`;
  }
}
function sfStart() {
  SF_OK = sfDetect();
  if (!SF_OK) return;
  document.documentElement.classList.add("sf");
  sfUp(document);
  new MutationObserver(() => sfUp(document)).observe(document.documentElement, {childList: true, subtree: true});
}
document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", sfStart) : sfStart();
// Fonts can finish loading after the first check: look once more.
setTimeout(() => { if (!SF_OK) sfStart(); }, 1200);
