# Scoring input inventory: what the Postgres port must keep (6 Dec 2026)

Read-only comparison of our Recovery/Strain inputs with pulse's storage (pulse @15b236d).
Rule: Recovery and Strain must see exactly the inputs they see today.

## Facts that change the migration
1. **Resting HR never comes from Google.** `google_health_client.py:136-145` serves only our
   own sleep RHR (`sleep_rhr`, method `ASLEEP_TIME_WEIGHTED_V1`); Recovery keeps baseline
   points only with the same method (`recovery_score.py:160-162`). Pulse stores Google's RHR
   in `daily_metrics.rhr_bpm` and would overwrite anything we put there.
2. **Past-day Strain exists only as saved results.** Daytime HR is never persisted;
   `finalized-strain:` rows (written once by `previous_day_sync.py`) are the only record.
   They must be migrated verbatim, with `sleep_rhr`, `sleep_days`, `awake_heart_rate`,
   `dynamic_steps`, effort ratings, check-ins and the profile.
3. Pulse does not fetch the 5-minute `heart-rate-variability` windows or `activity-level`.
4. Pulse compacts heart rate older than 30 days to one mean per minute; `sustained_peak`
   needs ≥10 readings a minute, and the despike and gap rules change at that resolution.
5. Pulse fetches with plain `:list`; we use `:reconcile` + the wearables data-source family
   (and `reconcile=False` for sleep). Values can differ, so keep our fetch semantics.
6. `strain_service.sleep_windows` is fetched but unused by Strain (`day_window` is midnight-based).

## Schema additions beyond pulse
| Data | Pulse | Add |
|---|---|---|
| Daily HRV, breathing, skin temp, SpO2, VO2 | `daily_metrics` | fetch with reconcile + wearables family; add `non_rem_hr`, `vo2max_estimated` |
| Resting HR | Google's only | `sleep_rhr(user_id, day, sleep_id, method, payload jsonb, completed_at)`, write-once; do not sync Google RHR into scoring |
| 5-min HRV | none | `hrv_samples(user_id, ts, rmssd_ms, utc_offset_min, raw jsonb)`; sleep-window job; never compacted; `night_hrv_windows` keeps `count or None` |
| Raw heart rate | `hr_days`, 30 days raw | keep second-keyed layout + UTC offset; compact a day only after its Strain is finalized |
| Past Strain | none | `strain_days(user_id, day, result jsonb, params jsonb, finalized bool)`; migrate finalized rows |
| Sleep sessions | partial | offsets, `type`, `is_nap`, period/latency/after-wake minutes, stage counts, raw jsonb; wake day from the session's own end offset |
| Sleep segments | partial | wider stage set, short awakenings, out-of-bed; keep hypnogram on unknown stage |
| Exercise | partial | offsets, `active_duration_s`, raw `exerciseType`; keep the `activity_id` hash so ratings match |
| Activity level | none | `activity_level_intervals` + job (14-day lookback) |
| Steps | yes | `windowSizeDays=1` + wearables family; no per-minute steps |
| Profile | partial | effective-dated `user_profile_versions` incl. persisted max HR |
| Effort, check-ins, awake HR, sleep stress, stage ranges, stress | none | port as is |
| Cursors, dirty queue | `sync_state`, `intraday_dirty` | adopt |

## Behaviour rules (decided)
- **Recompute:** a max-HR change marks today and later dirty, never finalized past days.
  Finalized Strain is looked up by (user, day) with the params it used, so age, sex or
  time-zone changes (including birthdays) no longer silently miss saved days.
- **Sealing:** once a day's recovery inputs are used, seal the row (`sealed_at`) so later
  re-fetches cannot move the 60-day baselines, as today.
- **Backfill:** 180 days, as pulse; for this account it only covers data since ~12 Nov.
- Keep our main-sleep rule (`sleep_selection.main_sleep_key`) and wake-date-from-offset.
