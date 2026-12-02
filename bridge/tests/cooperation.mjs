// Cooperation check: the billing clock freeze (bridge) and the stall watchdog
// (game) must agree about paused and stalled turns.
//
//   node --test bridge/tests/cooperation.mjs
//
// Real bridge, real game subprocess, fake TikBox. Pause mid-turn with a
// playing controller: the clock freezes and the watchdog stays quiet. Resume:
// the clock resumes and the paused time is given back. Then bench the tank and
// kill the bridge: the GAME must recover the turn on its own.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { spawn } from 'node:child_process';
import { join } from 'node:path';

import { createBridge } from '../index.mjs';
import { STREAM, GAME_DIR, ROOT, sleep, waitFor, freePort, waitPort, startFakeTikBox, envelope } from './harness.mjs';

const BRIDGE_TOKEN = 'cooperation-bridge-token';
const OPERATOR_TOKEN = 'cooperation-operator-token';
const STALL_BOUND_S = 1;

function openSocket(url) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(url);
    ws.addEventListener('open', () => resolve(ws), { once: true });
    ws.addEventListener('error', () => reject(new Error(`socket failed: ${url}`)), { once: true });
  });
}

async function setup() {
  const dir = mkdtempSync(join(ROOT, 'tanktok-coop-'));
  const tikbox = await startFakeTikBox();
  const gamePort = await freePort();
  const game = spawn('python3', ['-m', 'tanktok', '--host', '127.0.0.1', '--port', String(gamePort), '--mode', 'two'], {
    cwd: GAME_DIR,
    env: {
      ...process.env,
      PYTHONPATH: GAME_DIR,
      PYTHONUNBUFFERED: '1',
      TANKTOK_OPERATOR_TOKEN: OPERATOR_TOKEN,
      TANKTOK_OPERATOR_TOKEN_FILE: '/dev/null',
      TANKTOK_BRIDGE_TOKEN: BRIDGE_TOKEN,
      TANKTOK_BRIDGE_TOKEN_FILE: '/dev/null',
      TANKTOK_STALL_BOUND: String(STALL_BOUND_S),
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let gameLog = '';
  game.stdout.on('data', (buf) => { gameLog += buf.toString(); });
  game.stderr.on('data', (buf) => { gameLog += buf.toString(); });

  const ctx = { dir, tikbox, game, gamePort, gameLog: () => gameLog, bridge: null, op: null };
  try {
    await waitPort(gamePort);
    ctx.op = await openSocket(`ws://127.0.0.1:${gamePort}/game`);
    ctx.op.send(JSON.stringify({ t: 'auth', token: OPERATOR_TOKEN }));
    ctx.bridge = createBridge({
      tikboxUrl: `ws://127.0.0.1:${tikbox.port}/ws`,
      streamId: STREAM,
      gameUrl: `ws://127.0.0.1:${gamePort}/game`,
      bridgeToken: BRIDGE_TOKEN,
      dbPath: join(dir, 'tanktok.db'),
      log: () => {},
    });
    await ctx.bridge.start();
    await waitFor(() => ctx.bridge.game.state, { timeout: 15000, label: 'first game state' });
    return ctx;
  } catch (err) {
    ctx.bridge?.close();
    ctx.op?.close();
    game.kill('SIGKILL');
    await tikbox.close();
    rmSync(dir, { recursive: true, force: true });
    throw err;
  }
}

function closeAll(ctx) {
  ctx.bridge?.close();
  ctx.op?.close();
  ctx.game.kill('SIGKILL');
  ctx.tikbox.close();
  rmSync(ctx.dir, { recursive: true, force: true });
}

test('M16c: pause freezes billing and the watchdog; resume gives the time back; a dead bridge is recovered by the game', async (t) => {
  const ctx = await setup();
  const { bridge } = ctx;
  const send = (env) => ctx.tikbox.send(env);
  try {
    await t.test('a controller is playing on team A', async () => {
      send(envelope('gift', 'viewer-1', {
        gift_id: 5655, gift_name: 'Rose', diamond_count: 1,
        repeat_count: 1, combo_count: 1, repeat_end: false, gift_type: 1,
      }));
      await waitFor(
        () => bridge.turn.running && bridge.turn.controller() === 'viewer-1',
        { timeout: 10000, label: 'viewer-1 owns an active turn' }
      );
      assert.equal(bridge.turn.team, 'A');
    });

    await t.test('pause freezes the clock and keeps the watchdog quiet', async () => {
      const before = bridge.turn.remaining();
      assert.ok(before > 1000, `turn should have time on it, got ${before}ms`);
      ctx.op.send(JSON.stringify({ t: 'pause' }));
      await waitFor(() => bridge.game.state?.paused === true, { label: 'game paused' });
      await waitFor(() => bridge.turn.frozenSince != null, { label: 'bridge clock frozen' });

      const logAtPause = ctx.gameLog().length;
      await sleep((STALL_BOUND_S + 0.6) * 1000);
      const added = ctx.gameLog().slice(logAtPause);
      assert.ok(!/^stall:/m.test(added), `watchdog must stay quiet while paused:\n${added}`);
      assert.ok(bridge.turn.frozenSince != null, 'clock still frozen after the stall bound');
      assert.ok(bridge.turn.remaining() < before, 'deadline untouched while frozen (thaw adds the pause back)');
    });

    await t.test('resume restores the clock and the paused time is not charged', async () => {
      const frozenRemaining = bridge.turn.remaining();
      const pausedAt = Date.now();
      ctx.op.send(JSON.stringify({ t: 'resume' }));
      await waitFor(() => bridge.game.state?.paused === false, { label: 'game resumed' });
      await waitFor(() => bridge.turn.frozenSince == null, { label: 'bridge clock thawed' });
      const pausedMs = Date.now() - pausedAt;
      const afterThaw = bridge.turn.remaining();
      // The pause was given back, not billed: the deadline gained the freeze.
      assert.ok(
        afterThaw > frozenRemaining + 500,
        `paused time must be returned (frozen ${frozenRemaining}ms, after thaw ${afterThaw}ms, paused ${pausedMs}ms)`
      );

      await sleep(800);
      const afterPlay = bridge.turn.remaining();
      assert.ok(afterPlay < afterThaw - 400, `clock must run again (thaw ${afterThaw}ms -> ${afterPlay}ms)`);
      // Roughly 800ms of play consumed; the ~1.6s pause is not part of it.
      assert.ok(afterPlay > afterThaw - 1400, `only play time may be charged (${afterThaw - afterPlay}ms)`);
    });

    await t.test('benched tank + dead bridge: the game recovers the turn itself', async () => {
      send(envelope('chat', 'viewer-1', {
        comment: 'a:90', is_command: false, command: null, command_args: null,
      }));
      await waitFor(
        () => bridge.game.state?.bots?.[0] === false,
        { timeout: 5000, label: 'human aim benched tank 0' }
      );

      const since = ctx.gameLog().length;
      ctx.bridge.close(); // kill the bridge's ticker source; the game socket dies with it
      await waitFor(
        () => /^stall:/m.test(ctx.gameLog().slice(since)),
        { timeout: 5000, label: 'game-side stall watchdog' }
      );
      const line = ctx.gameLog().slice(since).split('\n').find((l) => l.startsWith('stall:'));
      assert.match(line, /tank 0/);
      assert.match(line, /reason=no-control/);
    });
  } finally {
    closeAll(ctx);
  }
});
