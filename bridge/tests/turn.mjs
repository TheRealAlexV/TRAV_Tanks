// Turn engine + chat grammar tests. Zero dependencies: node:test / node:assert.
//   node --test bridge/tests/turn.mjs
// Deterministic: fake clock advanced by hand, fake ledger, fake seats.

import { test } from 'node:test';
import assert from 'node:assert/strict';

import { parse, clampAim, clampPower } from '../grammar.mjs';
import { TurnEngine } from '../turn.mjs';

class FakeLedger {
  constructor(balances = {}, teams = {}, likes = {}) {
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
    this.spends.push(id);
    return true;
  }
}

class FakeSeats {
  constructor(ledger, rows) {
    this.ledger = ledger;
    this.rows = rows;
  }

  roster() {
    return this.rows.map((r) => ({
      user_id: r.user_id,
      team: r.team,
      coins: this.ledger.balance(r.user_id),
      likes: this.ledger.balance(r.user_id, 'likes'),
    }));
  }

  nextPlayer(team, roster = this.roster(), currency = 'coins') {
    const hit = roster.find((r) => r.team === team && Number(r[currency] ?? 0) > 0);
    return hit ? hit.user_id : null;
  }

  membership() {
    const teams = { A: [], B: [] };
    for (const r of this.rows) if (teams[r.team]) teams[r.team].push(r.user_id);
    return { teams, counts: { A: teams.A.length, B: teams.B.length } };
  }
}

function harness({ balances = {}, likes = {}, rows = [], currency } = {}) {
  const commands = [];
  const events = [];
  let clock = 0;

  const teams = Object.fromEntries(rows.map((r) => [r.user_id, r.team]));
  const ledger = new FakeLedger(balances, teams, likes);
  const seats = new FakeSeats(ledger, rows);
  const eng = new TurnEngine({
    ledger,
    seats,
    now: () => clock,
    config: currency ? { currency } : undefined,
    onCommand: (i, msg) => commands.push({ i, ...msg }),
    onEvent: (name, data = {}) => events.push({ name, ...data }),
  });

  return {
    eng,
    ledger,
    seats,
    commands,
    events,
    at: (ms) => {
      clock = ms;
    },
    named: (name) => events.filter((e) => e.name === name),
  };
}

// --- 1. grammar -------------------------------------------------------------

test('1. grammar: tokens, spacing, clamps and garbage', () => {
  assert.deepEqual(parse('a:78'), { aim: 78 });
  assert.deepEqual(parse('p:80'), { power: 80 });
  assert.deepEqual(parse('a:78 p:80'), { aim: 78, power: 80 });
  assert.deepEqual(parse('fire!'), { fire: true });
  assert.deepEqual(parse('a:78 p:80 fire!'), { aim: 78, power: 80, fire: true });
  assert.deepEqual(parse('3'), { shell: 3 });

  // case, spacing, order, optional bangs
  assert.deepEqual(parse('  A : 78   P : 80  FIRE! '), { aim: 78, power: 80, fire: true });
  assert.deepEqual(parse('p:80 a:78'), { aim: 78, power: 80 });
  assert.deepEqual(parse('FIRE'), { fire: true });

  // Owner's rule: any capitalisation, optional spaces before a bang-only run.
  for (const text of ['fire', 'Fire', 'FIRE', 'fire!', 'FIRE!!!', 'Fire !',
    'Fire   !!!', '  fire  ', '\tFIRE!\n']) {
    assert.deepEqual(parse(text), { fire: true }, `${JSON.stringify(text)} must fire`);
  }
  // Nothing but bangs may follow. Every other trailing mark makes it a word.
  for (const text of ['fire?', 'fire.', 'fire,', 'fire;', 'fire…', 'fire!?',
    'fire?!', 'fire!x', 'Fire?', 'fire, ']) {
    assert.deepEqual(parse(text), {}, `${JSON.stringify(text)} must not fire`);
  }
  // Lookalikes keep their ordinary meaning: never a fire. A bare `f` is a word,
  // not a shot: an alias here fired shots nobody asked for.
  for (const text of ['fireball', 'fireman', 'ceasefire', 'misfire', 'fireball!', 'buffet', 'fired', 'f', 'F']) {
    assert.deepEqual(parse(text), {}, `${JSON.stringify(text)} must not fire`);
  }
  // The keyword still combines with a shot.
  assert.deepEqual(parse('a:78 p:80 Fire !'), { aim: 78, power: 80, fire: true });

  // clamps, never rejections
  assert.deepEqual(parse('a:1'), { aim: 2 });
  assert.deepEqual(parse('a:200'), { aim: 178 });
  assert.deepEqual(parse('p:5'), { power: 10 });
  assert.deepEqual(parse('p:150'), { power: 100 });
  assert.equal(clampAim(1), 2);
  assert.equal(clampAim(200), 178);
  assert.equal(clampPower(5), 10);
  assert.equal(clampPower(150), 100);

  // garbage and unknowns
  assert.deepEqual(parse('hello world'), {});
  assert.deepEqual(parse('a:abc x:9'), {});
  assert.deepEqual(parse(''), {});
  assert.deepEqual(parse(null), {});
  console.log('   grammar table, clamps and garbage all parse as specified');
});

