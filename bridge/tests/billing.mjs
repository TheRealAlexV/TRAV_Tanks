// Billing and fairness regressions. Every case here fails on the pre-fix tree
// and passes on this branch; they drive the real bridge modules (real Store,
// Ledger, Seats, TurnEngine, GameClient and createBridge), not copies.
//
//   node --test bridge/tests/billing.mjs

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, rmSync } from 'node:fs';
import { join } from 'node:path';

import { open } from '../store.mjs';
import { Ledger } from '../credits.mjs';
import { Seats } from '../seats.mjs';
import { TurnEngine } from '../turn.mjs';
import { GameClient } from '../game.mjs';
import { createBridge } from '../index.mjs';
import {
  HEART_ME_GIFT_ID,
  HEART_ME_TURNS,
  SEAT_TURNS,
  STEAL_COINS,
  FUTURE_ENCOUNTER_GIFT_ID,
} from '../config.mjs';

const ROOT = '/tmp/opencode/tanktok-billing-tests';
mkdirSync(ROOT, { recursive: true });

let seq = 0;
function freshDb() {
  const dir = mkdtempSync(join(ROOT, 'case-'));
  return { dir, path: join(dir, 'tanktok.db'), cleanup: () => rmSync(dir, { recursive: true, force: true }) };
}

// --- a minimal fake ledger/seats for the engine clock and steal tests -------

class FakeLedger {
  constructor({ balances = {}, teams = {}, likes = {} } = {}) {
    this.bal = new Map(Object.entries(balances));
    this.likesBal = new Map(Object.entries(likes));
    this.teams = teams;
    this.spends = [];
  }
  get(userId) {
    const id = String(userId);
    return {
      user_id: id,
      coins: this.bal.get(id) ?? 0,
      likes: this.likesBal.get(id) ?? 0,
      team: this.teams[id] ?? null,
    };
  }
  balance(userId, currency = 'coins') {
    const map = currency === 'likes' ? this.likesBal : this.bal;
    return map.get(String(userId)) ?? 0;
  }
  spend(userId, currency = 'coins') {
    const id = String(userId);
    const map = currency === 'likes' ? this.likesBal : this.bal;
    const current = map.get(id) ?? 0;
    if (current <= 0) return false;
    map.set(id, current - 1);
    this.spends.push([id, currency]);
    return true;
  }
}

class FakeSeats {
  constructor(ledger, rows = []) { this.ledger = ledger; this.rows = rows; }
  roster() {
    return this.rows.map((r) => ({
      user_id: r.user_id,
      team: r.team,
      coins: this.ledger.balance(r.user_id),
      likes: this.ledger.balance(r.user_id, 'likes'),
    }));
  }
  nextPlayer(team, roster = this.roster(), currency = 'coins') {
    return roster.find((r) => r.team === team && Number(r[currency] ?? 0) > 0)?.user_id ?? null;
  }
}

function makeEngine({ balances = {}, teams = {}, rows = [], likes = {}, onCommand = null, currency = 'coins' } = {}) {
  let clock = 0;
  const commands = [];
  const events = [];
  const ledger = new FakeLedger({ balances, teams, likes });
  const seats = new FakeSeats(ledger, rows);
  const eng = new TurnEngine({
    ledger,
    seats,
    now: () => clock,
    config: { currency },
    onCommand: (i, msg) => {
      commands.push({ i, ...msg });
      if (onCommand) return onCommand(i, msg);
      return true;
    },
    onEvent: (name, data = {}) => events.push({ name, ...data }),
  });
  return {
    eng, ledger, seats, commands, events,
    at: (ms) => { clock = ms; },
    named: (name) => events.filter((e) => e.name === name),
  };
}

// --- 1. never charge for a turn that could not be played --------------------

