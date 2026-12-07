-- 0007: Phase 6: the optional body profile (sex and weight) and Web Push.
--
-- user_body_profile: sex and weight for the fitness level (FRIEND norms) and Health Age's optional VO2 max domain.
-- Kept apart from user_profile_versions.sex on purpose: that column feeds Strain's sex coefficients, which this
-- must not change. One row per user, both values optional.
-- push_subscriptions: browsers the user turned notifications on in (pulse push_subscriptions); one endpoint belongs
-- to one browser profile, so a new owner takes it over. push_log: one row per user, notification kind and local
-- day, claimed before sending (INSERT ... ON CONFLICT DO NOTHING), so each alert goes out at most once a day.
-- Conventions as in 0001. Idempotent: the file can be executed again without error or change.

CREATE TABLE IF NOT EXISTS user_body_profile (
    user_id    bigint      PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
    sex        text        CHECK (sex IS NULL OR sex IN ('female', 'male')),
    weight_kg  real        CHECK (weight_kg IS NULL OR weight_kg BETWEEN 25 AND 400),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    user_id    bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    endpoint   text        NOT NULL UNIQUE CHECK (endpoint LIKE 'https://%' AND length(endpoint) <= 2048),
    p256dh     text        NOT NULL CHECK (length(p256dh) BETWEEN 1 AND 256),
    auth       text        NOT NULL CHECK (length(auth) BETWEEN 1 AND 256),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, endpoint)
);

CREATE TABLE IF NOT EXISTS push_log (
    user_id bigint      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    kind    text        NOT NULL CHECK (kind IN ('recovery', 'bedtime', 'sync')),
    day     date        NOT NULL,
    sent_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, kind, day)
);