// --- 2. one timeout, one credit --------------------------------------------

test('2. a 30s turn expires and the credit is spent exactly once', () => {
  const h = harness({ balances: { p1: 2 }, rows: [{ user_id: 'p1', team: 'A' }] });
  h.eng.start();
  assert.equal(h.eng.player, 'p1');

  h.at(29_999);
  assert.equal(h.eng.tick(), false);
  assert.equal(h.ledger.balance('p1'), 2);

  h.at(30_000);
  assert.equal(h.eng.tick(), true);
  assert.equal(h.ledger.spends.length, 1);
  assert.equal(h.ledger.balance('p1'), 1);
  assert.equal(h.named('turn_ended')[0].reason, 'timeout');
  console.log(`   spent once: ${h.ledger.spends.length} spend, ${h.ledger.balance('p1')} left`);
});

// --- 3. timeout passes within the team, game silent ------------------------

test('3. timeout passes to the next same-team viewer, then a broke team forfeits', () => {
  const h = harness({
    balances: { p1: 1, p2: 1 },
    rows: [
      { user_id: 'p1', team: 'A' },
      { user_id: 'p2', team: 'A' },
    ],
  });
  h.eng.start();
  assert.equal(h.eng.player, 'p1');

  h.at(30_000);
  h.eng.tick();
  assert.equal(h.eng.player, 'p2');
  assert.equal(h.eng.team, 'A');
  assert.equal(h.eng.deadline - h.eng.turnStartedAt, 30_000);
  assert.equal(h.eng.deadline, 60_000);
  assert.equal(h.commands.length, 0);

  h.at(60_000);
  h.eng.tick();
  const last = h.named('no_credits').at(-1);
  assert.deepEqual(last && { name: last.name, team: last.team }, { name: 'no_credits', team: 'A' });
  assert.equal(h.eng.player, null);
  // S3: with nobody left who can pay, forfeit the tank so the game advances.
  assert.equal(h.commands.length, 3);
  assert.deepEqual(h.commands.map((c) => c.t), ['aim', 'power', 'fire']);
  assert.equal(h.commands[0].a, 2);
  assert.equal(h.commands[1].p, 10);
  assert.equal(h.ledger.balance('p1'), 0);
  assert.equal(h.ledger.balance('p2'), 0);
  console.log('   passed p1 -> p2, then no_credits; forfeit a:2 p:10 fired, charges nothing');
});

// --- 4. three timeouts fire the forfeit shot -------------------------------

test('4. three timeouts produce the forfeit shot a:2 p:10 fire and cross teams', () => {
  const h = harness({
    balances: { p1: 5, b1: 2 },
    rows: [
      { user_id: 'p1', team: 'A' },
      { user_id: 'b1', team: 'B' },
    ],
  });
  h.eng.start();

  for (const ms of [30_000, 60_000, 90_000]) {
    h.at(ms);
    h.eng.tick();
  }

  assert.equal(h.commands.length, 3);
  assert.deepEqual(h.commands.map((c) => [c.t, c.i]), [['aim', 0], ['power', 0], ['fire', 0]]);
  assert.equal(h.commands[0].a, 2);
  assert.equal(h.commands[1].p, 10);
  assert.ok(h.commands[2].nonce != null);
  assert.equal(h.named('turn_ended').at(-1).reason, 'forfeit');
  assert.equal(h.eng.team, 'B');
  assert.equal(h.eng.player, 'b1');
  assert.equal(h.eng.passes, 0);
  assert.equal(h.ledger.balance('p1'), 2); // three timeouts, three credits
  console.log('   forfeit shot sent as aim 2 / power 10 / fire on tank 0, turn crossed to B');
});

