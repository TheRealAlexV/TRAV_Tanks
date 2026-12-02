// Regressions for the live re-review findings. Every test here fails on
// 83a4adc and passes on the fix branch.
//
//   node --test bridge/tests/rereview.mjs

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';

import * as turnMod from '../turn.mjs';
import { Ledger } from '../credits.mjs';
import { Seats } from '../seats.mjs';
import { open } from '../store.mjs';
import { CAP, FUTURE_ENCOUNTER_GIFT_ID, STEAL_COINS } from '../config.mjs';

const { TurnEngine } = turnMod;

const ROOT = '/tmp/opencode';

function freshDb() {
  const dir = mkdtempSync(join(ROOT, 'rereview-case-'));
  return { dir, path: join(dir, 'tanktok.db'), cleanup: () => rmSync(dir, { recursive: true, force: true }) };
}

class FakeLedger {
  constructor({ balances = {}, likes = {}, teams = {}, rows = [] } = {}) {
    this.bal = new Map(Object.entries(balances));
    this.likesBal = new Map(Object.entries(likes));
    this.teams = { ...teams };
    this.rows = rows;
    this.spends = [];
  }
  get(userId) {
    const id = String(userId);
    return { user_id: id, coins: this.bal.get(id) ?? 0, likes: this.likesBal.get(id) ?? 0, team: this.teams[id] ?? null };
  }
  balance(userId, currency = 'coins') {
    const map = currency === 'likes' ? this.likesBal : this.bal;
    return map.get(String(userId)) ?? 0;
  }
  spend(userId, currency = 'coins') {
    const id = String(userId);
    const map = currency === 'likes' ? this.likesBal : this.bal;
    const n = map.get(id) ?? 0;
    if (n <= 0) return false;
    map.set(id, n - 1);
    this.spends.push([id, currency]);
    return true;
  }
}

class FakeSeats {
  constructor(ledger, rows) { this.ledger = ledger; this.rows = rows; }
  roster() {
    return this.rows.map((r) => ({ user_id: r.user_id, team: r.team, coins: this.ledger.balance(r.user_id), likes: 0 }));
  }
  nextPlayer(team, roster = this.roster(), currency = 'coins') {
    return roster.find((r) => r.team === team && Number(r[currency] ?? 0) > 0)?.user_id ?? null;
  }
}

function makeEngine({ balances = {}, likes = {}, teams = {}, rows = [], config = {} } = {}) {
  let clock = 0;
  const commands = [];
  const events = [];
  const ledger = new FakeLedger({ balances, likes, teams, rows });
  const seats = new FakeSeats(ledger, rows);
  const eng = new TurnEngine({
    ledger,
    seats,
    now: () => clock,
    config,
    onCommand: (i, msg) => { commands.push({ i, ...msg }); return true; },
    onEvent: (name, data = {}) => events.push({ name, ...data }),
  });
  return {
    eng, ledger, seats, commands, events,
    at: (ms) => { clock = ms; },
    named: (name) => events.filter((e) => e.name === name),
  };
}

const AIMING_A = { phase: 'AIMING', turn: 0, round: 1 };

// --- 1. a paid steal is queued, delivered, or visibly refunded -------------

test('1a. Future Encounter between turns is queued and fires on the buyer\'s next turn', () => {
  const h = makeEngine({ balances: { bob: 3 }, teams: { bob: 'A', amy: 'B' }, rows: [{ user_id: 'bob', team: 'A' }, { user_id: 'amy', team: 'B' }] });
  assert.equal(h.eng.running, false, 'no turn is running (gifts land between turns constantly)');

  const paid = h.eng.purchaseSteal('amy', { purchaseId: 'fe-1' });
  assert.equal(paid.queued, true);
  assert.equal(h.eng.pendingSteals.size, 1);
  assert.equal(h.named('steal_queued').length, 1, 'the viewer gets a queued event');
  assert.equal(h.eng.stealing, null, 'nothing was applied yet');

  h.eng.start('A');                       // the next turn the buyer can use
  assert.equal(h.eng.stealing?.stealer, 'amy', 'the queued steal took the turn');
  assert.equal(h.eng.pendingSteals.size, 0);
  assert.equal(h.named('steal_delivered').at(-1).purchaseId, 'fe-1');
});

