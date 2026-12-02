// Gift-catalogue guard: stale ids must fail loudly, re-priced ids log once.
//
//   node --test bridge/tests/catalogue.mjs

import { test } from 'node:test';
import assert from 'node:assert/strict';

import { CATALOGUE, verifyGiftIds, checkGiftDiamonds } from '../catalogue.mjs';

test('every configured gift id resolves against the snapshot', () => {
  const lines = [];
  const { missing } = verifyGiftIds([
    { name: 'Rose', id: 5655 },
    { name: 'Heart Me', id: 7934 },
    { name: 'Heart Me Flex', id: 10802 },
    { name: 'Money Gun', id: 7168 },
    { name: 'Future Encounter', id: 10668 },
  ], (line) => lines.push(line));
  assert.deepEqual(missing, []);
  assert.ok(lines.some((l) => /Future Encounter, 1500 diamonds/.test(l)), lines.join('\n'));
});

test('an id absent from the snapshot produces the loud line and is returned', () => {
  const lines = [];
  const { missing } = verifyGiftIds([{ name: 'Ghost', id: 9978 }], (line) => lines.push(line));
  assert.deepEqual(missing, ['Ghost (9978)']);
  assert.ok(
    lines.some((l) => l === `gift id 9978 UNRESOLVED in catalogue snapshot of ${CATALOGUE.snapshot_date}` +
      ' — this gift will do nothing'),
    lines.join('\n')
  );
});

test('a diamond mismatch logs once and does not spam', () => {
  const lines = [];
  const log = (line) => lines.push(line);
  checkGiftDiamonds(7934, 5, log);
  checkGiftDiamonds(7934, 5, log);
  checkGiftDiamonds(7934, 7, log);
  assert.equal(lines.length, 1, lines.join('\n'));
  assert.match(lines[0], /7934 diamond_count 5 disagrees with snapshot \(1\)/);
});

test('a matching diamond count and an unknown id stay quiet', () => {
  const lines = [];
  const log = (line) => lines.push(line);
  checkGiftDiamonds(5655, 1, log);
  checkGiftDiamonds(424242, 3, log);
  assert.deepEqual(lines, []);
});
