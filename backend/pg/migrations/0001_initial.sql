-- 0001: initial Postgres schema (Phase 1 of docs/plans/2026-12-06-pulse-migration.md).
--
-- What storage must hold is defined by docs/plans/scoring-input-inventory.md.
-- Conventions: every per-user table leads with user_id (bigint, FK to users,
-- ON DELETE CASCADE); instants are timestamptz; local calendar days are date;
-- raw provider payloads and saved results are jsonb; floats are double precision.
-- Idempotent: every statement uses IF NOT EXISTS, so re-running the file is a no-op.
-- CHECK constraints stay inline because Postgres has no ADD CONSTRAINT IF NOT EXISTS.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version    text        PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

-- Ownership ---------------------------------------------------------------

-- Single-user app, but every row is still owned by a user. The Google Health
-- user id is the identity (provider identity is authoritative, never email).
CREATE TABLE IF NOT EXISTS users (
    user_id               bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    google_health_user_id text        NOT NULL UNIQUE CHECK (btrim(google_health_user_id) <> ''),
    email                 text,
    display_name          text,
    time_zone             text        NOT NULL DEFAULT 'UTC',
    created_at            timestamptz NOT NULL DEFAULT now()
);

-- Table design adapted from pulse's oauth_tokens (PolyForm Noncommercial 1.0.0).
-- Tokens are stored encrypted only (as provider_credentials in the SQLite
-- database): key_id identifies the key that produced the ciphertext.
CREATE TABLE IF NOT EXISTS oauth_tokens (
    user_id           bigint      PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
    access_token_enc  bytea       NOT NULL,
    refresh_token_enc bytea,                      -- null until offline access is granted
    key_id            text        NOT NULL,
    access_expires_at timestamptz NOT NULL,
    scopes            text[]      NOT NULL DEFAULT '{}',
    revoked_at        timestamptz,
    updated_at        timestamptz NOT NULL DEFAULT now()
);

-- Effective-dated scoring inputs. A version applies from effective_from until
-- the next one; a new max HR applies from today onward, never to finalized days.
CREATE TABLE IF NOT EXISTS user_profile_versions (
    profile_version_id bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id            bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    effective_from     date        NOT NULL,
    birth_date         date,
    age_years          smallint    CHECK (age_years IS NULL OR age_years BETWEEN 0 AND 120),  -- used if no birth_date
    sex                text        NOT NULL DEFAULT 'unknown' CHECK (sex IN ('female', 'male', 'other', 'unknown')),
    time_zone          text        NOT NULL,
    max_hr             smallint    CHECK (max_hr IS NULL OR max_hr BETWEEN 120 AND 230),     -- strain.PERSONAL_HR_MAX_RANGE
    created_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, effective_from),
    CHECK (birth_date IS NULL OR birth_date <= effective_from)
);

-- Sync bookkeeping (adapted from pulse's sync_state / intraday_dirty) -------

CREATE TABLE IF NOT EXISTS sync_state (
    user_id             bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    data_type           text        NOT NULL,
    synced_through      timestamptz,
    backfill_days_done  integer     CHECK (backfill_days_done IS NULL OR backfill_days_done >= 0),
    backfill_days_total integer     CHECK (backfill_days_total IS NULL OR backfill_days_total >= 0),
    last_error          text,                     -- status and code only, never bodies or tokens
    updated_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, data_type),
    CHECK (backfill_days_done IS NULL OR backfill_days_total IS NULL OR backfill_days_done <= backfill_days_total)
);

CREATE TABLE IF NOT EXISTS intraday_dirty (
    user_id   bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    day       date        NOT NULL,
    marked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, day)
);

-- Daily values ------------------------------------------------------------

-- Fetched with :reconcile and the wearables data-source family.
-- google_rhr_bpm is Google's daily resting HR: display only, never a scoring
-- input (Recovery uses sleep_rhr). sealed_at freezes a day once Recovery used it.
CREATE TABLE IF NOT EXISTS daily_metrics (
    user_id          bigint           NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    day              date             NOT NULL,
    hrv_ms           double precision CHECK (hrv_ms IS NULL OR hrv_ms >= 0),
    hrv_deep_ms      double precision CHECK (hrv_deep_ms IS NULL OR hrv_deep_ms >= 0),
    non_rem_hr       double precision CHECK (non_rem_hr IS NULL OR non_rem_hr > 0),
    resp_bpm         double precision CHECK (resp_bpm IS NULL OR resp_bpm > 0),
    nightly_temp_c   double precision,
    temp_baseline_c  double precision,
    temp_sd_c        double precision CHECK (temp_sd_c IS NULL OR temp_sd_c >= 0),
    spo2_pct         double precision CHECK (spo2_pct IS NULL OR spo2_pct BETWEEN 0 AND 100),
    vo2max_daily     double precision CHECK (vo2max_daily IS NULL OR vo2max_daily > 0),
    vo2max_estimated boolean,
    steps            integer          CHECK (steps IS NULL OR steps >= 0),
    google_rhr_bpm   double precision CHECK (google_rhr_bpm IS NULL OR google_rhr_bpm > 0),
    sealed_at        timestamptz,
    updated_at       timestamptz      NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, day)
);