test('1a. a paused turn is not billed and its deadline is corrected', () => {
  const h = makeEngine({ balances: { p1: 2 }, teams: { p1: 'A' }, rows: [{ user_id: 'p1', team: 'A' }] });
  h.eng.start();
  const paused = { phase: 'AIMING', turn: 0, round: 1, paused: true };
  h.at(10_000);
  assert.equal(h.eng.tick(paused), false);
  h.at(70_000);
  assert.equal(h.eng.tick({ ...paused, paused: false }), false);
  assert.equal(h.ledger.spends.length, 0, 'paused time never spends');
  assert.equal(h.ledger.balance('p1'), 2);
  assert.equal(h.eng.deadline, 90_000, '30s of playable time, not 60s of wall clock');
});

test('1b. a disconnected game bills nothing and gives the time back', () => {
  const h = makeEngine({ balances: { p1: 2 }, teams: { p1: 'A' }, rows: [{ user_id: 'p1', team: 'A' }] });
  h.eng.start();
  h.at(10_000);
  h.eng.tick(null, { connected: false, stateAt: 10_000 });
  h.at(40_000);
  h.eng.tick(null, { connected: true, stateAt: 40_000 });
  assert.equal(h.ledger.spends.length, 0);
  assert.equal(h.eng.deadline, 60_000, 'the 30s outage was pushed past the deadline');
});

test('1c. a stale state frame bills nothing', () => {
  const h = makeEngine({ balances: { p1: 2 }, teams: { p1: 'A' }, rows: [{ user_id: 'p1', team: 'A' }] });
  h.eng.start();
  const frame = { phase: 'AIMING', turn: 0, round: 1 };
  h.at(0);
  h.eng.tick(frame, { connected: true, stateAt: 0 });
  h.at(20_000);
  h.eng.tick(frame, { connected: true, stateAt: 0 }); // 20s old
  h.at(31_000);
  h.eng.tick(frame, { connected: true, stateAt: 31_000 });
  assert.equal(h.ledger.spends.length, 0);
  assert.equal(h.ledger.balance('p1'), 2);
});

test('1d. an operator takeover freezes the clock', () => {
  const h = makeEngine({ balances: { p1: 2 }, teams: { p1: 'A' }, rows: [{ user_id: 'p1', team: 'A' }] });
  h.eng.start();
  const held = { phase: 'AIMING', turn: 0, round: 1, takeover: 0 };
  h.at(0);
  h.eng.tick(held, { connected: true, stateAt: 0 });
  h.at(60_000);
  h.eng.tick({ ...held, takeover: null }, { connected: true, stateAt: 60_000 });
  assert.equal(h.ledger.spends.length, 0);
  assert.equal(h.ledger.balance('p1'), 2);
  assert.equal(h.eng.deadline, 90_000, 'the takeover window does not eat the turn');
});

test('1e. the watchdog refuses stale and disconnected data', () => {
  const h = makeEngine({ balances: { p1: 2 }, teams: { p1: 'A', b1: 'B' }, rows: [
    { user_id: 'p1', team: 'A' }, { user_id: 'b1', team: 'B' },
  ] });
  h.eng.start();
  h.eng.roundEnded(); // no live turn; the game says it is aiming at tank 1
  const frame = { phase: 'AIMING', turn: 1, round: 1 };
  h.at(0);
  h.eng.tick(frame, { connected: false, stateAt: 0 });
  h.at(100_000);
  const acted = h.eng.tick(frame, { connected: false, stateAt: 0 });
  assert.equal(acted, false);
  assert.equal(h.commands.length, 0, 'no forfeit shot and no unseat on dead data');
});

// --- 2. charge only on a real acknowledgement -------------------------------

test('2a. a game ack timeout is unknown, never success', async () => {
  const g = new GameClient({ url: 'ws://127.0.0.1:1', WebSocketImpl: class {} });
  g._send = () => {};
  let settled;
  g._commandAck({ t: 'fire', i: 0 }).then((v) => { settled = v; });
  await new Promise((r) => setTimeout(r, 650));
  assert.equal(settled, null, 'no ack is not an acceptance');
});

