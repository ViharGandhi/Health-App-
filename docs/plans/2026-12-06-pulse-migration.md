# Pulse migration plan (refined brief)

Source: the user's brief of 6 Dec 2026, refined after studying pulse
(github.com/adityaongit/pulse at 15b236d) and Google's Coachable Health Age paper.

## Ground rules

1. **UI stays ours.** Only bug fixes, plus the Health Age screen, which follows
   pulse's layout (age orb, pace scale, history chart, contributor cards).
2. **Recovery and Strain scoring stay ours.** Nothing is taken from pulse's Charge or Effort.
3. **Licence.** Pulse is PolyForm Noncommercial 1.0.0. Personal, noncommercial use
   is allowed. Every ported file keeps pulse's "Required Notice" lines, and a
   `THIRD_PARTY_NOTICES.md` carries the licence URL. Pulse's Google client files
   (`oauth.ts`, `client.ts`, `catalogue.ts`) say they derive from Hælan (AGPL-3.0),
   so we re-implement that behaviour from the Google Health API docs instead of
   copying those files.
4. **Stack.** Our backend stays Python FastAPI. Pulse's TypeScript sync and schema
   are ported to Python (psycopg 3 + plain SQL migrations), so there is one backend
   and one language writing the database.

## Corrections to the original brief (from reading pulse)

- Pulse has **no** manual or "force" baseline, so that part is new design (phase 5).
- Pulse has **no** Sunday job; Pulse Age is computed daily and the UI shows the
  Sunday snapshot. We do the same: compute daily, display the Sunday value.
- Pulse's "health age" (Pulse Age) uses its own nine-input model. The brief asks
  for Google's method, so the number comes from Google's Coachable Health Age
  (arXiv 2611.08568) and only the screen comes from pulse.
- Pulse's sleep consistency is the **Sleep Regularity Index** (Phillips 2017),
  not 1 − CV.
- Pulse's auth adds email/password accounts (better-auth). This app is single-user:
  we keep Google sign-in only, with credentials in one `.env`.

## Phases (each one is a branch + PR, tested before the next)

### Phase 0 — Safety and inventory (before any code)
- Back up `backend/data` (all SQLite files, including the 1 GB cache) outside the repo.
- Export the October Fitbit Air week (second account, 332k heart-rate samples and
  workouts, the dataset behind `validation/fitbit_air`) to a local, uncommitted fixture.
