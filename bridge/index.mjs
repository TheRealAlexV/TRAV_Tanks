// The bridge: TikBox in, credits and turns out, the game on both sides.
//
//   TikBox gift  -> ledger.applyGift (deduped) -> seat if new -> turn credit
//                   -> Rose extends the live clock, Future Encounter steals it
//   TikBox chat  -> if the sender controls the turn -> grammar -> turn.feed
//   TikBox like  -> ledger.applyLikes + Special Round counter (every 1000)
//   turn command -> game socket;  game state -> turn.startRound on a round edge
//
// No HTTP server: run it beside the game and the panel.
// Env: TIKBOX_WS_URL, TIKTOK_STREAM_ID ("*" = every stream), GAME_WS_URL,
// TANKTOK_DB, TANKTOK_BRIDGE_TOKEN (authenticates this socket to the game;
// unset = the game keeps its open legacy behaviour).

import { EventEmitter } from 'node:events';
import { createHash, randomUUID } from 'node:crypto';
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { dirname } from 'node:path';
import { pathToFileURL } from 'node:url';

import { open } from './store.mjs';
import { Ledger } from './credits.mjs';
import { Seats } from './seats.mjs';
import { TurnEngine } from './turn.mjs';
import { TikBoxClient } from './tikbox.mjs';
import { GameClient } from './game.mjs';
import { ShellMenu, MENU_MS } from './menu.mjs';
import { LikeBank } from './likes.mjs';
import { createSimulator } from './sim.mjs';
import { parse as parseChat } from './grammar.mjs';
import {
  DEFAULT_DB_PATH,
  DEFAULT_STREAM_FILE,
  DEFAULT_PRICING_FILE,
  PRICING_MODES,
  PRICING,
  ROSE_GIFT_ID,
  HEART_ME_GIFT_ID,
  HEART_ME_FLEX_GIFT_ID,
  FUTURE_ENCOUNTER_GIFT_ID,
  MONEY_GUN_GIFT_ID,
  MONEY_GUN_HEARTS,
  FFA,
  PHASE_STUCK_MS,
} from './config.mjs';
import { CATALOGUE, verifyGiftIds } from './catalogue.mjs';

/** Gift ids the bridge keys on, checked against the committed snapshot. */
const CONFIGURED_GIFTS = [
  { name: 'Rose', id: ROSE_GIFT_ID },
  { name: 'Heart Me', id: HEART_ME_GIFT_ID },
  { name: 'Heart Me Flex', id: HEART_ME_FLEX_GIFT_ID },
  { name: 'Money Gun', id: MONEY_GUN_GIFT_ID },
  { name: 'Future Encounter', id: FUTURE_ENCOUNTER_GIFT_ID },
];

/** Likes that fire one Special Round (PLAN 5.8). */
export const SPECIAL_ROUND_LIKES = 1000;

/** How often the turn clock and overlay publisher are driven. */
const TICK_MS = 250;

/** Friendly shell names for the overlay menu, matching the premium set. */
const SHELL_NAMES = Object.freeze({
  eventhorizon: 'EVENT HORIZON',
  phaseshift: 'PHASE SHIFT',
  armageddon: 'ARMAGEDDON',
  tectonic: 'TECTONIC FURY',
  quantumecho: 'QUANTUM ECHO',
  anglerlure: "ANGLER'S LURE",
  foxfire: 'FOXFIRE',
  hardlight: 'HARDLIGHT LANCE',
  paradox: 'PARADOX',
  atomicbreath: 'ATOMIC BREATH',
  sporebloom: 'SPORE BLOOM',
  burrower: 'BURROWER',
  serpent: 'SERPENT',
  constellation: 'CONSTELLATION',
  broadside: 'BROADSIDE',
  glyph: 'GLYPH',
});

/** Game team int (0/1) -> engine team letter. */
const teamLetter = (team) => (Number(team) === 0 ? 'A' : 'B');

/** Persisted stream filter, or null when the file is missing/corrupt. */
function readStreamFile(path) {
  try {
    const value = JSON.parse(readFileSync(path, 'utf8'));
    if (value && typeof value.id === 'string' && value.id.trim() !== '') return value.id;
  } catch {
    // no file yet (or unreadable): fall back to env/default
  }
  return null;
}

function writeStreamFile(path, id) {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, JSON.stringify({ id }));
}

/** Persisted pricing mode, or null when the file is missing/corrupt/unknown. */
function readPricingFile(path) {
  try {
    const value = JSON.parse(readFileSync(path, 'utf8'));
    if (value && PRICING_MODES.includes(value.mode)) return value.mode;
  } catch {
    // no file yet (or unreadable): fall back to the default mode
  }
  return null;
}

function writePricingFile(path, mode) {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, JSON.stringify({ mode }));
}

