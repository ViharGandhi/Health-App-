# Awake heart rate for sleep dip

Sleep date D uses the awake baseline for calendar date D-1. The calculation is
`(awake_mean - sleeping_hr) / awake_mean * 100`. The existing 0–25% dip-to-score
mapping and 18% sleep-score weight remain unchanged. Sleeping HR remains the
saved asleep-stage HR calculation.

`awake_heart_rate.py` downloads fresh raw reconciled HR and every page of exercise
and sleep sessions. It starts at the final wake time of the selected main sleep
on D-1 and ends at 22:00, exclusive. Every logged exercise interval and every
other sleep interval (including naps) is excluded. The mean is arithmetic over
valid raw BPM samples, never over the chart's 15-minute medians. Identical
timestamps count once; conflicting timestamps and invalid BPM are excluded.
Missing main sleep or missing readings leave the component unavailable.

The mean, sample count and exclusion metadata are stored by user, date and timezone in
the Postgres `awake_heart_rate` table. Recalculating replaces the baseline. Raw awake
samples are used only in memory and discarded after calculation. The general
intraday mean is a separate daily summary and does not replace this filtered mean.

## Automatic collection

The backend lifespan starts `awake_hr_scheduler.py` beside the sync worker (it is
off when the worker is). Every five minutes, for each user with a live Google grant
and in that user's stored time zone, it repairs yesterday for today's score and,
after 22:00, saves today for tomorrow. A day is calculated only once its heart rate,
sleep and exercise have synced past 22:00 (the sync cursors and the newest stored
heart-rate sample); until then it waits for the next pass. Successful days are not
recalculated unless explicitly requested.

## APIs

* `GET /api/health/awake-heart-rate?day=2026-10-14` returns a saved baseline and
  retained samples (default: yesterday).
* `POST /api/sleep/awake-heart-rate/recalculate?sleep_date=2026-10-15` freshly
  collects October 14, invalidates cached results and returns that baseline plus
  the recalculated October 15 sleep response. Default: today's sleep date.
* `GET /api/sleep` adds `waking_hr`, `waking_hr_date`,
  `waking_hr_sample_count` and `hr_dip_pct`.

These routes require the normal signed session cookie and honor
`X-User-Timezone`. The Sleep screen has a recalculation button for today's score.
Only recorded sleep and exercise can be excluded; missing device logs cannot be
inferred from high or low BPM alone.