- **Scoring input inventory:** for `recovery_from_history`, `calculate_strain`,
  `_recovery_sleep_need`, `night_hrv_windows` and the sleep resting-HR calculation,
  list every input and map it to a Postgres table and a sync job. Add what pulse
  does not sync. Known gaps:
  - 5-minute `heart-rate-variability` windows (pulse fetches only the daily value);
  - our sleep-weighted resting HR (Google's daily value was missing for this account);
  - dense heart rate: `sustained_peak` needs 10+ readings a minute and Strain was
    validated at 2–3 s, so check what pulse stores and what its compaction keeps.
- **Recompute rule:** pulse marks every day dirty on a profile change; ours applies
  a new max HR from today onward. Ours wins for Strain (daytime samples are not
  re-downloadable for old days anyway); document it.
- Confirm every Health Age constant against the paper's Methods section before coding.
- Check this account's live API (not the cache) for Active Zone Minutes, VO2 max
  and daily resting HR.

### Phase 1 — Postgres and setup
- Local Postgres (choice pending: Windows installer, Docker Desktop or hosted).
- `DATABASE_URL`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `SESSION_SECRET` in
  one `backend/.env`; `.env.example` and a one-page setup guide.
- Schema ported from pulse's Drizzle migrations: oauth tokens, sync state,
  raw daily metrics, sleep sessions/segments, exercises, heart-rate and step
  samples (UTC buckets), derived daily scores, profile, plus our own tables:
  effort ratings, morning check-ins, baselines.
- A one-off script copies what cannot be re-downloaded from the old SQLite files
  (birth date, effort ratings, check-ins) before they are deleted. Effort ratings are
  keyed today by a hash of local start/end times, which shifts with timezone; the new
  key is Google's data-point name (or UTC times) and the script remaps old ratings.
- Tests: a dedicated test database with per-test rollback for the 826 tests.
- OAuth: confirm offline access (refresh token) for the 15-minute worker and compare
  scopes with pulse's list; a new scope means re-consenting once.

### Phase 2 — Sync (pulse behaviour, Python)
- Worker loop every 15 min, plus on-open sync (skipped if under 5 min old) and
  "Sync now"; per-user lock.
- First connect backfills 180 days, oldest first, with a per-type
  `synced_through` cursor committed with its rows (resumable).
- Re-fetch overlap: 3 days for daily types, 30 for sleep and exercise, 1 h for
  intraday heart rate and steps.
- 4 requests/s, 5 tries with exponential backoff, `Retry-After`, 30 s timeout;
  each job fails on its own and records a safe error.
- Upserts that only write changed rows and mark those days for recomputation.
- Main-sleep rule, timezone handling and causality as in pulse.
- Heart rate older than 30 days compacted, as now.

### Phase 3 — Parity gate, read path, then removal of the old layer
- While both paths exist, run the same days through each and diff the inputs reaching
  Recovery and Strain and the `/api/recovery` and `/api/strain` responses. Deletion
  waits until they match (this reorders "delete first" so scores cannot silently change).
- Every endpoint reads Postgres. The frontend fetch layer is updated to the new
  endpoints (one call per screen, as pulse does).
- Delete the SQLite stores, the old sync modules, page snapshots and the 1 GB cache.
- Port or retire the 24 storage-coupled test files; full suite green.

### Phase 4 — Features from pulse
- **Sleep debt:** pulse's ledger. Need = 75th percentile of the last 28 nights
  (floor 8 h, cap 9.5 h, 8 h under 7 nights); 14 nights; carry 0.55;
  under 10 min counts as 0; credited sleep = main sleep + yesterday's naps.
- **Sleep consistency:** Sleep Regularity Index, replacing ours.
- **Streaks:** wear streak (today counts after 6 h of heart rate) in the Home
  header flame, and a 7,000-step streak with longest and last-30-days count.
- **Stress Monitor:** pulse's algorithm and inputs, replacing ours.

### Phase 5 — Health Age and baselines
- **Health Age (Google CHA):**
  `Δ = (1/0.1) · Σ wᵢ · ln HRᵢ`, `HealthAge = age + Δ`.
  - Resting HR (w 0.7066): 0 up to 60; ln 1.08 per 10 bpm to 70; then up to
    ln 1.33 at 90.
  - Steps (w 0.4773): (min(steps, 9000) − 8000)/1000 · ln 0.88.
  - Sleep (w 0.8790): below 6 h, ln 1.20 per hour; above 9 h, ln 1.34 per hour.
  - Active Zone Minutes per week (w 0.6950): 0 below 115; ln 0.76 at 245;
    ln 0.71 at 418; ln 0.68 from 500.
  - Optional, weight 1: VO2 max against the FRIEND expected value (ln 0.88 per
    3.5 mL/kg/min); sleep regularity (SD of sleep midpoint).
  - 90-day window, valid weeks need 2 complete days, at least 5 valid weeks.
  - Computed daily, shown as the Sunday morning value with "Next update in N days";
    pulse's age orb, pace scale, 26-week chart and contributor cards.
  - Judgement calls: Fitbit's resting HR in place of the paper's minute minimum;
    AZM from heart-rate zone minutes if the API lacks it; Fitbit's VO2 estimate.
  - Labelled "estimate, not a medical assessment".
  - Cold start: the band has data from about 12 Nov and the paper needs 5 valid weeks,
    so the screen shows a "building" state until about late December.
  - Pulse's "pace of aging" scale is not part of Google's method: dropped, or labelled
    as our own if kept.
- **Baselines from the official app:** a settings screen to enter the Fitbit
  app's personal ranges (HRV, resting HR, breathing rate, skin temperature).
  Recovery uses them as its reference until enough own nights exist, then blends
  toward its own reference. Recovery's formula itself is unchanged.

### Phase 6 — Other pulse features worth adding (list for approval, not built)
Sleep planner, energy bank, journal impact, notifications, weekly/monthly reports.

## Decisions (user, 6 Dec 2026)
1. Postgres: installed on Windows with the official installer.
2. Sign-in: Google only, credentials in one `.env`.
3. Old data: migrate birth date, effort ratings and check-ins; export the October week
   to a local fixture; back up the old files before deleting them.
4. Recovery keeps its own sleep need; pulse's need and debt are used on the Sleep screen.

## Decisions (user, 6 Dec 2026, second round)
5. Copy pulse's code as is, including the Google client files derived from Hælan
   (AGPL-3.0); the repo will be published under the same licence. Carry all Required
   Notices and credits (pulse, noop, Hælan). Port TypeScript faithfully to Python.
6. Production target: Oracle server. Keep the database layer deployment-ready
   (env-configured DATABASE_URL, pooled connections, migrations, no localhost assumptions).
7. Old data migration is not important: everything is re-fetched from the API.
8. Old cache and fetch layers are removed and replaced by pulse's sync.
9. Baselines: entered once from the previous app as the starting point; after that they
   update only from our own data. No later manual edits.

## Still open (superseded)
1. Where Postgres runs (nothing is installed).
2. Google-only sign-in (recommended for one user) vs. pulse's email/password accounts.
3. Old data: migrate inputs and export the October week (recommended) vs. wipe all.
4. Recovery's sleep need: keep ours (Recovery unchanged) vs. pulse's (changes Recovery).
5. What "fetch was not working properly" looked like (decides cache vs. endpoint fix).
6. Baseline override: blend toward own data (recommended) vs. keep entered values.
