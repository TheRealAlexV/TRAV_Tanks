// Wiring: every planned gift and like effect driven through the real bridge.
//
//   node --test bridge/tests/wiring.mjs
//
// The unit suites test the handlers in isolation. This file proves the live
// event path reaches them: one synthetic TikBox envelope in, one observable
// change out (credits, deadline, a control frame on the game socket, ammo in
// the game's own state). A fake TikBox speaks the envelope; the game is the
// real subprocess, so a shell or a Special Round is asserted against its state,
// not against the bridge's bookkeeping.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { createHash } from 'node:crypto';
import net from 'node:net';
import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { createBridge } from '../index.mjs';
import { PREMIUM_KEYS } from '../menu.mjs';
import { FUTURE_ENCOUNTER_GIFT_ID } from '../config.mjs';

const HERE = fileURLToPath(new URL('.', import.meta.url));
const GAME_DIR = join(HERE, '..', '..', 'game');
const ROOT = '/tmp/opencode';
const GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';
const STREAM = 'default';

const PREMIUM = new Set(PREMIUM_KEYS);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(fn, { timeout = 8000, interval = 25, label = 'condition' } = {}) {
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
    sockets.add(socket);
    socket.on('close', () => sockets.delete(socket));
    socket.on('error', () => sockets.delete(socket));
    socket.on('data', () => {}); // the bridge never speaks; drain anyway
  });

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  return {
    port: server.address().port,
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
    id: over.id ?? `wire-${++seq}`,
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
  const dir = mkdtempSync(join(ROOT, 'tanktok-wiring-'));
  const tikbox = await startFakeTikBox();
  const gamePort = await freePort();
  // The game only registers a bridge (and therefore only relays ledger control
  // frames such as `ffa`) when a bridge token is configured. Share one.
  const bridgeToken = 'wiring-bridge-token';
  writeFileSync(join(dir, 'bridge.token'), bridgeToken + '\n');

  const game = spawn('python3', ['-m', 'tanktok', '--host', '127.0.0.1', '--port', String(gamePort), '--mode', 'two'], {
    cwd: GAME_DIR,
    env: {
      ...process.env,
      PYTHONPATH: GAME_DIR,
      TANKTOK_OPERATOR_TOKEN_FILE: '/dev/null',
      TANKTOK_BRIDGE_TOKEN_FILE: join(dir, 'bridge.token'),
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let gameLog = '';
  game.stdout.on('data', (buf) => (gameLog += buf.toString()));
  game.stderr.on('data', (buf) => (gameLog += buf.toString()));

  const ctx = { dir, tikbox, game, gamePort, gameLog: () => gameLog, bridge: null, cmds: [], overlays: [], closed: false };

  try {
    await waitPort(gamePort);

    ctx.bridge = createBridge({
      tikboxUrl: `ws://127.0.0.1:${tikbox.port}/ws`,
      streamId: STREAM,
      gameUrl: `ws://127.0.0.1:${gamePort}/game`,
      dbPath: join(dir, 'tanktok.db'),
      bridgeToken,
      log: process.env.TANKTOK_DEBUG ? (line) => console.error('[bridge]', line) : () => {},
    });
    ctx.bridge.events.on('overlay', (payload) => ctx.overlays.push(payload));

    await Promise.race([
      ctx.bridge.start(),
      sleep(15000).then(() => {
        throw new Error(`bridge did not start:\n${gameLog}`);
      }),
    ]);
    await waitFor(() => ctx.bridge.game.state, { timeout: 15000, label: 'first game state' });

    // Everything the bridge sends the game, so a steal's pinned power or the
    // menu's shell load can be asserted on the wire.
    const gameCommand = ctx.bridge.game.command.bind(ctx.bridge.game);
    ctx.bridge.game.command = (msg) => {
      ctx.cmds.push(msg);
      return gameCommand(msg);
    };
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
    await Promise.race([exited, sleep(3000)]);
    if (ctx.game.exitCode == null) ctx.game.kill('SIGKILL');
    await ctx.tikbox.close();
    rmSync(ctx.dir, { recursive: true, force: true });
  }
}

test('M5b: the live event path reaches every planned effect', async (t) => {
  let ctx = null;
  try {
    ctx = await setup();
    const { bridge, tikbox } = ctx;
    const send = (env) => tikbox.send(env);
    const balance = (userId) => bridge.store.getBalance(userId) ?? { coins: 0 };
    const gift = (userId, { id = 5655, coins = 1, repeat = 1 } = {}) =>
      send(
        envelope('gift', userId, {
          gift_id: id,
          gift_name: 'Gift',
          diamond_count: coins,
          repeat_count: repeat,
          combo_count: repeat,
          repeat_end: false,
          gift_type: 1,
          icon_url: null,
        })
      );
    const chat = (userId, text, extra = {}) =>
      send(envelope('chat', userId, { comment: text, is_command: false, command: null, command_args: null, ...extra }));
    const like = (userId, count) => send(envelope('like', userId, { like_count: count, total_likes: count }));

    await t.test('1. Roses extend the live clock: five Roses = +10s, capped at 60s', async () => {
      // A 3-coin first gift seats alice on team A and buys her the first turn.
      gift('alice', { coins: 3 });
      await waitFor(() => bridge.turn.running && bridge.turn.controller() === 'alice', { label: 'turn on alice' });

      const base = bridge.turn.turnMs;
      assert.equal(base, 30000, 'a turn starts at 30s');

      gift('alice', { repeat: 5 });
      await waitFor(() => bridge.turn.turnMs > base, { label: 'rose extension' });
      assert.equal(bridge.turn.turnMs, base + 10000, 'five Roses add exactly 10s');
      assert.equal(bridge.turn.deadline - bridge.turn.turnStartedAt, base + 10000, 'the deadline moved, not just a counter');

      gift('alice', { repeat: 30 }); // asks for +60s, the engine caps the total
      await waitFor(() => bridge.turn.turnMs === 60000, { label: 'rose cap' });
      assert.equal(bridge.turn.deadline - bridge.turn.turnStartedAt, 60000, 'cap holds on the deadline too');
      assert.equal(bridge.turn.controller(), 'alice', 'an extension never changes who controls the turn');
    });

    await t.test('2. 1000 likes fire a Special Round that reloads both tanks in the game', async () => {
      const before = Object.fromEntries(bridge.game.state.tanks.map((t) => [t.index, t.ammo]));
      like('liker-1', 1000);

      const ammo = await waitFor(
        () => {
          const tanks = bridge.game.state?.tanks ?? [];
          return tanks.length >= 2 && tanks.every((t) => PREMIUM.has(t.ammo)) ? tanks : null;
        },
        { label: 'both tanks on a premium shell' }
      );
      for (const tank of ammo) {
        assert.ok(PREMIUM.has(tank.ammo), `tank ${tank.index} ammo ${tank.ammo} is not a premium shell`);
        assert.notEqual(tank.ammo, before[tank.index], 'the special round actually loaded a new shell');
      }
      assert.ok(ctx.overlays.some((o) => o.now), 'the overlay still publishes');
    });

    await t.test('3. a 100-coin gift opens the 9-shell menu; 0 pages; expiry picks at random in-game', async () => {
      const shellsSelected = [];
      bridge.events.on('shell_selected', (p) => shellsSelected.push(p));

      gift('bob', { id: 12345, coins: 100 });
      const menu = await waitFor(() => bridge.menu.pending(), { label: 'shell menu open' });
      assert.equal(menu.viewer, 'bob');
      assert.equal(menu.numbers.length, 9, 'nine numbered shells on page one');

      // `0` pages forward, and the chat digit is eaten before grammar parsing.
      chat('bob', '0');
      const paged = await waitFor(() => bridge.menu.pending()?.page === 1 ? bridge.menu.pending() : null, { label: 'menu paged' });
      assert.equal(paged.numbers.length, 7, 'the second page holds the remaining seven');

      // 20s with no choice: the ticker picks one so the gift is never wasted.
      bridge.menu.menu.expiresAt = Date.now() - 1;
      const chosen = await waitFor(() => shellsSelected.find((s) => s.reason === 'expired') ?? shellsSelected[0], {
        label: 'random fallback',
      });
      assert.ok(PREMIUM.has(chosen.key), `expired pick ${chosen.key} must come from the premium set`);
      const loaded = await waitFor(() => ctx.cmds.find((c) => c.t === 'effect' && c.kind === 'shell'), {
        label: 'shell load sent to the game',
      });
      assert.equal(loaded.key, chosen.key);
      assert.equal(loaded.i, 1, "bob's team B tank is game index 1");
    });

    await t.test('4. followRole on the envelope reaches the roster as the follower badge', async () => {
      chat('alice', 'nice', { follow_role: 2 });
      const payload = await waitFor(
        () => ctx.overlays.filter((o) => o.viewers?.some((v) => v.id === 'alice' && v.follower)).pop(),
        { label: 'follower badge in the overlay' }
      );
      const alice = payload.viewers.find((v) => v.id === 'alice');
      assert.equal(alice.follower, true);
      assert.equal(bridge.store.getMeta('follow:alice'), '2');
    });

    await t.test('5. chat grammar is accepted only from the controller', async () => {
      const aims = () => ctx.cmds.filter((c) => c.t === 'aim');
      const ignoredBefore = bridge.turn.ignored;
      const before = aims().length;

      chat('bob', 'a:91'); // bob is seated on team B, the turn is alice's
      await sleep(300);
      assert.equal(aims().length, before, 'a non-controller chat never reaches the tank');
      assert.ok(bridge.turn.ignored > ignoredBefore, 'it is counted as ignored for the operator console');

      chat('alice', 'a:91');
      const sent = await waitFor(() => aims().find((c) => c.a === 91 && c.i === 0), { label: 'aim from the controller' });
      assert.equal(sent.a, 91);
    });

    await t.test('6. a Future Encounter steals the turn at 100% power and the victim keeps the credit', async () => {
      const refused = [];
      bridge.events.on('steal_refused', (p) => refused.push(p));
      const victimCoins = balance('alice').coins;
      assert.ok(victimCoins > 0, 'alice holds a credit to keep');

      gift('bob', { id: FUTURE_ENCOUNTER_GIFT_ID, coins: 1000 });
      await waitFor(() => bridge.turn.stealing?.stealer === 'bob', { label: 'steal started' });

      assert.equal(bridge.turn.controller(), 'bob', 'chat now belongs to the stealer');
      assert.equal(bridge.turn.stealing.lockedPower, 100);
      const power = await waitFor(() => ctx.cmds.find((c) => c.t === 'power' && c.p === 100), { label: 'pinned power on the wire' });
      assert.equal(power.i, 0, "the enemy tank (team A's) is forced to 100%");
      assert.equal(balance('alice').coins, victimCoins, 'the victim does not lose their turn credit');

      // Three is the per-match limit; the fourth gift is refused.
      gift('bob', { id: FUTURE_ENCOUNTER_GIFT_ID, coins: 1000 });
      gift('bob', { id: FUTURE_ENCOUNTER_GIFT_ID, coins: 1000 });
      gift('bob', { id: FUTURE_ENCOUNTER_GIFT_ID, coins: 1000 });
      await waitFor(() => refused.some((r) => r.reason === 'limit'), { label: 'fourth steal refused' });
      assert.equal(bridge.turn.steals.get('bob'), 3);
    });
  } finally {
    if (ctx) await teardown(ctx);
  }
});

/** A bare console client on the game socket: send a control frame, read the reply. */
function connectConsole(port) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(`ws://127.0.0.1:${port}/game`);
    const results = [];
    ws.addEventListener('message', (ev) => {
      if (typeof ev.data !== 'string') return;      // binary state frame
      try {
        const msg = JSON.parse(ev.data);
        if (msg && typeof msg.cmd === 'string') results.push(msg);
      } catch { /* not JSON */ }
    });
    ws.addEventListener('open', () => resolve({
      send: (m) => ws.send(JSON.stringify(m)),
      results,
      close: () => ws.close(),
    }));
    ws.addEventListener('error', () => reject(new Error('control console failed to connect')));
  });
}

