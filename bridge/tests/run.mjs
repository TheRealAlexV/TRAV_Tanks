// Credit ledger + seating tests. Runs both ways:
//   node tests/run.mjs
//   node --test tests/
// Zero dependencies: node:test / node:assert only.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { spawn } from 'node:child_process';

import { open } from '../store.mjs';
import { Ledger } from '../credits.mjs';
import { Seats } from '../seats.mjs';
import { CAP, HEART_ME_GIFT_ID, HEART_ME_TURNS, SEAT_TURNS } from '../config.mjs';

const ROOT = '/tmp/opencode/tanktok-tests';
mkdirSync(ROOT, { recursive: true });

let seq = 0;
function freshDb() {
  const dir = mkdtempSync(join(ROOT, 'case-'));
  return { dir, path: join(dir, 'tanktok.db'), cleanup: () => rmSync(dir, { recursive: true, force: true }) };
}

function gift(ledger, id, userId, coins, giftId = 5655) {
  return ledger.applyGift({ id, user_id: userId, gift_id: giftId, coins });
}

test('1. a 1-coin gift seats a new viewer with exactly 1 turn', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  const res = gift(ledger, 'g1', 'viewer-1', 1);
  assert.equal(res.status, 'credited');
  assert.equal(res.seated, true);
  assert.ok(res.team === 'A' || res.team === 'B');
  assert.equal(ledger.balance('viewer-1', 'coins'), 1);
  console.log(`   seated on ${res.team} with ${ledger.balance('viewer-1')} turn`);
  store.close();
  db.cleanup();
});

test('2. later gifts: 3 coins = 1 turn, 99 coins caps at 10 (not 33)', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  gift(ledger, 'g1', 'v', 1); // seat
  gift(ledger, 'g2', 'v', 3);
  assert.equal(ledger.balance('v'), 2, 'seat + 1 = 2');
  gift(ledger, 'g3', 'v', 99);
  assert.equal(ledger.balance('v'), CAP, 'capped at 10, not 35');
  console.log(`   after 3 coins: 2, after 99 coins: ${ledger.balance('v')}`);
  store.close();
  db.cleanup();
});

test('3. Heart Me gives +2 and cannot exceed the cap', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  gift(ledger, 'g1', 'hm', 1); // seat, 1 turn
  ledger.applyGift({ id: 'g2', user_id: 'hm', gift_id: HEART_ME_GIFT_ID, coins: 1 });
  assert.equal(ledger.balance('hm'), 3);

  const store2 = open(join(db.dir, 'second.db'));
  const ledger2 = new Ledger(store2);
  gift(ledger2, 'h1', 'hm2', 1);
  // bank 9 turns with a 27-coin gift, then Heart Me -> cap
  gift(ledger2, 'h2', 'hm2', 27);
  assert.equal(ledger2.balance('hm2'), CAP);
  ledger2.applyGift({ id: 'h3', user_id: 'hm2', gift_id: HEART_ME_GIFT_ID, coins: 1 });
  assert.equal(ledger2.balance('hm2'), CAP, 'Heart Me never exceeds cap');
  console.log(`   Heart Me: 1+2=3, and 10 stays ${ledger2.balance('hm2')}`);
  store.close();
  store2.close();
  db.cleanup();
});

test('3b. all three seat triggers seat and pay exactly one seat turn', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);

  // Trigger 1: any gift worth 1 coin or more (this is Rose, 1 coin, id 5655).
  const byGift = ledger.applyGift({ id: 's1', user_id: 'seat-gift', gift_id: 5655, coins: 1 });
  assert.equal(byGift.seated, true, 'a 1-coin gift seats');
  assert.equal(ledger.get('seat-gift').team !== null, true, 'the 1-coin gifter has a team');
  assert.equal(ledger.balance('seat-gift'), SEAT_TURNS, 'seating by gift grants exactly 1 turn');

  // Trigger 2: a follow.
  const byFollow = ledger.applyFollow('seat-follow');
  assert.equal(byFollow.seated, true, 'a follow seats');
  assert.equal(ledger.get('seat-follow').team !== null, true, 'the follower has a team');
  assert.equal(ledger.balance('seat-follow'), SEAT_TURNS, 'seating by follow grants exactly 1 turn');
  // TikBox re-sends follow frames on reconnect: never a second turn.
  assert.equal(ledger.applyFollow('seat-follow').status, 'duplicate');
  assert.equal(ledger.balance('seat-follow'), SEAT_TURNS, 'a replayed follow pays nothing');

  // Trigger 3: Heart Me (its own +2 rides on top of the 1 seat turn, PLAN 5.2).
  const byHeart = ledger.applyGift({ id: 's2', user_id: 'seat-heart', gift_id: HEART_ME_GIFT_ID, coins: 1 });
  assert.equal(byHeart.seated, true, 'a Heart Me seats');
  assert.equal(ledger.get('seat-heart').team !== null, true, 'the Heart Me gifter has a team');
  assert.equal(ledger.balance('seat-heart'), SEAT_TURNS + HEART_ME_TURNS,
    'seat grants 1 turn; Heart Me adds its own 2');

  // An already-seated viewer who follows is not re-seated and is not paid again,
  // exactly like a 1-coin gift to a seated viewer.
  const before = ledger.balance('seat-gift');
  const seatedFollow = ledger.applyFollow('seat-gift');
  assert.equal(seatedFollow.seated, false);
  assert.equal(ledger.balance('seat-gift'), before);

  console.log(`   seat turns: gift=${SEAT_TURNS} follow=${SEAT_TURNS} heart=${SEAT_TURNS}+${HEART_ME_TURNS}`);
  store.close();
  db.cleanup();
});


