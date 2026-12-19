-- SupplyWatch: columns for "why, when, and from what" (APP-TASKS.md Task 3)
-- and the alert outbox (Task 4).
--
-- BEFORE RUNNING: take a backup of the database. This script changes
-- existing tables.
--
-- Idempotent: safe to run more than once. Every ADD COLUMN uses IF NOT
-- EXISTS, and the backfill only touches rows that have no rule_version.
--
-- Order: run this BEFORE deploying the code that writes these columns.
-- The new snapshot job and dashboard read and write them and fail without
-- them. (create_all does not alter existing tables, and the repo has no
-- Alembic migrations, so this script is the migration.)
--
-- Usage (against a database you have backed up):
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f scripts/sql/trust_columns.sql
-- psql needs a postgresql:// URL, not postgresql+asyncpg://.

BEGIN;

-- Task 3: rule version, source status and evidence on each daily snapshot.
ALTER TABLE daily_snapshots ADD COLUMN IF NOT EXISTS rule_version text;
ALTER TABLE daily_snapshots ADD COLUMN IF NOT EXISTS sources jsonb;
ALTER TABLE daily_snapshots ADD COLUMN IF NOT EXISTS evidence jsonb;

-- Rows written before this script were scored by the old averaging rule.
-- NOTE: rows inserted by scripts/seed_from_backtest.py were scored from one
-- merged record, which gives the same result under both rules. They are
-- labelled v1-averaged here too, because this script cannot tell them
-- apart from live rows. See the pull request for the decision this needs.
UPDATE daily_snapshots SET rule_version = 'v1-averaged' WHERE rule_version IS NULL;

-- Task 4: alert outbox. Existing alert_history rows were sent directly by
-- the old pipeline, so they get status 'sent' (via the column default at
-- creation); new rows default to 'pending'. Old rows keep alert_date NULL,
-- so earlier same-day repeats do not clash with the unique key (NULLs are
-- distinct in a Postgres unique index).
ALTER TABLE alert_history ADD COLUMN IF NOT EXISTS material_id integer REFERENCES materials(id);
ALTER TABLE alert_history ADD COLUMN IF NOT EXISTS alert_date date;
ALTER TABLE alert_history ADD COLUMN IF NOT EXISTS band varchar(16);
ALTER TABLE alert_history ADD COLUMN IF NOT EXISTS status varchar(16) NOT NULL DEFAULT 'sent';
ALTER TABLE alert_history ALTER COLUMN status SET DEFAULT 'pending';
ALTER TABLE alert_history ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0;
CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_outbox_key
    ON alert_history (subscription_id, material_id, alert_date, band);

COMMIT;
