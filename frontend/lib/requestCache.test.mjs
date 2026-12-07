import test from 'node:test';
import assert from 'node:assert/strict';
import { RequestCache } from './requestCache.ts';

test('duplicate in-flight reads share one request and different settings stay separate', async () => {
  const cache = new RequestCache();
  let calls = 0;
  const fetcher = async () => ++calls;
  assert.deepEqual(await Promise.all([cache.get('age22', fetcher), cache.get('age22', fetcher)]), [1, 1]);
  assert.equal(await cache.get('age23', fetcher), 2);
});

test('a settled read is not reused, and a failed one can retry', async () => {
  const cache = new RequestCache();
  let calls = 0;
  assert.equal(await cache.get('a', async () => ++calls), 1);
  assert.equal(await cache.get('a', async () => ++calls), 2);
  await assert.rejects(cache.get('b', async () => { throw Error('offline'); }));
  assert.equal(await cache.get('b', async () => 'ok'), 'ok');
});

test('after clear a late previous request is not shared with new reads', async () => {
  const cache = new RequestCache();
  let finish;
  const old = cache.get('same', () => new Promise(resolve => { finish = resolve; }));
  cache.clear();
  assert.equal(await cache.get('same', async () => 'new account'), 'new account');
  finish('old account');
  assert.equal(await old, 'old account');
  assert.equal(await cache.get('same', async () => 'fresh'), 'fresh');
});
