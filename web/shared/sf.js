/* SF Symbols on Apple devices. Any <svg data-sf="name"> is redrawn with the real
   SF Symbols glyph from the system's SF Pro font when that font can draw it;
   everywhere else the drawn lookalike stays. No Apple files are shipped. */
const SF = {paintbrush: 0x100391, "square.grid.2x2": 0x1001f7, "list.bullet": 0x1002f2, map: 0x10064a, "mappin.and.ellipse": 0x1003ab, eye: 0x1002ed,
  "person.2": 0x10026b, mappin: 0x1003aa, xmark: 0x100184, "chevron.left": 0x100189, "chevron.right": 0x10018a, "chevron.down": 0x100188,
  "arrow.up.right.square": 0x100114, link: 0x100263, checkmark: 0x100185, "exclamationmark.triangle": 0x1001fe, sparkles: 0x1001bf,
  "arrow.clockwise": 0x100148, "bubble.left.and.bubble.right": 0x1004a4, paperplane: 0x10021f, "square.and.arrow.up": 0x100202,
  "square.and.arrow.down": 0x100204, table: 0x1003e3, plus: 0x10017c, minus: 0x10017d, location: 0x1002d1, magnifyingglass: 0x1002ab,
  "slider.horizontal.3": 0x100306, "doc.on.doc": 0x100241, "checkmark.circle.fill": 0x100063, "exclamationmark.triangle.fill": 0x1001ff,
  "arrow.down.doc": 0x10023d, "doc.text": 0x10023f, "plus.circle": 0x10004c, "location.fill": 0x1002d2, "arrow.down.circle": 0x100078, "checkmark.circle": 0x100062, "arrow.up": 0x100128, house: 0x10039e};
const SF_FONT = '"SF Pro", "SF Pro Text", -apple-system, system-ui';
const SF_OK = (() => { try {
  const c = document.createElement("canvas"); c.width = c.height = 40; const x = c.getContext("2d");
  const ink = cp => { x.clearRect(0, 0, 40, 40); x.font = "28px " + SF_FONT; x.fillText(String.fromCodePoint(cp), 4, 30); return Array.from(x.getImageData(0, 0, 40, 40).data.filter((v, i) => i % 4 === 3 && v > 128)).length + ":" + Math.round(x.measureText(String.fromCodePoint(cp)).width); };
  const none = ink(0x10fffd);
  return [0x10017c, 0x1002ab, 0x10064a].every(cp => ink(cp) !== none);
} catch { return false; } })();
function sfUp(root) {
  if (!SF_OK) return;
  for (const s of (root.querySelectorAll ? root.querySelectorAll("svg[data-sf]:not([data-sfd])") : [])) {
    const cp = SF[s.dataset.sf]; if (!cp) continue;
    const vb = (s.getAttribute("viewBox") || "0 0 24 24").split(/[\s,]+/).map(Number), cx = vb[0] + vb[2] / 2, cy = vb[1] + vb[3] / 2;
    const sw = parseFloat(getComputedStyle(s).strokeWidth) || 1.7, w = sw <= 1.5 ? 300 : sw <= 1.9 ? 400 : sw <= 2.25 ? 500 : 600;
    const sz = +(s.dataset.sfSize || Math.min(vb[2], vb[3]) * 0.78);
    s.setAttribute("data-sfd", "");
    s.innerHTML = `<text x="${cx}" y="${cy}" text-anchor="middle" dominant-baseline="central" font-family='${SF_FONT}' font-size="${sz}" font-weight="${w}" fill="currentColor" stroke="none">${String.fromCodePoint(cp)}</text>`;
  }
}
if (SF_OK) {
  document.documentElement.classList.add("sf");
  const go = () => sfUp(document);
  new MutationObserver(go).observe(document.documentElement, {childList: true, subtree: true});
  document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", go) : go();
}