test('M5c: Free For All is a real toggle: likes buy seats and turns, coins untouched', async () => {
  let ctx = null;
  let panel = null;
  try {
    ctx = await setup();
    const { bridge, tikbox } = ctx;
    const send = (env) => tikbox.send(env);
    const like = (userId, count) => send(envelope('like', userId, { like_count: count, total_likes: count }));
    const balance = (userId) => bridge.store.getBalance(userId) ?? { coins: 0, likes: 0, team: null };
    const seated = (userId) => bridge.seats.roster().some((r) => r.user_id === userId);

    // --- off: a like is only a Special Round tick, never a seat or a credit.
    like('liker-off', 1);
    await sleep(600);
    assert.equal(seated('liker-off'), false, 'FFA off: 1 like seats nobody');
    assert.equal(Number(balance('liker-off').likes ?? 0), 0, 'FFA off: no like credit banked');

    // --- toggle on through the real relay: console -> game -> bridge -> console.
    panel = await connectConsole(ctx.gamePort);
    panel.send({ t: 'ffa' });
    const on = await waitFor(() => panel.results.find((r) => r.cmd === 'ffa'), { label: 'ffa control_result' });
    assert.equal(on.ok, true, `the bridge accepted the toggle: ${JSON.stringify(on)}`);
    assert.equal(bridge.state.ffa, true, 'bridge state follows the control frame');
    assert.equal(bridge.turn.cfg.currency, 'likes', 'turns now cost likes');
    assert.equal(bridge.ledger.ffa, true);
    assert.equal(bridge.overlayPayload().ffa, true, 'the payload publishes FFA');
    assert.equal(bridge.overlayPayload().currency, 'likes');

    // --- on: one like seats, one like buys a turn, coins are untouched.
    like('like-a', 1);
    like('like-b', 1);
    await waitFor(() => seated('like-a') && seated('like-b'), { label: 'likes seated two viewers' });
    for (const id of ['like-a', 'like-b']) {
      assert.equal(Number(balance(id).likes), 1, `${id} banked exactly one like`);
      assert.equal(Number(balance(id).coins ?? 0), 0, `${id} coins stay zero`);
    }
    assert.ok(bridge.store.allBalances().every((r) => Number(r.coins ?? 0) === 0),
      'the coin ledger is untouched by FFA likes');

    const buyer = await waitFor(() => (bridge.turn.running ? bridge.turn.controller() : null),
      { label: 'one like bought the turn' });
    assert.ok(['like-a', 'like-b'].includes(buyer), 'the controller was seated by a like');
    assert.equal(balance(buyer).team, bridge.turn.team, 'the buying like is on the aiming team');
    assert.equal(bridge.turn.turnMs, 30000, 'FFA keeps the 30s clock');
    const payload = bridge.overlayPayload();
    assert.equal(payload.viewers.find((v) => v.id === buyer).credits, 1, 'the roster count is likes');
    assert.equal(payload.turn_viewer.credits, 1, 'the turn card count is likes');

    // --- toggle off: limits return, banked FFA credit is preserved.
    panel.send({ t: 'ffa' });
    const off = await waitFor(() => panel.results.filter((r) => r.cmd === 'ffa')[1], { label: 'ffa off result' });
    assert.equal(off.ok, true);
    assert.equal(bridge.state.ffa, false);
    assert.equal(bridge.turn.cfg.currency, 'coins');
    assert.equal(bridge.overlayPayload().ffa, false);
    assert.equal(Number(balance(buyer).likes), 1, 'banked FFA credit survives toggle-off');

    like('liker-off-2', 1);
    await sleep(600);
    assert.equal(seated('liker-off-2'), false, 'FFA off again: 1 like seats nobody');
    assert.equal(Number(balance('liker-off-2').likes ?? 0), 0);

    // --- 1000 likes still fire the Special Round with FFA off.
    like('liker-off-3', 1000);
    await waitFor(() => ctx.cmds.some((c) => c.t === 'effect' && c.kind === 'special'),
      { label: 'special round on 1000 likes' });
  } finally {
    panel?.close();
    if (ctx) await teardown(ctx);
  }
});
