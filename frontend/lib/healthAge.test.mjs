import test from 'node:test';
import assert from 'node:assert/strict';
import {
  barPosition, contributorValue, countValue, deltaColor, deltaText, easeOutCubic, factorCopy, factorState, healthAgeInsight,
  inSentence, nextUpdateText, nextWeek, orbTone, paceFraction, particleCount, previousWeek, segmentGoodness, tickEmphasis,
  tickIndex, tickLabelLeft, trendGeometry, weekLabel, yearsValue, NEUTRAL, OLDER, ORB, ORB_PALETTE, TICKS, YOUNGER,
} from './healthAge.ts';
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

test('delta wording and tile colour: younger teal, older amber, rounding to zero neutral', () => {
  assert.equal(deltaText(-1.44), '1.4 years younger');
  assert.equal(deltaText(1.0), '1.0 year older');
  assert.equal(deltaText(0.02), 'Same as your age');
  assert.equal(deltaText(null), '');
  assert.equal(deltaColor(-0.5), YOUNGER);
  assert.equal(deltaColor(0.5), OLDER);
  assert.equal(deltaColor(0.01), NEUTRAL);
  assert.equal(deltaColor(null), NEUTRAL);
});

test('orb colour by state: green from 0.3 younger, amber from 0.3 older, cool blue while building or level', () => {
  assert.equal(orbTone(true, -0.3), 'younger');
  assert.equal(orbTone(true, -4), 'younger');
  assert.equal(orbTone(true, 0.3), 'older');
  assert.equal(orbTone(true, 2.1), 'older');
  assert.equal(orbTone(true, -0.29), 'level');
  assert.equal(orbTone(true, 0.29), 'level');
  assert.equal(orbTone(true, 0), 'level');
  assert.equal(orbTone(false, -3), 'level'); // building, or no birth date
  assert.equal(orbTone(true, null), 'level');
  assert.equal(orbTone(true, NaN), 'level');
  // The hues really are green, amber and blue: G leads for younger, R for older, B for level.
  const [gr, gg, gb] = ORB_PALETTE.younger.base; assert.ok(gg > gr && gg > gb);
  const [or, og, ob] = ORB_PALETTE.older.base; assert.ok(or > og && og > ob);
  const [br, bg, bb] = ORB_PALETTE.level.base; assert.ok(bb > bg && bg > br);
  // Particle budget: capped for 60 fps at the 300 px hero, scaled by area, fewer when dim.
  assert.equal(particleCount(300), ORB.particles.max);
  assert.equal(particleCount(600), ORB.particles.max);
  assert.ok(particleCount(108) < 150 && particleCount(108) >= ORB.particles.min);
  assert.ok(particleCount(300, true) < particleCount(300));
});

test('pace tick scale: 48 ticks, marker ±1 tick, slides between ticks, label clear of the ends', () => {
  assert.equal(TICKS, 48);
  assert.equal(paceFraction(null), 0.5);
  assert.equal(paceFraction(-1), 0);
  assert.equal(paceFraction(3), 1);
  assert.equal(paceFraction(9), 1);
  assert.equal(tickIndex(0), 0);
  assert.equal(tickIndex(1), 47);
  assert.equal(tickIndex(paceFraction(1)), 24); // 1.0x sits at 23.5, which rounds up
  assert.equal(tickIndex(paceFraction(0.5)), 18);
  assert.deepEqual([16, 17, 18, 19, 20].map(i => tickEmphasis(i, 18)), [0, 1, 1, 1, 0]);
  assert.equal(tickEmphasis(18, 17.5), 1);
  assert.equal(tickEmphasis(20, 18.5), 0.5); // easing in as the marker slides toward it
  assert.equal(tickEmphasis(5, null), 0); // building: no marker
  assert.equal(tickLabelLeft(0), 12);
  assert.equal(tickLabelLeft(1), 88);
  assert.equal(tickLabelLeft(0.5), 50);
  assert.equal(tickLabelLeft(null), 50);
});

test('factor state and copy: outperforming at or below -0.3 years, room to improve at or above 0.3', () => {
  assert.equal(factorState(-0.3), 'outperforming');
  assert.equal(factorState(-0.29), 'on_track');
  assert.equal(factorState(0.29), 'on_track');
  assert.equal(factorState(0.3), 'underperforming');
  assert.equal(factorCopy('Daily steps', -1).title, 'Outperforming');
  assert.match(factorCopy('Daily steps', -1).body, /your daily steps\./);
  assert.equal(factorCopy('VO2 max', 1).title, 'Room to improve');
  assert.match(factorCopy('VO2 max', 1).body, /Your VO2 max is adding years to your Health Age/);
  assert.equal(factorCopy('Resting heart rate', 0).title, 'On track');
  assert.equal(inSentence('Hours of sleep'), 'hours of sleep');
  assert.equal(inSentence('Active Zone Minutes'), 'Active Zone Minutes');
});

