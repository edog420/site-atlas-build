// /r/<token>/...: one reader's link. Serves that reader's copy of the report, and tells the page who it is for.
import { link, notFound } from "../../_lib.js";

export async function onRequestGet({ request, params, env }) {
  const t = params.token, l = link(t);
  if (!l || l.off) return notFound();
  const url = new URL(request.url);
  const rest = (params.path || []).join("/");
  if (!url.pathname.endsWith("/") && !rest) return Response.redirect(url.origin + "/r/" + t + "/" + url.search + url.hash, 301);
  if (rest.split("/").some(p => p === ".." || p.startsWith("."))) return notFound();
  // Pages serves a folder's index.html at the folder itself (and redirects /index.html there).
  const asset = new URL("/e/" + l.e + "/" + (rest === "index.html" ? "" : rest), url.origin);
  const res = await env.ASSETS.fetch(new Request(asset, {method: "GET", headers: request.headers}));
  if (rest && rest !== "index.html") return res;
  if (!res.ok) return notFound();
  let html = await res.text();
  const cfg = `<script>window.ATLAS_WEB=${JSON.stringify({t, api: "/api/v/"})}</script>`;
  html = html.replace(/<head[^>]*>/i, m => m + cfg);
  return new Response(html, {headers: {"content-type": "text/html; charset=utf-8", "cache-control": "no-store",
    "x-robots-tag": "noindex, nofollow", "referrer-policy": "no-referrer"}});
}