// --- 5. a real fire resets the pass counter --------------------------------

test('5. a fire before the third timeout resets the counter', () => {
  const h = harness({
    balances: { p1: 5, b1: 5 },
    rows: [
      { user_id: 'p1', team: 'A' },
      { user_id: 'b1', team: 'B' },
    ],
  });
  h.eng.start();

  h.at(30_000);
  h.eng.tick();
  h.at(60_000);
  h.eng.tick();
  assert.equal(h.eng.passes, 2);

  assert.equal(h.eng.feed('p1', 'fire!'), true);
  assert.equal(h.eng.passes, 0);
  assert.equal(h.eng.team, 'B');
  assert.equal(h.commands.filter((c) => c.t === 'aim').length, 0);

  // Two fresh timeouts on B must not reach a forfeit.
  h.at(90_000);
  h.eng.tick();
  h.at(120_000);
  h.eng.tick();
  assert.equal(h.eng.passes, 2);
  assert.equal(h.commands.filter((c) => c.t === 'aim').length, 0);

  h.at(150_000);
  h.eng.tick();
  assert.equal(h.commands.filter((c) => c.t === 'aim').length, 1);
  assert.equal(h.commands.at(-1).t, 'fire');
  assert.equal(h.commands.at(-1).i, 1); // B's tank
  assert.equal(h.eng.team, 'A');
  console.log('   counter reset by fire, then reached 3 on the other team');
});

// --- 6. roses ----------------------------------------------------------------

test('6. five Roses add exactly 10s and the cap stops at 60s', () => {
  const h = harness({ balances: { p1: 5, b1: 1 }, rows: [
    { user_id: 'p1', team: 'A' },
    { user_id: 'b1', team: 'B' },
  ] });
  h.eng.start();
  assert.equal(h.eng.turnMs, 30_000);
  assert.equal(h.eng.deadline, 30_000);

  h.at(5_000);
  assert.equal(h.eng.roses('p1', 5), 10_000);
  assert.equal(h.eng.turnMs, 40_000);
  assert.equal(h.eng.deadline, 40_000);

  // Not the acting player: no extension.
  assert.equal(h.eng.roses('b1', 5), 0);
  assert.equal(h.eng.turnMs, 40_000);

  assert.equal(h.eng.roses('p1', 20), 20_000); // would be +40s, capped
  assert.equal(h.eng.turnMs, 60_000);
  assert.equal(h.eng.deadline, 60_000);
  assert.equal(h.eng.roses('p1', 5), 0); // already at the cap
  console.log('   +10s for five Roses, deadline hard-capped at 60s from turn start');
});

// --- 7. steal ---------------------------------------------------------------

test('7. steal: enemy power pinned at 100, victim credits intact, 4th steal refused', () => {
  const h = harness({
    balances: { p1: 2, villain: 1, mate: 1 },
    rows: [
      { user_id: 'p1', team: 'A' },
      { user_id: 'mate', team: 'A' },
      { user_id: 'villain', team: 'B' },
    ],
  });
  h.eng.start();
  assert.equal(h.eng.player, 'p1');

  assert.equal(h.eng.steal('villain'), true);
  assert.equal(h.eng.controller(), 'villain');
  assert.deepEqual(
    h.commands.map((c) => [c.t, c.p]),
    [['power', 100]],
  );
  assert.equal(h.ledger.balance('p1'), 2); // victim keeps their credit
  assert.equal(h.ledger.balance('villain'), 1); // stealer not charged

  // setPower from chat is ignored while the enemy tank is pinned.
  assert.equal(h.eng.feed('villain', 'p:20'), false);
  assert.equal(h.commands.filter((c) => c.t === 'power' && c.p === 20).length, 0);

  // Aim still works, clamped by the grammar.
  assert.equal(h.eng.feed('villain', 'a:250'), true);
  assert.equal(h.commands.at(-1).a, 178);

  // Firing under a steal spends nobody.
  assert.equal(h.eng.feed('villain', 'fire!'), true);
  assert.equal(h.ledger.balance('p1'), 2);
  assert.equal(h.ledger.balance('villain'), 1);
  assert.equal(h.ledger.spends.length, 0);

  // Four steals from one player: the fourth is refused.
  const g = harness({
    balances: { p1: 3, villain: 1 },
    rows: [
      { user_id: 'p1', team: 'A' },
      { user_id: 'villain', team: 'B' },
    ],
  });
  g.eng.start();
  assert.equal(g.eng.steal('villain'), true);
  assert.equal(g.eng.steal('villain'), true);
  assert.equal(g.eng.steal('villain'), true);
  assert.equal(g.eng.steal('villain'), false);
  const refused = g.named('steal_refused');
  assert.equal(refused.length, 1);
  assert.equal(refused[0].reason, 'limit');

  // A teammate may NOT steal their own side's turn: it robs a paying player.
  const s = harness({
    balances: { p1: 2, mate: 2 },
    rows: [
      { user_id: 'p1', team: 'A' },
      { user_id: 'mate', team: 'A' },
    ],
  });
  s.eng.start();
  assert.equal(s.eng.steal('mate'), false);
  assert.equal(s.named('steal_refused').at(-1).reason, 'same_team');
  assert.equal(s.commands.filter((c) => c.t === 'power').length, 0);
  assert.equal(s.eng.feed('mate', 'p:35'), false);
  assert.equal(s.eng.steal('nobody'), false);
  console.log('   enemy pin 100, same-team steal refused, victim credit intact, 4th steal refused');
});

