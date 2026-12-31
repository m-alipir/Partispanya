// Partispanya Free-Tier Cloudflare Worker + D1 Telemetry Collector
// Strictly allowlists anonymous fields; never stores IP addresses, paths, or PII.

const ALLOWED_EVENTS = new Set(["install", "daily_summary"]);

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "POST" && url.pathname === "/v1/events") {
      let body;
      try {
        body = await request.json();
      } catch {
        return Response.json({ ok: false, error: "Invalid JSON" }, { status: 400 });
      }

      const event = String(body?.event || "");
      const installId = String(body?.install_id || "").slice(0, 64);
      const version = String(body?.version || "").slice(0, 32);
      const os = String(body?.os || "").slice(0, 32);
      const date = String(body?.date || "").slice(0, 16);

      if (!ALLOWED_EVENTS.has(event) || !installId || !version || !date) {
        return Response.json({ ok: false, error: "Missing required fields" }, { status: 400 });
      }

      const tier = String(body?.tier || "unknown").slice(0, 24);
      const totalCalls = Math.max(0, Number(body?.total_calls || 0) | 0);
      const savedChars = Math.max(0, Number(body?.saved_chars || 0) | 0);
      const savingsPct = Math.max(0, Math.min(100, Number(body?.savings_pct || 0)));

      await env.DB.prepare(
        `INSERT INTO telemetry_events
          (event, install_id, version, os, tier, total_calls, saved_chars, savings_pct, event_date)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`
      )
        .bind(event, installId, version, os, tier, totalCalls, savedChars, savingsPct, date)
        .run();

      return Response.json({ ok: true });
    }

    if (request.method === "GET" && url.pathname === "/v1/stats") {
      const auth = request.headers.get("Authorization") || "";
      if (!env.ADMIN_TOKEN || auth !== `Bearer ${env.ADMIN_TOKEN}`) {
        return Response.json({ ok: false, error: "Unauthorized" }, { status: 401 });
      }

      const installs = await env.DB.prepare(
        `SELECT COUNT(DISTINCT install_id) AS unique_installs FROM telemetry_events WHERE event = 'install'`
      ).first();
      const dau = await env.DB.prepare(
        `SELECT event_date, COUNT(DISTINCT install_id) AS dau, ROUND(AVG(savings_pct), 2) AS avg_savings_pct
         FROM telemetry_events
         WHERE event = 'daily_summary'
         GROUP BY event_date
         ORDER BY event_date DESC
         LIMIT 30`
      ).all();

      return Response.json({
        ok: true,
        unique_installs: installs?.unique_installs || 0,
        daily: dau?.results || [],
      });
    }

    return Response.json({ ok: false, error: "Not found" }, { status: 404 });
  },
};
