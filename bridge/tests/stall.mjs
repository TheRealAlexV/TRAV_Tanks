// The stalled-turn watchdog: the arena must never sit in AIMING with no actor
// able to advance it.
//   node --test bridge/tests/stall.mjs
//
// Case 1 is the exact frozen state that cost 45 minutes of stream: a 0-credit
// seat holds the turn, the game refuses the forfeit shot, and its aim already
// benched the tank's bot. Nothing can fire, so the turn index never changes.
// The watchdog has to move it inside two turn windows.

import { test } from 'node:test';
import assert from 'node:assert/strict';

import { TurnEngine, TURN_MS, STALL_MARGIN_MS } from '../turn.mjs';

class FakeLedger {
  constructor(balances = {}, teams = {}) {
    this.bal = new Map(Object.entries(balances));
    this.teams = teams;
    this.spends = [];
  }

  get(userId) {
    const id = String(userId);
    return { user_id: id, coins: this.bal.get(id) ?? 0, likes: 0, team: this.teams[id] ?? null };
  }

  balance(userId) {
    return this.bal.get(String(userId)) ?? 0;
  }

  spend(userId) {
    const id = String(userId);
    const now = this.bal.get(id) ?? 0;
    if (now <= 0) return false;
    this.bal.set(id, now - 1);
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
    return this.rows.map((r) => ({ user_id: r.user_id, team: r.team, coins: this.ledger.balance(r.user_id) }));
  }

  nextPlayer(team, roster = this.roster(), currency = 'coins') {
    const hit = roster.find((r) => r.team === team && Number(r[currency] ?? 0) > 0);
    return hit ? hit.user_id : null;
  }
}

/** A ticker harness: fake clock, recorded commands, a game that can refuse. */
function harness({ balances = {}, rows = [], fireOk = false, config = {} } = {}) {
  const ledger = new FakeLedger(balances, Object.fromEntries(rows.map((r) => [r.user_id, r.team])));
  const seats = new FakeSeats(ledger, rows);
  const commands = [];
  const events = [];
  let clock = 0;
  const eng = new TurnEngine({
    ledger,
    seats,
    now: () => clock,
    config,
    // The synthetic game refuses aim/power/fire with `fireOk: false`, or acks
    // the fire with a resolved promise when `fireOk: true`.
    onCommand: (i, msg) => {
      commands.push({ ...msg, i });
      if (msg.t !== 'fire') return undefined;
      return fireOk ? Promise.resolve(true) : false;
    },
    onEvent: (name, payload) => events.push({ name, ...payload }),
    onGameCommand: (i, msg) => {
      commands.push({ ...msg, i, game: true });
      if (msg.t !== 'fire') return undefined;
      return fireOk ? Promise.resolve(true) : false;
    },
  });
  return {
    eng,
    ledger,
    seats,
    commands,
    events,
    at(ms) {
      clock = ms;
    },
    named(name) {
      return events.filter((e) => e.name === name);
    },
    /** Drive the ticker for `ms` of fake clock in 250ms steps. */
    run(ms, state, step = 250) {
      const until = clock + ms;
      while (clock < until) {
        clock = Math.min(until, clock + step);
        eng.tick(state);
      }
    },
  };
}

// --- 1. the exact frozen state recovers inside two turn windows -----------

test('1. a 0-credit seat holding a refused turn is recovered by the watchdog', async () => {
  const h = harness({
    balances: { broke: 0 },
    rows: [{ user_id: 'broke', team: 'A' }],
    fireOk: false,
  });

  h.eng.start('A');
  const noCred = h.named('no_credits').at(-1);
  assert.ok(noCred, 'a team with no payer reports no_credits');
  assert.equal(h.eng.running, false, 'no turn clock: nobody can pay for one');
  assert.equal(h.commands.length, 3, 'one forfeit shot is sent for that tank');

  // The game is still AIMING on tank 0 and its bot is benched: the frozen state.
  const frozen = { phase: 'AIMING', turn: 0, round: 1, paused: false };

  // A turn window plus the margin goes by with no phase change.
  h.run(TURN_MS + STALL_MARGIN_MS - 500, frozen);
  assert.equal(h.commands.length, 3, 'nothing is forced before the deadline plus margin');

  // Inside two turn windows the watchdog must have moved it on its own.
  const frozenAt = h.eng.stallSince;
  while (!h.commands.some((c) => c.t === 'unseat') && h.eng.now() - frozenAt <= 2 * TURN_MS) {
    h.run(250, frozen);
  }
  const unseatAt = h.eng.now() - frozenAt;
  assert.ok(unseatAt <= 2 * TURN_MS, `recovered after ${unseatAt}ms, inside two turn windows`);
  assert.ok(h.commands.length > 3, 'the watchdog retried the forfeit shot');

  const recovered = h.named('stall_recovered');
  assert.ok(recovered.length >= 1, 'the recovery is logged, not silent');
  assert.equal(recovered[0].tank, 0);
  assert.equal(recovered[0].reason, 'forfeit-retry');
  assert.equal(recovered[0].attempt, 1);
  assert.equal(recovered[0].key, '1:0');

  // Bounded retries, then the escalation: unseat the human so the bot plays.
  const unseats = h.commands.filter((c) => c.t === 'unseat');
  assert.equal(unseats.length, 1, 'exactly one unseat');
  assert.equal(unseats[0].i, 0);
  assert.equal(unseats[0].game, true, 'the unseat names a game tank, not an engine one');
  assert.equal(recovered.at(-1).reason, 'unseated');
  assert.equal(h.eng.recoveries, 1);

  // Never a loop: no further commands once the stall has been escalated.
  const after = h.commands.length;
  h.run(10 * TURN_MS, frozen);
  assert.equal(h.commands.length, after, 'the watchdog stops after escalating');

  // The game finally advances: the stall record clears with the turn.
  h.at(h.eng.now() + 1);
  h.eng.tick({ phase: 'AIMING', turn: 1, round: 1, paused: false });
  assert.equal(h.eng.stalled, null, 'a new turn clears the stall');
  console.log(
    `   frozen turn recovered after ${unseatAt}ms (two windows = ${2 * TURN_MS}ms): ` +
      `${h.commands.length} commands, ${recovered.length} logged recoveries, ${h.eng.recoveries} unseat`
  );
});