// --- 8. non-controlling chat ------------------------------------------------

test('8. a non-controlling viewer of chat has no effect', () => {
  const h = harness({
    balances: { p1: 2, p2: 2, x: 1 },
    rows: [
      { user_id: 'p1', team: 'A' },
      { user_id: 'p2', team: 'A' },
      { user_id: 'x', team: 'B' },
    ],
  });
  h.eng.start();

  assert.equal(h.eng.feed('p2', 'a:50'), false);
  assert.equal(h.eng.feed('x', 'fire!'), false);
  assert.equal(h.eng.feed('stranger', 'p:100'), false);
  assert.equal(h.commands.length, 0);
  assert.equal(h.eng.ignored, 3);

  assert.equal(h.eng.feed('p1', 'a:50'), true);
  assert.deepEqual([h.commands.at(-1).t, h.commands.at(-1).a], ['aim', 50]);

  // Under a steal the owner is no longer the controller either.
  assert.equal(h.eng.steal('x'), true);
  assert.equal(h.eng.feed('p1', 'a:120'), false);
  assert.equal(h.eng.ignored, 4);
  console.log('   three outside messages ignored, controller still acts');
});

// --- 9. round end and restart ----------------------------------------------

test('9. startRound() after a round end re-arms the clock and keeps credits', () => {
  const h = harness({ balances: { p1: 3 }, rows: [{ user_id: 'p1', team: 'A' }] });
  h.eng.start();

  h.at(10_000);
  h.eng.roundEnded();
  assert.equal(h.eng.running, false);
  assert.equal(h.eng.deadline, null);

  h.at(100_000);
  assert.equal(h.eng.tick(), false);
  assert.equal(h.commands.length, 0);
  assert.equal(h.ledger.balance('p1'), 3);

  h.eng.startRound();
  assert.equal(h.eng.running, true);
  assert.equal(h.eng.player, 'p1');
  assert.equal(h.eng.team, 'A');
  assert.equal(h.eng.turnMs, 30_000);
  assert.equal(h.eng.deadline, 130_000);
  assert.equal(h.ledger.balance('p1'), 3); // credits carried
  assert.equal(h.named('turn_started').length, 2);
  console.log('   clock stopped on round end, re-armed with 30s, credits still 3');
});

// --- 10/11. fire acks (B1): the game's ok decides charge + advance ----------

function ackHarness({ balances = {}, rows = [], fireOk = true } = {}) {
  const commands = [];
  const events = [];
  let clock = 0;
  const teams = Object.fromEntries(rows.map((r) => [r.user_id, r.team]));
  const ledger = new FakeLedger(balances, teams);
  const seats = new FakeSeats(ledger, rows);
  const pending = [];
  const eng = new TurnEngine({
    ledger,
    seats,
    now: () => clock,
    onCommand: (i, msg) => {
      commands.push({ i, ...msg });
      if (msg.t !== 'fire') return Promise.resolve(true);
      return new Promise((resolve) => pending.push(() => resolve(fireOk)));
    },
    onEvent: (name, data = {}) => events.push({ name, ...data }),
  });
  return {
    eng,
    ledger,
    commands,
    events,
    at: (ms) => { clock = ms; },
    ackFire: () => pending.shift()?.(),
    named: (name) => events.filter((e) => e.name === name),
  };
}

