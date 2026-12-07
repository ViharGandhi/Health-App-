# Connected Recovery estimate

`recovery_score.py` contains pure functions and all requested tuning constants.
This implements the supplied app heuristic. Its normal-CDF percentage is a
rescaling of the combined signal, not a probability of recovery, a validated
clinical score, or WHOOP's proprietary calculation. Higher than usual HRV is
described as **above normal**, without claiming it is necessarily better.

## Google Health data mapping

The [official Google v4 schema](https://developers.google.com/health/reference/rest/v4/users.dataTypes.dataPoints)
calls daily RMSSD `dailyHeartRateVariability.averageHeartRateVariabilityMilliseconds`
(milliseconds), rather than `dailyRmssd`. Deep-sleep RMSSD and non-REM HR are
different optional fields and are not substituted. RHR uses
`dailyRestingHeartRate.beatsPerMinute` (a numeric string), with
`dailyRestingHeartRateMetadata.calculationMethod`. Only `WITH_SLEEP` or
`ONLY_WITH_AWAKE_DATA` can establish a comparable RHR reference. Missing or
unspecified methods fall back to HRV alone.

Daily records use Google's wearer-local date; the endpoint honors `X-User-Date`.
Each reconciled date counts once. Baseline: D−67 through D−8 inclusive; recent:
D−7 through D−1 inclusive. Today's HRV appears only in the separate 60% term.
Nonpositive, missing and nonfinite HRV/RHR values are
discarded. No gaps are imputed. Google's daily HRV is the median of the night's 5-minute RMSSD windows (checked on
real Fitbit Air nights). When the stored windows for last night's main sleep number
fewer than 36 (3 hours), that median errs by 0.07+ ln units, over 60% of normal
night-to-night variation, so last night's HRV is set aside and the past week's is
used (`rejected_readings.hrv_today_low_coverage`). With no windows stored yet the
daily value is used as before.

## Calculation and missing data

- HRV uses ln(RMSSD), median/MAD reference with a .05 ln-unit spread floor,
  and .4 recent-mean/.6 current-night weighting, so last night leads and the
  prior week steadies one noisy reading. The 60% is a judgement; no study fixes
  it. Missing current HRV uses the recent mean, provided at least four recent
  readings exist.
- The HRV z is capped at +1.5 before weighting (`components.z_hrv`; the
  uncapped value is `z_hrv_raw`). HRV far above normal is not reliably better
  (parasympathetic saturation, artefacts), so it cannot push Recovery to 100%
  alone. Low HRV is not capped.
- RHR uses an inverted robust z-score, with a 1 bpm floor and at least 14
  same-method reference dates. When usable it contributes .4 and HRV .6;
  otherwise HRV contributes alone.
- The last completed main sleep uses actual `summary.minutesAsleep`, excluding
  pending, impossible or unfinished readings. Below 180 minutes, that sleep is
  excluded from the duration modifier. This cutoff does not infer missing
  duration/coverage for historical daily HRV summaries.
- Last night's need is reconstructed by `SleepNeedInputs.for_tonight(D−1)`
  from the existing sleep, activity-day strain and nap calculations. It excludes
  the current sleep ending D; tonight's need is never substituted. Missing
  preceding-day HR means missing strain and therefore missing need. With
  missing sleep or need, the modifier is zero and confidence cannot be high.
- Sleep performance is capped at 1. At 85% or above there is no penalty;
  at 60% or below the penalty is −.5. Efficiency, stages, composite sleep score
  and strain are not additional Recovery components.
- Respiratory rate and wrist skin temperature use their own D−67…D−8
  references. `illness_flag` is temperature-led: skin temperature above 2.5
  robust SD, or temperature and breathing rate both above 1.5. Breathing rate
  alone and low values never set it. With real Fitbit Air noise this fires on
  about 2% of ordinary days (4% with a 14-day reference) instead of 6–12% for
  "either above 2 SD". Fewer than 14 valid readings or a zero-spread
  reference leaves that signal unassessed. Absent signals also leave the flag
  false. This is an anomaly heuristic, not an illness diagnosis.
- The HRV/RHR composite is divided by 0.68 (`Z_SCALE`), its measured spread on
  ordinary days, so the percent reads as "better than X% of your usual
  mornings". The sleep adjustment is added after that.
- Final z is bounded to ±3, then capped at −.5 when flagged. Exact −.5 is
  **normal** under the supplied strict zone boundaries; the flag is separate.
  Classification and CDF rescaling happen before z is rounded for output.

The sleep modifier inherits the app's existing strain capacity and age-based
heart-rate-zone estimates. Confidence labels describe data availability under
the requested thresholds; they do not validate wearable measurement accuracy.

## One-time baseline seed from the Fitbit app

`baseline_seed.py`. The user may enter, once, the personal ranges the official Fitbit app shows for HRV, resting
HR and breathing rate (Settings, `/connect`; `GET`/`PUT /api/baseline-seed`). Saved ranges are locked: stored as
`baselines` rows with source `manual`, at most one per metric (0005), and a second save is refused (409).

- **Conversion:** the inverse of the app's own "typical range" (median ± one robust SD, HRV in log space):
  HRV center = (ln low + ln high)/2, spread = (ln high − ln low)/2; RHR and breathing center = midpoint,
  spread = half-width.
- **Blending:** for the day being scored, each day of the D−67…D−8 window that precedes the user's first own reading
  of that metric gets one pseudo-night: the seed's normal quantiles, scaled so that alone they give exactly its center
  and spread under the median/MAD reference. Real nights replace them as the window slides; once the window starts on
  or after the first own reading the seed has no effect. Later gaps are never filled. RHR pseudo-nights carry the
  method of today's reading (our sleep resting HR), and are added only when today has one.
- Pseudo-nights can end `building_reference`, but `baseline_days`, `rhr_baseline_days` and the confidence label
  count own nights only. `status_reason` mentions the seed while it counts. The formula is unchanged, no response
  field is added, and without a seed every result is identical (golden test).
- Historical days in `/api/recovery/analytics` are computed on read, so they also use the seed. Typical ranges and
  Health Monitor stay own-data only.
- Skin temperature is not seeded: the Fitbit app shows a variation from its baseline, while Recovery's reference is
  the absolute nightly temperature, so the range has no center to map onto. Breathing rate only feeds the illness
  flag, which also needs a temperature reference, so its seed rarely matters.
- Resting HR changes method too: the Fitbit app's range is Fitbit's daily resting HR, while Recovery compares our
  sleep resting HR, which ran a median 5.3 bpm lower (2.9-9.1 bpm, 24 paired days) on the real account. The seed's
  center is moved by the median of (our sleep RHR − Fitbit's daily RHR) over the user's own days with both; with
  fewer than 7 such days the resting-HR seed is not used. Uncorrected, the seed would have read every own night as
  "better than usual" for weeks.

## Response and scope

Connected `/api/recovery` adds `z`, `percent`, `zone`, `confidence`, `estimated`,
`components`, `sleep_context`, `baseline_days`, `recent_nights`,
`rhr_baseline_days`, `illness_flag` and `status_reason`.

- `building_reference`: fewer than 14 baseline HRV days or four recent nights;
  z/zone/percent/confidence are null. Counts and an explanation remain present.
- `ok`: zone and percent (and legacy `score`, its alias) available. At low
  confidence the percent is still shown, labelled as a rough guide, so a new
  device gets a score after about three weeks instead of four.
- High requires 45 baseline days, six recent nights, usable RHR and sleep.
  Medium requires 28 baseline days and five recent nights. Otherwise low.
- The existing `today_hrv`, `today_rhr`, 14-day medians and reference counts
  remain descriptive comparison fields. They are distinct from the 60-day
  scoring reference and its new counts.

Home and Recovery now preview this calculator through `/api/recovery/analytics`.
The old disconnected demo remains available with `demo=legacy`; the default
`/api/recovery` response keeps that legacy demo for existing consumers. Connected
requests always use device readings. An expired connected session gets a
reconnect response instead of silently falling back to demo data.

The connected endpoint makes nine range fetches before pagination/retries: four
daily vital types, current main sleep, historical main sleeps, naps, and one
range each for HR samples and exercises. Eight daily strain calculations reuse
those fetched activity records. Historical need matches the existing daily
calculation, with no new derived storage or stale cache. API errors propagate;
unavailable optional fields/empty collections remain missing.

## UI trends

`GET /api/recovery/analytics?timeframe=W|M|6M&end_date=YYYY-MM-DD&demo=estimate|legacy`
honors `X-User-Date`, rejects future dates, and returns daily readings, current
Recovery, personal typical ranges, previous-period averages, six monthly buckets,
prior-30-day comparisons, available sleep context and Health Monitor coverage.
W is seven days, M is 30 days, and 6M is six calendar months. Previous/next arrows
move by these same periods. Missing readings remain gaps and are excluded from
averages. RHR trends and comparisons include only the current reading's known
calculation method. Typical bands use the scoring reference's median ± robust SD
(HRV in log space), with the existing HRV/RHR spread floors; other flat or
insufficient bands are unassessed. These are descriptive personal ranges.

Historical Recovery recalculates the documented HRV/RHR-only fallback separately
for each date, since historical sleep need is not stored. Its confidence cannot
be high. Each plotted day exposes this missing sleep context. Current Recovery
uses the same sleep/need path as `/api/recovery`; historical connected composite
sleep performance remains unavailable without historical need. No score or sleep
algorithm is changed for the UI. Six-month vital plots overlay monthly averages
on a faint daily trace; percentage plots retain bars.

Disconnected UI fixtures provide date-seeded varied vitals, outliers and gaps,
using the existing sleep mock fixtures and calculation. The footer labels all
demo values synthetic and lets users switch to the older prototype score. That
prototype has no stored historical scores, so its earlier bars remain blank.
Stress Monitor and Behavior Insights retain their layouts with unavailable
states, rather than inventing daytime stress or causal claims. Activity times,
device battery and streak are unavailable when the data layer does not supply
them; workout badges show recorded heart-rate-zone minutes, not a fabricated
workout strain score.

The connected analytics endpoint makes ten range fetches before pagination and
retries: five daily vital types, main sleep history and the four existing
sleep-need inputs. The returned `current` fields match `/api/recovery`.

## Demo and tests

`mock_recovery.py` supplies twelve seeded Google v4-shaped scenarios through the
real normalization and connected computation path, replacing only network I/O.
These are synthetic fixtures, not measured physiological data. They do not
replace the app's default demo-mode algorithm.

Run from the repository root in PowerShell:

```powershell
& .\.venv\Scripts\python.exe backend/mock_recovery.py
$env:PYTHONPATH = 'backend'
& .\.venv\Scripts\python.exe -m unittest backend.test_recovery_score backend.test_recovery_integration backend.test_health
```

Live Google Health/Fitbit device verification remains pending API access.
