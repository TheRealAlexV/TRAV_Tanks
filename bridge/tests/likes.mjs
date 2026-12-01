// Like batching (S1): a storm must not become one fsync per like.
//   node --test bridge/tests/likes.mjs

import { test } from 'node:test';
import assert from 'node:assert/strict';

import { LikeBank } from '../likes.mjs';

class CountingLedger {
  constructor() {
    this.writes = 0;
    this.seen = new Map();
  }
  applyLikes(id, n) {
    this.writes += 1;
    const key = String(id);
    this.seen.set(key, (this.seen.get(key) ?? 0) + n);
  }
}

class CountingStore {
  constructor() {
    this.writes = 0;
    this.meta = new Map();
  }
  getMeta(key) {
    return this.meta.get(key) ?? null;
  }
  setMeta(key, value) {
    this.writes += 1;
    this.meta.set(key, value);
  }
}

test('S1: 500 likes in one tick are one batched balance write + one meta write', () => {
  const ledger = new CountingLedger();
  const store = new CountingStore();
  const bank = new LikeBank({ ledger, store, limit: 1000 });

  for (let n = 0; n < 500; n += 1) bank.add('viewer-1', 1);
  assert.equal(ledger.writes, 0, 'no balance write per event');
  assert.equal(store.writes, 0, 'no meta write per event');

  bank.flush();
  assert.equal(ledger.writes, 1, 'one applyLikes for the whole storm');
  assert.equal(store.writes, 1, 'one likes:total write');
  assert.equal(ledger.seen.get('viewer-1'), 500);
  assert.equal(store.meta.get('likes:total'), '500');
  assert.equal(bank.flushes, 1);

  // A second tick with nothing banked touches nothing.
  bank.flush();
  assert.equal(ledger.writes, 1);
  assert.equal(store.writes, 1);
});

test('S1: several viewers are one balance write each, still one meta write', () => {
  const ledger = new CountingLedger();
  const store = new CountingStore();
  const bank = new LikeBank({ ledger, store, limit: 1000 });
  for (let n = 0; n < 300; n += 1) bank.add(`v${n % 3}`, 1);
  bank.flush();
  assert.equal(ledger.writes, 3, 'one per distinct viewer, not per event');
  assert.equal(store.writes, 1, 'total still written once');
});

test('S1: Special Rounds cross exactly once at each 1,000 boundary', () => {
  const ledger = new CountingLedger();
  const store = new CountingStore();
  const at = [];
  const bank = new LikeBank({ ledger, store, limit: 1000, onSpecial: (a) => at.push(a) });

  bank.add('v', 999);
  bank.flush();
  assert.deepEqual(at, []);

  bank.add('v', 1);
  bank.flush();
  assert.deepEqual(at, [1000]);

  bank.add('v', 2000);
  bank.flush();
  assert.deepEqual([...at].sort((a, b) => a - b), [1000, 2000, 3000]);
});
