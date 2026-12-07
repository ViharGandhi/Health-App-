import test from 'node:test';
import assert from 'node:assert/strict';
import { clockLabel, curvePath, durationLabel, periodLabel, recoveryBandColor, signed } from './featureFormat.ts';

test('bedtimes are local clock times from the wake day midnight, wrapping the evening before', () => {
  assert.equal(clockLabel(-60), '11:00 PM');
  assert.equal(clockLabel(-75.4), '10:45 PM');
  assert.equal(clockLabel(0), '12:00 AM');
  assert.equal(clockLabel(390), '6:30 AM');
  assert.equal(clockLabel(720), '12:00 PM');
  assert.equal(clockLabel(1440 + 15), '12:15 AM');
});

test('durations and signed changes', () => {
  assert.equal(durationLabel(474), '7h 54m');
  assert.equal(durationLabel(45), '45m');
  assert.equal(durationLabel(null), '—');
  assert.equal(signed(3.4), '+3');
  assert.equal(signed(-2.46, 1), '−2.5');
  assert.equal(signed(-0.2), '0');
  assert.equal(signed(undefined), '—');
});

test('curve paths break at gaps', () => {
  assert.equal(curvePath([100, 50, null, 0], 30, 10), 'M0.0 0.0L10.0 5.0M30.0 10.0');
  assert.equal(curvePath([null, null], 10, 10), '');
});

test('period labels and recovery bands', () => {
  assert.equal(periodLabel('week', '2026-11-23', '2026-11-29'), 'Nov 23 – Nov 29, 2026');
  assert.equal(periodLabel('week', '2025-12-29', '2026-01-04'), 'Dec 29, 2025 – Jan 4, 2026');
  assert.equal(periodLabel('month', '2026-11-01', '2026-11-30'), 'November 2026');
  assert.equal(recoveryBandColor(33.9), '#FF0026');
  assert.equal(recoveryBandColor(66), '#FFDE00');
  assert.equal(recoveryBandColor(67), '#00E82D');
});

test('ordinals', async () => {
  const { ordinal } = await import('./featureFormat.ts');
  assert.deepEqual([1, 2, 3, 4, 11, 12, 13, 21, 22, 63, 72.4, 100].map(ordinal),
    ['1st', '2nd', '3rd', '4th', '11th', '12th', '13th', '21st', '22nd', '63rd', '72nd', '100th']);
});
