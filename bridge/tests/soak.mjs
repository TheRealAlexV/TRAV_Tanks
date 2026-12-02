// Soak: the real bridge and a real game server through many rounds under
// adversarial conditions.
//   SOAK=1 node --test bridge/tests/soak.mjs
//   SOAK=1 SOAK_ROUNDS=300 node --test bridge/tests/soak.mjs
//
// Off by default because a round costs a few seconds of real animation: 100
// rounds is ~10 minutes of wall clock. CI runs the fast suites; this one is the
// deliberate long soak.
// What would have caught the 45-minute freeze: a turn that stays in AIMING
// while nobody can advance it. Every round of this soak is watched for exactly
// that. The adversarial schedule seeds the dead state on purpose: a seat that
// spends its last credit, gifts that start turns nobody pays for, chat that is
// refused, a viewer who goes quiet mid-turn, an operator pause and resume, and
// a spectator socket that must never be able to shoot.
//
// The game runs fast (TANKTOK_HZ, TANKTOK_BOT_DELAY, TANKTOK_RESTART_DELAY) so a
// round costs a second instead of ten; everything else is production code.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import net from 'node:net';
import { createHash, randomUUID } from 'node:crypto';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { createBridge } from '../index.mjs';
import {
  GAME_DIR,
  ROOT,
  STREAM,
  sleep,
  waitFor,
  freePort,
  waitPort,
  startFakeTikBox,
  envelope,
  startGame,
  stopGame,
} from './harness.mjs';

const ROUNDS = Number(process.env.SOAK_ROUNDS ?? 100);
/** The bridge's turn clock. The soak's assertion is this plus ten seconds. */
const TURN_MS = Number(process.env.SOAK_TURN_MS ?? 500);
/** No turn may sit in one AIMING frame longer than this. */
const TURN_BUDGET_MS = TURN_MS + 10_000;
const GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';

/**
 * A tiny RFC6455 client: enough to be an operator or a spectator socket.
 * Reads unmasked server frames (text and binary) and writes masked ones.
 */
async function wsClient(port, path = '/game') {
  const socket = net.connect(port, '127.0.0.1');
  const key = Buffer.from(randomUUID().replace(/-/g, '')).toString('base64');
  const texts = [];
  let binary = 0;
  let buffered = Buffer.alloc(0);

  await new Promise((resolve, reject) => {
    socket.once('error', reject);
    socket.once('connect', () => {
      socket.write(
        `GET ${path} HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\nUpgrade: websocket\r\n` +
          `Connection: Upgrade\r\nSec-WebSocket-Key: ${key}\r\n` +
          `Sec-WebSocket-Version: 13\r\n\r\n`
      );
      resolve();
    });
  });
  await new Promise((resolve) => socket.once('data', resolve));

  socket.on('data', (buf) => {
    buffered = Buffer.concat([buffered, buf]);
    for (;;) {
      if (buffered.length < 2) return;
      const opcode = buffered[0] & 0x0f;
      let len = buffered[1] & 0x7f;
      let off = 2;
      if (len === 126) {
        if (buffered.length < 4) return;
        len = buffered.readUInt16BE(2);
        off = 4;
      } else if (len === 127) {
        if (buffered.length < 10) return;
        len = Number(buffered.readBigUInt64BE(2));
        off = 10;
      }
      if (buffered.length < off + len) return;
      const payload = buffered.subarray(off, off + len);
      buffered = buffered.subarray(off + len);
      if (opcode === 0x1) texts.push(payload.toString('utf8'));
      else if (opcode === 0x2) binary += 1;
    }
  });

  return {
    get texts() {
      return texts;
    },
    get binary() {
      return binary;
    },
    send(obj) {
      const payload = Buffer.from(JSON.stringify(obj), 'utf8');
      const mask = Buffer.from([1, 2, 3, 4]);
      const header =
        payload.length < 126
          ? Buffer.from([0x81, 0x80 | payload.length])
          : Buffer.from([0x81, 0x80 | 126, payload.length >> 8, payload.length & 0xff]);
      const masked = Buffer.from(payload);
      for (let i = 0; i < masked.length; i += 1) masked[i] ^= mask[i % 4];
      socket.write(Buffer.concat([header, mask, masked]));
    },
    close() {
      socket.destroy();
    },
  };
}

