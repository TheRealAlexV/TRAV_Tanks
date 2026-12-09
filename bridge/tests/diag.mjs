// Diagnostics capture: the events table, the `diag` frames, retention, and the
// runtime stream filter.
//
//   node --test bridge/tests/diag.mjs
//
// Drives the real bridge with a fake TikBox and the real game subprocess, then
// reads back what the bridge persisted and what it pushed at the console.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { createBridge } from '../index.mjs';
import {
  startFakeTikBox,
  startGame,
  stopGame,
  freePort,
  waitPort,
  envelope,
  waitFor,
  sleep,
  ROOT,
} from './harness.mjs';

const HERE = fileURLToPath(new URL('.', import.meta.url));
const STREAM = 'default';

async function setup() {
  const dir = mkdtempSync(join(ROOT, 'tanktok-diag-'));
  const tikbox = await startFakeTikBox();
  const gamePort = await freePort();
  const bridgeToken = 'diag-bridge-token';
  const tokenFile = join(dir, 'bridge.token');
  writeFileSync(tokenFile, bridgeToken + '\n');

  const game = await startGame(gamePort, {
    env: { TANKTOK_BRIDGE_TOKEN_FILE: tokenFile },
  });

  const ctx = {
    dir,
    tikbox,
    game,
    cmds: [],
    streamFile: join(dir, 'stream.json'),
    closed: false,
    bridge: null,
  };
  try {
    await waitPort(gamePort);
    ctx.bridge = createBridge({
      tikboxUrl: `ws://127.0.0.1:${tikbox.port}/ws`,
      gameUrl: `ws://127.0.0.1:${gamePort}/game`,
      dbPath: join(dir, 'diag.db'),
      streamFile: ctx.streamFile,
      streamId: STREAM,
      bridgeToken,
      log: () => {},
    });
    // Everything the bridge sends the game, so diag frames and the stream ack
    // can be asserted on the wire (same seam wiring.mjs uses).
    const command = ctx.bridge.game.command.bind(ctx.bridge.game);
    ctx.bridge.game.command = (msg) => {
      ctx.cmds.push(msg);
      return command(msg);
    };

    await Promise.race([
      ctx.bridge.start(),
      sleep(15000).then(() => {
        throw new Error('bridge did not start');
      }),
    ]);
    await waitFor(() => ctx.bridge.game.state, { timeout: 15000, label: 'first game state' });
  } catch (err) {
    await cleanup(ctx);
    throw err;
  }
  return ctx;
}

async function cleanup(ctx) {
  if (!ctx || ctx.closed) return;
  ctx.closed = true;
  try {
    ctx.bridge?.close();
  } catch {
    // already closed
  }
  try {
    await ctx.tikbox.close();
  } catch {
    // already closed
  }
  try {
    await stopGame(ctx.game);
  } catch {
    // already exited
  }
  rmSync(ctx.dir, { recursive: true, force: true });
}

const giftEnv = (userId, { id, giftId = 11111, coins = 3, repeat = 1, stream = STREAM } = {}) =>
  envelope('gift', userId, {
    gift_id: giftId,
    gift_name: 'Test Gift',
    diamond_count: Math.max(1, Math.round(coins / repeat)),
    repeat_count: repeat,
    gift_type: 1,
  }, { id, stream_id: stream });

const chatEnv = (userId, text, { id, stream = STREAM } = {}) =>
  envelope('chat', userId, {
    comment: text,
    is_command: false,
    command: null,
    command_args: null,
  }, { id, stream_id: stream });

const rows = (bridge) => bridge.store.listEvents(1000);

const diagFrames = (ctx) => ctx.cmds.filter((m) => m.t === 'diag').map((m) => m.ev);

