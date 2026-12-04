-- 003_job_registry: written by `python -m pln_agent migrate --make job_registry`; review before committing.
-- Never edit this file once it has been applied anywhere: add a new one.

CREATE TABLE IF NOT EXISTS job_runs (
  id BIGSERIAL PRIMARY KEY,
  job TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  duration_ms INTEGER,
  status TEXT,
  error TEXT,
  detail JSONB,
  actor TEXT
);

CREATE TABLE IF NOT EXISTS job_state (
  job TEXT PRIMARY KEY,
  last_started_at TEXT,
  last_finished_at TEXT,
  last_status TEXT,
  last_error TEXT,
  last_duration_ms INTEGER,
  consecutive_failures INTEGER DEFAULT 0,
  runs_day TEXT,
  runs_today INTEGER,
  last_ok_at TEXT,
  lock_owner TEXT,
  lock_until TEXT,
  created_at TEXT
);

CREATE INDEX IF NOT EXISTS ix_job_runs_job ON job_runs(job, started_at);

CREATE INDEX IF NOT EXISTS ix_job_runs_started ON job_runs(started_at);