-- Our sleep-weighted resting HR (sleep_rhr.METHOD). Write-once: insert with
-- ON CONFLICT DO NOTHING; payload is the calculation result as computed.
CREATE TABLE IF NOT EXISTS sleep_rhr (
    user_id      bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    day          date        NOT NULL,
    sleep_id     text        NOT NULL,
    method       text        NOT NULL,
    payload      jsonb       NOT NULL,
    completed_at timestamptz NOT NULL,
    PRIMARY KEY (user_id, day)
);

-- Samples -----------------------------------------------------------------

-- 5-minute heart-rate-variability windows; never compacted.
CREATE TABLE IF NOT EXISTS hrv_samples (
    user_id        bigint           NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    ts             timestamptz      NOT NULL,
    rmssd_ms       double precision NOT NULL CHECK (rmssd_ms >= 0),
    utc_offset_min integer          NOT NULL DEFAULT 0,
    raw            jsonb,
    PRIMARY KEY (user_id, ts)
);

-- Layout adapted from pulse's hr_days: one row per user and UTC day; parallel
-- arrays sorted by offset (second of the UTC day). minute = compacted to one
-- mean per minute, allowed only after that day's Strain is finalized.
CREATE TABLE IF NOT EXISTS hr_days (
    user_id        bigint     NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    bucket         date       NOT NULL,
    offsets        integer[]  NOT NULL,
    values         smallint[] NOT NULL,
    utc_offset_min integer[]  NOT NULL,
    minute         boolean    NOT NULL DEFAULT false,
    PRIMARY KEY (user_id, bucket),
    CHECK (cardinality(offsets) = cardinality(values)
           AND cardinality(offsets) = cardinality(utc_offset_min))
);

-- Sleep -------------------------------------------------------------------

-- id = Google data point name. day = local wake day from the session's own end offset.
CREATE TABLE IF NOT EXISTS sleep_sessions (
    user_id          bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    id               text        NOT NULL,
    day              date        NOT NULL,
    start_at         timestamptz NOT NULL,
    end_at           timestamptz NOT NULL,
    start_offset_min integer     NOT NULL DEFAULT 0,
    end_offset_min   integer     NOT NULL DEFAULT 0,
    is_main          boolean     NOT NULL DEFAULT false,
    is_nap           boolean     NOT NULL DEFAULT false,
    type             text,
    processed        boolean     NOT NULL DEFAULT true,
    stages_status    text,
    asleep_min       integer     CHECK (asleep_min IS NULL OR asleep_min >= 0),
    awake_min        integer     CHECK (awake_min IS NULL OR awake_min >= 0),
    period_min       integer     CHECK (period_min IS NULL OR period_min >= 0),        -- minutesInSleepPeriod
    latency_min      integer     CHECK (latency_min IS NULL OR latency_min >= 0),      -- minutesToFallAsleep
    after_wake_min   integer     CHECK (after_wake_min IS NULL OR after_wake_min >= 0),-- minutesAfterWakeUp
    deep_min         integer     CHECK (deep_min IS NULL OR deep_min >= 0),
    light_min        integer     CHECK (light_min IS NULL OR light_min >= 0),
    rem_min          integer     CHECK (rem_min IS NULL OR rem_min >= 0),
    deep_count       integer     CHECK (deep_count IS NULL OR deep_count >= 0),
    light_count      integer     CHECK (light_count IS NULL OR light_count >= 0),
    rem_count        integer     CHECK (rem_count IS NULL OR rem_count >= 0),
    awake_count      integer     CHECK (awake_count IS NULL OR awake_count >= 0),
    raw              jsonb,
    updated_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, id),
    CHECK (end_at > start_at)
);
CREATE INDEX IF NOT EXISTS sleep_sessions_user_day ON sleep_sessions (user_id, day);

