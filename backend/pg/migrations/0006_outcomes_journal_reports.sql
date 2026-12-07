-- 0006: Phase 6 pulse features (docs/plans/2026-12-06-pulse-migration.md): the finalized per-day outcomes that
-- weekly/monthly reports, journal impact and the Recovery forecast read, the daily behaviour journal, its impact
-- cache, and the stored reports.
--
-- outcome_days: one row per user and past local day, written once when the day's inputs are in storage and never
-- recomputed (the finalize-once rule of strain_days; see backend/outcome_days.py). Today and days not yet final are
-- computed on read and never stored. Recovery is the Recovery trend's value for the day (recovery_score.
-- recovery_from_history, the same function the Recovery screen charts); strain is the finalized strain_days value;
-- sleep_perf is hours vs. needed with pulse's sleep need (the Sleep screen's row). Nothing here changes a score.
-- reports: one row per user and ended ISO week (2026-W40) or calendar month (2026-10), written once when every
-- day of the period is final (backend/report_store.py). journal_impacts: a recomputable cache (one row per user).
-- Conventions as in 0001. Idempotent: the file can be executed again without error or change.

CREATE TABLE IF NOT EXISTS outcome_days (
    user_id           bigint           NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    day               date             NOT NULL,
    recovery          double precision CHECK (recovery IS NULL OR recovery BETWEEN 0 AND 100),
    hrv               double precision CHECK (hrv IS NULL OR hrv >= 0),
    hrv_z             double precision,              -- last night's HRV against Recovery's baseline (uncapped z)
    rhr               double precision CHECK (rhr IS NULL OR rhr > 0),
    strain            double precision CHECK (strain IS NULL OR strain BETWEEN 0 AND 21),
    sleep_hours       double precision CHECK (sleep_hours IS NULL OR sleep_hours >= 0),  -- main sleep + naps
    sleep_need_hours  double precision CHECK (sleep_need_hours IS NULL OR sleep_need_hours > 0),
    sleep_perf        double precision CHECK (sleep_perf IS NULL OR sleep_perf BETWEEN 0 AND 100),
    sleep_consistency double precision CHECK (sleep_consistency IS NULL OR sleep_consistency BETWEEN 0 AND 100),
    params            jsonb            NOT NULL,    -- version, time zone, age, sources
    finalized_at      timestamptz      NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, day)
);

-- One answer per user, day and behaviour; no row means "not answered" (kept apart from an answered no = 0).
CREATE TABLE IF NOT EXISTS journal_entries (
    user_id    bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    day        date        NOT NULL,
    tag        text        NOT NULL CHECK (tag ~ '^[a-z0-9_]{1,64}$'),
    value      smallint    NOT NULL CHECK (value IN (0, 1)),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, day, tag)
);

-- The latest journal impact (pulse_features.journal_impact) and the hash of its inputs; recomputed when they change.
CREATE TABLE IF NOT EXISTS journal_impacts (
    user_id     bigint      PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
    as_of       date        NOT NULL,
    input_key   text        NOT NULL,
    impacts     jsonb       NOT NULL,
    computed_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS reports (
    user_id      bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    period       text        NOT NULL CHECK (period ~ '^\d{4}-(W\d{2}|\d{2})$'),
    kind         text        NOT NULL CHECK (kind IN ('week', 'month')),
    data         jsonb       NOT NULL,              -- pulse_features.build_report
    params       jsonb       NOT NULL,
    finalized_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, period),
    CHECK ((kind = 'week') = (period LIKE '%W%'))
);
