// The event simulator: drive the whole game as if TikTok were live, without it.
//
//   operator console -> server {"t":"sim",action,...} -> bridge -> here
//
// Every event action fabricates a REAL TikBox envelope and pushes it through
// `normaliseEvent` + the bridge's own `onEvent`, the same two calls a socket
// frame makes. There is deliberately no side door: a simulated gift seats,
// credits and extends the clock exactly like a live one, a simulated chat only
// fires for the current controller, and the diagnostics row is the handler's
// own row (with `detail.sim: true` added as a badge).
//
// Gift/chat/like `data` is TikBox's wire shape (PLAN 3.1: `gift_id`,
// `gift_name`, `diamond_count`, `repeat_count`, `comment`, `like_count`). The
// camelCase `giftId`/`giftName` and the bare `count` are carried as aliases so
// a console written against the written-down contract sees the names it was
// given; `normaliseEvent` reads only the wire keys, so the aliases are inert.

import { randomUUID } from 'node:crypto';

import { normaliseEvent } from './tikbox.mjs';

/** Every viewer this simulator creates has an id under this prefix. */
export const SIM_PREFIX = 'sim-';

/** A fill seats at most this many viewers. */
export const MAX_FILL = 40;

/** Turn credits (in the active currency) each filled viewer gets. */
export const FILL_CREDITS = 10;

/** Display names for filled viewers, cycled in order. Deliberately small. */
export const SIM_NAMES = Object.freeze([
  'Ava', 'Ben', 'Cleo', 'Dara', 'Eli', 'Faye', 'Gus', 'Hana',
  'Ivo', 'Jade', 'Kai', 'Lena', 'Milo', 'Nina', 'Omar', 'Pia',
  'Quinn', 'Rae', 'Sol', 'Tess',
]);

/** Event actions: one fabricated envelope each, handled by the real pipeline. */
export const EVENT_ACTIONS = Object.freeze([
  'gift', 'chat', 'like', 'follow', 'join', 'share', 'subscribe',
]);

export const SIM_ACTIONS = Object.freeze([...EVENT_ACTIONS, 'fill', 'clear']);

/** A viewer id for a display name: `sim-alice`, `sim-a-b` for "A B!". */
export function simUserId(name) {
  const slug = String(name ?? '')
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
  return `${SIM_PREFIX}${slug || 'viewer'}`;
}

const isNum = (v) => v !== null && v !== '' && Number.isFinite(Number(v));
const bad = (field) => ({ ok: false, reason: `bad-field:${field}` });

/**
 * Build one TikBox envelope. Pure: same input, same shape (the id and the
 * timestamp are the only time-dependent parts, and `now` is injectable).
 */
export function buildEnvelope(msg, { streamId = '*', now = Date.now() } = {}) {
  const action = msg.action;
  const name = String(msg.user ?? '').trim();
  const base = {
    id: `${SIM_PREFIX}${randomUUID()}`,
    event_type: action,
    // TikBox timestamps are unix SECONDS; normaliseEvent converts to ms once.
    timestamp: Math.floor(now / 1000),
    user_id: simUserId(name),
    username: name,
    display_name: name,
    profile_picture_url: null,
    data: {},
    is_simulated: true,
    // The filter itself, so the frame can never be dropped as another stream;
    // a wildcard filter is spelled `default` on the wire, as TikBox does.
    stream_id: streamId === '*' || streamId == null ? 'default' : String(streamId),
  };

  switch (action) {
    case 'gift': {
      const giftId = isNum(msg.giftId) ? Math.trunc(Number(msg.giftId)) : 5655;
      const gift = typeof msg.gift === 'string' && msg.gift.trim() ? msg.gift.trim() : 'Rose';
      const diamonds = isNum(msg.coins) ? Math.max(0, Math.trunc(Number(msg.coins))) : 1;
      const repeat = isNum(msg.repeat) ? Math.max(1, Math.trunc(Number(msg.repeat))) : 1;
      base.data = {
        gift_id: giftId,
        gift_name: gift,
        diamond_count: diamonds,
        repeat_count: repeat,
        combo_count: repeat,
        repeat_end: true,
        gift_type: 1,
        icon_url: null,
        // aliases only (see the module comment)
        giftId,
        giftName: gift,
      };
      break;
    }
    case 'chat':
      base.data = { comment: String(msg.text), is_command: false };
      break;
    case 'like': {
      const count = Math.max(0, Math.trunc(Number(msg.count)));
      base.data = { like_count: count, count };
      break;
    }
    case 'follow':
      base.data = { action: 'follow', follow_role: 0 };
      break;
    case 'join':
    case 'share':
    case 'subscribe':
      // TikBox sends no payload for these; the kind is the whole event.
      base.data = {};
      break;
    default:
      base.data = {};
      break;
  }

  return base;
}