test('10. a refused fire charges nothing and keeps the turn', async () => {
  const h = ackHarness({ balances: { p1: 1 }, rows: [{ user_id: 'p1', team: 'A' }], fireOk: false });
  h.eng.start();

  const done = h.eng.feed('p1', 'fire!');
  assert.equal(h.eng.firing, true);
  assert.equal(h.ledger.balance('p1'), 1, 'nothing charged before the ack');
  h.ackFire();

  assert.equal(await done, false);
  assert.equal(h.ledger.balance('p1'), 1, 'a refused shot costs nothing');
  assert.equal(h.eng.running, true, 'the turn is still running');
  assert.equal(h.eng.player, 'p1');
  assert.equal(h.named('fire_refused').length, 1);
  assert.equal(h.named('turn_ended').length, 0);
  console.log('   refused fire: no charge, turn kept, fire_refused emitted');
});

test('11. an accepted fire charges once and waits for the AIMING edge to advance', async () => {
  const h = ackHarness({
    balances: { p1: 3, b1: 1 },
    rows: [
      { user_id: 'p1', team: 'A' },
      { user_id: 'b1', team: 'B' },
    ],
    fireOk: true,
  });
  h.eng.start();

  const done = h.eng.feed('p1', 'fire!');
  assert.equal(h.ledger.balance('p1'), 3, 'nothing charged before the ack');
  h.ackFire();

  assert.equal(await done, true);
  assert.equal(h.ledger.balance('p1'), 2, 'charged exactly once');
  // The ack fires on enqueue: the next clock starts on the game's own AIMING
  // edge, not here. The engine therefore holds team A until that edge arrives.
  assert.equal(h.eng.running, false);
  assert.equal(h.eng.team, 'A');
  assert.equal(h.named('turn_ended').length, 1);

  // The bridge's AIMING edge is the only thing that starts the next turn.
  h.eng.start('B');
  assert.equal(h.eng.team, 'B');
  assert.equal(h.eng.player, 'b1');
  console.log('   accepted fire: one charge, next turn waits for the AIMING edge');
});

test('12. FFA: a like is the credit; 30s clock, same-team pass and three-timeout forfeit are identical', () => {
  // Same engine, same clock: only the currency changes (the bridge sets
  // cfg.currency = 'likes' when FFA is on; wiring.mjs asserts that).
  const h = harness({
    likes: { p1: 1, p2: 1 },
    rows: [
      { user_id: 'p1', team: 'A' },
      { user_id: 'p2', team: 'A' },
    ],
    currency: 'likes',
  });
  h.eng.start();

  assert.equal(h.eng.team, 'A');
  assert.equal(h.eng.player, 'p1');
  assert.equal(h.eng.turnMs, 30_000, 'the turn is still 30s in FFA');
  assert.equal(h.eng.deadline - h.eng.turnStartedAt, 30_000);
  assert.equal(h.ledger.balance('p1', 'likes'), 1);

  h.at(30_000);
  h.eng.tick();
  assert.equal(h.eng.player, 'p2', 'a timeout passes within the team');
  assert.equal(h.eng.team, 'A');
  assert.equal(h.eng.deadline - h.eng.turnStartedAt, 30_000, 'the next turn is a fresh 30s');
  assert.equal(h.ledger.balance('p1', 'likes'), 0, 'the timeout spent exactly one like');
  assert.equal(h.ledger.balance('p2', 'likes'), 1);

  // Three timeouts on the same viewer: three likes spent, then the forfeit shot.
  const f = harness({
    likes: { solo: 3, b1: 1 },
    rows: [
      { user_id: 'solo', team: 'A' },
      { user_id: 'b1', team: 'B' },
    ],
    currency: 'likes',
  });
  f.eng.start();
  for (const ms of [30_000, 60_000, 90_000]) {
    f.at(ms);
    f.eng.tick();
  }

  assert.equal(f.commands.length, 3);
  assert.deepEqual(f.commands.map((c) => [c.t, c.i]), [['aim', 0], ['power', 0], ['fire', 0]]);
  assert.equal(f.commands[0].a, 2);
  assert.equal(f.commands[1].p, 10);
  assert.equal(f.named('turn_ended').at(-1).reason, 'forfeit');
  assert.equal(f.eng.team, 'B');
  assert.equal(f.ledger.balance('solo', 'likes'), 0, 'three timeouts spent three likes');
  console.log('   FFA: one like per timeout, same-team pass, then the a:2 p:10 forfeit');
});
