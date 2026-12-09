// Every reader's visits, for the owner's hub. Needs the site's ADMIN_KEY (a Cloudflare secret).
import { LINKS, json } from "../_lib.js";

export async function onRequestGet({ request, env }) {
  const k = (request.headers.get("authorization") || "").replace(/^Bearer\s+/i, "");
  if (!env.ADMIN_KEY || k !== env.ADMIN_KEY) return json({error: "unauthorized"}, 401);
  const { results } = await env.DB.prepare("SELECT token, data, updated FROM views").all();
  return json({links: LINKS, views: results.map(r => ({token: r.token, updated: r.updated, ...JSON.parse(r.data)}))});
}
