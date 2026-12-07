import test from 'node:test';
import assert from 'node:assert/strict';
import { backfillProgress, changedSince, lastSyncedAt, syncProblem } from './syncStatus.ts';

const base = { enabled: true, connected: true, revoked: false, missing_scopes: [], types: [], running: false,
  last_run_at: null, last_success_at: null, last_error: null, last_changed_at: null };
const type = (name, done, total, success = null) => ({ type: name, synced_through: null, backfill_days_done: done,
  backfill_days_total: total, last_attempt_at: null, last_success_at: success, last_error: null });

test('backfill progress is the slowest unfinished type with the longest backfill; null once all are done', () => {
  const status = { ...base, types: [type('sleep', 180, 180), type('heart-rate', 42, 180), type('steps', 90, 180),
    type('activity-level', 3, 14), type('height', null, null)] };
  assert.deepEqual(backfillProgress(status), { done: 42, total: 180 });
  assert.deepEqual(backfillProgress({ ...base, types: [type('sleep', 180, 180), type('activity-level', 3, 14)] }),
    { done: 3, total: 14 });
  assert.equal(backfillProgress({ ...base, types: [type('sleep', 180, 180)] }), null);
});

test('last synced is the newest success from the worker (ms) or any type (ISO)', () => {
  const status = { ...base, last_success_at: Date.parse('2026-12-07T10:00:00Z'),
    types: [type('sleep', 0, 0, '2026-12-07T10:05:00Z'), type('steps', 0, 0, null)] };
  assert.equal(lastSyncedAt(status), Date.parse('2026-12-07T10:05:00Z'));
  assert.equal(lastSyncedAt(base), null);
});

test('pages reload only after a run brought new data since the last status seen', () => {
  assert.equal(changedSince(null, { ...base, last_changed_at: 5 }), false);  // first look: pages load anyway
  assert.equal(changedSince({ ...base, last_changed_at: 5 }, { ...base, last_changed_at: 5 }), false);
  assert.equal(changedSince({ ...base, last_changed_at: 5 }, { ...base, last_changed_at: 9 }), true);
  assert.equal(changedSince({ ...base }, { ...base, last_changed_at: 9 }), true);
  assert.equal(changedSince({ ...base }, { ...base }), false);
});

test('a failed finished run or a revoked grant is a sync problem; a running one is not yet', () => {
  assert.equal(syncProblem({ ...base, last_error: '[google] sleep: http_503' }), true);
  assert.equal(syncProblem({ ...base, last_error: 'x', running: true }), false);
  assert.equal(syncProblem({ ...base, revoked: true }), true);
  assert.equal(syncProblem({ ...base, enabled: false, revoked: true }), false);
  assert.equal(syncProblem(base), false);
});