test('2b. a lost ack is settled by the AIMING edge, charged once', async () => {
  let resolveFire;
  const h = makeEngine({
    balances: { p1: 3 }, teams: { p1: 'A', b1: 'B' }, rows: [
      { user_id: 'p1', team: 'A' }, { user_id: 'b1', team: 'B' },
    ],
    onCommand: (i, msg) => {
      if (msg.t !== 'fire') return true;
      return new Promise((resolve) => { resolveFire = resolve; });
    },
  });
  h.eng.start();
  h.at(0);
  h.eng.tick({ phase: 'AIMING', turn: 0, round: 1 });
  const fired = h.eng.feed('p1', 'fire!');
  h.at(1_000);
  // No ack, but the game has left AIMING: the shot ran. Charge once here.
  h.eng.tick({ phase: 'INTERLUDE', round: 1, turn: 0 });
  assert.equal(h.ledger.spends.length, 1);
  assert.equal(h.ledger.balance('p1'), 2);
  assert.equal(h.eng.running, false);
  assert.equal(h.named('turn_ended').at(-1).reason, 'fire');

  resolveFire(true); // a late ack must not charge a second time
  await fired;
  assert.equal(h.ledger.spends.length, 1);
});

test('2c. an unacked shot with no state edge is released unpaid', async () => {
  const h = makeEngine({
    balances: { p1: 3 }, teams: { p1: 'A' }, rows: [{ user_id: 'p1', team: 'A' }],
    onCommand: (i, msg) => (msg.t === 'fire' ? new Promise(() => {}) : true),
  });
  h.eng.start();
  h.at(0);
  h.eng.tick({ phase: 'AIMING', turn: 0, round: 1 });
  h.eng.feed('p1', 'fire!');
  h.at(7_000);
  h.eng.tick({ phase: 'AIMING', turn: 0, round: 1 });
  assert.equal(h.ledger.spends.length, 0, 'an unconfirmed shot costs nothing');
  assert.equal(h.ledger.balance('p1'), 3);
  assert.equal(h.eng.running, false, 'the turn is released, not left hanging');
  assert.equal(h.named('turn_ended').at(-1).reason, 'fire_unconfirmed');
  assert.equal(h.named('charge_skipped').length, 1);
});

test('2d. a real ack charges but does not start the next clock', async () => {
  let ack;
  const h = makeEngine({
    balances: { p1: 3 }, teams: { p1: 'A', b1: 'B' }, rows: [
      { user_id: 'p1', team: 'A' }, { user_id: 'b1', team: 'B' },
    ],
    onCommand: (i, msg) => (msg.t === 'fire' ? new Promise((r) => { ack = r; }) : true),
  });
  h.eng.start();
  h.at(0);
  h.eng.tick({ phase: 'AIMING', turn: 0, round: 1 });
  const fired = h.eng.feed('p1', 'fire!');
  ack(true);
  await fired;
  assert.equal(h.ledger.spends.length, 1);
  assert.equal(h.eng.running, false);
  assert.equal(h.eng.team, 'A', 'the AIMING edge, not the ack, starts the next turn');
  const charge = h.named('charge_recorded')[0];
  assert.deepEqual(
    { user: charge.user, amount: charge.amount, reason: charge.reason },
    { user: 'p1', amount: 1, reason: 'fire' }
  );
});

// --- 3. Future Encounter: real debit, right gift, no free shots -------------

test('3a. Future Encounter keys on the gift id and banks no coins', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  const res = ledger.applyGift({
    id: 'fe-1', user_id: 'bob', gift_id: FUTURE_ENCOUNTER_GIFT_ID, coins: STEAL_COINS,
  });
  assert.equal(res.purchase, 'steal');
  assert.equal(res.added, 0, 'the price is not also converted into turns');
  assert.equal(ledger.balance('bob'), 0, 'the 1000 coins never enter the ledger');
  // A plain 1000-coin gift is not a steal any more.
  const plain = ledger.applyGift({ id: 'plain-1', user_id: 'bob', gift_id: 5655, coins: 1000 });
  assert.equal(plain.purchase, undefined);
  assert.equal(plain.coins, 10, 'ordinary coins still convert (and cap)');
  store.close();
  db.cleanup();
});

