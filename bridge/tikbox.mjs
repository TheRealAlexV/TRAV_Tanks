// TikBox -> normalised events. One socket, one normaliser, no npm.
//
// The envelope (confirmed with the TikBox owner, 2026-12):
//   {id, event_type, timestamp, user_id, username, display_name,
//    profile_picture_url, data, is_simulated, stream_id}
// timestamp is unix SECONDS; this module converts to milliseconds once, here.
// Control frames (overlay_visibility, clear_overlays, obs_scene_switch) share
// the socket and are recognised by a top-level "type" key: ignored, always.
//
// Follow role spelling: TikBox HEAD (a4c213b, 2026-11-28), file
// ingest/src/connector.js:169-183 emits the follow frame as
// `data: { action: 'follow' }` — HEAD carries no role field at all. PLAN.md
// 3.1 patches it to `follow_role: data.followRole ?? 0`, and the library's
// simplifyObject is what supplies `followRole`. So the wire literal to prefer
// is `data.follow_role`; `data.followRole` is accepted for the live box.
//
// Gift data: diamond_count is the per-unit price; value = diamond_count *
// repeat_count. Streaks (gift_type 2) arrive already debounced into one frame,
// so summing diamond_count * repeat_count over delivered frames is correct for
// both kinds. combo_count is not a sum and is never used for money.

/** Preferred spelling of the follow role on the wire. */
export const FOLLOW_KEY = 'follow_role';

/** Bounded dedupe window for server-generated event ids. */
const SEEN_MAX = 5000;

function num(value, fallback = 0) {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
}

function followRoleOf(data) {
  const raw = data?.follow_role ?? data?.followRole ?? 0;
  return Math.trunc(num(raw, 0));
}

/** Seconds -> milliseconds, tolerating a box that already sends milliseconds. */
function toMillis(timestamp) {
  const n = Number(timestamp);
  if (!Number.isFinite(n) || n <= 0) return Date.now();
  return n > 1e11 ? Math.trunc(n) : Math.round(n * 1000);
}

/**
 * Normalise one envelope.
 * Returns null for control frames and for other streams.
 */
export function normaliseEvent(env, { streamId = '*' } = {}) {
  if (!env || typeof env !== 'object' || Array.isArray(env)) return null;
  if ('type' in env) return null; // control frame, not an event

  const stream = env.stream_id ?? 'default';
  if (streamId !== '*' && String(stream) !== String(streamId)) return null;

  const data = env.data && typeof env.data === 'object' ? env.data : {};
  const base = {
    eventId: env.id != null ? String(env.id) : null,
    userId: env.user_id != null ? String(env.user_id) : null,
    username: env.username ?? null,
    displayName: env.display_name ?? env.username ?? null,
    avatar: env.profile_picture_url ?? null,
    followRole: followRoleOf(data),
    ts: toMillis(env.timestamp),
    streamId: String(stream),
    // A simulator frame is a real frame in every other way; the flag lets the
    // diagnostics row say so instead of pretending a human sent it.
    simulated: env.is_simulated === true,
  };

  switch (env.event_type) {
    case 'gift': {
      const price = num(data.diamond_count, 0);
      const repeat = Math.max(1, Math.trunc(num(data.repeat_count, 1)));
      return {
        kind: 'gift',
        ...base,
        giftId: data.gift_id ?? null,
        giftName: data.gift_name ?? null,
        diamondCount: price,
        coins: price * repeat,
        repeat,
        repeatEnd: data.repeat_end === true,
        giftType: num(data.gift_type, 0),
        streak: num(data.gift_type, 0) === 2,
        icon: data.icon_url ?? null,
      };
    }
    case 'chat':
      return {
        kind: 'chat',
        ...base,
        text: typeof data.comment === 'string' ? data.comment : '',
        isCommand: data.is_command === true,
        command: data.command ?? null,
        args: data.command_args ?? null,
      };
    case 'like':
      return {
        kind: 'like',
        ...base,
        likeCount: num(data.like_count, 0), // the delta; total_likes is unreliable
        totalLikes: num(data.total_likes, 0),
      };
    case 'follow':
      return {
        kind: 'follow',
        ...base,
        followStatus: data.follow_status ?? data.followStatus ?? null,
      };
    case 'share':
      return { kind: 'share', ...base };
    case 'subscribe':
      return { kind: 'subscribe', ...base, tier: num(data.tier, 0) };
    case 'join':
      return { kind: 'join', ...base };
    default:
      return { kind: 'unknown', eventType: env.event_type ?? null, ...base };
  }
}

/** Exponential backoff with jitter, never over 30s. */
function backoff(attempt) {
  const cap = 30_000;
  const base = Math.min(cap, 500 * 2 ** Math.min(attempt, 10));
  return Math.min(cap, Math.round(base * (0.5 + Math.random() * 0.5)));
}

