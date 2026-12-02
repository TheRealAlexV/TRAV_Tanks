// Money Gun (500 coins): +1 heart to the gifter's team, no other effect.
//
//   node --test bridge/tests/moneygun.mjs
//
// The whole live path is real: a TikBox envelope goes into the bridge's own
// socket handler, the ledger seats/credits, and the heal leaves over the game
// socket as the same effect frame the Shell Menu sends. Only the two sockets
// are fakes; tests/m13_money_gun.py feeds that exact frame to a real
// wsserver/Arena and watches the real tank's hearts go 2 -> 3, then stay 3.
//
// Rules pinned here:
//   * gift identified by id (MONEY_GUN_GIFT_ID 7168), never by name;
//   * the team is the gifter's seat as it was when the gift arrived, so an
//     unseated gifter is refused with a log line instead of being guessed at;
//   * a tank already at max_hp is a logged no-op: no frame, nothing else spent.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

import { createBridge } from '../index.mjs';
import { CAP, MONEY_GUN_GIFT_ID } from '../config.mjs';

const ROOT = '/tmp/opencode/tanktok-tests';
mkdirSync(ROOT, { recursive: true });

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** A two-tank state frame body (0x03 + JSON is what the game sends). */
function gameState(hpA, hpB) {
  return {
    mode: 'two', phase: 'INTERLUDE', turn: 0, round: 1, wins: [0, 0], wind: 0,
    finished: false, paused: false, likesToNextSpecial: 0,
    tanks: [
      { index: 0, team: 0, hp: hpA, max_hp: 3, alive: hpA > 0, ammo: 'basic', charge: 0 },
      { index: 1, team: 1, hp: hpB, max_hp: 3, alive: hpB > 0, ammo: 'basic', charge: 0 },
    ],
  };
}

/** The smallest WebSocket both clients accept; records every text frame sent. */
class FakeSocket {
  static all = [];

  constructor(url) {
    this.url = String(url);
    this.readyState = 0;
    this.sent = [];
    this.listeners = new Map();
    FakeSocket.all.push(this);
    // Open after the client has attached its listeners.
    queueMicrotask(() => {
      this.readyState = 1;
      this.emit('open', {});
    });
  }

  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }

  emit(type, event) {
    for (const fn of this.listeners.get(type) ?? []) fn(event);
  }

  send(data) {
    this.sent.push(data);
    if (typeof data !== 'string') return;
    let msg;
    try { msg = JSON.parse(data); } catch { return; }
    // The game client asks for state on connect; answer like the game does.
    if (msg?.t === 'state' && this.isGame) this.pushState(this.state);
  }

  pushState(state) {
    if (state) this.state = state;
    if (!this.state) return;
    const text = JSON.stringify(this.state);
    const bytes = new Uint8Array(1 + text.length);
    bytes[0] = 0x03;
    bytes.set(new TextEncoder().encode(text), 1);
    this.emit('message', { data: bytes });
  }

  /** Every JSON frame the bridge sent over this socket. */
  frames() {
    return this.sent
      .filter((d) => typeof d === 'string')
      .map((d) => { try { return JSON.parse(d); } catch { return null; } })
      .filter(Boolean);
  }

  close() {
    this.readyState = 3;
    this.emit('close', {});
  }
}

function openBridge() {
  FakeSocket.all = [];
  const dir = mkdtempSync(join(ROOT, 'moneygun-'));
  const logs = [];
  const bridge = createBridge({
    tikboxUrl: 'ws://fake-tikbox/ws',
    gameUrl: 'ws://fake-game/game',
    streamId: '*',
    dbPath: join(dir, 'tanktok.db'),
    bridgeToken: null,
    log: (line) => logs.push(line),
    WebSocketImpl: FakeSocket,
  });
  return { bridge, logs, dir, cleanup: () => rmSync(dir, { recursive: true, force: true }) };
}

function sockets() {
  const game = FakeSocket.all.find((s) => s.url.includes('fake-game'));
  const tikbox = FakeSocket.all.find((s) => s.url.includes('fake-tikbox'));
  game.isGame = true;
  return { game, tikbox };
}

let seq = 0;
function moneyGunEnvelope(userId, over = {}) {
  return {
    id: over.id ?? `mg-${++seq}`,
    event_type: 'gift',
    timestamp: Date.now() / 1000,
    user_id: userId,
    username: String(userId),
    display_name: `Display ${userId}`,
    profile_picture_url: null,
    data: {
      gift_id: MONEY_GUN_GIFT_ID,
      gift_name: 'Money Gun',
      diamond_count: 500,
      repeat_count: 1,
      combo_count: 1,
      repeat_end: true,
      gift_type: 1,
    },
    is_simulated: false,
    stream_id: 'default',
  };
}

const feed = (tikbox, env) => tikbox.emit('message', { data: JSON.stringify(env) });
const heals = (game) => game.frames().filter((m) => m.t === 'effect' && m.kind === 'heal');

test('Money Gun: 500-coin gift heals the gifter\'s team once, and is a no-op at 3', async () => {
  const { bridge, logs, cleanup } = openBridge();
  try {
    await bridge.start();
    const { game, tikbox } = sockets();
    assert.equal(bridge.cfg.ffa, false, 'normal mode by default: a like buys nothing');

    // A seated team-B viewer; their tank (game index 1) is one heart short.
    bridge.seats.join('gunner');
    bridge.seats.move('gunner', 'B');
    game.pushState(gameState(3, 2));
    await sleep(20);

    feed(tikbox, moneyGunEnvelope('gunner'));
    await sleep(20);

    assert.deepEqual(heals(game), [{ t: 'effect', kind: 'heal', i: 1, amount: 1 }],
      'one heal frame, for team B\'s tank, worth exactly one heart');
    assert.equal(game.frames().filter((m) => ['aim', 'power', 'fire'].includes(m.t)).length, 0,
      'the heal consumes no control of the turn');
    assert.equal(bridge.ledger.balance('gunner'), CAP, 'only the normal gift credit was paid');

    // Same tank now at 3/3: the cap makes the next Money Gun a pure no-op.
    game.pushState(gameState(3, 3));
    await sleep(20);
    const before = heals(game).length;
    feed(tikbox, moneyGunEnvelope('gunner'));
    await sleep(20);

    assert.equal(heals(game).length, before, 'no heal frame is sent at max hp');
    assert.ok(logs.some((l) => /money gun: team B tank 1 at 3\/3, no-op/.test(l)),
      `expected the no-op log line, got ${JSON.stringify(logs.slice(-4))}`);
    assert.equal(bridge.ledger.balance('gunner'), CAP, 'a no-op heal spends nothing');
  } finally {
    bridge.close();
    cleanup();
  }
});

test('Money Gun: an unseated gifter is refused, not guessed', async () => {
  const { bridge, logs, cleanup } = openBridge();
  try {
    await bridge.start();
    const { game, tikbox } = sockets();
    game.pushState(gameState(2, 2));

    feed(tikbox, moneyGunEnvelope('randomer'));
    await sleep(20);

    assert.deepEqual(heals(game), [], 'no team to heal: nothing goes to the game');
    assert.ok(logs.some((l) => /money gun: Display randomer is not seated, no team to heal \(refused\)/.test(l)),
      `expected the refusal log line, got ${JSON.stringify(logs.slice(-4))}`);
    // The gift still follows the ordinary economy (they are now seated with turns).
    assert.ok(['A', 'B'].includes(bridge.ledger.get('randomer').team));
  } finally {
    bridge.close();
    cleanup();
  }
});
