// Overlay publisher: the payload is sticky state, republished on a heartbeat.
//   node --test bridge/tests/overlay.mjs
// A real bridge is built against fake sockets; timers and Date are mocked, so
// "30 s with no TikBox event" costs no wall clock.

import { test, mock } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { createBridge } from '../index.mjs';

class FakeSocket {
  static opened = [];

  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.sent = [];
    this.handlers = new Map();
    FakeSocket.opened.push(this);
  }

  addEventListener(name, fn) {
    const list = this.handlers.get(name) ?? [];
    list.push(fn);
    this.handlers.set(name, list);
  }

  removeEventListener() {}

  send(raw) {
    this.sent.push({ at: Date.now(), msg: JSON.parse(raw) });
  }

  close() {
    this.readyState = 3;
  }

  open() {
    this.readyState = 1;
    for (const fn of this.handlers.get('open') ?? []) fn({});
  }

  overlays() {
    return this.sent.filter((s) => s.msg.t === 'overlay');
  }
}

test('overlay: 30 s with no events still publishes the current payload', async () => {
  mock.timers.enable({ apis: ['setInterval', 'setTimeout', 'Date'] });
  FakeSocket.opened = [];
  const dir = mkdtempSync(join(tmpdir(), 'tanktok-overlay-'));
  const bridge = createBridge({
    tikboxUrl: 'ws://test.local/tikbox',
    gameUrl: 'ws://test.local/game',
    dbPath: join(dir, 'bridge.db'),
    log: () => {},
    WebSocketImpl: FakeSocket,
  });

  try {
    const started = bridge.start();
    for (const socket of FakeSocket.opened) socket.open();
    await started;

    const game = FakeSocket.opened.find((s) => s.url === 'ws://test.local/game');
    assert.ok(game, 'the fake game socket opened');
    assert.equal(game.overlays().length, 1, 'one payload at startup');

    // 30 s of silence, in 100 ms steps so the mocked Date advances as it would
    // in production (a single big tick freezes Date for every interval callback).
    for (let i = 0; i < 300; i++) mock.timers.tick(100);

    const sent = game.overlays();
    assert.ok(sent.length >= 14, `heartbeat frames in 30s: ${sent.length}`);
    /* `now` is a clock stamp, so it moves; everything else must be identical. */
    const sticky = (data) => JSON.stringify({ ...data, now: undefined });
    assert.equal(sticky(sent.at(-1).msg.data), sticky(sent[0].msg.data), 'the same sticky payload');
    assert.ok(sent.at(-1).msg.data.now > sent[0].msg.data.now, 'the server clock advances');
    for (let i = 1; i < sent.length; i++) {
      const gap = sent[i].at - sent[i - 1].at;
      assert.ok(gap <= 2500, `gap ${gap}ms at frame ${i} exceeds the 2s heartbeat`);
    }
  } finally {
    bridge.close();
    mock.timers.reset();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('during a turn the published clock only falls and matches the engine', () => {
  /* The page times the turn from (turn_ends_at - now), so the publisher is what
   * has to be monotone: one heartbeat every 250ms for 10s must never report more
   * time left than the beat before, and never disagree with the engine by 1s. */
  mock.timers.enable({ apis: ['Date'] });
  const dir = mkdtempSync(join(tmpdir(), 'tanktok-clock-'));
  const bridge = createBridge({
    tikboxUrl: 'ws://test.local/tikbox',
    gameUrl: 'ws://test.local/game',
    dbPath: join(dir, 'bridge.db'),
    log: () => {},
    WebSocketImpl: FakeSocket,
  });
  try {
    const t = bridge.turn;
    const base = Date.now();
    t.running = true;
    t.player = '42';
    t.turnStartedAt = base;
    t.turnMs = 30_000;
    t.deadline = base + t.turnMs;

    let prev = null;
    const seen = [];
    for (let beat = 0; beat <= 40; beat++) {
      const p = bridge.overlayPayload();
      const left = (p.turn_ends_at - p.now) / 1000;
      const engine = (t.deadline - Date.now()) / 1000;
      assert.equal(p.turn_ends_at, t.deadline, 'the deadline never moves on its own');
      assert.ok(Math.abs(left - engine) <= 1, `beat ${beat}: page clock ${left}s, engine ${engine}s`);
      if (prev != null) assert.ok(left <= prev + 1e-9, `beat ${beat}: clock went up ${prev} -> ${left}`);
      prev = left;
      if (beat % 10 === 0) seen.push(`${left.toFixed(1)}s`);
      mock.timers.tick(250);
    }
    assert.equal(seen.join(' '), '30.0s 27.5s 25.0s 22.5s 20.0s', 'ten seconds, two and a half per sample');
  } finally {
    bridge.close();
    mock.timers.reset();
    rmSync(dir, { recursive: true, force: true });
  }
});