// --- 2. a live turn that nobody can shoot is recovered the same way --------

test('2. a running turn whose every fire is refused is unseated, not looped', async () => {
  const h = harness({
    balances: { p1: 5 },
    rows: [{ user_id: 'p1', team: 'A' }],
    fireOk: false,
  });
  h.eng.start('A');
  assert.equal(h.eng.running, true);
  assert.equal(h.eng.player, 'p1');

  const state = { phase: 'AIMING', turn: 0, round: 1, paused: false };
  // Three timeouts: each spends a credit and fires the forfeit, which the game
  // refuses. Without the ack guard this is the credit-draining ping-pong.
  h.run(3 * TURN_MS + 1_000, state);

  const forfeits = h.named('turn_ended').filter((e) => e.reason === 'forfeit');
  assert.equal(forfeits.length, 1, 'one forfeit, not a bounce per timeout');
  assert.equal(h.ledger.balance('p1'), 2, 'the payer was charged for the spent turns');
  assert.equal(h.eng.team, 'A', 'a refused forfeit does not bounce to the other team');
  assert.equal(h.eng.running, false);

  h.run(TURN_MS + 10_000, state);
  const unseats = h.commands.filter((c) => c.t === 'unseat');
  assert.equal(unseats.length, 1, 'the watchdog escalated to an unseat');
  assert.equal(h.eng.recoveries, 1);
  console.log('   refused forfeit: one shot, then one unseat; no credit drain loop');
});

// --- 3. paused time is not a stall ----------------------------------------

test('3. an operator pause never trips the watchdog', async () => {
  const h = harness({ balances: { broke: 0 }, rows: [{ user_id: 'broke', team: 'A' }] });
  h.eng.start('A');
  const paused = { phase: 'AIMING', turn: 0, round: 1, paused: true };
  const before = h.commands.length;
  h.run(5 * TURN_MS, paused);
  assert.equal(h.commands.length, before, 'no commands while the game is paused');
  assert.equal(h.named('stall_recovered').length, 0);

  // Resume: the window restarts from the resume, not from the pause.
  h.run(TURN_MS + STALL_MARGIN_MS - 1_000, { ...paused, paused: false });
  assert.equal(h.commands.length, before, 'the pause time does not count as a stall');
  console.log('   pause/resume adds no recovery and no false positive');
});

// --- 4. a healthy turn is never touched ------------------------------------

test('4. a normal turn in progress is left alone', async () => {
  const h = harness({ balances: { p1: 3 }, rows: [{ user_id: 'p1', team: 'A' }], fireOk: true });
  h.eng.start('A');
  const state = { phase: 'AIMING', turn: 0, round: 1, paused: false };
  const before = h.commands.length;
  h.run(TURN_MS - 1_000, state);
  assert.equal(h.commands.length, before, 'no commands from the watchdog');
  assert.equal(h.named('stall_recovered').length, 0);
  console.log('   a turn inside its clock produces no recovery');
});

// --- 5. the forfeit never shoots the wrong tank ----------------------------

test('5. a forfeit aimed at another team is skipped, not sent', () => {
  const h = harness({ balances: { broke: 0 }, rows: [{ user_id: 'broke', team: 'A' }] });
  // The game is waiting on tank 1 (team B): a shot for tank 0 would be refused
  // and its aim would bench tank 1's bot for nothing.
  h.eng.tick({ phase: 'AIMING', turn: 1, round: 1, paused: false });
  h.eng.start('A');
  const skipped = h.named('forfeit_skipped').at(-1);
  assert.ok(skipped, 'the mismatch is reported');
  assert.deepEqual(
    h.commands.map((c) => c.t),
    [],
    'nothing is sent to the game'
  );
  console.log('   cross-team forfeit skipped instead of benching the acting tank');
});

// --- 6. a broke viewer can never become the controller ----------------------

test('6. a steal from a viewer with no credit is refused', async () => {
  const h = harness({
    balances: { p1: 3, broke: 0 },
    rows: [
      { user_id: 'p1', team: 'A' },
      { user_id: 'broke', team: 'B' },
    ],
  });
  h.eng.start('A');
  assert.equal(h.eng.steal('broke'), false);
  assert.equal(h.named('steal_refused').at(-1).reason, 'broke');
  assert.equal(h.eng.controller(), 'p1');
  console.log('   broke stealer refused: the turn stays with a player who can shoot');
});
