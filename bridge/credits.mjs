// The credit ledger. One row per TikTok user_id with two currencies kept
// separately: `coins` (gifts) and `likes` (Free For All). The seat/turn
// conversion from PLAN.md 5.2/5.3 lives here and nowhere else.

import {
  CAP,
  HEART_ME_GIFT_ID,
  HEART_ME_TURNS,
  COINS_PER_TURN,
  SEAT_TURNS,
  DEDUPE_LRU_SIZE,
  CURRENCIES,
} from './config.mjs';
import { Seats } from './seats.mjs';

const ZERO = Object.freeze({ coins: 0, likes: 0, seated_at: null, team: null });

export class Ledger {
  constructor(store, { cap = CAP, seats = new Seats(store), ffa = false } = {}) {
    this.store = store;
    this.cap = cap;
    this.seats = seats;
    this.ffa = ffa === true;
    this.seen = new Map(); // bounded LRU of gift event ids
  }

  /** Viewer record, synthesised when never seen. */
  get(userId) {
    const row = this.store.getBalance(userId);
    return row ?? { user_id: String(userId), ...ZERO };
  }

  /** Banked balance for a currency. */
  balance(userId, currency = 'coins') {
    return Number(this.get(userId)[currency] ?? 0);
  }

  /**
   * Apply a gift event.
   * @param {{id: string|number, user_id: string, gift_id: number|string,
   *          coins?: number, diamond_count?: number}} event
   * @returns {{status: 'credited'|'duplicate', ...}}
   */
  applyGift(event) {
    if (!this._markSeen(event?.id)) return { status: 'duplicate', user_id: String(event?.user_id) };

    const userId = String(event.user_id);
    const before = this.get(userId);
    let seated = false;
    let delta;

    const giftCoins = Number(event.coins ?? event.diamond_count ?? 0);
    const heart = Number(event.gift_id) === HEART_ME_GIFT_ID;
    if (before.seated_at == null) {
      // Seating costs the first coin and grants one turn; every 3 coins after
      // that buys another turn. Heart Me stays +2 on top of that.
      delta = heart
        ? SEAT_TURNS + HEART_ME_TURNS
        : Math.max(0, giftCoins) >= 1
          ? SEAT_TURNS + Math.floor(Math.max(0, giftCoins - 1) / COINS_PER_TURN)
          : 0;
      // A seat nobody can pay a turn from is an actor who cannot shoot: exactly
      // the state that froze the arena. No credit, no seat.
      if (delta < 1) {
        return { status: 'credited', user_id: userId, team: null, seated: false, added: 0, coins: before.coins };
      }
      this.seats.join(userId);
      seated = true;
    } else if (heart) {
      delta = HEART_ME_TURNS;
    } else {
      delta = Math.floor(giftCoins / COINS_PER_TURN);
    }

    const row = this.get(userId);
    const coins = clampCap(row.coins + delta, this.cap);
    this.store.putBalance(userId, { ...row, coins });

    return {
      status: 'credited',
      user_id: userId,
      team: row.team,
      seated,
      added: coins - row.coins,
      coins,
    };
  }

  /**
   * Add like credits (Free For All). 1 like = 1 credit, capped like coins.
   *
   * FFA only: in normal mode a like buys no seat and no credit. It still feeds
   * the 1,000-like Special Round counter, which lives in ``likes.mjs`` and is
   * counted for every mode, so this returns without writing anything.
   */
  applyLikes(userId, likeCount) {
    const id = String(userId);
    const before = this.get(id);
    if (!this.ffa) {
      return {
        status: 'ignored',
        user_id: id,
        team: before.team,
        seated: false,
        added: 0,
        likes: Number(before.likes ?? 0),
      };
    }
    if (before.seated_at == null) {
      // One like is one turn in FFA, so a viewer whose likes still cannot buy a
      // turn gets no seat: a broke seat can hold a turn nobody can shoot.
      const pending = clampCap(Number(before.likes ?? 0) + Math.max(0, Math.trunc(Number(likeCount) || 0)), this.cap);
      if (pending < 1) {
        return { status: 'credited', user_id: id, team: before.team, seated: false, added: 0, likes: Number(before.likes ?? 0) };
      }
      this.seats.join(id);
    }

    const row = this.get(id);
    const likes = clampCap(row.likes + Math.max(0, Math.trunc(Number(likeCount) || 0)), this.cap);
    this.store.putBalance(id, { ...row, likes });

    return {
      status: 'credited',
      user_id: id,
      team: row.team,
      seated: before.seated_at == null,
      added: likes - row.likes,
      likes,
    };
  }

  /**
   * Spend one credit. Returns false at zero and never goes negative.
   * Fire and timeout both call this; there is no free turn.
   */
  spend(userId, currency = 'coins') {
    if (!(currency in CURRENCIES)) throw new Error(`unknown currency: ${currency}`);
    const row = this.store.getBalance(userId);
    if (!row) return false;
    const current = Number(row[currency] ?? 0);
    if (current <= 0) return false;
    this.store.putBalance(userId, { ...row, [currency]: current - 1 });
    return true;
  }

  /** True while the id is new; false for a duplicate. Evicts oldest past the cap. */
  _markSeen(id) {
    if (id === undefined || id === null || id === '') return true;
    const key = String(id);
    if (this.seen.has(key)) return false;
    this.seen.set(key, true);
    while (this.seen.size > DEDUPE_LRU_SIZE) {
      this.seen.delete(this.seen.keys().next().value);
    }
    return true;
  }
}

function clampCap(value, cap) {
  return Math.max(0, Math.min(cap, Math.trunc(value)));
}
