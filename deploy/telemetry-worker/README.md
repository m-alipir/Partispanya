# Partispanya Free-Tier Telemetry Collector (Cloudflare Worker + D1)

Zero-cost anonymous telemetry backend (fits inside Cloudflare Workers & D1 free tier).

## Deploy Steps
1. `npx wrangler d1 create partispanya-telemetry` and paste `database_id` into `wrangler.toml`.
2. `npx wrangler d1 execute partispanya-telemetry --remote --file=schema.sql`
3. `npx wrangler secret put ADMIN_TOKEN` (for reading `GET /v1/stats`).
4. `npx wrangler deploy`
5. Configure clients via `PARTISPANYA_TELEMETRY_ENDPOINT=https://<your-worker>.workers.dev/v1/events` or `hub telemetry set-endpoint <url>`.