-- Short awakenings overlay other stages and can share a start time, so the
-- stage is part of the key (as in the SQLite schema). Unrecognised Google
-- stage types are stored as 'unknown' so the hypnogram is kept.
CREATE TABLE IF NOT EXISTS sleep_segments (
    user_id    bigint      NOT NULL,
    session_id text        NOT NULL,
    start_at   timestamptz NOT NULL,
    end_at     timestamptz NOT NULL,
    stage      text        NOT NULL CHECK (stage IN ('awake', 'light', 'deep', 'rem', 'asleep', 'restless',
                                                     'unknown', 'short_awakening', 'out_of_bed')),
    PRIMARY KEY (user_id, session_id, start_at, stage),
    FOREIGN KEY (user_id, session_id) REFERENCES sleep_sessions(user_id, id) ON DELETE CASCADE,
    CHECK (end_at > start_at)
);

-- Activity ----------------------------------------------------------------

-- id = Google data point name. day = local start day. activity_id keeps the
-- legacy hash that effort_ratings are keyed by until the Phase 2 re-key.
CREATE TABLE IF NOT EXISTS exercises (
    user_id           bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    id                text        NOT NULL,
    day               date        NOT NULL,
    start_at          timestamptz NOT NULL,
    end_at            timestamptz NOT NULL,
    start_offset_min  integer     NOT NULL DEFAULT 0,
    end_offset_min    integer     NOT NULL DEFAULT 0,
    active_duration_s integer     CHECK (active_duration_s IS NULL OR active_duration_s >= 0),
    exercise_type     text,
    name              text,
    activity_id       text,
    raw               jsonb,
    updated_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, id),
    CHECK (end_at > start_at)
);
CREATE INDEX IF NOT EXISTS exercises_user_day ON exercises (user_id, day);
CREATE INDEX IF NOT EXISTS exercises_user_activity_id ON exercises (user_id, activity_id) WHERE activity_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS activity_level_intervals (
    user_id        bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    start_at       timestamptz NOT NULL,
    end_at         timestamptz NOT NULL,
    level          text        NOT NULL CHECK (level IN ('sedentary', 'light', 'moderate', 'very_active')),
    utc_offset_min integer     NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, start_at),
    CHECK (end_at > start_at)
);

-- Results and derived values ----------------------------------------------

-- Daily Strain. Finalized rows are the only record of past days (daytime HR
-- is not re-downloadable); result is kept verbatim, params records the inputs
-- (profile, max HR, config) it was computed with.
CREATE TABLE IF NOT EXISTS strain_days (
    user_id      bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    day          date        NOT NULL,
    result       jsonb       NOT NULL,
    params       jsonb       NOT NULL,
    finalized    boolean     NOT NULL DEFAULT false,
    finalized_at timestamptz,                     -- null for finalized rows imported from SQLite (time unknown)
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, day),
    CHECK (finalized OR finalized_at IS NULL)
);

CREATE TABLE IF NOT EXISTS awake_heart_rate (
    user_id    bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    day        date        NOT NULL,
    time_zone  text        NOT NULL,
    payload    jsonb       NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, day, time_zone)
);

-- What the user tells us (mirrors user_inputs.py) --------------------------

-- TODO(Phase 2): activity_id is the legacy hash of local start/end times; re-key
-- to Google's exercise data point name (exercises.id) and remap old ratings.
CREATE TABLE IF NOT EXISTS effort_ratings (
    user_id       bigint           NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    activity_id   text             NOT NULL,
    activity_date date             NOT NULL,
    rpe           smallint         NOT NULL CHECK (rpe BETWEEN 1 AND 10),
    minutes       double precision NOT NULL CHECK (minutes > 0 AND minutes <= 600),
    updated_at    timestamptz      NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, activity_id)
);
CREATE INDEX IF NOT EXISTS effort_ratings_user_date ON effort_ratings (user_id, activity_date);

CREATE TABLE IF NOT EXISTS morning_checkins (
    user_id      bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    checkin_date date        NOT NULL,
    feeling      smallint    NOT NULL CHECK (feeling BETWEEN 1 AND 5),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, checkin_date)
);

-- Personal reference ranges: entered from the Fitbit app ('manual') or our own
-- ('computed'). History is kept; the latest entry per metric and source applies.
CREATE TABLE IF NOT EXISTS baselines (
    baseline_id bigint           GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id     bigint           NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    metric      text             NOT NULL CHECK (btrim(metric) <> ''),
    low         double precision NOT NULL,
    high        double precision NOT NULL,
    source      text             NOT NULL CHECK (source IN ('manual', 'computed')),
    entered_at  timestamptz      NOT NULL DEFAULT now(),
    CHECK (low <= high)
);
CREATE INDEX IF NOT EXISTS baselines_user_metric ON baselines (user_id, metric, entered_at DESC);
