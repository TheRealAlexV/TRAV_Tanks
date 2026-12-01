// One-command local demo: the whole tanktok loop with no TikTok.
//
//   node bridge/demo.mjs
//
// Starts the real game (`python3 -m tanktok --mode two`) on a free port, runs
// a fake TikBox WebSocket server in-process, points the real bridge at both,
// and plays a scripted timeline with human pacing. Open the printed URL in a
// browser to watch the same game the script is driving.
//
// Stdlib only. No files outside bridge/ are touched.

import { createServer } from 'node:http';
import { createHash } from 'node:crypto';
import net from 'node:net';
import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { createBridge } from './index.mjs';
import { PREMIUM_KEYS } from './menu.mjs';

const HERE = fileURLToPath(new URL('.', import.meta.url));
const GAME_DIR = join(HERE, '..', 'game');
const ROOT = '/tmp/opencode';
const GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';
const STREAM = 'default';

/** Shot phases in the game's state machine; seeing one means the tank fired. */
const SHOT_PHASES = new Set(['FLIGHT', 'IMPACT', 'SETTLE', 'DESTRUCTION', 'BLESSING']);

const startedAt = Date.now();
const say = (line) => console.log(`[${((Date.now() - startedAt) / 1000).toFixed(1)}s] ${line}`);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(fn, { timeout = 8000, interval = 40, label = 'condition' } = {}) {
  const since = Date.now();
  for (;;) {
    const value = await fn();
    if (value) return value;
    if (Date.now() - since > timeout) throw new Error(`timeout after ${timeout}ms waiting for ${label}`);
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

async function httpAnswers(port, path = '/game') {
  return new Promise((resolve) => {
    const req = net.connect(port, '127.0.0.1', () => {
      req.write(`GET ${path} HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n`);
    });
    let buf = '';
    req.on('data', (chunk) => {
      buf += chunk.toString();
    });
    req.on('end', () => resolve(/^HTTP\/1\.[01] 200/.test(buf)));
    req.on('error', () => resolve(false));
    req.setTimeout(2000, () => {
      req.destroy();
      resolve(false);
    });
  });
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
      if (buf.length && (buf[0] & 0x0f) === 0x8) socket.end();
    });
    sockets.add(socket);
    socket.on('close', () => sockets.delete(socket));
  });

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();

  return {
    port,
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

const VIEWERS = {
  v1: { userId: '7001', username: 'ada', displayName: 'Ada', team: '?' },
  v2: { userId: '7002', username: 'bo', displayName: 'Bo', team: '?' },
  v3: { userId: '7003', username: 'cy', displayName: 'Cy', team: '?' },
  v4: { userId: '7004', username: 'di', displayName: 'Di', team: '?' },
};

let seq = 0;

/** A TikBox envelope; timestamp is unix SECONDS. */
function envelope(event_type, viewer, data) {
  return {
    id: `demo-${++seq}`,
    event_type,
    timestamp: Date.now() / 1000,
    user_id: viewer.userId,
    username: viewer.username,
    display_name: viewer.displayName,
    profile_picture_url: null,
    data,
    is_simulated: false,
    stream_id: STREAM,
  };
}

/** Free port, the real game, and the panel URL. */
async function startGame() {
  const port = await freePort();
  const child = spawn(
    'python3',
    ['-m', 'tanktok', '--host', '127.0.0.1', '--port', String(port), '--mode', 'two'],
    { cwd: GAME_DIR, env: { ...process.env, PYTHONPATH: GAME_DIR }, stdio: ['ignore', 'pipe', 'pipe'] }
  );

  let output = '';
  child.stdout.on('data', (buf) => {
    output += buf.toString();
  });
  child.stderr.on('data', (buf) => {
    output += buf.toString();
  });

  await waitFor(() => httpAnswers(port), { timeout: 20000, interval: 100, label: `game on port ${port}` });
  return { child, port, output: () => output };
}

async function stopGame(game) {
  if (!game || game.child.exitCode !== null || game.child.signalCode !== null) return;
  const exited = new Promise((resolve) => game.child.once('exit', resolve));
  game.child.kill('SIGTERM');
  await Promise.race([exited, sleep(5000)]);
  if (game.child.exitCode === null && game.child.signalCode === null) {
    game.child.kill('SIGKILL');
    await Promise.race([exited, sleep(2000)]);
  }
}

// ---------------------------------------------------------------------------

async function main() {
  let game = null;
  let tikbox = null;
  let bridge = null;
  const dir = mkdtempSync(join(ROOT, 'tanktok-demo-'));

  const stats = {
    turns: 0,
    shots: 0,
    hits: 0,
    specials: 0,
    shells: [],
    ignored: 0,
    likes: 0,
    lastHp: null,
    lastRound: null,
  };

  const cleanup = async () => {
    try {
      bridge?.close();
    } catch {
      // already closed
    }
    try {
      await tikbox?.close();
    } catch {
      // already closed
    }
    await stopGame(game);
    rmSync(dir, { recursive: true, force: true });
  };

  const onSignal = (signal) => {
    say(`${signal}: stopping`);
    void cleanup().then(() => process.exit(130));
  };
  process.once('SIGINT', onSignal);
  process.once('SIGTERM', onSignal);

  try {
    game = await startGame();
    const url = `http://127.0.0.1:${game.port}/game`;
    say(`game is up.  OPEN THIS IN A BROWSER: ${url}`);

    tikbox = await startFakeTikBox();
    say(`fake TikBox listening on ws://127.0.0.1:${tikbox.port}/ws (stream "${STREAM}")`);

    bridge = createBridge({
      tikboxUrl: `ws://127.0.0.1:${tikbox.port}/ws`,
      streamId: STREAM,
      gameUrl: `ws://127.0.0.1:${game.port}/game`,
      dbPath: join(dir, 'tanktok.db'),
      log: (line) => {
        // Surface only the lines a watcher needs: connection trouble and stalls.
        if (/^(game|tikbox)/.test(line) || /no_credits/.test(line)) say(`bridge: ${line}`);
      },
    });

    bridge.events.on('special_round', (payload) => {
      stats.specials += 1;
      say(`*** SPECIAL ROUND at ${payload.at} likes (effect lands in M7) ***`);
    });
    bridge.events.on('shell_selected', (payload) => {
      // The menu names the pick by key (menu.mjs); only the turn engine's own
      // grammar path carries a shell number, and the demo uses neither.
      const pick = payload.key ?? payload.shell;
      if (!stats.shells.includes(pick)) stats.shells.push(pick);
      say(`shell menu: ${VIEWERS.v1.displayName} picked shell ${pick} (page ${payload.page ?? '-'}, ${payload.how ?? 'menu'})`);
    });
    bridge.events.on('no_credits', ({ team }) => {
      say(`bridge: no viewer on team ${team} holds a turn credit`);
    });
    // Proof line: the overlay payload carries a display name plus the stable id.
    let overlayShown = false;
    bridge.events.on('overlay', (data) => {
      if (overlayShown || !Array.isArray(data.viewers) || data.viewers.length === 0) return;
      overlayShown = true;
      for (const v of data.viewers) say(`overlay viewer: name="${v.name}" id=${v.id}`);
      if (data.turn_viewer) say(`overlay turn: name="${data.turn_viewer.name}" id=${data.turn_viewer.id}`);
    });
    bridge.events.on('state', (state) => {
      if (stats.lastRound === null) stats.lastRound = state.round;
      else if (state.round !== stats.lastRound) {
        stats.lastRound = state.round;
        say(`round ${state.round} begins`);
      }
      if (stats.lastHp) {
        for (const tank of state.tanks) {
          const before = stats.lastHp[tank.index];
          if (before != null && tank.hp < before) {
            stats.hits += 1;
            say(`  hit! team ${tank.team === 0 ? 'A' : 'B'} tank drops to ${tank.hp}/${tank.max_hp} hp`);
          }
        }
      }
      stats.lastHp = Object.fromEntries(state.tanks.map((t) => [t.index, t.hp]));
    });

    // Everything the bridge sends the game, so the demo can prove the shell pick
    // command on the wire instead of trusting the menu's event shape.
    const sentCommands = [];
    const gameCommand = bridge.game.command.bind(bridge.game);
    bridge.game.command = (msg) => {
      sentCommands.push(msg);
      return gameCommand(msg);
    };

    const send = (env) => tikbox.send(env);
    const gift = (viewer, { giftId = 5655, name = 'Rose', coins = 1 } = {}) =>
      send(
        envelope('gift', viewer, {
          gift_id: giftId,
          gift_name: name,
          diamond_count: coins,
          repeat_count: 1,
          combo_count: 1,
          repeat_end: false,
          gift_type: 1,
          icon_url: null,
        })
      );
    const chat = (viewer, text) =>
      send(
        envelope('chat', viewer, {
          comment: text,
          is_command: false,
          command: null,
          command_args: null,
        })
      );

    // Gift results come from the bridge event, never from a balance read: a
    // read can land before the frame is applied.
    const giftWaiters = [];
    bridge.events.on('gift', (payload) => {
      for (const waiter of giftWaiters.splice(0)) waiter(payload);
    });
    const nextGift = () =>
      Promise.race([
        new Promise((resolve) => giftWaiters.push(resolve)),
        sleep(5000).then(() => {
          throw new Error('gift was not credited within 5s');
        }),
      ]);

    await bridge.start();
    await waitFor(() => bridge.game.state, { timeout: 10000, label: 'first game state' });
    say('bridge connected: TikBox -> ledger/turns -> game');

    // Control frames share the socket; the bridge must ignore them.
    send({ type: 'clear_overlays', timestamp: Date.now() / 1000 });
    send({ type: 'overlay_visibility', overlay: 'shell_menu', visible: false });
    say('sent control frames with a top-level "type" (they must be ignored)');

    const seatTeamOf = (userId) => bridge.store.getBalance(userId)?.team ?? '?';

    // --- seating: four Roses, two per side --------------------------------
    for (const key of ['v1', 'v2', 'v3', 'v4']) {
      const viewer = VIEWERS[key];
      const credited = nextGift();
      gift(viewer);
      await credited;
      viewer.team = seatTeamOf(viewer.userId);
      say(
        `gift: ${viewer.displayName} sent a Rose -> seats on team ${viewer.team}` +
          ` with ${bridge.store.getBalance(viewer.userId).coins} turn`
      );
      await sleep(900);
    }
    const seatsByTeam = (team) =>
      Object.values(VIEWERS)
        .filter((v) => v.team === team)
        .map((v) => v.displayName)
        .join(', ');
    say(`seats: A = ${seatsByTeam('A')} | B = ${seatsByTeam('B')}`);

    // --- a chat from someone who is not the controller is ignored ----------
    const controller = () => String(bridge.turn.controller() ?? '');
    let turnEvents = 0;
    bridge.events.on('turn_started', () => {
      turnEvents += 1;
    });
    bridge.events.on('turn_ended', () => {
      turnEvents += 1;
    });

    const outsider = Object.values(VIEWERS).find((v) => v.userId !== controller());
    await waitFor(() => bridge.game.state?.phase === 'AIMING', { timeout: 10000, label: 'game aiming before the ignored-chat check' });
    const beforeTurn = bridge.game.state.turn;
    const beforePhase = bridge.game.state.phase;
    chat(outsider, 'a:12');
    await sleep(600);
    const after = bridge.game.state;
    if (after.turn !== beforeTurn || after.phase !== beforePhase || turnEvents !== 0) {
      throw new Error(`${outsider.displayName}'s out-of-turn chat reached the game`);
    }
    stats.ignored = 1;
    say(
      `chat: ${outsider.displayName} sent "a:12" out of turn -> ignored` +
        ` (turn.ignored stays ${bridge.turn.ignored}: the bridge gates it before the engine)`
    );

    // --- Heart Me on one viewer: +2 turns ----------------------------------
    const heartMe = VIEWERS.v2;
    const heartMeCredit = nextGift();
    gift(heartMe, { giftId: 7934, name: 'Heart Me', coins: 1 });
    const heartMeRes = await heartMeCredit;
    say(
      `gift: ${heartMe.displayName} sent Heart Me -> +${heartMeRes.res.added} turns,` +
        ` ${heartMeRes.res.coins} banked (2 extra turns)`
    );

    // --- 100-coin gift opens the shell menu (menu is demo-side for now) ----
    const bigSpender = VIEWERS.v1;
    const bigCredit = nextGift();
    gift(bigSpender, { giftId: 9999, name: 'Galaxy', coins: 100 });
    const bigRes = await bigCredit;
    say(
      `gift: ${bigSpender.displayName} sent Galaxy (100 coins) -> +${bigRes.res.added} turns,` +
        ` ${bigRes.res.coins} banked (ledger cap)`
    );
    say(
      'shell menu opened for ' +
        bigSpender.displayName +
        '  page 0: ' +
        PREMIUM_KEYS.slice(0, 4)
          .map((k, i) => `[${i + 1}] ${k}`)
          .join('  ')
    );
    say(`  (the pick below goes out as {t:"effect",kind:"shell",i,key:"${PREMIUM_KEYS[2]}"} and the game loads it)`);

    // --- turns --------------------------------------------------------------
    // Angles are mirrored per side and tuned against this arena so most shots
    // land. Wind is deterministic (the game seeds itself), so the script is
    // reproducible.
    const ANGLES = { A: [62, 58, 66, 60, 64, 56, 61, 59], B: [118, 122, 114, 120, 116, 124, 119, 121] };
    let angleIndex = 0;

    const current = () => bridge.game.state;
    const turnTeam = () => {
      const state = current();
      const tank = state?.tanks?.find((t) => t.index === state.turn);
      return tank ? (tank.team === 0 ? 'A' : 'B') : null;
    };
    const stateLog = [];
    bridge.events.on('state', (state) => {
      stateLog.push(state);
    });

    const likeBatch = async () => {
      const viewer = VIEWERS.v1;
      send(envelope('like', viewer, { like_count: 100, total_likes: stats.likes + 100 }));
      stats.likes += 100;
      await sleep(40);
      say(`like: ${viewer.displayName} sent 100 likes -> ${Number(bridge.store.getMeta('likes:total'))} total`);
      await sleep(260);
    };

    const waitTurn = () =>
      waitFor(
        () => current()?.phase === 'AIMING' && bridge.turn.controller() && turnTeam(),
        { timeout: 15000, label: 'game aiming with a controller' }
      );

    let played = 0;
    let shellProof = null; // {i, key, loaded, reverted} once the menu pick is on the wire
    while (played < 8) {
      await waitTurn();
      const team = turnTeam();
      const who = String(bridge.turn.controller());
      const viewer = Object.values(VIEWERS).find((v) => v.userId === who);
      const angle = ANGLES[team][angleIndex % ANGLES[team].length];
      angleIndex += 1;

      // The 100-coin gifter picks a shell on their first turn: chat "3" -> menu
      // -> {t:"effect",kind:"shell",i,key} -> game loads it, and the state frame
      // reports that key on the tank until the shot spends it.
      if (!stats.shells.length && who === VIEWERS.v1.userId) {
        const expected = PREMIUM_KEYS[2]; // "3" is the third shell of page 0
        chat(VIEWERS.v1, '3');
        await sleep(800);

        const effect = sentCommands.find((m) => m.t === 'effect' && m.kind === 'shell' && m.key === expected);
        if (!effect) {
          const seen = sentCommands.filter((m) => m.t === 'effect');
          throw new Error(
            `shell pick "3" never reached the game: expected {t:"effect",kind:"shell",key:"${expected}"}, ` +
              `sent ${JSON.stringify(seen)}`
          );
        }
        say(`shell pick: chat "3" -> menu -> game ${JSON.stringify(effect)}`);

        const loaded = await waitFor(
          () => {
            const tank = current()?.tanks?.find((t) => t.index === effect.i);
            return tank && tank.ammo === expected ? tank : null;
          },
          { timeout: 4000, label: `tank ${effect.i} to carry ${expected}` }
        );
        say(`state: tank ${effect.i} ammo=${loaded.ammo} (loaded from the menu pick)`);
        shellProof = { i: effect.i, key: expected, loaded: true, reverted: false };
      }

      chat(viewer, `a:${angle}`);
      await sleep(1100);
      chat(viewer, 'p:80');
      await sleep(1100);

      const turnBefore = current().turn;
      const seenFrom = stateLog.length;
      const beforeShot = Date.now();
      chat(viewer, 'fire!');
      const shot = await waitFor(
        () =>
          stateLog
            .slice(seenFrom)
            .find((s) => SHOT_PHASES.has(s.phase) || (s.phase === 'AIMING' && s.turn !== turnBefore)),
        { timeout: 6000, label: `${viewer.displayName}'s shot` }
      );
      played += 1;
      stats.turns += 1;
      stats.shots += 1;
      say(
        `turn ${played}: ${viewer.displayName} (team ${team}) a:${angle} p:80 fire!` +
          ` -> ${shot.phase} in ${((Date.now() - beforeShot) / 1000).toFixed(1)}s`
      );

      // The shot spends the granted shell: the game puts the tank's own ammo back
      // (effects.restore_if_spent) as soon as the shot is in flight, so the very
      // next state frames report the original key again.
      if (shellProof && !shellProof.reverted) {
        const back = await waitFor(
          () => {
            const tank = current()?.tanks?.find((t) => t.index === shellProof.i);
            return tank && tank.ammo !== shellProof.key ? tank : null;
          },
          { timeout: 10000, label: `tank ${shellProof.i} to revert after the shot` }
        );
        say(`state: tank ${shellProof.i} ammo back to ${back.ammo} after the shot (was ${shellProof.key})`);
        shellProof.reverted = true;
      }

      await likeBatch();
      await waitFor(() => current()?.phase === 'AIMING', { timeout: 10000, label: 'next aiming phase' });
    }

    // Finish the like counter at exactly 1,000.
    while (stats.likes < 1000) await likeBatch();
    await sleep(400);

    // --- summary ------------------------------------------------------------
    const state = bridge.game.state;
    const credits = bridge.store.allBalances();
    const nameOf = (userId) => Object.values(VIEWERS).find((v) => v.userId === userId)?.displayName ?? userId;

    say('--- summary ---');
    say(`turns played: ${stats.turns}`);
    say(`shots fired:  ${stats.shots}`);
    say(`hits landed:  ${stats.hits}`);
    say(`rounds won:   team A ${state.wins[0]}, team B ${state.wins[1]}`);
    say(`special rounds: ${stats.specials} (at ${Number(bridge.store.getMeta('likes:total'))} likes)`);
    say(`shells chosen: ${stats.shells.length ? stats.shells.join(', ') : 'none'}`);
    say(`chats ignored (not the controller): ${stats.ignored}`);
    say('credits:');
    for (const row of credits) {
      say(`  ${nameOf(row.user_id)} (team ${row.team}): ${row.coins} coins, ${row.likes} likes`);
    }

    if (stats.specials !== 1) throw new Error(`expected exactly 1 special_round, saw ${stats.specials}`);
    if (stats.turns !== 8) throw new Error(`expected 8 turns, played ${stats.turns}`);
    if (stats.ignored !== 1) throw new Error(`expected 1 ignored chat, saw ${stats.ignored}`);
    if (!shellProof) throw new Error('the shell menu pick never reached the game as an effect command');
    if (!shellProof.loaded) throw new Error('the game never reported the picked shell on the tank');
    if (!shellProof.reverted) throw new Error('the tank kept the granted shell after firing');

    say(`demo finished; the game URL was ${url}`);
    process.exitCode = 0;
  } catch (err) {
    say(`FAILED: ${err?.message ?? err}`);
    const output = game?.output?.().trim();
    if (output) say(`--- game output ---\n${output}`);
    process.exitCode = 1;
  } finally {
    await cleanup();
    if (!game) {
      say('cleanup: no game process was started');
    } else {
      const free = await new Promise((resolve) => {
        const socket = net.connect(game.port, '127.0.0.1');
        socket.once('connect', () => {
          socket.destroy();
          resolve(false);
        });
        socket.once('error', () => resolve(true));
      });
      say(free ? 'cleanup: game stopped, port is free' : 'cleanup: WARNING, the game port is still open');
    }
  }
}

await main();