test('diagnostics capture: rows, diag frames, retention, stream switch', async (t) => {
  const ctx = await setup();
  const { bridge, tikbox } = ctx;
  try {
    await t.test('gift that seats records applied/seed-turn and pushes a diag frame', async () => {
      tikbox.send(giftEnv('alice', { id: 'diag-seat-1', coins: 3 }));
      await waitFor(
        () => rows(bridge).find((r) => r.id === 'diag-seat-1'),
        { label: 'seat gift row' }
      );
      const row = rows(bridge).find((r) => r.id === 'diag-seat-1');
      assert.equal(row.kind, 'gift');
      assert.equal(row.outcome, 'applied');
      assert.equal(row.reason, 'seed-turn');
      assert.equal(row.stream, STREAM);
      assert.equal(row.user_id, 'alice');
      const detail = JSON.parse(row.detail);
      assert.equal(detail.coins, 3);
      assert.equal(detail.repeat, 1);
      assert.equal(detail.giftId, 11111);
      const frame = diagFrames(ctx).find((f) => f.id === 'diag-seat-1');
      assert.ok(frame, 'diag frame sent for the seat gift');
      assert.deepEqual(frame.user, { id: 'alice', name: 'Display alice' });
      assert.equal(frame.outcome, 'applied');
      assert.equal(frame.reason, 'seed-turn');
      await waitFor(
        () => bridge.turn.running && bridge.turn.controller() === 'alice',
        { label: 'turn on alice' }
      );
    });

    await t.test('duplicate gift is recorded ignored/duplicate-event', async () => {
      tikbox.send(giftEnv('alice', { id: 'diag-dup-1', coins: 3 }));
      await waitFor(() => rows(bridge).find((r) => r.id === 'diag-dup-1'), { label: 'first dup gift' });
      tikbox.send(giftEnv('alice', { id: 'diag-dup-1', coins: 3 }));
      const dup = await waitFor(
        () => rows(bridge).find((r) => r.id.startsWith('diag-dup-1:dup:')),
        { label: 'duplicate row' }
      );
      assert.equal(dup.outcome, 'ignored');
      assert.equal(dup.reason, 'duplicate-event');
      await waitFor(
        () => diagFrames(ctx).find((f) => f.id === dup.id),
        { label: 'duplicate diag frame' }
      );
    });

    await t.test('controller chat is applied with reason fire', async () => {
      tikbox.send(chatEnv('alice', 'fire!', { id: 'diag-chat-fire' }));
      const row = await waitFor(
        () => rows(bridge).find((r) => r.id === 'diag-chat-fire'),
        { label: 'controller chat row' }
      );
      assert.equal(row.outcome, 'applied');
      assert.equal(row.reason, 'fire');
      assert.deepEqual(JSON.parse(row.detail), { text: 'fire!' });
      await waitFor(() => diagFrames(ctx).find((f) => f.id === 'diag-chat-fire'), {
        label: 'chat fire diag frame',
      });
    });

    await t.test('non-controller chat is recorded ignored/not-controller', async () => {
      tikbox.send(chatEnv('bob', 'p:50', { id: 'diag-chat-bob' }));
      const row = await waitFor(
        () => rows(bridge).find((r) => r.id === 'diag-chat-bob'),
        { label: 'non-controller chat row' }
      );
      assert.equal(row.outcome, 'ignored');
      assert.equal(row.reason, 'not-controller');
    });

    await t.test('like batch is one applied/banked row', async () => {
      tikbox.send(
        envelope('like', 'alice', { like_count: 7, total_like_count: 7 }, { id: 'diag-like-1' })
      );
      const row = await waitFor(
        () => rows(bridge).find((r) => r.id === 'diag-like-1'),
        { label: 'like row' }
      );
      assert.equal(row.kind, 'like');
      assert.equal(row.outcome, 'applied');
      assert.equal(row.reason, 'banked');
      assert.deepEqual(JSON.parse(row.detail), { count: 7 });
    });

    await t.test('follow seats and records applied/seat', async () => {
      tikbox.send(
        envelope('follow', 'newbie', { action: 'follow', follow_role: 2 }, { id: 'diag-follow-1' })
      );
      const row = await waitFor(
        () => rows(bridge).find((r) => r.id === 'diag-follow-1'),
        { label: 'follow row' }
      );
      assert.equal(row.kind, 'follow');
      assert.equal(row.outcome, 'applied');
      assert.equal(row.reason, 'seat');
      assert.deepEqual(JSON.parse(row.detail), {});
    });

    await t.test('like from an unseated follower seats and records applied/seat', async () => {
      tikbox.send(
        envelope(
          'like',
          'liona',
          { like_count: 3, total_like_count: 3, follow_role: 2 },
          { id: 'diag-like-seat' }
        )
      );
      const row = await waitFor(
        () => rows(bridge).find((r) => r.id === 'diag-like-seat'),
        { label: 'like seat row' }
      );
      assert.equal(row.kind, 'like');
      assert.equal(row.outcome, 'applied');
      assert.equal(row.reason, 'seat');
      assert.deepEqual(JSON.parse(row.detail), { count: 3, seated: true });
      const bal = bridge.ledger.get('liona');
      assert.ok(bal.team, 'like follower was actually seated');
    });

    await t.test('like from a seated viewer banks with no seat claim', async () => {
      tikbox.send(
        envelope(
          'like',
          'alice',
          { like_count: 5, total_like_count: 5, follow_role: 2 },
          { id: 'diag-like-seated' }
        )
      );
      const row = await waitFor(
        () => rows(bridge).find((r) => r.id === 'diag-like-seated'),
        { label: 'seated like row' }
      );
      assert.equal(row.kind, 'like');
      assert.equal(row.outcome, 'applied');
      assert.equal(row.reason, 'banked');
      const detail = JSON.parse(row.detail);
      assert.equal(detail.count, 5);
      assert.ok(!('seated' in detail), 'no seat claim for an already-seated viewer');
    });

    await t.test('gift that seats records the seat in detail', async () => {
      tikbox.send(giftEnv('gina', { id: 'diag-gift-seat-2', coins: 1 }));
      const row = await waitFor(
        () => rows(bridge).find((r) => r.id === 'diag-gift-seat-2'),
        { label: 'gift seat row' }
      );
      assert.equal(row.outcome, 'applied');
      assert.equal(row.reason, 'seed-turn');
      const detail = JSON.parse(row.detail);
      assert.equal(detail.seated, true);
      assert.equal(detail.coins, 1);
    });

    await t.test('retention keeps 50k and drops >7-day rows on write', async () => {
      // Seed directly (one transaction) so the assertion is about trimming on
      // the next writes, not about the seeding itself.
      const now = Date.now();
      const insert = bridge.store.db.prepare(
        'INSERT INTO events (id, ts, kind, stream, user_id, user_name, detail, outcome, reason) VALUES (?,?,?,?,?,?,?,?,?)'
      );
      bridge.store.db.exec('BEGIN');
      for (let i = 0; i < 50_010; i += 1) {
        insert.run(`seed-${i}`, now - 1000, 'chat', STREAM, 'seed', null, '{}', 'none', null);
      }
      for (let i = 0; i < 5; i += 1) {
        insert.run(`old-${i}`, now - 8 * 86_400_000, 'chat', STREAM, 'old', null, '{}', 'none', null);
      }
      bridge.store.db.exec('COMMIT');
      assert.ok(bridge.store.eventCount() > 50_000, 'seeded above the cap');

      // Write exactly up to the next trim boundary (recordEvent trims every 200
      // inserts), so the post-write count is the trimmed one, not the interval
      // overshoot.
      const need = (200 - (bridge.store.eventWrites % 200)) % 200 || 200;
      for (let i = 0; i < need; i += 1) {
        bridge.store.recordEvent({
          id: `trim-${i}`,
          ts: now,
          kind: 'chat',
          stream: STREAM,
          userId: 'trim',
          detail: {},
          outcome: 'none',
        });
      }

      assert.ok(bridge.store.eventCount() <= 50_000, 'row cap enforced');
      assert.ok(
        !bridge.store.listEvents(60_000).some((r) => r.id.startsWith('old-')),
        'rows older than 7 days are gone'
      );
    });

    await t.test('stream frame switches the filter, acks, and persists', async () => {
      // A frame from the server, on the same seam the socket feeds.
      bridge.game.onText({ t: 'stream', id: 'other' });
      assert.equal(bridge.cfg.streamId, 'other');
      assert.equal(bridge.tikbox.streamId, 'other');
      const persisted = JSON.parse(readFileSync(ctx.streamFile, 'utf8'));
      assert.equal(persisted.id, 'other');
      assert.ok(
        ctx.cmds.some((m) => m.t === 'stream' && m.ok === true && m.id === 'other'),
        'stream ack sent'
      );

      // The old stream is now filtered out before the handler.
      const before = bridge.store.eventCount();
      tikbox.send(giftEnv('ghost', { id: 'diag-wrong-stream', stream: STREAM }));
      await sleep(300);
      assert.equal(
        rows(bridge).some((r) => r.id === 'diag-wrong-stream'),
        false,
        'old stream events stop arriving'
      );

      // The new stream still arrives, and the row records which stream it was.
      tikbox.send(giftEnv('ghost', { id: 'diag-new-stream', stream: 'other' }));
      const row = await waitFor(
        () => rows(bridge).find((r) => r.id === 'diag-new-stream'),
        { label: 'new stream row' }
      );
      assert.equal(row.stream, 'other');
      assert.ok(bridge.store.eventCount() > before);

      // Invalid ids are refused and leave the filter alone.
      bridge.game.onText({ t: 'stream', id: '' });
      assert.equal(bridge.cfg.streamId, 'other');
      assert.ok(
        ctx.cmds.some((m) => m.t === 'stream' && m.ok === false && m.reason === 'bad-id'),
        'bad-id refusal sent'
      );

      // Persistence across a fresh process: env must lose to the file.
      const script = `
        import { createBridge } from ${JSON.stringify(join(HERE, '..', 'index.mjs'))};
        const b = createBridge({ dbPath: ${JSON.stringify(join(ctx.dir, 'fresh.db'))}, log: () => {} });
        process.stdout.write(String(b.cfg.streamId));
        b.close();
      `;
      const child = spawn(process.execPath, ['--input-type=module', '-e', script], {
        env: { ...process.env, TANKTOK_STREAM_FILE: ctx.streamFile, TIKTOK_STREAM_ID: 'env-loses' },
        stdio: ['ignore', 'pipe', 'pipe'],
      });
      let out = '';
      child.stdout.on('data', (buf) => (out += buf.toString()));
      const code = await new Promise((resolve) => child.once('exit', resolve));
      assert.equal(code, 0, 'fresh process exited cleanly');
      assert.equal(out, 'other', 'persisted filter wins on a fresh start');
    });
  } finally {
    await cleanup(ctx);
  }
});
