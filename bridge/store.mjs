// Persistence: node:sqlite (synchronous API shipped with Node >= 22.5).
// Balances are committed with synchronous=FULL in WAL mode, so a committed
// write survives a killed writer and a reopen returns identical state.

import { DatabaseSync } from 'node:sqlite';
import { mkdirSync } from 'node:fs';
import { dirname } from 'node:path';
import { randomUUID } from 'node:crypto';

/** Durable event log: one row per inbound TikBox event, for diagnostics. */
const SCHEMA = `
CREATE TABLE IF NOT EXISTS balances (
  user_id      TEXT PRIMARY KEY,
  coins        INTEGER NOT NULL DEFAULT 0,
  likes        INTEGER NOT NULL DEFAULT 0,
  seated_at    INTEGER,
  team         TEXT,
  display_name TEXT
);
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY, ts INTEGER NOT NULL, kind TEXT NOT NULL, stream TEXT,
  user_id TEXT, user_name TEXT, detail TEXT, outcome TEXT, reason TEXT
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts DESC);
`;

/** Trim the event log every N inserts: cheap amortisation of two deletes. */
const EVENT_TRIM_EVERY = 200;
/** Hard cap on retained rows. */
export const EVENT_MAX = 50_000;
/** Hard cap on retained age. */
export const EVENT_TTL_MS = 7 * 24 * 60 * 60 * 1000;

export function open(path) {
  return new Store(path);
}

export class Store {
  constructor(path) {
    this.path = path;
    if (path && path !== ':memory:') mkdirSync(dirname(path), { recursive: true });
    this.db = new DatabaseSync(path);
    this.db.exec('PRAGMA journal_mode = WAL;');
    this.db.exec('PRAGMA synchronous = FULL;');
    this.db.exec('PRAGMA busy_timeout = 5000;');
    this.db.exec(SCHEMA);
    // Migration: DBs written before display names existed gain the column here.
    // Existing rows stay NULL and are backfilled on the viewer's next sighting.
    const columns = this.db.prepare('PRAGMA table_info(balances)').all().map((c) => c.name);
    if (!columns.includes('display_name')) {
      this.db.exec('ALTER TABLE balances ADD COLUMN display_name TEXT');
    }
    this.stmtGet = this.db.prepare(
      'SELECT user_id, coins, likes, seated_at, team, display_name FROM balances WHERE user_id = ?'
    );
    this.stmtAll = this.db.prepare(
      'SELECT user_id, coins, likes, seated_at, team, display_name FROM balances ORDER BY seated_at, rowid'
    );
    this.stmtUpsert = this.db.prepare(`
      INSERT INTO balances (user_id, coins, likes, seated_at, team)
      VALUES (?, ?, ?, ?, ?)
      ON CONFLICT(user_id) DO UPDATE SET
        coins = excluded.coins,
        likes = excluded.likes,
        seated_at = excluded.seated_at,
        team = excluded.team
    `);
    this.stmtSeat = this.db.prepare(`
      INSERT INTO balances (user_id, seated_at, team)
      VALUES (?, ?, ?)
      ON CONFLICT(user_id) DO UPDATE SET
        seated_at = excluded.seated_at,
        team = excluded.team
    `);
    this.stmtName = this.db.prepare(`
      INSERT INTO balances (user_id, display_name) VALUES (?, ?)
      ON CONFLICT(user_id) DO UPDATE SET display_name = excluded.display_name
      WHERE balances.display_name IS NOT excluded.display_name
    `);
    this.stmtNameGet = this.db.prepare('SELECT display_name FROM balances WHERE user_id = ?');
    this.stmtMetaGet = this.db.prepare('SELECT value FROM meta WHERE key = ?');
    this.stmtMetaDelete = this.db.prepare('DELETE FROM meta WHERE key = ?');
    this.stmtDelete = this.db.prepare('DELETE FROM balances WHERE user_id = ?');
    this.stmtMetaSet = this.db.prepare(`
      INSERT INTO meta (key, value) VALUES (?, ?)
      ON CONFLICT(key) DO UPDATE SET value = excluded.value
    `);
    this.stmtEventInsert = this.db.prepare(`
      INSERT OR IGNORE INTO events
        (id, ts, kind, stream, user_id, user_name, detail, outcome, reason)
      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    `);
    this.stmtEventsTrimOld = this.db.prepare('DELETE FROM events WHERE ts < ?');
    this.stmtEventsTrim = this.db.prepare(`
      DELETE FROM events WHERE id NOT IN (
        SELECT id FROM events ORDER BY ts DESC, rowid DESC LIMIT ?
      )
    `);
    this.stmtEventCount = this.db.prepare('SELECT COUNT(*) AS c FROM events');
    this.stmtEventsList = this.db.prepare(`
      SELECT id, ts, kind, stream, user_id, user_name, detail, outcome, reason
      FROM events ORDER BY ts DESC, rowid DESC LIMIT ?
    `);
    this.eventWrites = 0;
  }