test('4. spending at zero returns false and never goes negative', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  gift(ledger, 'g1', 'sp', 1); // 1 turn
  assert.equal(ledger.spend('sp', 'coins'), true);
  assert.equal(ledger.balance('sp'), 0);
  assert.equal(ledger.spend('sp', 'coins'), false);
  assert.equal(ledger.spend('sp', 'coins'), false);
  assert.equal(ledger.balance('sp'), 0);
  assert.equal(ledger.spend('never-seen', 'coins'), false);
  console.log('   spend x1 true, then false, balance stays 0');
  store.close();
  db.cleanup();
});

test('5. nextPlayer skips a viewer with no credits and returns null when empty', () => {
  const db = freshDb();
  const store = open(db.path);
  const seats = new Seats(store);
  store.putBalance('broke', { coins: 0, likes: 0, seated_at: 1, team: 'A' });
  store.putBalance('rich', { coins: 2, likes: 0, seated_at: 2, team: 'A' });

  assert.equal(seats.nextPlayer('A'), 'rich');
  assert.equal(seats.nextPlayer('B'), null);

  const ledger = new Ledger(store, { seats });
  assert.equal(ledger.spend('rich', 'coins'), true);
  assert.equal(seats.nextPlayer('A'), 'rich');
  assert.equal(ledger.spend('rich', 'coins'), true);
  assert.equal(seats.nextPlayer('A'), null, 'team has no credits left');
  console.log('   skipped broke viewer, then null once rich was empty');
  store.close();
  db.cleanup();
});

test('6. seating balances: 6 viewers land 3/3, the 7th joins the smaller side', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  const seats = new Seats(store);
  for (let i = 1; i <= 6; i++) gift(ledger, `g${i}`, `viewer-${i}`, 1);
  assert.deepEqual(seats.counts(), { A: 3, B: 3 });
  const counts6 = seats.counts();
  gift(ledger, 'g7', 'viewer-7', 1);
  const counts7 = seats.counts();
  assert.equal(counts7.A + counts7.B, 7);
  assert.equal(Math.abs(counts7.A - counts7.B), 1, '7th keeps teams within one');
  // 7th went to the alternated side; the 8th must go to the now-smaller side.
  const smaller = counts7.A < counts7.B ? 'A' : 'B';
  gift(ledger, 'g8', 'viewer-8', 1);
  assert.equal(ledger.get('viewer-8').team, smaller);
  console.log(`   after 6: ${JSON.stringify(counts6)}, 7th team=${ledger.get('viewer-7').team}`);
  store.close();
  db.cleanup();
});

test('7. the same gift event id applied twice credits once', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  const ev = { id: 'evt-42', user_id: 'dup', gift_id: 5655, coins: 9 };
  const first = ledger.applyGift(ev);
  assert.equal(first.status, 'credited');
  assert.equal(ledger.balance('dup'), 3); // seat: 1 + floor((9-1)/3) = 3
  const second = ledger.applyGift(ev);
  assert.equal(second.status, 'duplicate');
  assert.equal(ledger.balance('dup'), 3);
  console.log('   second application returned duplicate, balance unchanged');
  store.close();
  db.cleanup();
});

test('8. FFA like currency: 5 likes = 5 credits, capped at 10', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store, { ffa: true });
  const first = ledger.applyLikes('liker', 5);
  assert.equal(first.likes, 5);
  assert.equal(ledger.balance('liker', 'likes'), 5);
  const second = ledger.applyLikes('liker', 20);
  assert.equal(ledger.balance('liker', 'likes'), CAP);
  assert.equal(second.added, 5);
  assert.equal(ledger.balance('liker', 'coins'), 0, 'like credits do not touch coins');
  console.log(`   likes: 5 -> ${CAP} capped; coins untouched`);
  store.close();
  db.cleanup();
});

