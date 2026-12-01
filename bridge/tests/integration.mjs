// M5 integration: the real bridge, a fake TikBox, the real game.
//
//   node bridge/tests/integration.mjs
//
// A tiny RFC6455 server speaks the TikBox envelope; the game runs as a real
// subprocess (`python3 -m tanktok --mode two`). Asserts seating, dedupe,
// control-frame and stream filtering, a chat command reaching the game, the
// Special Round edge, and gift value.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { createHash } from 'node:crypto';
import net from 'node:net';
import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { createBridge } from '../index.mjs';
import { CAP } from '../config.mjs';

const HERE = fileURLToPath(new URL('.', import.meta.url));
const GAME_DIR = join(HERE, '..', '..', 'game');
const ROOT = '/tmp/opencode';
const GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';
const STREAM = 'default';

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(fn, { timeout = 5000, interval = 25, label = 'condition' } = {}) {
  const started = Date.now();
  for (;;) {
    const value = await fn();
    if (value) return value;
    if (Date.now() - started > timeout) throw new Error(`timeout after ${timeout}ms waiting for ${label}`);
    await sleep(interval);
  }
}

async function freePort() {
  const server = net.createServer();
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  await new Promise((resolve) => server.close(resolve));
  return port;
}

async function waitPort(port, timeout = 15000) {
  await waitFor(
    () =>
      new Promise((resolve) => {
        const socket = net.connect(port, '127.0.0.1');
        socket.once('connect', () => {
          socket.destroy();
          resolve(true);
        });
        socket.once('error', () => resolve(false));
      }),
    { timeout, interval: 100, label: `game port ${port}` }
  );
}

async function assertPortFree(port) {
  const open = await new Promise((resolve) => {
    const socket = net.connect(port, '127.0.0.1');
    socket.once('connect', () => {
      socket.destroy();
      resolve(true);
    });
    socket.once('error', () => resolve(false));
  });
  assert.equal(open, false, `port ${port} is still accepting connections after teardown`);
}

/** One unmasked server->client text frame (0x81). */
function wsTextFrame(text) {
  const payload = Buffer.from(text, 'utf8');
  const len = payload.length;
  let header;
  if (len < 126) {
    header = Buffer.from([0x81, len]);
  } else if (len < 65536) {
    header = Buffer.alloc(4);
    header[0] = 0x81;
    header[1] = 126;
    header.writeUInt16BE(len, 2);
  } else {
    header = Buffer.alloc(10);
    header[0] = 0x81;
    header[1] = 127;
    header.writeBigUInt64BE(BigInt(len), 2);
  }
  return Buffer.concat([header, payload]);
}

/** The smallest useful TikBox: handshake, then broadcast text frames. */
async function startFakeTikBox() {
  const sockets = new Set();
  const server = createServer((req, res) => {
    res.writeHead(404);
    res.end();
  });

  server.on('upgrade', (req, socket) => {
    const key = req.headers['sec-websocket-key'];
    const accept = createHash('sha1').update(key + GUID).digest('base64');
    socket.write(
      'HTTP/1.1 101 Switching Protocols\r\n' +
        'Upgrade: websocket\r\n' +
        'Connection: Upgrade\r\n' +
        `Sec-WebSocket-Accept: ${accept}\r\n\r\n`
    );
    socket.on('error', () => {});
    socket.on('data', (buf) => {
      // The only inbound frame we care about is the client's close.
      if (buf.length && (buf[0] & 0x0f) === 0x8) socket.end();
    });
    sockets.add(socket);
    socket.on('close', () => sockets.delete(socket));
  });

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();

  return {
    port,
    get clients() {
      return sockets.size;
    },
    send(env) {
      const frame = wsTextFrame(JSON.stringify(env));
      for (const socket of sockets) socket.write(frame);
    },
    async close() {
      for (const socket of sockets) socket.destroy();
      sockets.clear();
      await new Promise((resolve) => server.close(resolve));
    },
  };
}

let seq = 0;

/** A TikBox envelope; timestamp is unix SECONDS on purpose. */
function envelope(event_type, userId, data, over = {}) {
  return {
    id: over.id ?? `evt-${++seq}`,
    event_type,
    timestamp: Date.now() / 1000,
    user_id: userId,
    username: String(userId),
    display_name: `Display ${userId}`,
    profile_picture_url: null,
    data,
    is_simulated: false,
    stream_id: over.stream_id ?? STREAM,
    ...over,
  };
}

