// Client for the tanktok game server (game/tanktok/wsserver.py). Same wire
// protocol the browser panel uses: binary frames out, JSON text frames in.
//
//   0x01 FULL   u8 cols, u8 rows, then <HHI6B cells (14 bytes each)
//   0x02 DELTA  14-byte cell records for changed cells only
//   0x03 STATE  UTF-8 JSON {mode, phase, turn, round, wins, wind, finished,
//               likesToNextSpecial, tanks:[{index, team, hp, ...}]}
//
// Commands are text: {t:"aim",i,a}, {t:"power",i,p}, {t:"fire",i,nonce},
// {t:"state"}. The full grid is kept in memory next to the last state.

const CELL = 14;
const STATE = 0x03;
const FULL = 0x01;
const DELTA = 0x02;

/** A control command the game acks: {ok, cmd, i}. */
const ACKED = new Set(['aim', 'power', 'fire']);
/** How long to wait for that ack before assuming the game took it. */
const ACK_MS = 500;
/** Queued (offline) messages kept for the next connection. */
const OUTBOX_MAX = 32;

function backoff(attempt) {
  const cap = 30_000;
  const base = Math.min(cap, 500 * 2 ** Math.min(attempt, 10));
  return Math.min(cap, Math.round(base * (0.5 + Math.random() * 0.5)));
}

export class GameClient {
  /**
   * @param {{url: string, onState?: (state: object) => void,
   *          onStatus?: (status: object) => void,
   *          log?: (line: string) => void,
   *          WebSocketImpl?: typeof WebSocket}} opts
   */
  constructor({ url, token = null, onState = () => {}, onStatus = () => {}, log = () => {},
                onText = () => {}, WebSocketImpl = WebSocket }) {
    this.url = url;
    this.token = token;
    this.onState = onState;
    this.onStatus = onStatus;
    this.log = log;
    this.onText = onText;
    this.WS = WebSocketImpl;

    this.ws = null;
    this.closed = false;
    this.connected = false;
    this.attempt = 0;
    this.timer = null;
    this.outbox = [];
    this.acks = []; // in-flight {cmd, i, resolve, timer} awaiting the game's reply
    this.badFrames = new Set();

    this.cols = 0;
    this.rows = 0;
    this.cp = new Uint32Array(0);
    this.fg = new Uint32Array(0);
    this.bg = new Uint32Array(0);
    this.state = null;
    this.stateAt = null; // Date.now() of the last state frame (stale-frame guard)
    this.frames = 0;

    this._readyResolve = null;
    this.ready = new Promise((resolve) => {
      this._readyResolve = resolve;
    });
  }

  start() {
    this.closed = false;
    this._open();
    return this.ready;
  }

  _open() {
    if (this.closed) return;
    this.onStatus({ state: this.attempt === 0 ? 'connecting' : 'reconnecting', attempt: this.attempt, url: this.url });

    let ws;
    try {
      ws = new this.WS(this.url);
    } catch (err) {
      this._retry(`connect: ${err?.message ?? err}`);
      return;
    }
    this.ws = ws;
    ws.binaryType = 'arraybuffer';

    ws.addEventListener('open', () => {
      this.attempt = 0;
      this.connected = true;
      opened = true;
      this.onStatus({ state: 'open', url: this.url });
      // Authenticate as the bridge before anything else.  A fresh connection
      // has no role, so this must run on every reconnect, not just the first.
      if (this.token) this._send({ t: 'auth', role: 'bridge', token: this.token });
      // A fresh connection has no grid and no state: ask now.
      this._send({ t: 'state' });
      this._flushOutbox();
      this._readyResolve?.();
    });

    ws.addEventListener('message', (event) => this._onMessage(event.data));

    // Node's WebSocket (undici) fires 'error' and then NEVER 'close' when the
    // connect itself fails (readyState stays 0), so a dead listener retried
    // once and then hung for good whenever the game was down.  Retry on either
    // event, at most once per socket, and never twice for one drop.
    let retried = false;
    let opened = false;
    const retryOnce = (reason) => {
      if (retried || this.closed) return;
      retried = true;
      this._retry(reason);
    };

    ws.addEventListener('error', (event) => {
      if (opened) return;                       // an open socket: close follows
      retryOnce(`connect error: ${event?.message ?? 'error'}`);
    });

    ws.addEventListener('close', (event) => {
      this.connected = false;
      if (this.closed) return;
      this.onStatus({ state: 'closed', code: event?.code ?? null });
      retryOnce(`closed ${event?.code ?? ''}`);
    });
  }

  _retry(reason) {
    if (this.closed) return;
    const delay = backoff(this.attempt++);
    this.log(`game: ${reason}; retrying in ${delay}ms`);
    this.timer = setTimeout(() => this._open(), delay);
  }

  async _onMessage(payload) {
    let buf;
    try {
      if (typeof payload === 'string') {
        // Text frames are the server's replies: auth, refusals, control results.
        this._text(payload);
        return;
      }
      if (payload instanceof ArrayBuffer) buf = new Uint8Array(payload);
      else if (ArrayBuffer.isView(payload)) buf = new Uint8Array(payload.buffer, payload.byteOffset, payload.byteLength);
      else if (payload && typeof payload.arrayBuffer === 'function') buf = new Uint8Array(await payload.arrayBuffer());
      else return;
    } catch (err) {
      this._bad('decode', err);
      return;
    }

    if (buf.length === 0) return;
    const type = buf[0];

    try {
      if (type === FULL) this._full(buf);
      else if (type === DELTA) this._cells(buf, 1, (buf.length - 1) / CELL);
      else if (type === STATE) this._state(buf.subarray(1));
    } catch (err) {
      this._bad(`frame 0x${type.toString(16)}`, err);
    }
  }