test('1b. an unseated buyer is queued (not lost) and fires once seated', () => {
  const h = makeEngine({ balances: { bob: 3 }, teams: { bob: 'A' }, rows: [{ user_id: 'bob', team: 'A' }] });
  assert.equal(h.eng.purchaseSteal('amy', { purchaseId: 'fe-2' }).queued, true, 'unseated is temporary, not a refusal');
  h.eng.start('A');
  assert.equal(h.eng.stealing, null, 'still unseated: no steal yet');
  assert.equal(h.eng.pendingSteals.size, 1, 'the purchase is still held');

  h.ledger.teams.amy = 'B';
  h.ledger.bal.set('amy', 3);
  h.seats.rows.push({ user_id: 'amy', team: 'B' });
  h.eng.start('A');
  assert.equal(h.eng.stealing?.stealer, 'amy');
  assert.equal(h.eng.pendingSteals.size, 0);
});

test('1c. a buyer on the acting team is queued for the next opposing turn', () => {
  const h = makeEngine({ balances: { amy: 3, bob: 3 }, teams: { amy: 'B', bob: 'A' }, rows: [{ user_id: 'amy', team: 'B' }, { user_id: 'bob', team: 'A' }] });
  h.eng.start('B');                       // amy's own team is acting
  assert.equal(h.eng.purchaseSteal('amy', { purchaseId: 'fe-3' }).queued, true);
  assert.equal(h.eng.stealing, null, 'a teammate cannot hijack their own tank');
  h.eng.start('A');                       // the next turn is stealable
  assert.equal(h.eng.stealing?.stealer, 'amy');
});

test('1d. the per-match cap is a refusal the bridge refunds, never a silent drop', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  // bob holds team A's turns and can pay; amy sits on B and buys the steals.
  store.putBalance('bob', { coins: 3, likes: 0, seated_at: 1, team: 'A' });
  store.putBalance('amy', { coins: 0, likes: 0, seated_at: 1, team: 'B' });
  const seats = new Seats(store);
  const events = [];
  const eng = new TurnEngine({
    ledger,
    seats,
    now: () => 0,
    onCommand: () => true,
    onEvent: (name, data = {}) => events.push({ name, ...data }),
  });

  // Buy through the real gift path (applyGift -> purchaseSteal, exactly what
  // onGift does) on three separate turns. The cap is per MATCH, so a turn
  // change must not hand the counter back: the fourth purchase is refused.
  const buy = (n) => {
    const purchaseId = `fe-4-${n}`;
    const paid = ledger.applyGift({
      id: purchaseId, user_id: 'amy', gift_id: FUTURE_ENCOUNTER_GIFT_ID, coins: STEAL_COINS,
    });
    assert.equal(paid.purchase, 'steal', 'the gift is the purchase');
    eng.start('A');                       // the next turn in the same match
    return eng.purchaseSteal('amy', { purchaseId });
  };

  for (let n = 1; n <= 3; n += 1) {
    assert.equal(buy(n).delivered, true, `steal ${n} is delivered on turn ${n}`);
  }
  const refused = buy(4);
  assert.equal(refused.refused, 'limit', 'the counter is per match, not per turn');
  assert.equal(eng.steals.get('amy'), 3);
  assert.equal(eng.pendingSteals.size, 0, 'queuing would be a lie: the cap is permanent for the match');
  store.close();
  db.cleanup();
});

test('1e. a queued steal expires on wall clock and emits a refund event', () => {
  const h = makeEngine({ config: { pendingStealMs: 100 } });
  assert.equal(turnMod.PENDING_STEAL_MS, 180_000, 'three minutes: two rounds, including a rose-extended turn');
  h.eng.purchaseSteal('amy', { purchaseId: 'fe-5' });
  h.at(99);
  h.eng.tick(null, { connected: true });
  assert.equal(h.eng.pendingSteals.size, 1, 'not before the window');
  h.at(101);
  h.eng.tick(null, { connected: true });
  assert.equal(h.eng.pendingSteals.size, 0);
  const gone = h.named('steal_expired').at(-1);
  assert.equal(gone.purchaseId, 'fe-5');
  assert.equal(gone.reason, 'expired');
});