  /**
   * Persist one inbound event. `detail` is stored as JSON text.
   * A repeat of the same TikBox event id (a duplicate delivery, recorded as an
   * outcome in its own right) gets a suffixed id so both rows survive.
   * @returns {string} the id actually stored
   */
  recordEvent(event) {
    const detail = event.detail == null
      ? null
      : (typeof event.detail === 'string' ? event.detail : JSON.stringify(event.detail));
    const write = (id) => this.stmtEventInsert.run(
      id,
      Math.trunc(Number(event.ts) || Date.now()),
      String(event.kind ?? 'unknown'),
      event.stream == null ? null : String(event.stream),
      event.userId == null ? null : String(event.userId),
      event.userName == null ? null : String(event.userName),
      detail,
      event.outcome == null ? 'none' : String(event.outcome),
      event.reason == null ? null : String(event.reason)
    );
    let id = event.id != null ? String(event.id) : randomUUID();
    if (write(id).changes === 0) {
      id = `${id}:dup:${randomUUID()}`;
      write(id);
    }
    this.eventWrites += 1;
    if (this.eventWrites % EVENT_TRIM_EVERY === 0) this.trimEvents();
    return id;
  }

  /** Keep at most 7 days and EVENT_MAX rows; called from recordEvent. */
  trimEvents(now = Date.now()) {
    this.stmtEventsTrimOld.run(now - EVENT_TTL_MS);
    this.stmtEventsTrim.run(EVENT_MAX);
  }

  eventCount() {
    return Number(this.stmtEventCount.get().c);
  }

  /** Newest events first, for the diagnostics test/console. */
  listEvents(limit = 100) {
    return this.stmtEventsList.all(Math.max(0, Math.trunc(limit))).map((r) => ({ ...r }));
  }

  /** Full balance row, or null when the viewer has never been seen. */
  getBalance(userId) {
    const row = this.stmtGet.get(String(userId));
    return row ? { ...row } : null;
  }

  /** Overwrite a viewer's full balance row. */
  putBalance(userId, { coins = 0, likes = 0, seated_at = null, team = null }) {
    this.stmtUpsert.run(String(userId), Math.trunc(coins), Math.trunc(likes), seated_at, team);
    return this.getBalance(userId);
  }

  /** Seat a viewer without touching their credit balances. */
  putSeat(userId, { seated_at = null, team = null }) {
    this.stmtSeat.run(String(userId), seated_at, team);
    return this.getBalance(userId);
  }

  /**
   * Remember a viewer's display name (first sighting or a later change).
   * Writes nothing when the name is unknown, so a missing envelope field never
   * erases a name already stored.
   */
  putName(userId, name) {
    const clean = typeof name === 'string' ? name.trim() : '';
    if (!clean) return this.displayName(userId);
    this.stmtName.run(String(userId), clean);
    return this.displayName(userId);
  }

  /** Stored display name, or null while it is still unknown. */
  displayName(userId) {
    const name = this.stmtNameGet.get(String(userId))?.display_name;
    return name != null && String(name).trim() !== '' ? String(name) : null;
  }

  allBalances() {
    return this.stmtAll.all().map((r) => ({ ...r }));
  }

  getMeta(key) {
    const row = this.stmtMetaGet.get(String(key));
    return row ? row.value : null;
  }

  setMeta(key, value) {
    this.stmtMetaSet.run(String(key), String(value));
  }

  deleteMeta(key) {
    this.stmtMetaDelete.run(String(key));
  }

  /**
   * Remove a viewer row outright. Used by the simulator's `clear`, which must
   * leave no trace of the fake ids it filled; real viewers are never deleted.
   */
  deleteBalance(userId) {
    this.stmtDelete.run(String(userId));
    return this.getBalance(userId) === null;
  }

  close() {
    if (!this.closed) {
      this.db.close();
      this.closed = true;
    }
  }
}
