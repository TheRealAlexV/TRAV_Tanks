// Test pricing mode (`pricing`): `normal` bills the real gift price, `flat1`
// is the owner's test economy where every gift banks as a 1-coin gift.
//
//   node --test bridge/tests/pricing.mjs
//
// The rules pinned here:
//   * the mode is operator-only, persisted beside the stream filter, and a
//     restart keeps it (temp path throughout: nothing touches /opt);
//   * `flat1` flattens ONLY the coins->turns rate: a 500-coin Money Gun still
//     heals and banks what a 1-coin gift banks, a 1500-coin Future Encounter
//     still steals, a 99-coin gift still opens the shell menu (the real price
//     is what the menu band and the purchase gate read);
//   * the safety rail: every diag row and every economy log line carries
//     `pricing=flat1` / `detail.pricing="flat1"` while the test economy is on.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, readFileSync } from 'node:fs';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

import { createBridge } from '../index.mjs';
import {
  CAP,
  MONEY_GUN_GIFT_ID,
  FUTURE_ENCOUNTER_GIFT_ID,
  HEART_ME_FLEX_GIFT_ID,
} from '../config.mjs';

const ROOT = '/tmp/opencode/tanktok-tests';
mkdirSync(ROOT, { recursive: true });

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Arena state the bridge sees: team A (index 0) at hpA, team B (index 1) at hpB. */
function gameState(hpA, hpB) {
  return {
    mode: 'two',
    phase: 'AIMING',
    turn: 0,
    round: 1,
    wins: [0, 0],
    finished: false,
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

  /** One JSON frame from the game to the bridge. */
  deliver(msg) {
    this.emit('message', { data: JSON.stringify(msg) });
  }

  close() {
    this.readyState = 3;
    this.emit('close', {});
  }
}

function openBridge(pricingFile) {
  FakeSocket.all = [];
  const dir = mkdtempSync(join(ROOT, 'pricing-'));
  const logs = [];
  const bridge = createBridge({
    tikboxUrl: 'ws://fake-tikbox/ws',
    gameUrl: 'ws://fake-game/game',
    streamId: '*',
    dbPath: join(dir, 'tanktok.db'),
    pricingFile: pricingFile ?? join(dir, 'pricing.json'),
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
function giftEnvelope(userId, { giftId = 5655, name = 'Rose', coins = 1 } = {}) {
  return {
    id: `pricing-${++seq}`,
    event_type: 'gift',
    timestamp: Date.now() / 1000,
    user_id: userId,
    username: String(userId),
    display_name: `Display ${userId}`,
    profile_picture_url: null,
    data: {
      gift_id: giftId,
      gift_name: name,
      diamond_count: coins,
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
const diagRows = (game) => game.frames().filter((m) => m.t === 'diag').map((m) => m.ev);
const pricingFrames = (game) => game.frames().filter((m) => m.t === 'pricing');

test('1. pricing defaults to normal and is announced to the game on connect', async () => {
  const { bridge, cleanup } = openBridge();
  try {
    assert.equal(bridge.cfg.pricing, 'normal', 'default mode');
    await bridge.start();
    const { game } = sockets();
    game.pushState(gameState(3, 3));   // the first frame is where the bridge announces
    await sleep(20);
    assert.equal(bridge.state.pricing, 'normal');
    assert.ok(pricingFrames(game).some((m) => m.mode === 'normal' && m.ok !== false),
      'the bridge tells the game its mode on every connect');
  } finally {
    bridge.close();
    cleanup();
  }
});

test('2. an operator switch to flat1 persists, is announced, and a bad mode changes nothing', async () => {
  const { bridge, logs, dir, cleanup } = openBridge();
  const file = join(dir, 'pricing.json');
  try {
    await bridge.start();
    const { game } = sockets();
    game.pushState(gameState(3, 3));
    await sleep(20);

    game.deliver({ t: 'pricing', mode: 'flat1' });
    await sleep(20);

    assert.equal(bridge.state.pricing, 'flat1');
    assert.equal(bridge.ledger.pricing, 'flat1', 'the ledger is what bills turns');
    assert.deepEqual(JSON.parse(readFileSync(file, 'utf8')), { mode: 'flat1' });
    assert.ok(pricingFrames(game).some((m) => m.ok === true && m.mode === 'flat1'),
      'the acknowledgement goes back to the game');
    assert.equal(logs.filter((l) => l === 'pricing mode=flat1').length, 1, 'one line on change');

    // The same mode again is a no-op: no second change line.
    game.deliver({ t: 'pricing', mode: 'flat1' });
    await sleep(20);
    assert.equal(logs.filter((l) => l === 'pricing mode=flat1').length, 1);

    // Unknown mode: refused, and nothing (state, file, ledger) moved.
    game.deliver({ t: 'pricing', mode: 'cheap' });
    await sleep(20);
    assert.ok(pricingFrames(game).some((m) => m.ok === false && m.reason === 'bad-field:mode'),
      'an unknown mode is refused with bad-field:mode');
    assert.equal(bridge.state.pricing, 'flat1');
    assert.equal(bridge.ledger.pricing, 'flat1');
    assert.deepEqual(JSON.parse(readFileSync(file, 'utf8')), { mode: 'flat1' });
  } finally {
    bridge.close();
    cleanup();
  }
});

test('3. a restart keeps the mode from the persisted file', async () => {
  const dir = mkdtempSync(join(ROOT, 'pricing-restart-'));
  const file = join(dir, 'pricing.json');
  try {
    const first = openBridge(file);
    await first.bridge.start();
    const { game } = sockets();
    game.deliver({ t: 'pricing', mode: 'flat1' });
    await sleep(20);
    assert.equal(first.bridge.state.pricing, 'flat1');
    first.bridge.close();
    await sleep(10);

    // A new process, the same file: flat1 comes back and is re-announced.
    const second = openBridge(file);
    try {
      assert.equal(second.bridge.cfg.pricing, 'flat1', 'the file outranks the default');
      await second.bridge.start();
      const again = sockets();
      again.game.pushState(gameState(3, 3));
      await sleep(20);
      assert.equal(second.bridge.state.pricing, 'flat1');
      assert.equal(second.bridge.ledger.pricing, 'flat1');
      assert.ok(pricingFrames(again.game).some((m) => m.mode === 'flat1'),
        'a restarted bridge re-announces the persisted mode');
    } finally {
      second.bridge.close();
      second.cleanup();
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('4. flat1: Money Gun heals and banks one coin; an unseated one seats with 1 turn', async () => {
  const { bridge, logs, dir, cleanup } = openBridge();
  try {
    await bridge.start();
    const { game, tikbox } = sockets();
    game.deliver({ t: 'pricing', mode: 'flat1' });
    await sleep(20);

    // Seated team-B viewer, whose tank is one heart short.
    bridge.seats.join('gunner');
    bridge.seats.move('gunner', 'B');
    game.pushState(gameState(3, 2));
    await sleep(20);

    feed(tikbox, giftEnvelope('gunner', {
      giftId: MONEY_GUN_GIFT_ID, name: 'Money Gun', coins: 500,
    }));
    await sleep(20);

    assert.deepEqual(heals(game), [{ t: 'effect', kind: 'heal', i: 1, amount: 1 }],
      'the named effect is unchanged: one heal for team B');
    assert.equal(bridge.ledger.balance('gunner'), 0,
      'a 1-coin gift banks 0 turns for a seated viewer, not 166 capped to 10');
    assert.ok(logs.some((l) => /^money gun: team B tank 1 \+1 heart for .* pricing=flat1$/.test(l)),
      `the heal line is marked, got ${JSON.stringify(logs.slice(-4))}`);

    const row = diagRows(game).find((ev) => ev.detail?.giftId === MONEY_GUN_GIFT_ID);
    assert.ok(row, 'the gift produced a diag row');
    assert.equal(row.detail.pricing, 'flat1', 'the diag row is marked as a test-economy charge');

    // Same 500-coin gift to a viewer with no seat: the ordinary 1-coin seat
    // grant (1 turn), never the expensive gift's 166.
    feed(tikbox, giftEnvelope('freshgunner', {
      giftId: MONEY_GUN_GIFT_ID, name: 'Money Gun', coins: 500,
    }));
    await sleep(20);
    assert.equal(bridge.ledger.balance('freshgunner'), 1,
      'an unseated Money Gun banks a 1-coin seat grant');
    assert.ok(bridge.ledger.balance('freshgunner') < CAP);
    assert.deepEqual(heals(game).length, 1, 'no team at arrival: no second heal');
  } finally {
    bridge.close();
    cleanup();
  }
});

test('5. flat1: Future Encounter still steals and a 99-coin gift still opens the menu', async () => {
  const { bridge, logs, cleanup } = openBridge();
  try {
    await bridge.start();
    const { game, tikbox } = sockets();
    game.deliver({ t: 'pricing', mode: 'flat1' });
    await sleep(20);

    bridge.seats.join('stealer');
    bridge.seats.move('stealer', 'A');
    game.pushState(gameState(3, 2));
    await sleep(20);

    feed(tikbox, giftEnvelope('stealer', {
      giftId: FUTURE_ENCOUNTER_GIFT_ID, name: 'Future Encounter', coins: 1500,
    }));
    await sleep(20);

    const stealRow = diagRows(game).find((ev) => ev.detail?.giftId === FUTURE_ENCOUNTER_GIFT_ID);
    assert.ok(stealRow, 'the purchase produced a diag row');
    assert.ok(['steal-pending', 'steal'].includes(stealRow.reason),
      `the steal still fires (queued or delivered), got ${stealRow.reason}`);
    assert.ok(!logs.some((l) => l.includes('future_encounter_refused')),
      'the real-price purchase gate did not refuse it');
    assert.ok(logs.some((l) => /^future_encounter_purchase .* pricing=flat1$/.test(l)),
      `the purchase line is marked, got ${JSON.stringify(logs.slice(-4))}`);

    // 90..199 is the shell-menu band and reads the REAL price, so 99 still opens.
    feed(tikbox, giftEnvelope('menuer', {
      giftId: HEART_ME_FLEX_GIFT_ID, name: 'Heart Me Flex', coins: 99,
    }));
    await sleep(20);
    assert.ok(bridge.menu.pending(), 'the shell menu opened on a 99-coin gift');
    const menuRow = diagRows(game).find((ev) => ev.detail?.giftId === HEART_ME_FLEX_GIFT_ID);
    assert.equal(menuRow?.reason, 'shell-menu');
    assert.equal(menuRow?.detail.pricing, 'flat1');
  } finally {
    bridge.close();
    cleanup();
  }
});