test('factor bars: segment colour by which end is good, sleep is a band, value position and lit segment', () => {
  assert.equal(segmentGoodness(0, [0, 12000], { kind: 'higher' }), 0);
  assert.equal(segmentGoodness(9, [0, 12000], { kind: 'higher' }), 1);
  assert.equal(segmentGoodness(0, [40, 90], { kind: 'lower' }), 1);
  const sleep = Array.from({ length: 10 }, (_, i) => segmentGoodness(i, [4, 11], { kind: 'band', from: 6, to: 9 }));
  assert.equal(sleep[4], 1); // 7.15 h
  assert.ok(sleep[0] < 0.5 && sleep[9] < 0.5); // 4.35 h and 10.65 h are both poor
  assert.deepEqual(barPosition(6000, [0, 12000]), { at: 0.5, lit: 5 });
  assert.deepEqual(barPosition(20000, [0, 12000]), { at: 1, lit: 9 });
  assert.deepEqual(barPosition(-5, [0, 12000]), { at: 0, lit: 0 });
  assert.equal(yearsValue(-0.61), '−0.6');
  assert.equal(yearsValue(2.04), '2.0');
  assert.equal(yearsValue(0.04), '0.0');
  assert.equal(yearsValue(null), '—');
  assert.equal(contributorValue({ key: 'sleep', value: 7.25 }), '7:15');
  assert.equal(contributorValue({ key: 'steps', value: 8456.4 }), '8,456');
  assert.equal(contributorValue({ key: 'rhr', value: 58.26 }), '58');
  assert.equal(contributorValue({ key: 'vo2', value: 44.26 }), '44.3');
  assert.equal(contributorValue({ key: 'azm', value: null }), '—');
});

test('insight: pace title, biggest boost and biggest lever; none without a result', () => {
  const c = (key, years, included = true) => ({ key, label: '', unit: '', core: true, included, value: 1, weight: 1, ln_hr: 0, years, note: null, source: null });
  const base = {
    state: 'ready', delta_years: -1.2, pace: { state: 'ready', value: 0.8, snapshots: 20, required: 13, label: 'Ojas estimate' },
    contributors: [c('steps', -0.6), c('azm', -1.4), c('rhr', 0.8), c('sleep', 0), c('vo2', null, false)],
  };
  const out = healthAgeInsight(base);
  assert.equal(out.title, 'Aging slower');
  assert.match(out.body, /Pace of Aging is 0\.8x/);
  assert.match(out.body, /biggest boost is Active Zone Minutes, worth 1\.4 years/);
  assert.match(out.body, /Resting heart rate adds the most, 0\.8 years: your biggest lever is 60 bpm or lower/);
  const building = healthAgeInsight({ ...base, pace: { ...base.pace, state: 'building', value: null } });
  assert.equal(building.title, 'Ahead of your age');
  assert.doesNotMatch(building.body, /Pace of Aging/);
  assert.match(healthAgeInsight({ ...base, contributors: [c('steps', -0.6), c('rhr', 0)] }).body, /No factor is adding years/);
  assert.equal(healthAgeInsight({ ...base, state: 'building' }), null);
  assert.equal(healthAgeInsight({ ...base, delta_years: null }), null);
});

test('week switcher: label, back to the last Sunday with data, forward up to the latest', () => {
  assert.equal(weekLabel('2026-12-06'), 'Nov 30 - Dec 6');
  assert.equal(weekLabel('2027-01-03'), 'Dec 28 - Jan 3');
  const point = (date, valid_weeks) => ({ date, valid_weeks, state: 'ready', delta_years: null, health_age: null, chronological_age: null });
  const history = [point('2026-11-22', 0), point('2026-11-29', 3), point('2026-12-06', 5)];
  assert.equal(previousWeek({ as_of: '2026-12-06', history }), '2026-11-29');
  assert.equal(previousWeek({ as_of: '2026-11-29', history }), null); // no data that week
  assert.equal(nextWeek({ as_of: '2026-12-06', latest: '2026-12-06' }), null);
  assert.equal(nextWeek({ as_of: '2026-11-29', latest: '2026-12-06' }), '2026-12-06');
  assert.equal(nextWeek({ as_of: '2026-12-06' }), null); // an older backend without `latest`
  assert.equal(nextUpdateText(1), 'Next update in 1 day');
  assert.equal(nextUpdateText(6), 'Next update in 6 days');
});

test('history chart breaks on building weeks, spans at least four years and places the age line', () => {
  const point = (date, health_age) => ({ date, health_age });
  assert.deepEqual(trendGeometry([point('2026-11-29', null)], 30, 340, 200).line, []);
  const g = trendGeometry([point('2026-10-25', 29), point('2026-11-01', null), point('2026-11-08', 28.5), point('2026-11-15', 28)], 30, 340, 200);
  assert.equal(g.line.length, 2);
  assert.equal(g.area.length, 2);
  assert.equal(g.dots.length, 3);
  assert.ok(g.max - g.min >= 4);
  assert.ok(g.dots[0].y < g.dots[2].y); // older is higher on the chart
  assert.ok(g.reference.y < g.dots[0].y); // your age (30) sits above every value
  assert.deepEqual(g.xTicks.map(t => t.label), ['Nov']);
  assert.equal(g.average, 28.5);
});

test('seed form: empty pairs skipped, half pairs and inverted ranges rejected', () => {
  const empty = { hrv: { low: '', high: '' }, rhr: { low: '', high: '' }, respiratory_rate: { low: '', high: '' } };
  assert.deepEqual(parseSeedForm(empty), { error: 'Enter at least one range.' });
  assert.deepEqual(parseSeedForm({ ...empty, hrv: { low: '30', high: '60' } }), { ranges: { hrv: { low: 30, high: 60 } } });
  assert.match(parseSeedForm({ ...empty, rhr: { low: '50', high: '' } }).error, /both ends/);
  assert.match(parseSeedForm({ ...empty, rhr: { low: '60', high: '50' } }).error, /below the high end/);
  assert.match(parseSeedForm({ ...empty, respiratory_rate: { low: '2', high: '16' } }).error, /5–40/);
});
