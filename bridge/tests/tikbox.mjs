// TikBox connect retry + overlay turn clock. Zero dependencies.
//   node --test bridge/tests/tikbox.mjs
//
// The fake socket below reproduces undici's behaviour on a refused connect:
// 'error' fires, 'close' never does. Before the retryOnce fix that parked the
// bridge forever with no log line.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';

import { TikBoxClient } from '../tikbox.mjs';
import { createBridge } from '../index.mjs';

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Undici-ish socket: emits 'error' only when the connect is refused. */
class RefusedWS {
  static sockets = 0;
  constructor(url) {
    RefusedWS.sockets += 1;
    this.url = url;
    this.readyState = 0;
    this._on = new Map();
    setTimeout(() => this._emit('error', { message: 'connect ECONNREFUSED 127.0.0.1:9' }), 0);
  }
  addEventListener(type, fn) {
    if (!this._on.has(type)) this._on.set(type, []);
    this._on.get(type).push(fn);
  }
  _emit(type, event) {
    for (const fn of this._on.get(type) ?? []) fn(event);
  }
  close() { this._emit('close', { code: 1006 }); }
}

test('refused connect logs a retry line, retries, and start() settles', async () => {
  RefusedWS.sockets = 0;
  const lines = [];
  const client = new TikBoxClient({
    url: 'wss://127.0.0.1:9/ws',
    WebSocketImpl: RefusedWS,
    log: (line) => lines.push(line),
  });

  const outcome = await Promise.race([client.start(), sleep(1000).then(() => 'HANG')]);
  assert.notEqual(outcome, 'HANG', 'start() must not hang on a refused connect');

  await sleep(650);
  client.close();

  const retryLines = lines.filter((l) => /^tikbox: connect error: .+; retrying in \d+ms$/.test(l));
  assert.ok(retryLines.length >= 1, `no retry line, got: ${JSON.stringify(lines)}`);
  // One retry per socket, never twice for one drop: two sockets inside 650ms.
  assert.equal(RefusedWS.sockets, 2, `expected 2 sockets, got ${RefusedWS.sockets}`);
});

test('a throwing socket constructor also settles start()', async () => {
  class ThrowWS {
    constructor() { throw new Error('bad url'); }
  }
  const lines = [];
  const client = new TikBoxClient({
    url: 'wss://nope/ws',
    WebSocketImpl: ThrowWS,
    log: (line) => lines.push(line),
  });
  const outcome = await Promise.race([client.start(), sleep(500).then(() => 'HANG')]);
  assert.notEqual(outcome, 'HANG');
  assert.match(lines[0], /^tikbox: connect error: bad url; retrying in \d+ms$/);
  client.close();
});

test('overlay turn_total follows Roses: 30 -> 40 -> 60 cap, null when idle', () => {
  const dir = mkdtempSync(join(tmpdir(), 'tanktok-tikbox-'));
  const bridge = createBridge({
    dbPath: join(dir, 'bridge.db'),
    tikboxUrl: 'wss://127.0.0.1:9/ws',
    gameUrl: 'ws://127.0.0.1:9/game',
    log: () => {},
  });
  try {
    const t = bridge.turn;
    const base = Date.now();
    t.running = true;
    t.player = '42';
    t.turnStartedAt = base;
    t.turnMs = 30_000;
    t.deadline = base + t.turnMs;

    let p = bridge.overlayPayload();
    assert.equal(p.turn_total, 30);
    assert.ok(p.turn_seconds > 29.9 && p.turn_seconds <= 30);
    assert.ok(p.turn_seconds <= p.turn_total, 'seconds must never exceed the bar total');
    /* The page times the turn from these two, so they must be the same instant
     * measured two ways: an absolute deadline and the server's own clock. */
    assert.equal(typeof p.now, 'number', 'the payload carries the server clock');
    assert.ok(Math.abs(p.now - Date.now()) < 2000, `now must be epoch ms, got ${p.now}`);
    assert.equal(p.turn_ends_at, t.deadline, 'the deadline is published absolute');
    assert.ok(Math.abs(p.turn_seconds - (p.turn_ends_at - p.now) / 1000) < 0.01);

    t.roses('42', 5); // +10s
    p = bridge.overlayPayload();
    assert.equal(p.turn_total, 40);
    assert.ok(p.turn_seconds > 30 && p.turn_seconds <= 40);
    assert.equal(p.turn_ends_at, base + 40_000, 'five Roses move the deadline exactly +10s');

    t.roses('42', 20); // +40s requested, engine caps at 60
    p = bridge.overlayPayload();
    assert.equal(p.turn_total, 60);
    assert.ok(p.turn_seconds > 40 && p.turn_seconds <= 60);

    t.running = false;
    t.deadline = null;
    p = bridge.overlayPayload();
    assert.equal(p.turn_total, null);
    assert.equal(p.turn_seconds, null);
  } finally {
    bridge.close();
    rmSync(dir, { recursive: true, force: true });
  }
});
