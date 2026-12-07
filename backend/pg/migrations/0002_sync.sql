-- 0002: storage for the Google Health sync (Phase 2 of docs/plans/2026-12-06-pulse-migration.md).
--
-- Adds what pulse's sync writes and 0001 lacks (table designs adapted from pulse's
-- src/server/db/schema.ts, PolyForm Noncommercial 1.0.0): sync_state attempt and
-- success times, pulse's daily_metrics / sleep_sessions / exercises columns, the raw
-- page archive, per-minute steps, shown-only daily values and heart-rhythm records.
-- Conventions as in 0001 (timestamptz instants, date days, jsonb). Idempotent: the
-- file can be executed again without error or change.

-- Sync bookkeeping ---------------------------------------------------------

ALTER TABLE sync_state
    ADD COLUMN IF NOT EXISTS last_attempt_at timestamptz,
    ADD COLUMN IF NOT EXISTS last_success_at timestamptz;

-- Pulse columns on 0001 tables ---------------------------------------------

-- google_rhr_bpm (0001) is pulse's rhr_bpm. hr_zones: [light, moderate, vigorous,
-- peak] minimum bpm, then the peak maximum. The personal-range columns stay null
-- (pulse does not fetch them: the API answers UNSUPPORTED_DATA_TYPE_ACTION).
ALTER TABLE daily_metrics
    ADD COLUMN IF NOT EXISTS rhr_method         text,
    ADD COLUMN IF NOT EXISTS vo2max_run         double precision,
    ADD COLUMN IF NOT EXISTS calories           double precision,
    ADD COLUMN IF NOT EXISTS weight_kg          double precision,
    ADD COLUMN IF NOT EXISTS body_fat_pct       double precision,
    ADD COLUMN IF NOT EXISTS hr_zones           jsonb,
    ADD COLUMN IF NOT EXISTS light_moderate_min double precision,
    ADD COLUMN IF NOT EXISTS vigorous_peak_min  double precision,
    ADD COLUMN IF NOT EXISTS rhr_range_low      double precision,
    ADD COLUMN IF NOT EXISTS rhr_range_high     double precision,
    ADD COLUMN IF NOT EXISTS hrv_range_low      double precision,
    ADD COLUMN IF NOT EXISTS hrv_range_high     double precision,
    ADD COLUMN IF NOT EXISTS source             text;

ALTER TABLE sleep_sessions
    ADD COLUMN IF NOT EXISTS source text;

ALTER TABLE exercises
    ADD COLUMN IF NOT EXISTS calories   double precision,
    ADD COLUMN IF NOT EXISTS distance_m double precision,
    ADD COLUMN IF NOT EXISTS source     text;

-- New tables ---------------------------------------------------------------

-- Gzipped raw Google pages, deduplicated by body hash, pruned after 7 days by the
-- sync. Heart rate and steps pages are not archived.
CREATE TABLE IF NOT EXISTS raw_payloads (
    id          bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id     bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    type        text        NOT NULL,
    range_start timestamptz NOT NULL,
    range_end   timestamptz NOT NULL,
    body_hash   text        NOT NULL,
    gz_body     bytea       NOT NULL,
    fetched_at  timestamptz NOT NULL,
    CONSTRAINT raw_payloads_dedupe UNIQUE (user_id, type, range_start, range_end, body_hash)
);
CREATE INDEX IF NOT EXISTS raw_payloads_fetched_at ON raw_payloads (fetched_at);

-- Steps per minute, same layout as hr_days (one row per user and UTC day; offset =
-- the minute start's second of the UTC day). Maximum across sources.
CREATE TABLE IF NOT EXISTS steps_days (
    user_id bigint    NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    bucket  date      NOT NULL,
    offsets integer[] NOT NULL,
    values  integer[] NOT NULL,
    PRIMARY KEY (user_id, bucket),
    CHECK (cardinality(offsets) = cardinality(values))
);

-- Google's daily roll-ups beyond the scored metrics: shown, never scored.
-- day is a date, or 'latest' for height_cm.
CREATE TABLE IF NOT EXISTS daily_values (
    user_id bigint           NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    day     text             NOT NULL,
    key     text             NOT NULL,
    value   double precision NOT NULL,
    PRIMARY KEY (user_id, day, key)
);
CREATE INDEX IF NOT EXISTS daily_values_key ON daily_values (user_id, key, day);

-- ECG readings and irregular rhythm notifications; never the ECG waveform.
CREATE TABLE IF NOT EXISTS health_records (
    user_id bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    id      text        NOT NULL,
    kind    text        NOT NULL CHECK (kind IN ('ecg', 'irn')),
    ts      timestamptz NOT NULL,
    day     date        NOT NULL,
    data    jsonb       NOT NULL,
    PRIMARY KEY (user_id, id)
);
CREATE INDEX IF NOT EXISTS health_records_ts ON health_records (user_id, ts);