test('3a-id. the steal fires on Future Encounter 10668 and never on stale 9978', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  assert.equal(FUTURE_ENCOUNTER_GIFT_ID, 10668, 'verified catalogue id');
  // The verified future-encounter gift, priced in diamonds on the event.
  const real = ledger.applyGift({
    id: 'fe-real', user_id: 'amy', gift_id: 10668, diamond_count: 1500,
  });
  assert.equal(real.purchase, 'steal');
  assert.equal(ledger.balance('amy'), 0);
  // 9978 is absent from the catalogue: it must not steal, whatever it costs.
  const stale = ledger.applyGift({ id: 'fe-stale', user_id: 'bob', gift_id: 9978, coins: STEAL_COINS });
  assert.equal(stale.purchase, undefined);
  assert.equal(ledger.balance('bob'), 10, 'stale id is ordinary coins, not a steal');
  store.close();
  db.cleanup();
});

test('3b. a same-team steal is refused with a reason and no power pin', () => {
  const h = makeEngine({
    balances: { p1: 2, mate: 2 }, teams: { p1: 'A', mate: 'A' }, rows: [
      { user_id: 'p1', team: 'A' }, { user_id: 'mate', team: 'A' },
    ],
  });
  h.eng.start();
  assert.equal(h.eng.steal('mate'), false);
  assert.equal(h.named('steal_refused').at(-1).reason, 'same_team');
  assert.equal(h.commands.filter((c) => c.t === 'power').length, 0);
  assert.equal(h.eng.steals.size, 0);
});

test('3c. the three steals are per match: rounds keep them, a new match returns them', () => {
  const h = makeEngine({
    balances: { p1: 2, villain: 2 }, teams: { p1: 'A', villain: 'B' }, rows: [
      { user_id: 'p1', team: 'A' }, { user_id: 'villain', team: 'B' },
    ],
  });
  h.eng.startMatch();
  assert.equal(h.eng.steal('villain'), true);
  assert.equal(h.eng.steal('villain'), true);
  assert.equal(h.eng.steal('villain'), true);
  assert.equal(h.eng.steal('villain'), false, 'the fourth is refused');
  // A new round in the same match is not a new match: the overlay promises the
  // allowance is per match, so the cap must survive roundEnded()/startRound().
  h.eng.roundEnded();
  h.eng.startRound();
  assert.equal(h.eng.steal('villain'), false, 'a round edge keeps the per-match cap');
  h.eng.startMatch(); // a new match hands the allowance back
  assert.equal(h.eng.steal('villain'), true);
});

// --- 4. make the cap loud ---------------------------------------------------

test('4a. a truncated gift logs the turns and coins it lost', () => {
  const db = freshDb();
  const store = open(db.path);
  store.putBalance('v', { coins: 9, likes: 0, seated_at: 1, team: 'A' });
  const logs = [];
  const ledger = new Ledger(store, { log: (line) => logs.push(line) });
  const res = ledger.applyGift({ id: 'g1', user_id: 'v', gift_id: 5655, coins: 300 });
  assert.equal(res.coins, 10, 'still capped at 10');
  assert.equal(res.turnsLost, 99);
  assert.ok(
    logs.includes('gift_capped user=v coins=300 turns_lost=99 extra_coins_lost=297'),
    `cap line missing from ${JSON.stringify(logs)}`
  );
  store.close();
  db.cleanup();
});

// --- 5. the smaller defects -------------------------------------------------

test('5a. a first-gift Heart Me is seat + 2 turns', () => {
  const db = freshDb();
  const store = open(db.path);
  const ledger = new Ledger(store);
  const res = ledger.applyGift({ id: 'h1', user_id: 'v', gift_id: HEART_ME_GIFT_ID, coins: 1 });
  assert.equal(res.seated, true);
  assert.equal(res.coins, SEAT_TURNS + HEART_ME_TURNS);
  store.close();
  db.cleanup();
});

