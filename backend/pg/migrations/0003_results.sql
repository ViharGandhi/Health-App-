-- 0003: the saved results that lived in SQLite (Phase 3b of docs/plans/2026-12-06-pulse-migration.md).
--
-- Profile versions, effort ratings, morning check-ins and awake heart rate already
-- have tables (0001). This adds the two result stores the app still reads or keeps:
-- sleep stage ranges (per-night stage statistics and their personal-range results)
-- and sleep stress (per-night results and the 5-minute windows they were scored
-- from). Columns follow the SQLite stores they replace (backend/migrations/001,
-- 002), keyed by our user and Google's sleep data point name. Conventions as in
-- 0001. Idempotent: the file can be executed again without error or change.

-- Sleep stage ranges ------------------------------------------------------

-- One row per stored sleep session: its wake date, interval, Google's main-sleep
-- flag, the pipeline state (ok, stages_pending, nap_excluded, ...) and, when the
-- stages could be counted, its stage statistics (sleep_stage_ranges.stats_to_dict).
CREATE TABLE IF NOT EXISTS sleep_stage_sessions (
    user_id    bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    sleep_id   text        NOT NULL,
    night_date date        NOT NULL,
    start_at   timestamptz NOT NULL,
    end_at     timestamptz NOT NULL,
    main_sleep boolean,
    state      text        NOT NULL,
    stats      jsonb,
    PRIMARY KEY (user_id, sleep_id)
);
CREATE INDEX IF NOT EXISTS sleep_stage_sessions_user_night ON sleep_stage_sessions (user_id, night_date);

-- The night's comparison with the personal ranges, as the endpoint returns it.
CREATE TABLE IF NOT EXISTS sleep_stage_results (
    user_id    bigint NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    sleep_id   text   NOT NULL,
    night_date date   NOT NULL,
    payload    jsonb  NOT NULL,
    PRIMARY KEY (user_id, sleep_id)
);
CREATE INDEX IF NOT EXISTS sleep_stage_results_user_night ON sleep_stage_results (user_id, night_date);

-- Sleep stress ------------------------------------------------------------

-- Saved only when the HRV window anchor is configured (SLEEP_STRESS_HRV_ANCHOR).
CREATE TABLE IF NOT EXISTS sleep_stress_results (
    user_id      bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    sleep_id     text        NOT NULL,
    night_date   date        NOT NULL,
    computed_at  timestamptz NOT NULL,
    algo_version text        NOT NULL,
    payload      jsonb       NOT NULL,
    PRIMARY KEY (user_id, sleep_id)
);

CREATE TABLE IF NOT EXISTS sleep_stress_windows (
    user_id  bigint           NOT NULL,
    sleep_id text             NOT NULL,
    start_at timestamptz      NOT NULL,
    end_at   timestamptz      NOT NULL,
    stage    text             NOT NULL,
    ln_hrv   double precision NOT NULL,
    hr       double precision NOT NULL,
    minutes  double precision NOT NULL,
    PRIMARY KEY (user_id, sleep_id, start_at),
    FOREIGN KEY (user_id, sleep_id) REFERENCES sleep_stress_results(user_id, sleep_id) ON DELETE CASCADE
);
