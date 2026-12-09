// One reader's visits (the same record a report keeps in its Claude db at views/<user>).
import { link, json } from "../../_lib.js";

export async function onRequestGet({ params, env }) {
  if (!link(params.token)) return json(null, 404);
  const row = await env.DB.prepare("SELECT data FROM views WHERE token = ?").bind(params.token).first();
  return json(row ? JSON.parse(row.data) : null);
}

export async function onRequestPost({ request, params, env }) {
  const l = link(params.token);
  if (!l || l.off) return json({ok: false}, 404);
  const body = await request.text();
  if (body.length > 200000) return json({ok: false}, 413);
  let d; try { d = JSON.parse(body); } catch { return json({ok: false}, 400); }
  if (!d || typeof d !== "object" || Array.isArray(d)) return json({ok: false}, 400);
  d.ip_country = request.cf?.country || "";
  d.city = request.cf?.city || "";
  await env.DB.prepare("INSERT INTO views (token, data, updated) VALUES (?1, ?2, ?3) ON CONFLICT(token) DO UPDATE SET data = ?2, updated = ?3")
    .bind(params.token, JSON.stringify(d), new Date().toISOString()).run();
  return json({ok: true});
}
