// Seating: unlimited roster, no queue. New viewers join the side with fewer
// seated players; ties alternate, and the alternation side is persisted so it
// is stable across restarts.

import { TEAMS, FIRST_TIE_SIDE } from './config.mjs';

const TIE_KEY = 'seat:next_side';

export class Seats {
  constructor(store) {
    this.store = store;
  }

  /** Count of seated players per team. */
  counts() {
    const counts = Object.fromEntries(TEAMS.map((t) => [t, 0]));
    for (const row of this.store.allBalances()) {
      if (row.team && row.team in counts) counts[row.team] += 1;
    }
    return counts;
  }

  /** Roster rows: every seated viewer with their balances, in seating order. */
  roster() {
    return this.store.allBalances().filter((r) => r.team && TEAMS.includes(r.team));
  }

  /**
   * Seat a viewer on the smaller team (ties alternate). Returns the team.
   * Already-seated viewers keep their team.
   */
  join(userId, now = Date.now()) {
    const existing = this.store.getBalance(userId);
    if (existing && existing.team) return existing.team;

    const counts = this.counts();
    let team;
    if (counts.A === counts.B) {
      team = this._nextTieSide();
      this._setNextTieSide(team === 'A' ? 'B' : 'A');
    } else {
      team = counts.A < counts.B ? 'A' : 'B';
    }
    this.store.putSeat(userId, { seated_at: now, team });
    return team;
  }

  /** Operator: move a viewer to a specific team. Returns membership. */
  move(userId, team) {
    if (!TEAMS.includes(team)) throw new Error(`unknown team: ${team}`);
    const row = this.store.getBalance(userId);
    if (!row) throw new Error(`unknown viewer: ${userId}`);
    this.store.putSeat(userId, { seated_at: row.seated_at ?? Date.now(), team });
    return this.membership();
  }

  /** Operator: remove a viewer from the roster. Credits are kept. */
  kick(userId) {
    const row = this.store.getBalance(userId);
    if (!row) throw new Error(`unknown viewer: ${userId}`);
    // Keep `seated_at` deliberately: a null timestamp is the "never gifted"
    // marker that earns the SEAT_TURNS grant. Nulling it here let a kicked
    // viewer re-seat with one coin and collect the seat bonus again.
    this.store.putSeat(userId, { seated_at: row.seated_at ?? Date.now(), team: null });
    return this.membership();
  }

  /** Operator: put a viewer back on a team (seats them if unseated). */
  reseat(userId, team) {
    if (!TEAMS.includes(team)) throw new Error(`unknown team: ${team}`);
    const row = this.store.getBalance(userId);
    this.store.putSeat(userId, { seated_at: row?.seated_at ?? Date.now(), team });
    return this.membership();
  }

  /** Snapshot of who is on which team. */
  membership() {
    const teams = Object.fromEntries(TEAMS.map((t) => [t, []]));
    for (const row of this.roster()) teams[row.team].push(row.user_id);
    return { teams, counts: Object.fromEntries(TEAMS.map((t) => [t, teams[t].length])) };
  }

  /**
   * Next viewer on `team` holding at least one `currency` credit.
   * Skips broke viewers, wraps around, returns null when nobody has a credit.
   */
  nextPlayer(team, roster = this.roster(), currency = 'coins') {
    const eligible = roster
      .filter((r) => r.team === team && Number(r[currency] ?? 0) > 0)
      .sort((a, b) => (a.seated_at ?? 0) - (b.seated_at ?? 0) || String(a.user_id).localeCompare(String(b.user_id)));
    if (eligible.length === 0) return null;

    const cursorKey = `cursor:${team}:${currency}`;
    const last = this.store.getMeta(cursorKey);
    const lastIdx = last ? eligible.findIndex((r) => r.user_id === last) : -1;
    const pick = eligible[(lastIdx + 1) % eligible.length];
    this.store.setMeta(cursorKey, pick.user_id);
    return pick.user_id;
  }

  _nextTieSide() {
    const side = this.store.getMeta(TIE_KEY);
    return side && TEAMS.includes(side) ? side : FIRST_TIE_SIDE;
  }

  _setNextTieSide(side) {
    this.store.setMeta(TIE_KEY, side);
  }
}