test(`soak: ${ROUNDS} rounds, adversarial, no turn stalls past ${TURN_BUDGET_MS}ms`, { skip: process.env.SOAK ? false : 'set SOAK=1 to run the long soak' }, async (t) => {
  const dir = mkdtempSync(join(ROOT, 'tanktok-soak-'));
  const tikbox = await startFakeTikBox();
  const gamePort = await freePort();
  // A bridge token turns role checks on, so the spectator socket below is a
  // viewer in the eyes of the game and not an anonymous controller.
  // Both tokens are set: with either unset, a loopback socket is promoted on
  // connect and role separation would not be under test.
  const bridgeToken = `soak-bridge-${process.pid}-${Date.now()}`;
  const operatorToken = `soak-operator-${process.pid}-${Date.now()}`;
  const bridgeTokenFile = join(dir, 'bridge.token');
  const operatorTokenFile = join(dir, 'operator.token');
  writeFileSync(bridgeTokenFile, bridgeToken + '\n', { mode: 0o600 });
  writeFileSync(operatorTokenFile, operatorToken + '\n', { mode: 0o600 });
  const gameCtx = startGame(gamePort, {
    env: {
      TANKTOK_BRIDGE_TOKEN_FILE: bridgeTokenFile,
      TANKTOK_OPERATOR_TOKEN_FILE: operatorTokenFile,
      TANKTOK_HZ: process.env.SOAK_HZ ?? '120', // the game's clock runs ~4x wall time
      TANKTOK_BOT_DELAY: '0.05', // a bot thinks at once; the live stream keeps 3-7s
      TANKTOK_RESTART_DELAY: '1', // no 8s beat between matches
    },
  });

  const bridgeLog = [];
  let bridge = null;
  let operator = null;
  let spectator = null;
  const turns = new Map(); // `${epoch}:${round}:${turn}` -> {at, phase, ms}
  let completed = 0; // rounds finished, counting across match restarts
  const roundAt = []; // [round, wall ms] so a slow soak says where the time went
  let epoch = 0; // a new match resets the round number: same number, new epoch
  let lastRound = null;
  let current = null;
  let refusals = 0;
  let stalls = 0;
  let pausedMs = 0;

  try {
    await waitPort(gamePort);

    bridge = createBridge({
      tikboxUrl: `ws://127.0.0.1:${tikbox.port}/ws`,
      streamId: STREAM,
      gameUrl: `ws://127.0.0.1:${gamePort}/game`,
      bridgeToken,
      dbPath: join(dir, 'tanktok.db'),
      log: (line) => {
        bridgeLog.push(line);
        if (bridgeLog.length > 400) bridgeLog.shift();
      },
      turn: { turnMs: TURN_MS },
    });

    // Every AIMING frame is a clock: a new key starts one, anything else ends it.
    bridge.events.on('state', (state) => {
      const now = Date.now();
      // The match restarts after two wins, so round numbers reset. Count every
      // change as one finished round, and key turns by epoch so a new match's
      // round 1 cannot inherit the old one's clock.
      if (state.round !== lastRound) {
        if (lastRound !== null) {
          completed += 1;
          roundAt.push([completed, now]);
          if (state.round < lastRound) epoch += 1;
        }
        lastRound = state.round;
      }
      if (state.phase === 'AIMING' && state.turn != null) {
        const key = `${epoch}:${state.round}:${state.turn}`;
        if (!current || current.key !== key) {
          if (current) current.ms = now - current.at;
          current = { key, at: now, round: state.round, turn: state.turn, ms: null };
          turns.set(key, current);
        }
      } else if (current) {
        current.ms = now - current.at;
        current = null;
      }
    });
    bridge.events.on('fire_refused', () => {
      refusals += 1;
    });
    bridge.events.on('turn_ended', (e) => {
      if (e.reason === 'forfeit') refusals += 1;
    });
    bridge.events.on('stall_recovered', () => {
      stalls += 1;
    });

    await Promise.race([
      bridge.start(),
      sleep(20000).then(() => {
        throw new Error(`bridge did not start:\n${gameCtx.gameLog()}`);
      }),
    ]);

    operator = await wsClient(gamePort);
    operator.send({ t: 'auth', token: operatorToken });
    spectator = await wsClient(gamePort);

    // Engine internals every second: the failure message must say why the
    // watchdog did or did not act, not just that a turn hung.
    const trail = [];
    const heartbeat = setInterval(() => {
      const t = bridge.turn;
      const st = t.state || {};
      trail.push(
        JSON.stringify({
          at: Date.now() % 100000,
          p: st.phase,
          turn: st.turn,
          round: st.round,
          key: t.gameKey,
          since: t.stallSince ? (Date.now() - t.stallSince) / 1000 : null,
          stalled: t.stalled,
          running: t.running,
          team: t.team,
          rec: t.recoveries,
        })
      );
      if (trail.length > 120) trail.shift();
    }, 1000);
    t.after(() => clearInterval(heartbeat));

    const viewers = ['alice', 'bob', 'carol', 'dave'];
    let complaints = 0;

    const gift = (user, coins, repeat = 1) =>
      tikbox.send(
        envelope('gift', user, {
          gift_id: 5655,
          gift_name: 'Rose',
          diamond_count: coins,
          repeat_count: repeat,
          repeat_end: false,
          gift_type: 1,
        })
      );
    const chat = (user, comment) =>
      tikbox.send(
        envelope('chat', user, {
          comment,
          is_command: false,
          command: null,
          command_args: null,
        })
      );

    // Adversarial schedule, one entry per round.
    for (let round = 1; round <= ROUNDS; round += 1) {
      // 1. every third round a viewer buys exactly one turn and then goes quiet.
      if (round % 3 === 1) gift(viewers[round % viewers.length], 1);
      // 2. every fifth round a viewer buys a single turn, spends it, and is
      //    left seated on zero credits (the real production path to a broke seat).
      if (round % 5 === 0) gift(viewers[(round + 1) % viewers.length], 1);
      // 3. a gift arriving for a team that cannot be started: no crash, no turn.
      if (round % 17 === 0) gift('ghost', 0);
      // 4. chat that must be refused: a non-controller, and nonsense.
      if (round % 7 === 0) {
        chat('nobody', 'a:45 p:50 fire');
        chat(viewers[round % viewers.length], 'not a command at all');
      }
      // 5. a controller who fires with the clock nearly gone, a real refusal
      //    window when the game is mid-transition.
      if (round % 11 === 0) chat(viewers[(round + 2) % viewers.length], 'fire');
      // 6. operator pause/resume: the bridge must not call the pause a stall.
      if (round % 9 === 0) {
        const at = Date.now();
        // Seat one viewer so a live turn exists, then shoot from inside the
        // pause: the game refuses it, and the bridge must not treat the pause
        // as a stall.
        gift(viewers[round % viewers.length], 1);
        await sleep(150);
        operator.send({ t: 'pause' });
        const holder = bridge.turn?.player;
        if (holder) chat(holder, 'fire');
        await sleep(900);
        operator.send({ t: 'resume' });
        pausedMs = Date.now() - at;
      }
      // 7. the spectator may only watch: every round.
      {
        const before = spectator.texts.length;
        spectator.send({ t: 'aim', i: 0, a: 90 });
        spectator.send({ t: 'fire', i: 0 });
        const until = Date.now() + 1_000;
        let refused = [];
        while (!refused.length && Date.now() < until) {
          await sleep(25);
          refused = spectator.texts.slice(before).filter((line) => line.includes('refused'));
        }
        if (!refused.length) complaints += 1;
      }

      // Watch this round through: it must reach the next round number, and no
      // AIMING frame may overstay the budget.
      const deadline = Date.now() + 30_000;
      while (completed < round) {
        if (Date.now() > deadline) {
          assert.fail(
            `round ${round} never completed in 30s (completed=${completed} epoch=${epoch} lastRound=${lastRound} turns=${turns.size}); game=${JSON.stringify(bridge.game.state)} ` +
              `turn=${JSON.stringify({ team: bridge.turn?.team, running: bridge.turn?.running, gameKey: bridge.turn?.gameKey, stalled: bridge.turn?.stalled, recoveries: bridge.turn?.recoveries })}\n` +
              bridgeLog.slice(-20).join('\n') +
              '\n' + trail.slice(-15).join('\n') +
              `\ngame exit=${gameCtx.game.exitCode} signal=${gameCtx.game.signalCode}\n` +
              gameCtx.gameLog().slice(-1500)
          );
        }
        if (current && Date.now() - current.at > TURN_BUDGET_MS) {
          assert.fail(
            `turn ${current.key} sat in AIMING for ${Date.now() - current.at}ms ` +
              `(budget ${TURN_BUDGET_MS}ms): the arena is stalled`
          );
        }
        await sleep(20);
      }
    }

    assert.equal(complaints, 0, 'the spectator socket was never able to shoot');
    const viewerRefusals = spectator.texts.filter((line) => line.includes('refused')).length;
    assert.ok(
      operator.texts.some((line) => line.includes('ok')),
      `the operator socket never got a reply: ${operator.texts.slice(0, 3).join(' ')}`
    );

    const durations = [...turns.values()].filter((tv) => tv.ms != null).map((tv) => tv.ms);
    const over = durations.filter((ms) => ms > TURN_BUDGET_MS);
    assert.deepEqual(over, [], `turns over budget: ${over.length}`);

    const average = durations.length ? Math.round(durations.reduce((a, b) => a + b, 0) / durations.length) : 0;
    const worst = durations.length ? Math.max(...durations) : 0;
    console.log(
      `   rounds=${completed} turns=${durations.length} avg=${average}ms worst=${worst}ms ` +
        `budget=${TURN_BUDGET_MS}ms bridge_refusals=${refusals} viewer_refusals=${viewerRefusals} ` +
        `recoveries=${stalls} paused=${pausedMs}ms`
    );
    console.log(`   per-round turn durations (ms): ${durations.slice(0, 40).join(',')} ...`);
    const perRound = roundAt.slice(1).map(([, at], i) => at - roundAt[i][1]);
    console.log(
      `   round wall times (ms): avg=${Math.round(perRound.reduce((a, b) => a + b, 0) / Math.max(1, perRound.length))} ` +
        `worst=${Math.max(...perRound)} total=${roundAt.length ? roundAt.at(-1)[1] - roundAt[0][1] : 0}`
    );
    assert.ok(turns.size > ROUNDS, `expected more than ${ROUNDS} turns, saw ${turns.size}`);
  } finally {
    spectator?.close();
    operator?.close();
    try {
      bridge?.close();
    } catch {
      // already closed
    }
    await stopGame(gameCtx);
    await tikbox.close();
    rmSync(dir, { recursive: true, force: true });
  }
});