export class TikBoxClient {
  /**
   * @param {{url: string, streamId?: string,
   *          onEvent?: (ev: object) => void,
   *          onDuplicate?: (ev: object) => void,
   *          onStatus?: (status: object) => void,
   *          log?: (line: string) => void,
   *          WebSocketImpl?: typeof WebSocket}} opts
   */
  constructor({ url, streamId = '*', onEvent = () => {}, onDuplicate = () => {}, onStatus = () => {}, log = () => {}, WebSocketImpl = WebSocket }) {
    this.url = url;
    this.streamId = streamId;
    this.onEvent = onEvent;
    this.onDuplicate = onDuplicate;
    this.onStatus = onStatus;
    this.log = log;
    this.WS = WebSocketImpl;

    this.ws = null;
    this.attempt = 0;
    this.closed = false;
    this.timer = null;
    this.seen = new Set();
    this.badFrames = new Set();
    this.frames = 0;
    this.connected = false;

    this._readyResolve = null;
    this._settled = false;
    this.ready = new Promise((resolve) => {
      this._readyResolve = resolve;
    });
  }

  start() {
    this.closed = false;
    this._open();
    return this.ready;
  }

  /**
   * Settle `ready` once, on the first open or the first definitive attempt
   * failure. Startup must never park on a dead feed: the retry loop keeps
   * running in the background after the promise resolves.
   */
  _settle() {
    if (this._settled) return;
    this._settled = true;
    this._readyResolve?.();
  }

  _open() {
    if (this.closed) return;
    this.onStatus({ state: this.attempt === 0 ? 'connecting' : 'reconnecting', attempt: this.attempt, url: this.url });

    let ws;
    try {
      ws = new this.WS(this.url);
    } catch (err) {
      this._retry(`connect error: ${err?.message ?? err}`);
      return;
    }
    this.ws = ws;

    ws.addEventListener('open', () => {
      this.attempt = 0;
      this.connected = true;
      this.onStatus({ state: 'open', url: this.url });
      this._settle();
    });

    ws.addEventListener('message', (event) => this._onMessage(event.data));

    // Node's WebSocket (undici) fires 'error' and then NEVER 'close' when the
    // connect itself fails (readyState stays 0), so a refused connect used to
    // park the whole bridge with no log line.  Retry on either event, at most
    // once per socket, and never twice for one drop.
    let retried = false;
    let opened = false;
    const retryOnce = (reason) => {
      if (retried || this.closed) return;
      retried = true;
      this._retry(reason);
    };

    ws.addEventListener('error', (event) => {
      if (opened) return;                       // an open socket: close follows
      // undici's ErrorEvent carries no message (TypeError("")), so fall back
      // to the endpoint: the URL is the one fact a dead feed must print.
      const why = event?.message || event?.error?.message || event?.error?.code
        || `handshake failed (${this.url})`;
      retryOnce(`connect error: ${why}`);
    });

    ws.addEventListener('close', (event) => {
      this.connected = false;
      if (this.closed) return;
      this.onStatus({ state: 'closed', code: event?.code ?? null, reason: event?.reason ?? '' });
      retryOnce(`closed ${event?.code ?? ''}`);
    });
  }

  _retry(reason) {
    if (this.closed) return;
    this._settle();
    const delay = backoff(this.attempt++);
    this.log(`tikbox: ${reason}; retrying in ${delay}ms`);
    this.timer = setTimeout(() => this._open(), delay);
  }

  _onMessage(payload) {
    let text;
    try {
      text = typeof payload === 'string' ? payload : new TextDecoder().decode(payload);
    } catch (err) {
      this._bad('decode', '', err);
      return;
    }

    let env;
    try {
      env = JSON.parse(text);
    } catch (err) {
      this._bad('json', text, err);
      return;
    }

    let ev;
    try {
      ev = normaliseEvent(env, { streamId: this.streamId });
    } catch (err) {
      this._bad(env?.event_type ?? 'normalise', text, err);
      return;
    }
    if (!ev) return;
    if (!this._dedupe(ev.eventId)) {
      // A re-delivered frame is still a diagnostic event: report it, but never
      // run the handler twice.
      try {
        this.onDuplicate(ev);
      } catch (err) {
        this._bad(`duplicate:${ev.kind}`, text, err);
      }
      return;
    }

    this.frames += 1;
    try {
      this.onEvent(ev);
    } catch (err) {
      this._bad(`handler:${ev.kind}`, text, err);
    }
  }

  /** True when the event id is new; marks it seen. Events without an id pass. */
  _dedupe(eventId) {
    if (eventId == null) return true;
    if (this.seen.has(eventId)) return false;
    this.seen.add(eventId);
    if (this.seen.size > SEEN_MAX) {
      const first = this.seen.values().next().value;
      this.seen.delete(first);
    }
    return true;
  }

  /** Log a bad frame once per unique error, with the type and first 200 bytes. */
  _bad(kind, text, err) {
    const message = `${kind}: ${err?.message ?? err}`;
    if (this.badFrames.has(message)) return;
    this.badFrames.add(message);
    this.log(`tikbox: dropped bad frame (${message}): ${String(text).slice(0, 200)}`);
  }

  /** Switch the stream filter in place; new frames obey it immediately. */
  setStreamId(streamId) {
    this.streamId = streamId;
  }

  close() {
    this.closed = true;
    this.connected = false;
    this._settle(); // a start() still waiting must not outlive the client
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    try {
      this.ws?.close();
    } catch {
      // already closed
    }
    this.ws = null;
  }
}

/** Convenience: construct and start in one call. */
export function connect(opts) {
  const client = new TikBoxClient(opts);
  client.start();
  return client;
}
