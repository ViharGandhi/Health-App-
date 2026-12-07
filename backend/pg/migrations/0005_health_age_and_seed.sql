-- 0005: Phase 5 of docs/plans/2026-12-06-pulse-migration.md: weekly Health Age snapshots and the one-time
-- baseline seed from the official Fitbit app.
--
-- health_age_weeks: one row per user and Sunday, written once when the 90-day window's inputs are fully in
-- storage and never recomputed (the finalize-once rule of strain_days; see backend/health_age_weeks.py). It holds
-- the wearable result (Delta, per-domain contributions, inputs); Health Age = max(18, age on that Sunday + Delta)
-- is applied on read, so a corrected birth date applies to every week.
--
-- baselines (0001) already holds personal ranges entered from the Fitbit app (source 'manual'). The seed is
-- entered once and then locked: at most one manual row per user and metric (backend/baseline_seed.py also
-- refuses a second save).
-- Conventions as in 0001. Idempotent: the file can be executed again without error or change.

CREATE TABLE IF NOT EXISTS health_age_weeks (
    user_id      bigint           NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    week         date             NOT NULL CHECK (extract(isodow FROM week) = 7),  -- the Sunday
    state        text             NOT NULL CHECK (state IN ('ready', 'building')),
    valid_weeks  smallint         NOT NULL CHECK (valid_weeks BETWEEN 0 AND 13),
    delta_years  double precision,
    result       jsonb            NOT NULL,  -- health_age.evaluate: window, domains, inputs, missing domains
    params       jsonb            NOT NULL,  -- version, time zone
    finalized_at timestamptz      NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, week),
    CHECK ((state = 'ready') = (delta_years IS NOT NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS baselines_manual_once ON baselines (user_id, metric) WHERE source = 'manual';