test('5b. a kicked viewer cannot re-collect the seat grant with one coin', () => {
  const db = freshDb();
  const store = open(db.path);
  const seats = new Seats(store);
  const ledger = new Ledger(store, { seats });
  ledger.applyGift({ id: 'g1', user_id: 'v', gift_id: 5655, coins: 1 });
  assert.equal(ledger.balance('v'), 1);
  seats.kick('v');
  assert.notEqual(ledger.get('v').seated_at, null, 'kick keeps the never-gifted marker false');
  const res = ledger.applyGift({ id: 'g2', user_id: 'v', gift_id: 5655, coins: 1 });
  assert.equal(res.seated, false);
  assert.equal(ledger.balance('v'), 1, 'no second seat grant');
  assert.equal(ledger.get('v').team, null);
  store.close();
  db.cleanup();
});

test('5c. a turn is bought in the currency it started with', () => {
  const h = makeEngine({
    balances: { p1: 1 }, likes: { p1: 0 }, teams: { p1: 'A' }, rows: [{ user_id: 'p1', team: 'A' }],
  });
  h.eng.start();
  h.eng.cfg.currency = 'likes'; // an `ffa` flip mid-turn
  assert.equal(h.eng.feed('p1', 'fire!'), true);
  assert.deepEqual(h.ledger.spends, [['p1', 'coins']], 'spends the currency the turn was bought in');
  assert.equal(h.ledger.balance('p1', 'coins'), 0);
  assert.equal(h.named('charge_recorded')[0].currency, 'coins');
});

test('5d. a failed spend is always logged', () => {
  const db = freshDb();
  const store = open(db.path);
  const logs = [];
  const ledger = new Ledger(store, { log: (line) => logs.push(line) });
  assert.equal(ledger.spend('ghost', 'coins'), false);
  assert.ok(logs.some((l) => l === 'spend_failed user=ghost currency=coins reason=unknown_user'));
  store.putBalance('broke', { coins: 0, likes: 0, seated_at: null, team: null });
  assert.equal(ledger.spend('broke', 'coins'), false);
  assert.ok(logs.includes('spend_failed user=broke currency=coins reason=no_balance'));
  store.close();
  db.cleanup();
});

test('5e. a missing id is reported, and dedupe survives a restart', () => {
  const db = freshDb();
  const store = open(db.path);
  const logs = [];
  const ledger = new Ledger(store, { log: (line) => logs.push(line) });
  const noId = ledger.applyGift({ id: '', user_id: 'v1', gift_id: 5655, coins: 3 });
  assert.equal(noId.dedupe, 'no_id');
  assert.equal(ledger.noId, 1);

  ledger.applyGift({ id: 'g-x', user_id: 'v2', gift_id: 5655, coins: 3 });
  store.close();

  // A bridge restart reopens the DB with an empty in-memory LRU. The recent
  // gift key must still suppress the re-delivery.
  const reopened = open(db.path);
  const ledger2 = new Ledger(reopened);
  const again = ledger2.applyGift({ id: 'g-x', user_id: 'v2', gift_id: 5655, coins: 3 });
  assert.equal(again.status, 'duplicate');
  reopened.close();
  db.cleanup();
});

test('5f. reset reports rows, users and a fingerprint, and clears the live turn', () => {
  const db = freshDb();
  const logs = [];
  const bridge = createBridge({
    dbPath: db.path,
    tikboxUrl: 'ws://127.0.0.1:1',
    gameUrl: 'ws://127.0.0.1:1',
    log: (line) => logs.push(line),
  });
  bridge.ledger.applyGift({ id: 'r1', user_id: 'v1', gift_id: 5655, coins: 3 });
  bridge.ledger.applyGift({ id: 'r2', user_id: 'v2', gift_id: 5655, coins: 1 });
  bridge.turn.start('A');
  bridge.turn.steals.set('v1', 2);

  const res = bridge.control({ cmd: 'reset', scope: 'ledger' });
  assert.equal(res.ok, true);
  assert.equal(res.detail.rows, 2);
  assert.equal(res.detail.users, 2);
  assert.match(res.detail.fp, /^[0-9a-f]{16}$/);
  assert.ok(
    logs.some((l) => l === `reset scope=ledger rows=2 users=2 fp=${res.detail.fp}`),
    `reset line missing from ${JSON.stringify(logs)}`
  );
  assert.equal(bridge.turn.running, false);
  assert.equal(bridge.turn.steals.size, 0);
  bridge.close();
  db.cleanup();
});