test('1f. the purchase id is not consumed until delivery', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  const event = { id: 'fe-id', user_id: 'amy', gift_id: FUTURE_ENCOUNTER_GIFT_ID, diamond_count: STEAL_COINS };
  const first = ledger.applyGift(event);
  assert.equal(first.purchase, 'steal');
  assert.equal(ledger.seen.has('fe-id'), false, 'the id must survive an undelivered purchase');
  assert.equal(ledger.applyGift(event).status, 'duplicate', 'a retry while queued must not buy twice');

  ledger.confirmPurchase('fe-id');
  assert.equal(ledger.applyGift(event).status, 'duplicate', 'after delivery it is spent');
  store.close();

  // Persisted dedupe: a bridge restart must not re-queue a delivered steal.
  const store2 = open(db.path);
  const restarted = new Ledger(store2);
  assert.equal(restarted.applyGift(event).status, 'duplicate');
  store2.close();
  db.cleanup();
});

test('1g. a refund seats and pays the buyer, exactly once', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  const refund = ledger.refundSteal('amy');
  assert.equal(refund.added, CAP);
  assert.equal(refund.seated, true, 'an unseated buyer is made playable');
  assert.equal(ledger.balance('amy'), CAP);
  const row = ledger.get('amy');
  assert.equal(row.team != null, true);
  store.close();
  db.cleanup();
});

// --- 5. an unconfirmed fire sends the forfeit -------------------------------

test('5. an unconfirmed fire forfeits instead of leaving a dead AIMING turn', () => {
  const h = makeEngine({ balances: { alice: 3, bob: 3 }, teams: { alice: 'A', bob: 'B' }, rows: [{ user_id: 'alice', team: 'A' }, { user_id: 'bob', team: 'B' }] });
  // The user's fire never acknowledges; every watchdog command does.
  let hung = false;
  h.eng.onCommand = (i, msg) => {
    h.commands.push({ i, ...msg });
    if (msg.t === 'fire' && !hung) { hung = true; return new Promise(() => {}); }
    return true;
  };
  h.eng.start('A');
  h.eng.tick(AIMING_A, { connected: true, stateAt: 0 });
  h.eng.feed('alice', 'fire');
  assert.equal(h.eng.pendingFire != null, true);

  h.at(10_000);                          // past fireConfirmMs
  h.eng.tick(AIMING_A, { connected: true, stateAt: 10_000 });
  const shots = h.commands.filter((c) => c.t === 'fire');
  assert.ok(shots.length >= 2, `a forfeit fire was sent (got ${shots.length} fire command(s))`);
  assert.ok(h.commands.some((c) => c.t === 'aim' && c.a === 2), 'the forfeit aims down');
  assert.ok(h.commands.some((c) => c.t === 'power' && c.p === 10), 'the forfeit uses minimum power');
  assert.equal(h.named('turn_ended').some((e) => e.reason === 'fire_unconfirmed'), true);
});

// --- 7. steal affordability uses the captured turn currency ----------------

test('7. an ffa toggle mid-turn does not change what a steal costs', () => {
  const h = makeEngine({
    balances: { amy: 0, bob: 3 },
    likes: { amy: 5 },
    teams: { amy: 'B', bob: 'A' },
    rows: [{ user_id: 'amy', team: 'B' }, { user_id: 'bob', team: 'A' }],
    config: { currency: 'coins' },
  });
  h.eng.start('A');
  h.eng.cfg.currency = 'likes';          // operator flips FFA mid-turn
  assert.equal(h.eng.steal('amy'), false, 'the turn was bought in coins and amy has none');
  assert.equal(h.named('steal_refused').at(-1).reason, 'broke');
});

// --- 8. no id means no credit ----------------------------------------------

test('8. duplicate gifts without an event id are refused, never double-credited', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  const gift = { user_id: 'amy', gift_id: 5655, coins: 300 };
  assert.equal(ledger.applyGift(gift).status, 'no_id');
  assert.equal(ledger.applyGift(gift).status, 'no_id');
  assert.equal(ledger.balance('amy'), 0, 'the same frame cannot be credited twice');
  assert.equal(ledger.noId, 2, 'both refusals are counted');
  store.close();
  db.cleanup();
});

// --- 9. the unreachable deadline-extension branch is gone ------------------

test('9. _timeout has no frozen deadline extension landmine', () => {
  const src = readFileSync(new URL('../turn.mjs', import.meta.url), 'utf8');
  assert.equal(src.includes('this.deadline = now + this.cfg.turnMs'), false,
    'moving deadline without turnStartedAt lets roses() recompute the clock backwards');
});