export function createBridge(config = {}) {
  const streamFile = config.streamFile ?? process.env.TANKTOK_STREAM_FILE ?? DEFAULT_STREAM_FILE;
  const pricingFile = config.pricingFile ?? process.env.TANKTOK_PRICING_FILE ?? DEFAULT_PRICING_FILE;
  const cfg = {
    tikboxUrl: config.tikboxUrl ?? process.env.TIKBOX_WS_URL ?? 'wss://tikbox.therealalexv.com/ws',
    // Precedence on startup: explicit config, persisted file, env, then all streams.
    streamId:
      config.streamId ??
      readStreamFile(streamFile) ??
      process.env.TIKTOK_STREAM_ID ??
      '*',
    streamFile,
    // Precedence: explicit config, persisted file, then `normal`. A file the
    // operator wrote survives a restart; an unknown mode in it is ignored.
    pricing:
      PRICING_MODES.includes(config.pricing) ? config.pricing
        : (readPricingFile(pricingFile) ?? PRICING),
    pricingFile,
    gameUrl: config.gameUrl ?? process.env.GAME_WS_URL ?? 'ws://127.0.0.1:8090/game',
    bridgeToken: config.bridgeToken ?? process.env.TANKTOK_BRIDGE_TOKEN ?? null,
    dbPath: config.dbPath ?? process.env.TANKTOK_DB ?? DEFAULT_DB_PATH,
    // Free For All (bridge-side economy mode): one like seats, one like buys a
    // turn. Off by default; toggled at runtime by the `ffa` control command.
    ffa: config.ffa ?? FFA,
    turn: config.turn ?? {},
    phaseStuckMs: config.phaseStuckMs ?? PHASE_STUCK_MS,
    log: config.log ?? ((line) => console.log(`[bridge] ${line}`)),
    WebSocketImpl: config.WebSocketImpl,
  };

  const log = cfg.log;
  const events = new EventEmitter();

  const store = open(cfg.dbPath);
  const seats = new Seats(store);
  const ledger = new Ledger(store, { seats, ffa: cfg.ffa, log, pricing: cfg.pricing });

  // --- diagnostics capture -------------------------------------------------
  // Every inbound event lands in the events table and goes to the console as
  // one `diag` frame. Write/send failures are logged, never thrown: gift and
  // chat handling must not depend on the diagnostics path.

  /** JSON detail payload for one event, shaped per kind. */
  function diagDetail(ev) {
    const detail = detailOf(ev);
    // The console badges a simulator event; it is the same row otherwise.
    if (ev.simulated) detail.sim = true;
    // Safety rail: while the test economy is on, every diag row says so. The
    // Activity feed and the ledger log must never show a flat1 charge as real.
    if (state.pricing === 'flat1') detail.pricing = 'flat1';
    return detail;
  }

  function detailOf(ev) {
    switch (ev.kind) {
      case 'gift':
        return {
          gift: ev.giftName ?? null,
          giftId: ev.giftId ?? null,
          coins: Number(ev.coins ?? 0),
          repeat: Number(ev.repeat ?? 1),
          diamonds: Number(ev.diamondCount ?? 0),
        };
      case 'chat':
        return { text: ev.text ?? '' };
      case 'like':
        return { count: Number(ev.likeCount ?? 0) };
      default:
        return {};
    }
  }

  function sendDiag(payload) {
    try {
      game.command({ t: 'diag', ev: payload });
    } catch (err) {
      log(`diag_send_failed: ${err?.message ?? err}`);
    }
  }

  /** Persist one event row and push its `diag` frame; both are best-effort. */
  function recordDiag(ev, { outcome = 'none', reason = null, detail: extra = null } = {}) {
    const ts = Number(ev.ts) || Date.now();
    const kind = ev.kind ?? 'unknown';
    const stream = ev.streamId == null ? null : String(ev.streamId);
    // Handlers can add side-effect facts (e.g. `seated`) to the per-kind shape.
    const detail = extra ? { ...diagDetail(ev), ...extra } : diagDetail(ev);
    const userId = ev.userId == null ? null : String(ev.userId);
    const userName = ev.displayName ?? ev.username ?? null;
    let id = ev.eventId != null ? String(ev.eventId) : randomUUID();
    try {
      id = store.recordEvent({ id, ts, kind, stream, userId, userName, detail, outcome, reason });
    } catch (err) {
      log(`diag_store_failed: ${err?.message ?? err}`);
    }
    sendDiag({ id, ts, kind, stream, user: { id: userId, name: userName }, detail, outcome, reason });
  }

  /** Switch the stream filter now, persist it, and let the console know. */
  function setStream(id) {
    cfg.streamId = id;
    tikbox.setStreamId(id);
    try {
      writeStreamFile(cfg.streamFile, id);
    } catch (err) {
      log(`stream_persist_failed: ${err?.message ?? err}`);
    }
    game.command({ t: 'stream', ok: true, id });
    log(`stream_filter id=${id}`);
    return id;
  }

  /** Accept `{t:"stream",id}` from the console: switch, persist, acknowledge. */
  function handleStreamFrame(msg) {
    const id = msg.id;
    if (typeof id !== 'string' || id.trim() === '') {
      game.command({ t: 'stream', ok: false, reason: 'bad-id' });
      return;
    }
    setStream(id.trim());
  }

  /**
   * Marker for an economy log line. The ledger marks its own lines; this covers
   * the gift effects the bridge itself logs (Money Gun heal, Rose clock, a
   * steal) so no flat1 movement anywhere reads like a real charge.
   */
  function eco(line) {
    return state.pricing === 'flat1' ? `${line} pricing=flat1` : line;
  }

  /** Switch the pricing mode now, persist it, and let the game report it. */
  function setPricing(mode) {
    const changed = state.pricing !== mode;
    state.pricing = mode;
    ledger.pricing = mode;
    try {
      writePricingFile(cfg.pricingFile, mode);
    } catch (err) {
      log(`pricing_persist_failed: ${err?.message ?? err}`);
    }
    // The game owns the 0x03 frame; it reports the mode only because the bridge
    // says so, and a delivered answer is what a waiting operator sees.
    game.command({ t: 'pricing', ok: true, mode });
    if (changed) log(`pricing mode=${mode}`);
    return mode;
  }

  /** Accept `{t:"pricing",mode}` from the console: switch, persist, acknowledge. */
  function handlePricingFrame(msg) {
    const mode = msg.mode;
    if (!PRICING_MODES.includes(mode)) {
      game.command({ t: 'pricing', ok: false, reason: 'bad-field:mode' });
      return;
    }
    setPricing(mode);
  }

  // Runtime economy mode. `ffa` is owned here, not by the game: the game keeps
  // running single/two; FFA only changes which currency buys seats and turns.
  // Toggling off does not destroy banked likes: they stay in the ledger and are
  // spendable again the moment FFA is turned back on.
  // `pricing` is the test economy (`flat1`): owned here too, persisted, and
  // reported to the game so 0x03 can say which economy is live.
  const state = { ffa: Boolean(cfg.ffa), pricing: cfg.pricing };
  ledger.ffa = state.ffa;
  ledger.pricing = state.pricing;

  // Turn commands arrive as {t, i, ...} where i is the engine's tank index
  // (A = 0, B = 1). Translate to the game's index for that team, in case a
  // future map orders tanks differently.
  const gameIndex = (engineIndex) => {
    const team = Number(engineIndex) === 0 ? 0 : 1;
    const tank = game.state?.tanks?.find((t) => Number(t.team) === team);
    return tank ? Number(tank.index) : Number(engineIndex);
  };

  let lastRound = null;
  let lastFinished = false;
  // Once per game connection: the pricing mode is announced with the first
  // state frame, which is the first proof the game accepted this bridge.
  let announcedPricing = false;

  // A tank may only be driven while the last state frame says the game is
  // AIMING on it. The frame that first carries a new round is still INTERLUDE,
  // and its `turn` is the tank that fired last, not the one that shoots next:
  // acting on it aims the wrong tank and every command is refused. So a turn is
  // started from the game's own AIMING edge, never from the round announcement.
  let lastAimKey = null;     // `${round}:${turn}` of the last AIMING frame
  let restartEdge = false;   // the next start follows a finished->live edge
  // The next turn start begins a new match (round 1 after a game restart or a
  // finished->live edge). Only a new match clears the per-match steal counter.
  let matchEdge = true;
  let edgeSettled = false;   // a fire settled by the game's own AIMING edge
  const deferred = [];       // control messages waiting for their AIMING frame
  const AIMING_WAIT_MS = 15_000;

  /** The tank the game is aiming on, or null when it is not asking for one. */
  function aimingTurn() {
    const state = game.state;
    if (!state || state.phase !== 'AIMING' || state.turn == null) return null;
    return Number(state.turn);
  }

  /** Start a turn for a team the game is actually waiting on, if it can pay. */
  function maybeStart(team, round, edge = false) {
    if (turn.running) return false;
    // A gift/like may not start a fresh turn on this tank while the previous
    // shot is still waiting for the game's AIMING edge. The edge itself may.
    if (!edge && turn.awaitingEdge) return false;
    if (!seats.roster().some((r) => r.team === team)) return false;   // bots own it
    const player = matchEdge ? turn.startMatch(team) : turn.start(team);
    // A team that cannot pay starts nothing: its forfeit shot (if the game takes
    // it) advances the game, and the AIMING edge starts the next team's turn.
    if (!player) return false;
    matchEdge = false;
    log(`round ${round}: turn on team ${team}${restartEdge ? ' (match restarted)' : ''} → ${player}`);
    restartEdge = false;
    return true;
  }

  function dropDeferred(item) {
    const at = deferred.indexOf(item);
    if (at >= 0) deferred.splice(at, 1);
    if (item.timer) { clearTimeout(item.timer); item.timer = null; }
  }

  /** Hold a command until the game is aiming on its tank. */
  function hold(item) {
    if (item.timer) clearTimeout(item.timer);
    item.timer = setTimeout(() => {
      dropDeferred(item);
      log(`control deferred: ${item.msg.t} i=${item.i} never became driveable ` +
          `(phase=${game.state?.phase} turn=${game.state?.turn})`);
      item.resolve(false);
    }, AIMING_WAIT_MS);
    if (item.timer.unref) item.timer.unref();
    deferred.push(item);
  }

  /** Deliver one command and settle its promise from the game's ack. */
  function deliver(item) {
    if (item.timer) { clearTimeout(item.timer); item.timer = null; }
    const result = game.command(item.msg);
    const done = (ok) => {
      // A refusal while connected means the game moved under us: hold it for
      // the next aiming frame rather than dropping it. One retry, then log it.
      if (ok === false && game.connected && !closing && item.tries < 1) {
        item.tries += 1;
        hold(item);
        return;
      }
      if (ok === false) log(`control refused: ${item.msg.t} i=${item.i}`);
      item.resolve(ok);
    };
    if (result && typeof result.then === 'function') result.then(done, () => done(false));
    else done(result);
  }

  /** Send one control command now, or hold it until that tank is aiming. */
  function sendControl(msg) {
    if (closing) return false;
    const i = Number(msg.i);
    let resolve;
    const promise = new Promise((done) => { resolve = done; });
    const item = { msg, i, tries: 0, resolve, timer: null };
    if (aimingTurn() === i) deliver(item);
    else hold(item);
    return promise;
  }

  /** Send every held command whose tank the game is now aiming on. */
  function flushDeferred() {
    if (!deferred.length) return;
    const turn = aimingTurn();
    if (turn === null) return;
    for (const item of deferred.slice()) {
      if (item.i !== turn) continue;
      dropDeferred(item);
      deliver(item);
    }
  }

  // Track the last parsed aim/power per viewer so the overlay reflects live inputs.
  const viewerAim = new Map();
  const viewerPower = new Map();
  // Last display name written per viewer: skip redundant store writes on the
  // event that already carries the same name.
  const nameCache = new Map();

  const menu = new ShellMenu({
    now: Date.now,
    random: Math.random,
    onEvent: (name, payload) => {
      log(eco(`menu: ${name}${payload?.viewer ? ` viewer=${payload.viewer}` : ''}`));
      events.emit(name, payload);
      if (name === 'shell_selected' && payload?.key) {
        const teamLetterSide = ledger.get(payload.viewer)?.team ?? 'A';
        const teamNum = teamLetterSide === 'A' ? 0 : 1;
        const targetIndex = gameIndex(teamNum);
        game.command({ t: 'effect', kind: 'shell', i: targetIndex, key: payload.key });
      }
      publishOverlay();
    },
  });

  const turn = new TurnEngine({
    ledger,
    seats,
    // FFA buys turns with likes; normal play keeps coins. Flipped at runtime by
    // the `ffa` control command.
    config: { currency: state.ffa ? 'likes' : 'coins', ...cfg.turn },
    onCommand: (_i, msg) => {
      // aim/power/fire resolve to the game's ack. Remember the aim only when
      // the game took it; a refused (or offline) aim is not the viewer's aim.
      // The gate holds the command if the game is not aiming on that tank yet.
      const result = sendControl({ ...msg, i: gameIndex(msg.i) });
      if (msg.t === 'aim' || msg.t === 'power') {
        const viewer = turn.controller();
        const applied = (ok) => {
          if (ok === false || viewer == null) return; // refused, or an idle forfeit
          if (msg.t === 'aim') viewerAim.set(viewer, msg.a);
          else viewerPower.set(viewer, msg.p);
          publishOverlay();
        };
        if (result && typeof result.then === 'function') result.then(applied, () => {});
        else applied(result);
      } else if (msg.t === 'fire' && result && typeof result.then === 'function') {
        result.then(() => publishOverlay(), () => publishOverlay());
      } else {
        publishOverlay();
      }
      return result;
    },
    // The watchdog names a game tank directly: never re-map it through a team.
    onGameCommand: (_i, msg) => sendControl(msg),
    onEvent: (name, payload) => {
      if (name === 'stall_recovered') {
        log(
          `stall: tank ${payload.tank} recovered by ${payload.reason}` +
            ` after ${payload.attempt} attempt(s) (turn ${payload.key})`
        );
      } else if (name === 'charge_recorded') {
        log(
          eco(`charge user=${payload.user} turn=${payload.key ?? ''} amount=${payload.amount}` +
            ` currency=${payload.currency} reason=${payload.reason}`)
        );
      } else if (name === 'spend_failed') {
        log(
          eco(`spend_failed user=${payload.user} currency=${payload.currency}` +
            ` reason=${payload.reason} turn=${payload.key ?? ''}`)
        );
      } else if (name === 'charge_skipped') {
        log(eco(`charge_skipped user=${payload.user} turn=${payload.key ?? ''} reason=${payload.reason}`));
        notice(payload.user, 'your shot was not confirmed, so that turn was released without charge.');
      } else if (name === 'turn_ended' && payload?.edge) {
        edgeSettled = true;
      } else if (name === 'steal_queued') {
        notice(
          payload.player,
          'your Future Encounter is queued: it fires on your next turn (within 3 minutes);' +
            ' if it cannot, those turn credits are refunded.'
        );
      } else if (name === 'steal_delivered') {
        ledger.confirmPurchase(payload.purchaseId);
        notice(payload.player, 'your queued Future Encounter steal is live now.');
      } else if (name === 'steal_expired') {
        refundPurchase(payload.player, payload.purchaseId, payload.reason);
      } else if (name === 'turn_desync') {
        log(`turn_desync turn=${payload.key} engine=${payload.team} game=${payload.aiming}`);
      } else if (name === 'clock_frozen') {
        log(`clock_frozen reason=${payload.reason} team=${payload.team ?? ''}`);
      } else if (name === 'fire_unacked') {
        log(`fire_unacked user=${payload.player} team=${payload.team} turn=${payload.key ?? ''}`);
      } else if (name === 'fire_confirmed_by_state') {
        log(`fire_confirmed_by_state user=${payload.player} turn=${payload.key ?? ''}`);
      } else if (name !== 'turn_tick') {
        log(`turn: ${name}${payload?.team ? ` team=${payload.team}` : ''}`);
      }
      events.emit(name, payload);
      publishOverlay();
    },
  });

  // Likes are banked in memory and flushed once per tick (see likes.mjs).
  const likes = new LikeBank({
    ledger,
    store,
    limit: SPECIAL_ROUND_LIKES,
    // Likes are money only in Free For All. Off, they just feed the counter.
    credits: () => state.ffa,
    onCredit: (ids) => {
      // A like can buy the turn for whoever is aiming: start that team only if
      // one of the credited viewers is on it (never start a broke, idle team).
      if (!ids.length || turn.running) return;
      const aiming = aimingTurn() !== null ? teamLetter(game.state.turn) : null;
      if (aiming && ids.some((id) => ledger.get(id)?.team === aiming)) ensureTurn(aiming);
    },
    onSpecial: (at, total) => {
      log(`special_round at ${at} likes`);
      game.command({ t: 'effect', kind: 'special' });
      events.emit('special_round', { at, likes: total });
    },
  });

  // --- event simulator -----------------------------------------------------
  // The operator can drive the game as if TikTok were live: every action
  // becomes a real envelope and runs through the same normaliser and handler a
  // socket frame does. `fill`/`clear` are roster moves, not events.
  const sim = createSimulator({
    onEvent: (ev) => onEvent(ev),
    seats,
    store,
    state,
    currency: () => (state.ffa ? 'likes' : 'coins'),
    streamId: cfg.streamId,
    log,
    publishOverlay: () => publishOverlay(),
  });

  function answerSim(msg) {
    const result = sim.handle(msg);
    log(`sim ${msg.action} #${msg.id}: ${result.ok ? 'ok' : result.reason}`);
    game.command({ ...result, id: msg.id });
  }

  // --- ledger control relay ------------------------------------------------
  // The game server forwards seat/kick/credits/reset here because the ledger
  // lives in this process. Every answer goes back as {t:'control_result'} and
  // the overlay is republished at once, so the panel never waits for the tick.
  const asTeam = (value) => {
    if (value === undefined || value === null || value === '') return null;
    if (typeof value === 'string') {
      const t = value.trim().toUpperCase();
      if (t === 'A' || t === '0') return 'A';
      if (t === 'B' || t === '1') return 'B';
      return null;
    }
    return Number(value) === 0 ? 'A' : 'B';
  };

  const asUser = (msg) => {
    const id = msg.user ?? msg.user_id;
    return id === undefined || id === null ? '' : String(id);
  };

  const asInt = (value) => {
    const n = Number(value);
    return Number.isFinite(n) ? Math.trunc(n) : 0;
  };

  function applyControl(msg) {
    const cmd = msg.cmd;
    const user = asUser(msg);

    if (cmd === 'seat') {
      if (!user) return { ok: false, detail: { reason: 'missing user' } };
      const team = asTeam(msg.team);
      seats.join(user);
      if (team) seats.move(user, team);
      const row = ledger.get(user);
      return { ok: true, detail: { user, team: row.team ?? null } };
    }

    if (cmd === 'kick') {
      if (!user) return { ok: false, detail: { reason: 'missing user' } };
      const row = store.getBalance(user);
      if (!row) return { ok: false, detail: { reason: 'unknown user' } };
      seats.kick(user);              // unseat only: coins stay banked
      return { ok: true, detail: { user, coins: Number(row.coins ?? 0) } };
    }

    if (cmd === 'credits') {
      if (!user) return { ok: false, detail: { reason: 'missing user' } };
      const row = store.getBalance(user) ?? { coins: 0, likes: 0, seated_at: null, team: null };
      const amount = asInt(msg.amount ?? msg.add ?? msg.coins);
      const mode = msg.mode === 'add' || msg.mode === 'set'
        ? msg.mode
        : (msg.add !== undefined ? 'add' : 'set');
      const coins = Math.max(0, mode === 'add' ? Number(row.coins ?? 0) + amount : amount);
      store.putBalance(user, {
        coins,
        likes: Number(row.likes ?? 0),
        seated_at: row.seated_at ?? null,
        team: row.team ?? null,
      });
      return { ok: true, detail: { user, mode, coins } };
    }

    if (cmd === 'reset') {
      const scope = msg.scope ?? 'ledger';
      if (!['ledger', 'likes', 'all'].includes(scope)) {
        return { ok: false, detail: { reason: `unknown scope ${scope}` } };
      }
      const wipeCoins = scope === 'ledger' || scope === 'all';
      const wipeLikes = scope === 'likes' || scope === 'all';
      const before = store.allBalances();
      const users = before.filter(
        (r) => Number(r.coins ?? 0) || Number(r.likes ?? 0) || r.team
      ).length;
      const fp = createHash('sha256')
        .update(JSON.stringify(before.map((r) => [r.user_id, r.coins, r.likes, r.team, r.seated_at])))
        .digest('hex')
        .slice(0, 16);
      let rows = 0;
      for (const row of before) {
        rows += 1;
        store.putBalance(row.user_id, {
          coins: wipeCoins ? 0 : Number(row.coins ?? 0),
          likes: wipeLikes ? 0 : Number(row.likes ?? 0),
          seated_at: row.seated_at ?? null,
          team: row.team ?? null,
        });
      }
      if (wipeLikes) store.setMeta('likes:total', '0');
      // A wipe must not leave a live turn (and its steals) bought with money
      // that no longer exists. State its size before and after, not just rows.
      turn.reset();
      log(`reset scope=${scope} rows=${rows} users=${users} fp=${fp}`);
      return { ok: true, detail: { scope, rows, users, fp } };
    }

    if (cmd === 'ffa') {
      // Omitting `on` flips the current mode (the console button's contract).
      const on = msg.on === undefined || msg.on === null
        ? !state.ffa
        : [true, 1, '1', 'on', 'true', 'yes'].includes(msg.on);
      state.ffa = Boolean(on);
      ledger.ffa = state.ffa;
      turn.cfg.currency = state.ffa ? 'likes' : 'coins';
      return { ok: true, detail: { ffa: state.ffa, currency: turn.cfg.currency } };
    }

    return { ok: false, detail: { reason: `unknown command ${cmd}` } };
  }

  function answerControl(msg) {
    const result = applyControl(msg);
    log(`control ${msg.cmd} #${msg.id}: ${result.ok ? 'ok' : 'failed'}`);
    publishOverlay();                // immediate, not on the next tick
    game.command({ t: 'control_result', id: msg.id, ok: result.ok, detail: result.detail });
  }

  const game = new GameClient({
    url: cfg.gameUrl,
    token: cfg.bridgeToken,
    log,
    WebSocketImpl: cfg.WebSocketImpl,
    onStatus: (s) => {
      if (s.state === 'open') log(`game_connected url=${s.url}`);
      else if (s.state === 'closed') {
        announcedPricing = false;      // the next connection announces again
        log(`game_disconnected code=${s.code ?? ''}`);
      } else log(`game_status ${s.state}${s.attempt != null ? ` attempt=${s.attempt}` : ''}`);
      events.emit('game_status', s);
    },
    onText: (msg) => {
      if (msg.t === 'control') answerControl(msg);
      else if (msg.t === 'sim') answerSim(msg);
      else if (msg.t === 'stream') handleStreamFrame(msg);
      else if (msg.t === 'pricing') handlePricingFrame(msg);
      else if (msg.ok === false) log(`game refused ${msg.cmd ?? 'command'}: ${msg.reason ?? 'no reason'}`);
    },
    onState: (state) => {
      // First state frame of a connection means the game accepted the bridge
      // (it answers the auth frame before any state). Announce the ledger's
      // persisted mode here, not on socket open: the auth frame is only sent
      // after onStatus('open'), so an open-time announce would race it.
      // `ledger.pricing` is the bridge's own truth; the frame's `pricing` is
      // what the game merely remembers, so it is never echoed back.
      if (!announcedPricing) {
        announcedPricing = true;
        game.command({ t: 'pricing', mode: ledger.pricing });
      }
      events.emit('state', state);

      const finishedNow = state.finished === true;
      const wasFinished = lastFinished;
      // A fresh match at round 1 after an operator mode switch or a game
      // restart must restart the bridge's round state too: key on any round
      // change (including going backwards) and on the finished -> live edge.
      const roundChanged = state.round !== lastRound;
      const roundWentBack = lastRound !== null && Number(state.round) < Number(lastRound);
      const restarted = roundChanged || (wasFinished && !finishedNow);
      // A finished->live edge or a round counter that went backwards is a new
      // match, not just a new round: only that hands back the steals.
      const newMatch = (wasFinished && !finishedNow) || roundWentBack;

      if (lastRound === null) {
        lastRound = state.round;
      } else if (restarted) {
        if (newMatch) matchEdge = true;
        if (roundChanged) {
          // Observe the round edge: stop the old clock and wait for the new
          // round's own AIMING frame. Without this the engine kept a turn for
          // the team that just lost, then the watchdog unseated an innocent.
          turn.roundEnded();
          lastAimKey = null;
        } else {
          restartEdge = true;
        }
        lastRound = state.round;
      }

      // Start the clock only on the game's own AIMING edge. The frame that
      // announces a new round is still INTERLUDE and its `turn` is the tank
      // that fired last, so starting there aims the wrong tank at a phase that
      // refuses every command.
      if (state.phase === 'AIMING' && state.turn != null) {
        const key = `${state.round}:${state.turn}`;
        if (key !== lastAimKey) {
          lastAimKey = key;
          maybeStart(teamLetter(state.turn), state.round, true);
        }
      } else {
        lastAimKey = null;   // re-arm when the phase leaves AIMING
      }

      flushDeferred();

      if (finishedNow && !wasFinished && turn.running) turn.roundEnded();
      lastFinished = finishedNow;
    },
  });

  const tikbox = new TikBoxClient({
    url: cfg.tikboxUrl,
    streamId: cfg.streamId,
    log,
    WebSocketImpl: cfg.WebSocketImpl,
    onStatus: (s) => {
      if (s.state === 'open') log(`tikbox_connected url=${s.url}`);
      else if (s.state === 'closed') log(`tikbox_disconnected code=${s.code ?? ''}`);
      else log(`tikbox_status ${s.state}${s.attempt != null ? ` attempt=${s.attempt}` : ''}`);
      events.emit('tikbox_status', s);
    },
    onEvent: (ev) => onEvent(ev),
    onDuplicate: (ev) => recordDiag(ev, { outcome: 'ignored', reason: 'duplicate-event' }),
  });

  /** Build and send the live overlay data payload to the game server. */
  let lastOverlayJson = '';
  let lastOverlayAt = 0;
  // A change is sent once, but the current payload is also republished on this
  // beat regardless of dedupe: a client that missed a frame recovers within 2s.
  const OVERLAY_HEARTBEAT_MS = 2000;
  let closing = false; // late acks must not touch a finalized store

  // A short line on the viewer overlay for a paying viewer's outcome. Public
  // channel by design: it names the viewer rather than opening a second socket.
  let noticeState = null;
  function notice(userId, text, ms = 8000) {
    if (userId == null || !text) return;
    const id = String(userId);
    const name = nameCache.get(id) || id;
    noticeState = { for: id, text: `@${name} ${text}`, until: Date.now() + ms };
    log(`notice ${id}: ${text}`);
  }

  /** Refund a paid steal that cannot be used and consume its id exactly once. */
  function refundPurchase(userId, purchaseId, reason) {
    const refund = ledger.refundSteal(userId);
    ledger.confirmPurchase(purchaseId);
    log(eco(`steal_refunded user=${userId} reason=${reason} turns=${refund.added}`));
    const tail = refund.added > 0
      ? `${refund.added} turn credit(s) refunded instead.`
      : 'your bank was already full, so no turn credits could be added; ask the operator for a credit.';
    notice(
      userId,
      reason === 'limit'
        ? `all three steals are already used this match; ${tail}`
        : `your queued steal could not be used; ${tail}`
    );
    return refund;
  }

  function buildOverlayPayload() {
    /* The page needs this to measure the offset between its own clock and the
     * server's. Every payload carries it, turn or not, so the offset is known
     * before the first turn starts (and re-measured after a reconnect). */
    const payload = { now: Date.now() };

    // Economy mode is published so every page can label the count truthfully:
    // in FFA the number beside a viewer is likes, not coins.
    payload.ffa = state.ffa;
    payload.currency = state.ffa ? 'likes' : 'coins';
    payload.notice = noticeState && Date.now() < noticeState.until
      ? { for: noticeState.for, text: noticeState.text }
      : null;

    // 1. Viewers roster
    const roster = seats.roster();
    const currentController = turn.running ? turn.controller() : null;
    payload.viewers = roster.map((r) => {
      const followMeta = store.getMeta(`follow:${r.user_id}`);
      const follower = followMeta != null && Number(followMeta) >= 1;
      const bot = false; // Real viewers in store are humans; bots are handled at game level
      return {
        name: r.display_name || String(r.user_id),
        id: String(r.user_id),
        team: r.team === 'A' ? 0 : 1,
        credits: ledger.balance(r.user_id, state.ffa ? 'likes' : 'coins'),
        coins: ledger.balance(r.user_id, 'coins'),
        follower,
        bot,
        up: currentController != null && String(r.user_id) === String(currentController),
      };
    });

    // 2. Turn viewer
    if (turn.running && currentController) {
      const team = turn.team === 'A' ? 0 : 1;
      const followMeta = store.getMeta(`follow:${currentController}`);
      const follower = followMeta != null && Number(followMeta) >= 1;
      const tv = {
        name: store.displayName(currentController) ?? String(currentController),
        id: String(currentController),
        team,
        credits: ledger.balance(currentController, state.ffa ? 'likes' : 'coins'),
        follower,
        bot: false,
      };
      if (viewerAim.has(currentController)) tv.aim = viewerAim.get(currentController);
      if (viewerPower.has(currentController)) tv.power = viewerPower.get(currentController);
      payload.turn_viewer = tv;
    } else {
      payload.turn_viewer = null;
    }

    // 3. Turn deadline. `turn_ends_at` is the truth (absolute, epoch ms); the
    // page subtracts its offset-corrected clock from it. `turn_seconds` is the
    // same thing as a snapshot relative to `now`, kept for older readers: a
    // snapshot is only correct at the moment it was taken, so nothing on the
    // display path should re-anchor a countdown to it.
    if (turn.running && turn.deadline) {
      payload.turn_ends_at = turn.deadline;
      payload.turn_seconds = Math.max(0, (turn.deadline - payload.now) / 1000);
      // Bar length: base 30s plus Roses, capped at 60s by the turn engine.
      payload.turn_total = turn.turnMs / 1000;
    } else {
      // null, not 0: the panel turns 0 into a fresh 30s countdown.
      payload.turn_ends_at = null;
      payload.turn_seconds = null;
      payload.turn_total = null;
    }

    // 4. Shell menu
    const pMenu = menu.pending();
    if (pMenu) {
      const gifterTeam = ledger.get(pMenu.viewer)?.team ?? 'A';
      const seconds = Math.max(0, (pMenu.expiresAt - Date.now()) / 1000);
      payload.shell_menu = {
        viewer: pMenu.viewer,
        gifter: store.displayName(pMenu.viewer) ?? String(pMenu.viewer),
        team: gifterTeam === 'A' ? 0 : 1,
        seconds,
        total: Math.round(MENU_MS / 1000),
        page: pMenu.page + 1,
        shells: (pMenu.numbers || []).map((x) => ({
          n: x.n,
          key: x.key,
          name: SHELL_NAMES[x.key] ?? x.key.toUpperCase(),
        })),
      };
    } else {
      payload.shell_menu = null;
    }

    return payload;
  }

  function publishOverlay() {
    if (closing) return;
    const data = buildOverlayPayload();
    const str = JSON.stringify(data);
    const now = Date.now();
    if (str === lastOverlayJson && now - lastOverlayAt < OVERLAY_HEARTBEAT_MS) return;
    lastOverlayJson = str;
    lastOverlayAt = now;
    events.emit('overlay', data);
    game.command({ t: 'overlay', data });
  }

  /**
   * After a gift: start a turn if none is running and the game is aiming on a
   * team that can pay. Never start a team the game is not waiting on: its
   * commands would be refused and the viewer's clock would run for nothing.
   */
  function ensureTurn(preferred) {
    if (turn.running) return;
    if (turn.awaitingEdge) return;
    const current = aimingTurn() !== null ? teamLetter(game.state.turn) : null;
    if (current === null || (preferred != null && preferred !== current)) return;
    maybeStart(current, game.state.round);
  }

  /**
   * Remember the viewer's display name (falling back to username) the first
   * time they are seen, and refresh it when it changes. Every normalised event
   * carries it, so one hook here covers gifts, chat, likes and follows.
   */
  function noteName(ev) {
    if (!ev.userId) return;
    const id = String(ev.userId);
    const name = ev.displayName || ev.username;
    if (!name || nameCache.get(id) === name) return;
    nameCache.set(id, name);
    store.putName(id, name);
  }

  /** Store the follow badge; 0/unknown is not stored (unknown is not "no"). */
  function noteFollow(ev) {
    if (!ev.userId || !(ev.followRole >= 1)) return null;
    store.setMeta(`follow:${ev.userId}`, String(ev.followRole));
    // A follow seats and pays one turn, exactly like the first 1-coin gift
    // (PLAN 5.2 as the owner states it; the ledger keeps it once per viewer).
    const res = ledger.applyFollow(ev.userId);
    if (res.seated) {
      log(`follow: ${ev.displayName ?? ev.userId} seated team ${res.team}, +${res.added} turn(s)`);
      ensureTurn(res.team);
    }
    events.emit('follow', { userId: ev.userId, followRole: ev.followRole, seat: res });
    return res;
  }

  /**
   * Money Gun: one heart to the gifter's team, through the same effect channel
   * the Shell Menu uses (``{t:"effect",kind:"heal",i,amount}`` -> effects.heal).
   * The game caps every heal at max_hp and refuses a full or destroyed tank
   * without touching anything else, so a heal at 3 hearts is a harmless no-op;
   * we skip the frame when the last state already says the tank is full.
   * The team is the one the gifter was seated on when the gift arrived: with no
   * seat there is no team to heal, so the gift is refused and logged, not guessed.
   */
  function moneyGun(team, who) {
    if (team !== 'A' && team !== 'B') {
      log(eco(`money gun: ${who} is not seated, no team to heal (refused)`));
      return false;
    }
    const i = gameIndex(team === 'A' ? 0 : 1);
    const tank = game.state?.tanks?.find((t) => Number(t.index) === i);
    if (tank && Number(tank.hp) >= Number(tank.max_hp)) {
      log(eco(`money gun: team ${team} tank ${i} at ${tank.hp}/${tank.max_hp}, no-op`));
      return false;
    }
    game.command({ t: 'effect', kind: 'heal', i, amount: MONEY_GUN_HEARTS });
    log(eco(`money gun: team ${team} tank ${i} +${MONEY_GUN_HEARTS} heart for ${who}`));
    return true;
  }

  function onGift(ev) {
    if (!ev.userId) return { outcome: 'ignored', reason: 'no-user' };
    // Seat as it was when the gift arrived: Money Gun heals the gifter's team,
    // and a first-time gifter has no team yet (applyGift would seat them).
    const teamBefore = ledger.get(ev.userId).team;
    const res = ledger.applyGift({
      id: ev.eventId,
      user_id: ev.userId,
      gift_id: ev.giftId,
      coins: ev.coins,
      // TikBox sends `data.diamond_count` (per unit); the normaliser keeps it
      // so the catalogue cross-check is live, not a test-only branch.
      diamond_count: ev.diamondCount,
    });
    if (res.status === 'duplicate') return { outcome: 'ignored', reason: 'duplicate-event' };
    const who = ev.displayName ?? ev.userId;

    if (res.status === 'no_id') {
      log(eco(`gift_no_id user=${ev.userId} gift=${ev.giftId} (refused: cannot dedupe without an event id)`));
      notice(ev.userId, 'that gift had no event id, so it could not be verified and was not credited.');
      return { outcome: 'refused', reason: 'no-id' };
    }
    if (res.turnsLost) {
      notice(ev.userId, `the bank is full: ${res.turnsLost} turn(s) from that gift could not be kept.`);
    }
    log(
      eco(`gift ${ev.giftName ?? ev.giftId} x${ev.repeat} from ${ev.displayName ?? ev.userId}` +
        ` -> ${res.added} turn(s), ${res.coins} banked, team ${res.team}${res.seated ? ' (new)' : ''}` +
        (res.turnsLost ? ` (capped: -${res.turnsLost} turn(s))` : ''))
    );
    events.emit('gift', { ev, res });
    const followSeat = noteFollow(ev);

    // Turn-state gifts act on the turn that is live now, so they run before
    // ensureTurn: a Rose must extend the current clock, and a Future Encounter
    // must steal the current turn, never a turn this gift starts itself.
    let clockAdded = 0;
    if (Number(ev.giftId) === ROSE_GIFT_ID) {
      clockAdded = turn.roses(ev.userId, ev.repeat ?? 1);
      if (clockAdded) log(eco(`roses: +${clockAdded}ms for ${ev.displayName ?? ev.userId}`));
    }
    let steal = null; // null = not a Future Encounter; else delivered|refused|queued
    if (Number(ev.giftId) === FUTURE_ENCOUNTER_GIFT_ID) {
      // The gift itself is the purchase; applyGift holds the id until the steal
      // is delivered or refunded. `purchase: true` only says the price is paid;
      // the steal still refuses a teammate as the target.
      if (res.purchase !== 'steal') {
        log(eco(`steal refused: ${who} (Future Encounter underpaid)`));
        notice(ev.userId, 'your Future Encounter was under the steal price; nothing was charged or stolen.');
        steal = 'refused';
      } else {
        const verdict = turn.purchaseSteal(ev.userId, { purchaseId: res.purchaseId });
        if (verdict.delivered) {
          ledger.confirmPurchase(res.purchaseId);
          notice(ev.userId, 'your Future Encounter steal is live now.');
          steal = 'delivered';
        } else if (verdict.refused) {
          refundPurchase(ev.userId, res.purchaseId, verdict.refused);
          steal = 'refused';
        } else {
          // Queued: the engine's steal_queued event publishes the confirmation.
          steal = 'queued';
        }
      }
    }
    let healed = null; // null = not a Money Gun; else true|false
    if (Number(ev.giftId) === MONEY_GUN_GIFT_ID) {
      healed = moneyGun(teamBefore, ev.displayName ?? ev.userId);
    }

    ensureTurn(res.team);

    // Shell Menu for 90..199 coin gifts
    const coins = Number(ev.coins ?? 0);
    const menuOpened = coins >= 90 && coins <= 199;
    if (menuOpened) {
      menu.open(ev.userId);
    }
    publishOverlay();

    // Report whichever action the handler actually took, most specific first.
    let result;
    if (steal === 'delivered') result = { outcome: 'applied', reason: 'steal' };
    else if (steal === 'refused') result = { outcome: 'refused', reason: 'steal-refused' };
    else if (steal === 'queued') result = { outcome: 'applied', reason: 'steal-pending' };
    else if (healed === true) result = { outcome: 'applied', reason: 'heal' };
    else if (healed === false) result = { outcome: 'refused', reason: 'heal-refused' };
    else if (clockAdded > 0) result = { outcome: 'applied', reason: 'clock' };
    else if (menuOpened) result = { outcome: 'applied', reason: 'shell-menu' };
    else if (Number(res.added) > 0) {
      result = { outcome: 'applied', reason: res.seated ? 'seed-turn' : 'turn-credit' };
    } else if (Number(res.coins) > 0) result = { outcome: 'applied', reason: 'banked' };
    else result = { outcome: 'ignored', reason: 'no-credit' };

    // A gift can seat without its reason saying so: applyGift seats a first
    // gifter, and noteFollow above can seat a follower even when the gift
    // itself paid nothing (e.g. a refused Future Encounter). A reason that
    // already names an effect keeps it and gains `seated` in detail; a passive
    // reason (banked/turn-credit/no-credit) is replaced by `seat`.
    if (res.seated || followSeat?.seated) {
      result.detail = { ...(result.detail ?? {}), seated: true };
      if (['banked', 'turn-credit', 'no-credit'].includes(result.reason)) {
        result.outcome = 'applied';
        result.reason = 'seat';
      }
    }
    return result;
  }

  function onChat(ev) {
    if (!ev.text) return { outcome: 'ignored', reason: 'empty' };
    const followSeat = noteFollow(ev);

    // A follow badge on a chat can seat and pay a turn. When the chat itself
    // does something applied, keep that reason and add `seated` to detail;
    // when it does nothing, the seat is the row's real outcome.
    const seat = followSeat?.seated
      ? { outcome: 'applied', reason: 'seat', detail: { seated: true } }
      : null;
    const withSeat = (result) =>
      seat ? { ...result, detail: { ...(result.detail ?? {}), seated: true } } : result;

    // Shell Menu chat routing (0 to page, 1..9 to select)
    const text = String(ev.text).trim();
    if (/^[0-9]$/.test(text)) {
      const digit = Number(text);
      if (menu.choose(ev.userId, digit) != null) {
        return withSeat({ outcome: 'applied', reason: 'shell' });
      }
    }

    // Aim/power are remembered inside onCommand only once the game acks them.
    // turn.feed owns the controller gate: it ignores (and counts) everyone else.
    const controlling =
      turn.running && ev.userId && String(turn.controller()) === String(ev.userId);
    const cmd = parseChat(text) ?? {};
    const applied = turn.feed(ev.userId, ev.text);
    if (!controlling) return seat ?? { outcome: 'ignored', reason: 'not-controller' };
    if (Object.keys(cmd).length === 0) return seat ?? { outcome: 'ignored', reason: 'unparsed' };
    if (cmd.fire) return withSeat({ outcome: 'applied', reason: 'fire' });
    if (cmd.aim != null) return withSeat({ outcome: 'applied', reason: 'aim' });
    if (cmd.power != null) return withSeat({ outcome: 'applied', reason: 'power' });
    if (cmd.shell != null) return withSeat({ outcome: 'applied', reason: 'shell' });
    return applied
      ? withSeat({ outcome: 'applied', reason: 'aim' })
      : seat ?? { outcome: 'ignored', reason: 'no-effect' };
  }

  function onLike(ev) {
    if (!ev.userId) return { outcome: 'ignored', reason: 'no-user' };
    const followSeat = noteFollow(ev);
    // No I/O and no overlay here: the ticker flushes the bank and publishes.
    likes.add(ev.userId, ev.likeCount);
    // A like from a follower seats and pays a turn as well as banking the like;
    // say so, since `banked` alone hid two real seats on the live box.
    if (followSeat?.seated) {
      return { outcome: 'applied', reason: 'seat', detail: { seated: true } };
    }
    return { outcome: 'applied', reason: 'banked' };
  }

  /** A follow seats a new viewer; return what the seat attempt actually did. */
  function onFollow(ev) {
    if (!ev.userId) return { outcome: 'ignored', reason: 'no-user' };
    const res = noteFollow(ev);
    if (!res) return { outcome: 'ignored', reason: 'no-follow-role' };
    return res.seated
      ? { outcome: 'applied', reason: 'seat' }
      : { outcome: 'ignored', reason: 'already-seated' };
  }

  function onEvent(ev) {
    events.emit('event', ev);
    noteName(ev);
    let result;
    try {
      switch (ev.kind) {
        case 'gift':
          result = onGift(ev);
          break;
        case 'chat':
          result = onChat(ev);
          break;
        case 'like':
          result = onLike(ev);
          break;
        case 'follow':
          result = onFollow(ev);
          break;
        default:
          result = { outcome: 'none', reason: null };
          break;
      }
    } catch (err) {
      recordDiag(ev, { outcome: 'none', reason: 'handler-error' });
      throw err;
    }
    recordDiag(ev, result);
  }

  let ticker = null;
  let lastPhase = null;
  let phaseSince = Date.now();
  let phaseAlert = false;

  async function start() {
    // A stale or wrong id is a stream-time no-op; say so before going live.
    log(`gift catalogue snapshot: ${CATALOGUE.snapshot_date}`);
    const ageDays = Math.floor((Date.now() - Date.parse(CATALOGUE.snapshot_date)) / 86_400_000);
    if (ageDays > 180) log(`gift catalogue snapshot is ${ageDays} days old — re-verify gift ids`);
    const { missing } = verifyGiftIds(CONFIGURED_GIFTS, log);
    if (missing.length) {
      throw new Error(`configured gift id missing from catalogue snapshot: ${missing.join(', ')}`);
    }
    ticker = setInterval(pump, TICK_MS);
    await Promise.all([tikbox.start(), game.start()]);
    publishOverlay();
    return bridge;
  }

  /** One bridge beat. Split out so tests can drive it without waiting. */
  function pump() {
    const s = game.state;
    if (s) {
      if (s.phase !== lastPhase) {
        lastPhase = s.phase;
        phaseSince = Date.now();
        phaseAlert = false;
      }
      if ((s.phase === 'INTERLUDE' || s.phase === 'RESULT') &&
          !phaseAlert && Date.now() - phaseSince > cfg.phaseStuckMs) {
        phaseAlert = true;
        log(`match_stuck phase=${s.phase} for=${Date.now() - phaseSince}ms round=${s.round}`);
      }
    }
    turn.tick(s, { connected: game.connected, stateAt: game.stateAt });
    // A fire acked only by the game's state frame consumed the AIMING edge in
    // onState while the engine still held the turn, so `maybeStart` refused it.
    // Now that the settle has released the turn, start the turn the game is
    // waiting on instead of leaving it to the re-attached bot.
    if (edgeSettled) {
      edgeSettled = false;
      const st = game.state;
      const team = st && st.phase === 'AIMING' && st.turn != null ? teamLetter(st.turn) : null;
      if (team && turn.awaitingEdge && !turn.running) {
        lastAimKey = `${st.round}:${st.turn}`;
        maybeStart(team, st.round, true);
      }
    }
    menu.tick();
    likes.flush();
    publishOverlay();
  }

  function close() {
    closing = true;
    for (const item of deferred.splice(0)) {
      if (item.timer) clearTimeout(item.timer);
      item.resolve(false);
    }
    if (ticker) {
      clearInterval(ticker);
      ticker = null;
    }
    turn.running = false;
    tikbox.close();
    game.close();
    try {
      store.close();
    } finally {
      events.emit('close');
    }
  }

  const bridge = {
    cfg,
    state,
    store,
    seats,
    ledger,
    turn,
    menu,
    likes,
    game,
    tikbox,
    events,
    overlayPayload: buildOverlayPayload,
    control: applyControl,
    sim,
    pump,
    start,
    close,
  };

  return bridge;
}

// Run directly: a single bridge process with env config and signal shutdown.
const isMain = process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url;

if (isMain) {
  const bridge = createBridge();
  console.log(`[bridge] tikbox: ${bridge.cfg.tikboxUrl} (stream ${bridge.cfg.streamId})`);
  console.log(`[bridge] game:   ${bridge.cfg.gameUrl}`);
  console.log(`[bridge] db:     ${bridge.cfg.dbPath}`);
  console.log(`[bridge] pricing:${bridge.cfg.pricing === 'flat1'
    ? ' flat1 (TEST ECONOMY: every gift banks 1 coin)' : ' normal'}`);
  console.log(`[bridge] auth:   ${bridge.cfg.bridgeToken ? 'bridge token set' : 'no bridge token (open socket)'}`);

  bridge.start().catch((err) => {
    console.error('[bridge] failed to start:', err);
    process.exit(1);
  });

  const shutdown = () => {
    console.log('\n[bridge] shutting down');
    bridge.close();
    process.exit(0);
  };

  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);
}
