-- Cloudflare D1 schema for Partispanya anonymous opt-in telemetry
CREATE TABLE IF NOT EXISTS telemetry_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event TEXT NOT NULL,
  install_id TEXT NOT NULL,
  version TEXT NOT NULL,
  os TEXT NOT NULL,
  tier TEXT DEFAULT 'unknown',
  total_calls INTEGER DEFAULT 0,
  saved_chars INTEGER DEFAULT 0,
  savings_pct REAL DEFAULT 0.0,
  event_date TEXT NOT NULL,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_events_date ON telemetry_events(event, event_date);
CREATE INDEX IF NOT EXISTS idx_events_install ON telemetry_events(install_id);