/** Validate one console message; returns null when it is usable. */
function badField(msg) {
  const action = msg.action;
  if (!EVENT_ACTIONS.includes(action) && action !== 'fill' && action !== 'clear') {
    return bad('action');
  }
  const name = String(msg.user ?? '').trim();
  if (action !== 'fill' && action !== 'clear' && !name) return bad('user');

  if (action === 'gift') {
    for (const field of ['giftId', 'coins', 'repeat']) {
      if (msg[field] !== undefined && msg[field] !== null && !isNum(msg[field])) {
        return bad(field);
      }
    }
    if (msg.gift !== undefined && msg.gift !== null && typeof msg.gift !== 'string') {
      return bad('gift');
    }
  }

  if (action === 'chat') {
    if (typeof msg.text !== 'string' || msg.text === '') return bad('text');
  }

  if (action === 'like') {
    const n = Number(msg.count);
    if (!isNum(msg.count) || !Number.isInteger(n) || n < 0) return bad('count');
  }

  if (action === 'fill') {
    const n = Number(msg.count);
    if (!isNum(msg.count) || !Number.isInteger(n) || n < 1 || n > MAX_FILL) {
      return bad('count');
    }
    const team = msg.team;
    if (team !== undefined && team !== null && team !== '' && team !== 'any'
        && team !== 'A' && team !== 'B' && team !== 'a' && team !== 'b') {
      return bad('team');
    }
    if (msg.prefix !== undefined && msg.prefix !== null
        && (typeof msg.prefix !== 'string' || !/^[A-Za-z0-9_-]{1,24}$/.test(msg.prefix))) {
      return bad('prefix');
    }
  }

  return null;
}

/**
 * The simulator.
 *
 * `onEvent` is the bridge's live handler (the exact function a TikBox frame
 * reaches); `currency` names the currency a turn is bought with right now.
 */
export function createSimulator({
  onEvent,
  seats,
  store,
  state = {},
  currency = () => 'coins',
  streamId = '*',
  log = () => {},
  publishOverlay = () => {},
  now = () => Date.now(),
}) {
  /** Turn-credit balance per currency, as one row value. */
  const creditPatch = (credits) => {
    const cur = currency();
    return { coins: cur === 'coins' ? credits : 0, likes: cur === 'likes' ? credits : 0 };
  };

  function fill(msg) {
    const requested = msg.team === 'a' ? 'A' : msg.team === 'b' ? 'B' : msg.team;
    const team = requested === 'A' || requested === 'B' ? requested : null; // null = balanced
    const prefix = typeof msg.prefix === 'string' && msg.prefix ? msg.prefix : 'sim';
    const count = Math.trunc(Number(msg.count));
    const at = now();
    const seated = [];
    const names = [];

    for (let i = 1; i <= count; i += 1) {
      const id = `${SIM_PREFIX}${prefix}-${i}`;
      const name = SIM_NAMES[(i - 1) % SIM_NAMES.length];
      // A fill owns its ids: overwrite the row so a repeated fill is the same
      // starting state, not a stack of old credits.
      store.putBalance(id, { ...creditPatch(FILL_CREDITS), seated_at: at, team: null });
      store.putName(id, name);
      if (team) {
        seats.reseat(id, team);
      } else {
        // Balanced: strictly the side with fewer seats, ties to A. seats.join's
        // own tie side is persisted and drifts, which is right for live joins
        // and wrong for a "balanced" fill.
        const counts = seats.counts();
        seats.reseat(id, counts.A <= counts.B ? 'A' : 'B');
      }
      const row = store.getBalance(id);
      names.push(name);
      seated.push({ id, name, team: row.team });
    }

    log(`sim fill ${count} team=${team ?? 'any'}`);
    publishOverlay();
    return { ok: true, action: 'fill', count, team: team ?? 'any', names, seated };
  }

  function clear() {
    const victims = store.allBalances()
      .map((r) => String(r.user_id))
      .filter((id) => id.startsWith(SIM_PREFIX));
    const names = [];
    for (const id of victims) {
      names.push(store.displayName(id) ?? id);
      store.deleteBalance(id);
      // Follow badges live in meta: leaving them would make the next simulated
      // follow of the same id a duplicate that seats and pays nothing.
      store.deleteMeta(`seat:follow:${id}`);
      store.deleteMeta(`follow:${id}`);
    }

    log(`sim clear removed ${victims.length}`);
    publishOverlay();
    return { ok: true, action: 'clear', removed: victims.length, users: victims, names };
  }

  /**
   * One console frame -> one reply frame. Never throws: a bad frame is a
   * refusal with no partial effect.
   */
  function handle(msg) {
    const action = msg && typeof msg === 'object' ? msg.action : null;
    const refusal = msg && typeof msg === 'object' ? badField(msg) : bad('action');
    if (refusal) return { t: 'sim', action, ...refusal };

    try {
      if (action === 'fill') return { t: 'sim', ...fill(msg) };
      if (action === 'clear') return { t: 'sim', ...clear() };

      const envelope = buildEnvelope(msg, { streamId, now: now() });
      const ev = normaliseEvent(envelope, { streamId });
      if (!ev) {
        // Only reachable with a filter that cannot match the frame we built;
        // say so instead of reporting a gift that never ran.
        return { t: 'sim', ok: false, action, reason: 'stream-filtered' };
      }
      onEvent(ev);
      return {
        t: 'sim',
        ok: true,
        action,
        user: ev.userId,
        event: ev.eventId,
      };
    } catch (err) {
      log(`sim ${action} failed: ${err?.message ?? err}`);
      return { t: 'sim', ok: false, action, reason: 'handler-error' };
    }
  }

  return { handle, fill, clear, state };
}