async function setup() {
  const dir = mkdtempSync(join(ROOT, 'tanktok-int-'));
  const tikbox = await startFakeTikBox();
  const gamePort = await freePort();

  const game = spawn('python3', ['-m', 'tanktok', '--host', '127.0.0.1', '--port', String(gamePort), '--mode', 'two'], {
    cwd: GAME_DIR,
    // Hermetic: do not inherit the host's /etc/tanktok/*.token files, or the
    // test's unauthenticated bridge is a plain viewer and every control is
    // refused with 'refused-role' (which is exactly what a provisioned CT did).
    env: {
      ...process.env,
      PYTHONPATH: GAME_DIR,
      TANKTOK_OPERATOR_TOKEN_FILE: '/dev/null',
      TANKTOK_BRIDGE_TOKEN_FILE: '/dev/null',
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let gameLog = '';
  game.stdout.on('data', (buf) => {
    gameLog += buf.toString();
  });
  game.stderr.on('data', (buf) => {
    gameLog += buf.toString();
  });

  const ctx = {
    dir,
    tikbox,
    game,
    gamePort,
    gameLog: () => gameLog,
    bridge: null,
    states: [],
    gifts: [],
    specials: [],
    closed: false,
  };

  try {
    await waitPort(gamePort);

    ctx.bridge = createBridge({
      tikboxUrl: `ws://127.0.0.1:${tikbox.port}/ws`,
      streamId: STREAM,
      gameUrl: `ws://127.0.0.1:${gamePort}/game`,
      dbPath: join(dir, 'tanktok.db'),
      log: () => {},
    });
    ctx.bridge.events.on('state', (state) => ctx.states.push(state));
    ctx.bridge.events.on('gift', (payload) => ctx.gifts.push(payload));
    ctx.bridge.events.on('special_round', (payload) => ctx.specials.push(payload));

    await Promise.race([
      ctx.bridge.start(),
      sleep(15000).then(() => {
        throw new Error(`bridge did not start:\n${gameLog}`);
      }),
    ]);

    await waitFor(() => ctx.bridge.game.state, { timeout: 15000, label: 'first game state' });
    return ctx;
  } catch (err) {
    if (ctx.bridge) ctx.bridge.close();
    game.kill('SIGKILL');
    await tikbox.close();
    rmSync(dir, { recursive: true, force: true });
    throw new Error(`${err.message}\n--- game output ---\n${gameLog}`);
  }
}

async function teardown(ctx) {
  if (ctx.closed) return;
  ctx.closed = true;
  try {
    ctx.bridge?.close();
  } finally {
    const exited = new Promise((resolve) => ctx.game.once('exit', resolve));
    ctx.game.kill('SIGTERM');
    await Promise.race([exited, sleep(5000)]);
    if (ctx.game.exitCode === null && ctx.game.signalCode === null) ctx.game.kill('SIGKILL');
    await Promise.race([exited, sleep(2000)]);
    await ctx.tikbox.close();
    rmSync(ctx.dir, { recursive: true, force: true });
  }
}

test('M5: bridge wired to TikBox and the game', async (t) => {
  let ctx = null;
  try {
    ctx = await setup();
    const { bridge, tikbox } = ctx;
    const send = (env) => tikbox.send(env);
    const balance = (userId) => bridge.store.getBalance(userId);

    await t.test('1. a gift seats the viewer on team A with 1 turn', async () => {
      const gift = envelope('gift', 'viewer-1', {
        gift_id: 5655,
        gift_name: 'Rose',
        diamond_count: 1,
        repeat_count: 1,
        combo_count: 1,
        repeat_end: false,
        gift_type: 1,
        icon_url: null,
      });
      send(gift);

      const row = await waitFor(() => balance('viewer-1'), { label: 'seated viewer' });
      assert.equal(row.team, 'A');
      assert.equal(row.coins, 1);

      const seen = await waitFor(() => ctx.gifts.find((g) => g.ev.eventId === gift.id), {
        label: 'normalised gift event',
      });
      assert.equal(seen.ev.kind, 'gift');
      assert.equal(seen.ev.coins, 1);
      // Envelope timestamps are seconds; the bridge converts once, at the edge.
      assert.ok(seen.ev.ts > 1e12, `ts should be milliseconds, got ${seen.ev.ts}`);
    });

    await t.test('2. the same frame id replayed credits nothing extra', async () => {
      const replay = envelope('gift', 'viewer-1', {
        gift_id: 5655,
        gift_name: 'Rose',
        diamond_count: 1,
        repeat_count: 1,
        combo_count: 1,
        repeat_end: false,
        gift_type: 1,
      }, { id: ctx.gifts[0].ev.eventId });
      const before = balance('viewer-1').coins;
      const framesBefore = bridge.tikbox.frames;
      send(replay);
      await sleep(400);
      assert.equal(balance('viewer-1').coins, before, 'replay must not add credit');
      assert.equal(bridge.tikbox.frames, framesBefore, 'replay must not reach the handler');
    });

    await t.test('3. a control frame with "type" is ignored and does not throw', async () => {
      const before = bridge.store.allBalances().length;
      const framesBefore = bridge.tikbox.frames;
      send({ type: 'overlay_visibility', overlay: 'gift_menu', visible: false, timestamp: Date.now() / 1000 });
      send({ type: 'obs_scene_switch', scene: 'Gameplay' });
      await sleep(400);
      assert.equal(bridge.store.allBalances().length, before);
      assert.equal(bridge.tikbox.frames, framesBefore);
      assert.equal(bridge.game.connected, true, 'bridge must survive a control frame');
    });

    await t.test('4. a frame for another stream_id is filtered out', async () => {
      send(envelope('gift', 'viewer-other', {
        gift_id: 5655,
        gift_name: 'Rose',
        diamond_count: 1,
        repeat_count: 1,
        repeat_end: false,
        gift_type: 1,
      }, { stream_id: 'other-stream' }));
      await sleep(400);
      assert.equal(balance('viewer-other'), null, 'other stream must not be credited');
    });

    await t.test('5. chat from the seated viewer fires the tank within 5s', async () => {
      await waitFor(
        () => bridge.game.state?.phase === 'AIMING' && bridge.game.state?.turn === 0,
        { timeout: 10000, label: 'game ready on team A' }
      );
      const from = ctx.states.length;

      send(envelope('chat', 'viewer-1', {
        comment: 'a:78 p:80 fire!',
        is_command: false,
        command: null,
        command_args: null,
      }));

      const shotPhases = new Set(['FLIGHT', 'IMPACT', 'SETTLE', 'DESTRUCTION', 'BLESSING', 'RESULT']);
      const hit = await waitFor(
        () => ctx.states.slice(from).find((s) => shotPhases.has(s.phase) || s.turn !== 0),
        { timeout: 5000, label: 'shot fired or turn passed to team B' }
      );
      assert.ok(
        shotPhases.has(hit.phase) || hit.turn === 1,
        `expected a shot (phase change) or turn -> team B, got ${JSON.stringify(hit)}`
      );
    });

    await t.test('6. likes increment the counter and exactly one 1,000-like Special Round fires', async () => {
      send(envelope('like', 'liker-1', { like_count: 1, total_likes: 1 }));
      await waitFor(() => Number(bridge.store.getMeta('likes:total')) === 1, { label: 'like counter at 1' });

      send(envelope('like', 'liker-1', { like_count: 1000, total_likes: 1001 }));
      await waitFor(() => Number(bridge.store.getMeta('likes:total')) === 1001, { label: 'like counter at 1001' });
      await sleep(300);

      assert.equal(ctx.specials.length, 1, 'exactly one special_round for the 1,000th like');
      assert.equal(ctx.specials[0].at, 1000);
    });

    await t.test('7. repeat_count 5 x diamond_count 99 credits to the ledger cap, once', async () => {
      const gift = envelope('gift', 'viewer-7', {
        gift_id: 9999,
        gift_name: 'Galaxy',
        diamond_count: 99,
        repeat_count: 5,
        combo_count: 5,
        repeat_end: false,
        gift_type: 1,
      });
      send(gift);

      const row = await waitFor(() => balance('viewer-7'), { label: 'viewer-7 seated' });
      assert.equal(row.coins, CAP, `expected the capped ${CAP} coins, got ${row.coins}`);

      const credits = ctx.gifts.filter((g) => g.ev.userId === 'viewer-7');
      assert.equal(credits.length, 1, 'one gift frame is one credit event, not five');
      assert.equal(credits[0].res.added, CAP);
      assert.equal(credits[0].ev.coins, 495, 'value = diamond_count * repeat_count');
    });
  } finally {
    if (ctx) await teardown(ctx);
  }

  if (ctx) await assertPortFree(ctx.gamePort);
});
