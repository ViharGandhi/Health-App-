import test from 'node:test';
import assert from 'node:assert/strict';
import { chartGeometry, contributorBar, contributorValue, countValue, deltaColor, deltaText, easeOutCubic, nextUpdateText, paceFraction, paceText, yearsText, NEUTRAL, OLDER, YOUNGER } from './healthAge.ts';
import { parseSeedForm } from './baselineSeed.ts';

test('count-up eases out from the start to the target and stops there', () => {
  assert.equal(countValue(30, 27, 0, 1600), 30);
  assert.equal(countValue(30, 27, 1600, 1600), 27);
  assert.equal(countValue(30, 27, 5000, 1600), 27);
  assert.ok(countValue(30, 27, 400, 1600) < 30 - 0.75); // an ease-out is ahead of linear (25% of the way) early on
  assert.equal(countValue(30, 27, 10, 0), 27);
  assert.equal(easeOutCubic(-1), 0);
  assert.equal(easeOutCubic(2), 1);
});

test('delta wording and colour: younger is teal, older amber, near zero neutral', () => {
  assert.equal(deltaText(-1.44), '1.4 years younger');
  assert.equal(deltaText(1.0), '1.0 year older');
  assert.equal(deltaText(0.02), 'Same as your age');
  assert.equal(deltaText(null), '');
  assert.equal(deltaColor(-0.5), YOUNGER);
  assert.equal(deltaColor(0.5), OLDER);
  assert.equal(deltaColor(0.01), NEUTRAL);
  assert.equal(deltaColor(null), NEUTRAL);
});

test('pace marker sits on the −1…3 scale, neutral 1.0x while building', () => {
  assert.equal(paceFraction(null), 0.5);
  assert.equal(paceFraction(1), 0.5);
  assert.equal(paceFraction(-1), 0);
  assert.equal(paceFraction(3), 1);
  assert.equal(paceFraction(9), 1);
  assert.equal(paceText(null), 'Building');
  assert.match(paceText(0.8), /slower/);
  assert.match(paceText(1.4), /faster/);
});

test('contributor bars diverge from the centre and cap at the edge', () => {
  assert.deepEqual(contributorBar(-2), { side: 'younger', width: 50 });
  assert.deepEqual(contributorBar(8), { side: 'older', width: 100 });
  assert.deepEqual(contributorBar(0), { side: 'none', width: 0 });
  assert.deepEqual(contributorBar(null), { side: 'none', width: 0 });
  assert.equal(yearsText(-0.61), '−0.6 yrs');
  assert.equal(yearsText(2.04), '+2.0 yrs');
  assert.equal(yearsText(null), '—');
  const base = { label: '', unit: '', core: true, included: true, weight: 1, ln_hr: 0, years: 0, note: null, source: null };
  assert.equal(contributorValue({ ...base, key: 'sleep', value: 7.25 }), '7:15');
  assert.equal(contributorValue({ ...base, key: 'steps', value: 8456.4 }), '8,456');
  assert.equal(contributorValue({ ...base, key: 'rhr', value: 58.26 }), '58.3');
  assert.equal(contributorValue({ ...base, key: 'azm', value: null }), '—');
});

test('trend chart breaks the line on building weeks and spans at least four years', () => {
  const point = (date, health_age, chronological_age = 30) => ({ date, state: health_age == null ? 'building' : 'ready', valid_weeks: 5, delta_years: null, health_age, chronological_age });
  assert.deepEqual(chartGeometry([point('2026-11-29', null)], 340, 150).lines, []);
  const geometry = chartGeometry([point('2026-11-15', 29), point('2026-11-22', null), point('2026-11-29', 28.5), point('2026-12-06', 28)], 340, 150);
  assert.equal(geometry.lines.length, 2);
  assert.equal(geometry.dots.length, 3);
  assert.ok(geometry.max - geometry.min >= 4);
  assert.ok(geometry.dots[0].y < geometry.dots[2].y); // older is higher on the chart
  assert.equal(nextUpdateText(1), 'Next update in 1 day');
  assert.equal(nextUpdateText(6), 'Next update in 6 days');
});

test('seed form: empty pairs skipped, half pairs and inverted ranges rejected', () => {
  const empty = { hrv: { low: '', high: '' }, rhr: { low: '', high: '' }, respiratory_rate: { low: '', high: '' } };
  assert.deepEqual(parseSeedForm(empty), { error: 'Enter at least one range.' });
  assert.deepEqual(parseSeedForm({ ...empty, hrv: { low: '30', high: '60' } }), { ranges: { hrv: { low: 30, high: 60 } } });
  assert.match(parseSeedForm({ ...empty, rhr: { low: '50', high: '' } }).error, /both ends/);
  assert.match(parseSeedForm({ ...empty, rhr: { low: '60', high: '50' } }).error, /below the high end/);
  assert.match(parseSeedForm({ ...empty, respiratory_rate: { low: '2', high: '16' } }).error, /5–40/);
});
