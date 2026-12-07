# Health Age

`health_age.py` (pure) implements Google's **Coachable Health Age** (CHA): Lee et al., arXiv:2611.08568v1,
§4.1.1–4.1.5 and Supp. Table 1, with the constants verified in `docs/plans/health-age-cha-spec.md`.
`health_age_weeks.py` stores the weekly snapshots in Postgres (`health_age_weeks`, migration 0005).
It is an estimate, not a medical assessment, and the screen says so.

```
Delta     = (1/0.1) · Σ wᵢ · ln HRᵢ       no cap, no shrinkage, no renormalisation
HealthAge = max(18, Age + Delta)
core:     resting HR 0.7066, steps 0.4773, sleep 0.8790, Active Zone Minutes 0.6950
optional: sleep regularity 1, VO2 max 1 (only when measured/available)
```

The 10 spec cases and the optional-domain cases are pytest cases in `test_health_age.py`.

## Window and cadence

- Snapshot per **Sunday**, from the 90 days ending the Saturday before (the evaluation day). "Updated every
  Sunday morning"; the screen shows the latest Sunday and "Next update in N days".
- The window splits into weeks counted back from that Saturday: 12 whole weeks and a 6-day remainder.
  A **valid week** has ≥ 2 complete days; a complete day has a step total > 0, a main sleep with minutes asleep,
  and a daily resting HR. ≥ 5 valid weeks are needed, else the state is `building`, with the number of valid
  weeks and an estimated ready Sunday (latest Sunday + 7 × weeks still missing, assuming each coming week is valid).
- Inputs are means over the complete days of the valid weeks; weekly AZM = 7 × mean daily AZM.
- **Finalize-once** (as `strain_days`): a Sunday is written once and never recomputed, and only when its inputs are
  in storage: the `steps-daily`, `sleep` and `daily-resting-heart-rate` jobs and one of `active-zone-minutes` /
  `time-in-heart-rate-zone` have finished their 180-day first backfill and are synced 12 h past that Sunday's
  local midnight. Until then a Sunday is computed on read (cheap: one range read of ~272 days of daily rows for
  all 26 Sundays) and never stored. The first request backfills the 26 Sundays of the trend chart from stored history.
- The latest Sunday comes from the server clock in the user's stored time zone, never from `X-User-Date`.
- A snapshot stores Delta and the per-domain contributions, not an age. Health Age is applied on read with the
  age on that Sunday from the profile birth date (decimal years), so a corrected birth date applies to every week.
  Without a birth date the screen asks for one instead of showing a number.

## Decisions on the spec's open points

| Point | Decision |
|---|---|
| Resting HR above 90 | Continues linearly (Eq. 3); not capped at the 90 bpm knot. |
| Resting HR source | Fitbit's daily resting HR (`daily_metrics.google_rhr_bpm`). **Deviation:** the paper uses the daily minimum of minute HR. Not our sleep resting HR (`sleep_rhr`, which Recovery uses). |
| Missing core domain | No result: the snapshot stays `building` with the domain listed in `missing`. Never silently dropped. |
| Active Zone Minutes | Fitbit's AZM roll-up (`daily_values` key `azm`: fat burn + cardio + peak as Google reports them; we have not confirmed whether Google's cardio/peak sums already carry Fitbit's 2× credit). Days without an AZM value are left out of the mean, not counted as 0. Only if the window has no AZM at all: 2 × `vigorous_peak_min` (Google's time in the VIGOROUS + PEAK heart-rate zones), a lower bound. Moderate minutes cannot be used: storage keeps LIGHT + MODERATE together, about 1,400 min a day on the real account (against 6–68 AZM a day), which would saturate the domain. The source is reported per snapshot. The paper defines AZM as fairly active + 2 × very active minutes. |
| VO2 max | Optional; would use Fitbit's VO2 estimate (not validated by the paper, which uses measured run VO2 max) only with sex and weight in the profile. The profile has neither, so it is not included and the contributor list says so. |
| Sleep regularity | SD (sample) of the main-sleep midpoint over the window's nights, in minutes after the previous local noon in the session's own UTC offset (so 23:55 and 00:05 are 10 minutes apart); needs ≥ 14 nights; capped at 120. Not part of the valid-week rule. |
| Main sleep | The longest `is_main` session per wake day; hours = its minutes asleep. |
| Insulin resistance | Not used. |

## Pace of aging (Ojas estimate, not Google's)

Labelled "Ojas estimate". Pace = 1 + the least-squares slope of Delta (years) against calendar time (years) over
the ready snapshots of the 26-week history, i.e. years of Health Age gained per calendar year (a flat Delta is
1.0x). It needs 13 ready snapshots (one 90-day window apart, since neighbouring windows overlap); before that the
scale shows a neutral "building" marker. Shown on a −1.0x … 3.0x scale and clamped to it.

## API

`GET /api/health-age?demo=false[&week=YYYY-MM-DD]` →
`{is_mock, state: ready|building, as_of, latest, window, needs_birth_date, chronological_age, health_age, delta_years,
valid_weeks, required_weeks, missing, ready_estimate, contributors: [{key, label, unit, core, included, value,
weight, ln_hr, years, note, source}], pace: {state, value, raw, snapshots, required, label}, history: [26 ×
{date, state, valid_weeks, delta_years, health_age, chronological_age}], next_update, next_update_in_days,
finalized, notes}`.

`week` (the screen's week switcher) picks one of the 26 loaded Sundays instead of the latest; any other date falls
back to the latest (a malformed one is a 422). `as_of` is the Sunday shown and `latest` the latest Sunday; the
history and the pace stop at the Sunday shown, so an earlier week has a shorter history and its pace can be
`building`. `next_update` stays the coming Sunday. Nothing is computed or stored beyond the usual 26 Sundays.

Demo (`demo=true`, or signed out): a calendar-seeded synthetic athlete through the same calculation; nothing is
read from or written to Postgres. Age from `X-User-Age`, else 35.
