// Shared by the reports website's functions. LINKS is written by `atlas site deploy` (functions/_links.js).
import LINKS from "./_links.js";
export { LINKS };
export const link = t => (typeof t === "string" && /^[a-z0-9]{6,32}$/.test(t) && Object.prototype.hasOwnProperty.call(LINKS, t)) ? LINKS[t] : null;
export const json = (d, s = 200) => new Response(JSON.stringify(d), {status: s, headers: {"content-type": "application/json", "cache-control": "no-store"}});
export const notFound = () => new Response("This link is not active. Ask the person who sent it for a new one.", {status: 404, headers: {"content-type": "text/plain; charset=utf-8"}});