test('5g. a round edge stops the old clock without charging or unseating', () => {
  const h = makeEngine({
    balances: { p1: 2, b1: 2 }, teams: { p1: 'A', b1: 'B' }, rows: [
      { user_id: 'p1', team: 'A' }, { user_id: 'b1', team: 'B' },
    ],
  });
  h.eng.start();
  h.at(0);
  h.eng.tick({ phase: 'AIMING', turn: 0, round: 1 });
  h.at(45_000); // past the old 30s deadline
  h.eng.tick({ phase: 'AIMING', turn: 1, round: 2 }); // the game moved to team B
  assert.equal(h.ledger.spends.length, 0, 'the old team is not billed');
  assert.equal(h.eng.running, false);
  assert.equal(h.named('round_ended').length, 1);
  assert.equal(h.commands.filter((c) => c.t === 'unseat').length, 0);
});

test('5h. the watchdog never unseats while the game aims at the other team', () => {
  const h = makeEngine({
    balances: { p1: 2 }, teams: { p1: 'A' }, rows: [{ user_id: 'p1', team: 'A' }],
  });
  h.eng.start();
  h.eng.roundEnded();
  h.at(0);
  h.eng.tick({ phase: 'AIMING', turn: 1, round: 1 });
  h.at(100_000);
  h.eng.tick({ phase: 'AIMING', turn: 1, round: 1 });
  assert.equal(h.commands.filter((c) => c.t === 'unseat').length, 0);
  assert.equal(h.named('stall_recovered').length, 0);
});

// --- 6. observability -------------------------------------------------------

test('6a. bridge logs both sockets connecting and disconnecting', () => {
  const db = freshDb();
  const logs = [];
  const bridge = createBridge({
    dbPath: db.path,
    tikboxUrl: 'ws://127.0.0.1:1',
    gameUrl: 'ws://127.0.0.1:1',
    log: (line) => logs.push(line),
  });
  bridge.game.onStatus({ state: 'open', url: 'ws://game' });
  bridge.game.onStatus({ state: 'closed', code: 1006 });
  bridge.tikbox.onStatus({ state: 'open', url: 'ws://tikbox' });
  bridge.tikbox.onStatus({ state: 'closed', code: 1006 });
  assert.ok(logs.includes('game_connected url=ws://game'));
  assert.ok(logs.includes('game_disconnected code=1006'));
  assert.ok(logs.includes('tikbox_connected url=ws://tikbox'));
  assert.ok(logs.includes('tikbox_disconnected code=1006'));
  bridge.close();
  db.cleanup();
});

test('6b. a team disagreement is reported once per turn key', () => {
  const h = makeEngine({
    balances: { p1: 2 }, teams: { p1: 'A' }, rows: [{ user_id: 'p1', team: 'A' }],
  });
  h.eng.start();
  const frame = { phase: 'AIMING', turn: 1, round: 1 };
  h.at(0);
  h.eng.tick(frame);
  h.eng.tick(frame);
  const notes = h.named('turn_desync');
  assert.equal(notes.length, 1);
  assert.deepEqual({ key: notes[0].key, team: notes[0].team, aiming: notes[0].aiming },
    { key: '1:1', team: 'A', aiming: 'B' });
});

test('6c. a match stuck outside AIMING is called out once', async () => {
  const db = freshDb();
  const logs = [];
  const bridge = createBridge({
    dbPath: db.path,
    tikboxUrl: 'ws://127.0.0.1:1',
    gameUrl: 'ws://127.0.0.1:1',
    phaseStuckMs: 10,
    log: (line) => logs.push(line),
  });
  bridge.game.state = { phase: 'INTERLUDE', round: 1 };
  bridge.game.stateAt = Date.now();
  bridge.pump();
  await new Promise((r) => setTimeout(r, 20));
  bridge.pump();
  assert.ok(logs.some((l) => /^match_stuck phase=INTERLUDE for=\d+ms round=1$/.test(l)),
    `match_stuck missing from ${JSON.stringify(logs)}`);
  bridge.close();
  db.cleanup();
});