  _text(payload) {
    let msg;
    try {
      msg = JSON.parse(payload);
    } catch (err) {
      this._bad('text', err);
      return;
    }
    if (msg && typeof msg === 'object') {
      // A game ack for one of our control commands: settle the waiting promise
      // first, then still let the bridge see it (it logs refusals).
      if (typeof msg.ok === 'boolean' && ACKED.has(msg.cmd)) this._resolveAck(msg);
      this.onText(msg);
    }
  }

  _full(buf) {
    if (buf.length < 3) throw new Error('short full frame');
    const cols = buf[1];
    const rows = buf[2];
    if ((buf.length - 3) % CELL !== 0) throw new Error(`full frame payload ${buf.length - 3} not a multiple of ${CELL}`);
    this.cols = cols;
    this.rows = rows;
    this.cp = new Uint32Array(cols * rows);
    this.fg = new Uint32Array(cols * rows);
    this.bg = new Uint32Array(cols * rows);
    this._cells(buf, 3, (buf.length - 3) / CELL);
    this.frames += 1;
  }

  _cells(buf, offset, count) {
    if (count < 0 || !Number.isInteger(count)) throw new Error(`cell count ${count}`);
    const total = this.cols * this.rows;
    const view = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
    let off = offset;
    for (let n = 0; n < count; n += 1, off += CELL) {
      if (off + CELL > buf.length) throw new Error('truncated cell record');
      const x = view.getUint16(off, true);
      const y = view.getUint16(off + 2, true);
      const idx = y * this.cols + x;
      if (idx >= total) continue;
      this.cp[idx] = view.getUint32(off + 4, true);
      this.fg[idx] = (buf[off + 8] << 16) | (buf[off + 9] << 8) | buf[off + 10];
      this.bg[idx] = (buf[off + 11] << 16) | (buf[off + 12] << 8) | buf[off + 13];
    }
    this.frames += 1;
  }

  _state(bytes) {
    const text = new TextDecoder().decode(bytes);
    const state = JSON.parse(text);
    this.state = state;
    this.stateAt = Date.now();
    this.frames += 1;
    this.onState(state);
  }

  /**
   * Send one command as a text frame.
   *
   * aim/power/fire are live control: they resolve to the game's ack (or `true`
   * after a 500ms timeout, since a loopback ack should never be late) and are
   * NEVER queued, so a reconnect cannot replay a stale shot. Everything else
   * (overlay, effects, control results) is fire-and-forget and may be queued.
   */
  command(msg) {
    const live = ACKED.has(msg?.t);
    if (!this.connected || this.ws?.readyState !== 1) {
      if (live) return false;
      this._queue(msg);
      return false;
    }
    if (!live) {
      this._send(msg);
      return true;
    }
    return this._commandAck(msg);
  }

  /** Send everything buffered while offline, then empty the outbox. */
  _flushOutbox() {
    const pending = this.outbox.splice(0);
    for (const msg of pending) this._send(msg);
    return pending.length;
  }

  /**
   * Queue one offline message. There is only ever one overlay in the outbox
   * (the newest: an older snapshot is worthless), and the whole queue is capped
   * so a long disconnect cannot replay a burst of stale frames into a fresh
   * match. Over-cap drops the oldest non-overlay message, keeping the snapshot.
   */
  _queue(msg) {
    if (msg?.t === 'overlay') this.outbox = this.outbox.filter((m) => m?.t !== 'overlay');
    this.outbox.push(msg);
    while (this.outbox.length > OUTBOX_MAX) {
      const dropAt = this.outbox.findIndex((m) => m?.t !== 'overlay');
      this.outbox.splice(dropAt >= 0 ? dropAt : 0, 1);
    }
  }

  /**
   * Send a control command and resolve with the game's ok flag.
   *
   * A timeout is NOT success. The game acks a fire on enqueue, so a late ack
   * still means the shot may run; the turn engine holds the turn and settles it
   * from the state frame's AIMING edge. Reporting `true` here charged viewers
   * for shots the game never took.
   */
  _commandAck(msg) {
    return new Promise((resolve) => {
      const entry = { cmd: msg.t, i: msg.i, resolve, timer: null };
      entry.timer = setTimeout(() => {
        const at = this.acks.indexOf(entry);
        if (at >= 0) this.acks.splice(at, 1);
        this.log(
          `game: no ack for ${msg.t} i=${msg.i} in ${ACK_MS}ms; no verdict, not a success`
        );
        // `null` = unknown (slow/lost), distinct from an explicit `false`
        // refusal. A fire is held on unknown; a refusal is not.
        resolve(null);
      }, ACK_MS);
      entry.timer.unref?.();
      this.acks.push(entry);
      this._send(msg);
    });
  }

  /** Settle the oldest in-flight ack matching this cmd (and index when known). */
  _resolveAck(msg) {
    const at = this.acks.findIndex(
      (a) => a.cmd === msg.cmd && (msg.i === undefined || a.i === undefined || Number(a.i) === Number(msg.i))
    );
    if (at < 0) return false;
    const [entry] = this.acks.splice(at, 1);
    clearTimeout(entry.timer);
    entry.resolve(msg.ok === true);
    return true;
  }

  _send(msg) {
    try {
      this.ws?.send(JSON.stringify(msg));
    } catch (err) {
      this._bad('send', err);
    }
  }

  _bad(kind, err) {
    const message = `${kind}: ${err?.message ?? err}`;
    if (this.badFrames.has(message)) return;
    this.badFrames.add(message);
    this.log(`game: dropped ${message}`);
  }

  close() {
    this.closed = true;
    this.connected = false;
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
