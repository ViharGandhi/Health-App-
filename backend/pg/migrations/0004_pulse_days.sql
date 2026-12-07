-- 0004: finalized per-day results for the Phase 4 pulse features (docs/plans/2026-12-06-pulse-migration.md):
-- Stress Monitor, Sleep Regularity Index and the wear streak.
--
-- One row per user and past local day, written once when the day's inputs are fully in storage and never
-- recomputed (the finalize-once rule of strain_days; see backend/pulse_days.py). Today and days not yet
-- finalizable are computed on read and never stored. Sleep need and sleep debt need no table: they read
-- sleep_sessions directly (a few dozen rows per request).
-- Conventions as in 0001. Idempotent: the file can be executed again without error or change.

-- Per-day scalars, read for every day of a user's history (stress baseline fold, trends, SRI coverage,
-- streak), so kept apart from the per-minute arrays below.
CREATE TABLE IF NOT EXISTS pulse_days (
    user_id       bigint           NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    day           date             NOT NULL,
    hr_count      integer          NOT NULL CHECK (hr_count >= 0),          -- heart-rate samples in the day
    hr_minutes_am integer          NOT NULL CHECK (hr_minutes_am BETWEEN 0 AND 720),  -- minutes with HR before noon
    hr_minutes_pm integer          NOT NULL CHECK (hr_minutes_pm BETWEEN 0 AND 780),  -- from noon (DST days: 660-780)
    day_aggregate double precision,          -- stress stage 1: P10 of waking hours' still-minute mean HR
    sri           double precision CHECK (sri IS NULL OR sri BETWEEN -100 AND 100),  -- raw Sleep Regularity Index
    stress        jsonb            NOT NULL,  -- stress stage 2 summary (pulse StressRow, hourly means, baseline)
    params        jsonb            NOT NULL,  -- version, time zone, heart-rate source (raw or compacted minutes)
    finalized_at  timestamptz      NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, day)
);

-- The finalized day's per-minute series (index = minute since local midnight), read only for the one day
-- whose stress timeline is shown. stress is 0-3 rounded to 2 dp; NULL = not scored / no heart rate.
CREATE TABLE IF NOT EXISTS pulse_day_minutes (
    user_id bigint NOT NULL,
    day     date   NOT NULL,
    hr      real[] NOT NULL,
    stress  real[] NOT NULL,
    PRIMARY KEY (user_id, day),
    FOREIGN KEY (user_id, day) REFERENCES pulse_days(user_id, day) ON DELETE CASCADE,
    CHECK (cardinality(hr) = cardinality(stress))
);