test('8c. FFA: one like seats a new viewer with one like credit', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store, { ffa: true });
  const res = ledger.applyLikes('liker', 1);
  assert.equal(res.status, 'credited');
  assert.equal(res.seated, true);
  assert.ok(res.team === 'A' || res.team === 'B');
  assert.equal(ledger.balance('liker', 'likes'), 1);
  assert.equal(ledger.get('liker').seated_at != null, true, 'a seat row is written');
  console.log(`   ffa like: seated on ${res.team} with ${res.likes} like`);
  store.close();
  db.cleanup();
});

test('8b. normal mode: a like seats nobody and credits nothing', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store); // ffa defaults to false
  const res = ledger.applyLikes('liker', 5);
  assert.equal(res.status, 'ignored');
  assert.equal(res.seated, false);
  assert.equal(res.added, 0);
  assert.equal(ledger.get('liker').seated_at, null, 'no seat row is written');
  assert.equal(ledger.get('liker').team, null);
  assert.equal(ledger.balance('liker', 'likes'), 0, 'no like credit');
  assert.equal(ledger.balance('liker', 'coins'), 0, 'no coin credit');
  console.log('   normal mode like: no seat, no credit');
  store.close();
  db.cleanup();
});

test('9. restart persistence: reopen returns identical balances', () => {
  const db = freshDb();
  let store = open(db.path);
  let ledger = new Ledger(store, { ffa: true });
  gift(ledger, 'p1', 'keeper', 6); // seat: 1 + floor((6-1)/3) = 2
  gift(ledger, 'p1b', 'keeper', 6); // later gift: 6/3 = 2 -> 4
  ledger.applyLikes('keeper', 4);
  const before = ledger.get('keeper');

  store.close();
  store = open(db.path);
  ledger = new Ledger(store, { ffa: true });
  const after = ledger.get('keeper');
  assert.deepEqual(after, before);
  assert.equal(after.coins, 4);
  assert.equal(after.likes, 4);

  // alternation state also survives
  const seatsBefore = store.getMeta('seat:next_side');
  store.close();
  store = open(db.path);
  const seats = new Seats(store);
  assert.equal(store.getMeta('seat:next_side'), seatsBefore);
  assert.equal(seats.counts().A + seats.counts().B, 1);
  console.log(`   reopening kept ${JSON.stringify(after)} and seat alternation state`);
  store.close();
  db.cleanup();
});

test('10. a killed writer does not lose committed balances', async () => {
  const db = freshDb();
  const storeUrl = pathToFileURL(join(import.meta.dirname, '..', 'store.mjs')).href;
  const code = `
    import { open } from ${JSON.stringify(storeUrl)};
    const s = open(process.env.STORE_PATH);
    s.putBalance('crash-1', { coins: 7, likes: 2, seated_at: 123, team: 'A' });
    console.log('committed');
    setInterval(() => {}, 1000);
  `;
  const child = spawn(process.execPath, ['--input-type=module', '-e', code], {
    env: { ...process.env, STORE_PATH: db.path },
    stdio: ['ignore', 'pipe', 'pipe'],
  });

  await new Promise((resolve, reject) => {
    let out = '';
    child.stdout.on('data', (d) => {
      out += d;
      if (out.includes('committed')) resolve();
    });
    child.on('error', reject);
    child.on('exit', () => reject(new Error(`child exited before commit: ${out}`)));
    setTimeout(() => reject(new Error('timeout waiting for commit')), 10000);
  });
  child.kill('SIGKILL');
  await new Promise((resolve) => child.on('exit', resolve));

  const reopened = open(db.path);
  const row = reopened.getBalance('crash-1');
  assert.ok(row, 'row survives a killed writer (WAL left uncheckpointed)');
  assert.equal(row.coins, 7);
  assert.equal(row.likes, 2);
  assert.equal(row.team, 'A');
  reopened.close();
  console.log(`   reopened after SIGKILL: ${JSON.stringify(row)}`);
  db.cleanup();
});

test('11. first gift scales: 1 + floor((coins - 1) / 3)', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  const firstGiftTurns = (userId, coins, giftId = 5655) => {
    gift(ledger, `first-${userId}`, userId, coins, giftId);
    return ledger.balance(userId);
  };
  assert.equal(firstGiftTurns('one', 1), 1);
  assert.equal(firstGiftTurns('four', 4), 2);
  assert.equal(firstGiftTurns('ninetynine', 99), CAP, '1 + 32 = 33, capped at 10');
  assert.equal(firstGiftTurns('heart', 1, HEART_ME_GIFT_ID), 3, 'seat 1 + Heart Me 2');
  assert.equal(firstGiftTurns('thousand', 1000), CAP, '334 capped at 10');
  const seats = new Seats(store);
  for (const u of ['one', 'four', 'ninetynine', 'heart', 'thousand']) {
    assert.ok(ledger.get(u).team, `${u} was seated`);
  }
  console.log(`   first gift: 1->1, 4->2, 99->${CAP}, HeartMe->3, 1000->${CAP}`);
  store.close();
  db.cleanup();
});
