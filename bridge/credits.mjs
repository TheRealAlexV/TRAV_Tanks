// The credit ledger. One row per TikTok user_id with two currencies kept
// separately: `coins` (gifts) and `likes` (Free For All). The seat/turn
// conversion from PLAN.md 5.2/5.3 lives here and nowhere else.

import {
  CAP,
  HEART_ME_GIFT_ID,
  HEART_ME_TURNS,
  COINS_PER_TURN,
  SEAT_TURNS,
  STEAL_COINS,
  FUTURE_ENCOUNTER_GIFT_ID,
  DEDUPE_LRU_SIZE,
  DEDUPE_TTL_MS,
  CURRENCIES,
  PRICING,
} from './config.mjs';
import { Seats } from './seats.mjs';
import { checkGiftDiamonds } from './catalogue.mjs';

const ZERO = Object.freeze({ coins: 0, likes: 0, seated_at: null, team: null });

export class Ledger {
  constructor(store, { cap = CAP, seats = new Seats(store), ffa = false, log = () => {},
                      pricing = PRICING } = {}) {
    this.store = store;
    this.cap = cap;
    this.seats = seats;
    this.ffa = ffa === true;
    this.pricing = pricing;
    // Every line this ledger writes is an economy line (a gift credited, a
    // purchase, a refund). While the test economy runs, each one carries the
    // marker, so no flat1 charge can be mistaken for a real one in the log.
    const sink = log;
    this.log = (line) => sink(this.pricing === 'flat1' ? `${line} pricing=flat1` : line);
    this.seen = new Map(); // bounded LRU of gift event ids
    // Future Encounter ids that are queued/paid but not yet delivered. They are
    // deliberately NOT in `seen`: the purchase id is consumed only when the
    // steal is delivered (or refunded), so a bridge restart re-queues it.
    this.pendingPurchases = new Set();
    this.noId = 0; // gifts refused because they carried no dedupe id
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
    const userId = String(event?.user_id);
    // A Future Encounter is a purchase, not a coin deposit: its 1000 coins are
    // spent on the steal and are deliberately NOT converted into turn credits.
    // Its id is held in `pendingPurchases` until the steal is delivered.
    if (Number(event.gift_id) === FUTURE_ENCOUNTER_GIFT_ID) {
      return { user_id: userId, ...this._applyPurchase(event) };
    }

    const mark = this._markSeen(event?.id);
    if (mark.noId) {
      // No id means the frame cannot be deduped: crediting it lets a re-delivered
      // frame double-credit. Refuse and say so (the overlay names the viewer).
      const before = this.get(userId);
      this.log(`gift_no_id_dropped user=${userId} gift=${event?.gift_id}`);
      return {
        status: 'no_id', user_id: userId, team: before.team ?? null, seated: false,
        added: 0, coins: Number(before.coins ?? 0), turnsLost: 0, dedupe: 'no_id',
      };
    }
    if (!mark.fresh) return { status: 'duplicate', user_id: userId };

    const before = this.get(userId);
    const giftCoins = Number(event.coins ?? event.diamond_count ?? 0);
    // The test economy (`flat1`) overrides ONLY the coins->turns rate: every
    // gift banks as if it cost one coin, whatever the sender actually paid.
    // The real price is still what `checkGiftDiamonds`, the Future Encounter
    // purchase gate and the shell-menu band read, so a Money Gun still heals
    // and a Future Encounter still steals.
    const bankCoins = this.pricing === 'flat1' ? 1 : giftCoins;
    // A re-priced gift is a signal, not a crash: report it once per id.
    checkGiftDiamonds(event.gift_id, event.diamond_count, this.log);
    const dedupe = 'ok';

    let seated = false;
    let delta;

    const heart = Number(event.gift_id) === HEART_ME_GIFT_ID;
    if (before.seated_at == null) {
      // Seating costs the first coin and grants one turn; Heart Me adds its two
      // turns ON TOP of the seat grant instead of replacing it.
      delta = SEAT_TURNS + (heart ? HEART_ME_TURNS : 0);
      if (!heart && Math.max(0, bankCoins) >= 1) {
        delta += Math.floor(Math.max(0, bankCoins - 1) / COINS_PER_TURN);
      }
      // A seat nobody can pay a turn from is an actor who cannot shoot: exactly
      // the state that froze the arena. No credit, no seat.
      if (delta < 1) {
        return {
          status: 'credited', user_id: userId, team: null, seated: false,
          added: 0, coins: before.coins, turnsLost: 0, dedupe,
        };
      }
      this.seats.join(userId);
      seated = true;
    } else if (heart) {
      delta = HEART_ME_TURNS;
    } else {
      delta = Math.floor(bankCoins / COINS_PER_TURN);
    }

    // A kicked viewer keeps `seated_at` (see Seats.kick), so their next gift
    // gets the normal conversion and never the first-gift seat grant again.
    // If those coins buy at least one turn they are seated again; a 1-coin gift
    // does not re-seat them and grants nothing.
    if (!before.team) {
      if (delta < 1) {
        return {
          status: 'credited', user_id: userId, team: null, seated: false,
          added: 0, coins: before.coins, turnsLost: 0, dedupe,
        };
      }
      if (!seated) {
        this.seats.join(userId);
        seated = true;
      }
    }

    const row = this.get(userId);
    const wanted = row.coins + delta;
    const coins = clampCap(wanted, this.cap);
    const turnsLost = Math.max(0, wanted - coins);
    if (turnsLost > 0) {
      // Cap loudly: silently dropping turns is how a viewer's 300-coin gift
      // became 0 turns with no trace in the log.
      this.log(
        `gift_capped user=${userId} coins=${giftCoins} banked_coins=${bankCoins}` +
          ` turns_lost=${turnsLost} extra_coins_lost=${turnsLost * COINS_PER_TURN}`
      );
    }
    this.store.putBalance(userId, { ...row, coins });

    return {
      status: 'credited',
      user_id: userId,
      team: row.team,
      seated,
      added: coins - row.coins,
      turnsLost,
      coins,
      dedupe,
    };
  }

  /**
   * A Future Encounter purchase. The id is NOT consumed here: the steal may be
   * refused because no turn is live, the buyer is unseated, it is their own
   * team's turn, or the per-match cap is reached. The bridge queues it on the
   * engine and calls ``confirmPurchase`` only when it is delivered or refunded,
   * so a crash between the two cannot eat a paid id.
   */
  _applyPurchase(event) {
    const userId = String(event.user_id);
    const before = this.get(userId);
    checkGiftDiamonds(event.gift_id, event.diamond_count, this.log);

    const rawId = event.id;
    if (rawId === undefined || rawId === null || rawId === '') {
      this.noId += 1;
      this.log(`future_encounter_no_id user=${userId} (cannot verify or dedupe)`);
      return {
        status: 'no_id', team: before.team ?? null, seated: false,
        added: 0, coins: before.coins, turnsLost: 0, dedupe: 'no_id', purchase: null,
      };
    }
    const key = String(rawId);
    if (this.seen.has(key) || this.pendingPurchases.has(key)) return { status: 'duplicate' };

    const recent = this._recentGifts();
    const at = recent.get(key);
    if (at != null && Date.now() - Number(at) < DEDUPE_TTL_MS) {
      this.seen.set(key, true);
      return { status: 'duplicate' };
    }

    const giftCoins = Number(event.coins ?? event.diamond_count ?? 0);
    // This gate reads the REAL price even under `flat1`: the test economy
    // flattens turn banking, it does not turn an underpaid purchase into a
    // steal. The steal itself (and the 1000 coins it buys) is unchanged.
    if (giftCoins < STEAL_COINS) {
      // An underpaid Future Encounter is refused, and its id is consumed: this
      // frame must never be retried into a steal, nor refunded as one.
      this._markSeen(key);
      this.log(`future_encounter_refused user=${userId} coins=${giftCoins} price=${STEAL_COINS}`);
      return {
        status: 'credited', team: before.team ?? null, seated: false,
        added: 0, coins: before.coins, turnsLost: 0, dedupe: 'ok', purchase: null,
      };
    }

    this.pendingPurchases.add(key);
    while (this.pendingPurchases.size > DEDUPE_LRU_SIZE) {
      this.pendingPurchases.delete(this.pendingPurchases.values().next().value);
    }
    this.log(`future_encounter_purchase user=${userId} price=${STEAL_COINS} coins_unbanked=${STEAL_COINS} id=${key}`);
    return {
      status: 'credited', team: before.team ?? null, seated: false,
      added: 0, coins: before.coins, turnsLost: 0, dedupe: 'ok',
      purchase: 'steal', purchaseId: key,
    };
  }

  /** The steal landed (or was refunded): the paid id is now spent. */
  confirmPurchase(id) {
    if (id === undefined || id === null || id === '') return false;
    const key = String(id);
    this.pendingPurchases.delete(key);
    if (!this.seen.has(key)) this._markSeen(key);
    return true;
  }

  /**
   * A paid steal that expired (or can never be used) is refunded as turn
   * credits, never silently dropped. `cap` is the most any gift can bank, so
   * this is exactly what the same 1000 coins would have granted.
   */
  refundSteal(userId, coins = this.cap) {
    const id = String(userId);
    const before = this.get(id);
    const wanted = Number(before.coins ?? 0) + Math.max(0, Math.trunc(Number(coins) || 0));
    const banked = clampCap(wanted, this.cap);
    let seated = false;
    if (!before.team && banked >= 1) {
      this.seats.join(id);
      seated = true;
    }
    const row = this.get(id);
    const added = Math.max(0, banked - Number(before.coins ?? 0));
    this.store.putBalance(id, { ...row, coins: banked });
    this.log(`steal_refunded user=${id} turns=${added} banked=${banked}`);
    return { user_id: id, added, coins: banked, seated };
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
    let seated = false;
    if (before.seated_at == null || !before.team) {
      // One like is one turn in FFA, so a viewer whose likes still cannot buy a
      // turn gets no seat: a broke seat can hold a turn nobody can shoot.
      const pending = clampCap(Number(before.likes ?? 0) + Math.max(0, Math.trunc(Number(likeCount) || 0)), this.cap);
      if (pending < 1) {
        return { status: 'credited', user_id: id, team: before.team, seated: false, added: 0, likes: Number(before.likes ?? 0) };
      }
      this.seats.join(id);
      seated = true;
    }

    const row = this.get(id);
    const likes = clampCap(row.likes + Math.max(0, Math.trunc(Number(likeCount) || 0)), this.cap);
    this.store.putBalance(id, { ...row, likes });

    return {
      status: 'credited',
      user_id: id,
      team: row.team,
      seated,
      added: likes - row.likes,
      likes,
    };
  }

  /**
   * Seat a viewer who follows (or Heart Mes) — the non-gift seat triggers.
   *
   * The owner's rule: a follow is a seat, exactly like the first 1-coin gift,
   * and seating always grants one turn (``SEAT_TURNS``). A viewer who is
   * already seated keeps their team and gains no extra turn, exactly as a
   * 1-coin gift to a seated viewer pays nothing. Once per viewer for the life
   * of the ledger: the ``seat:follow:<id>`` meta flag survives a bridge restart,
   * so a replayed follow frame (TikBox re-sends on reconnect) never pays twice.
   */
  applyFollow(userId, now = Date.now()) {
    const id = String(userId);
    const flag = `seat:follow:${id}`;
    if (this.store.getMeta(flag)) {
      const row = this.get(id);
      return {
        status: 'duplicate', user_id: id, team: row.team ?? null,
        seated: false, added: 0, coins: Number(row.coins ?? 0), turnsLost: 0,
      };
    }
    this.store.setMeta(flag, String(now));

    const before = this.get(id);
    let seated = false;
    if (before.seated_at == null || !before.team) {
      this.seats.join(id, now);
      seated = true;
    }

    // Seating is what pays the seat turn, exactly as the first 1-coin gift does:
    // an already-seated viewer follows, the badge is recorded, no turn is paid.
    const row = this.get(id);
    if (!seated) {
      return {
        status: 'credited', user_id: id, team: row.team ?? null,
        seated: false, added: 0, coins: Number(row.coins ?? 0), turnsLost: 0,
      };
    }
    const wanted = Number(row.coins ?? 0) + SEAT_TURNS;
    const coins = clampCap(wanted, this.cap);
    const turnsLost = Math.max(0, wanted - coins);
    if (turnsLost > 0) {
      this.log(`follow_capped user=${id} turns_lost=${turnsLost}`);
    }
    this.store.putBalance(id, { ...row, coins });

    return {
      status: 'credited', user_id: id, team: this.get(id).team ?? null,
      seated, added: coins - Number(row.coins ?? 0), coins, turnsLost,
    };
  }

  /**
   * Spend one credit. Returns false at zero and never goes negative.
   * Fire and timeout both call this; there is no free turn.
   */
  spend(userId, currency = 'coins') {
    if (!(currency in CURRENCIES)) throw new Error(`unknown currency: ${currency}`);
    const row = this.store.getBalance(userId);
    if (!row) {
      this.log(`spend_failed user=${userId} currency=${currency} reason=unknown_user`);
      return false;
    }
    const current = Number(row[currency] ?? 0);
    if (current <= 0) {
      this.log(`spend_failed user=${userId} currency=${currency} reason=no_balance`);
      return false;
    }
    this.store.putBalance(userId, { ...row, [currency]: current - 1 });
    return true;
  }

  /**
   * True while the id is new; false for a duplicate. Dedupe survives a bridge
   * restart through a short-TTL key in `meta`, so a re-delivered gift after the
   * automatic restart is not credited twice. A missing id cannot be deduped,
   * so it is refused rather than credited twice on a re-delivered frame.
   */
  _markSeen(id) {
    if (id === undefined || id === null || id === '') {
      this.noId += 1;
      return { fresh: false, noId: true };
    }
    const key = String(id);
    if (this.seen.has(key)) return { fresh: false, noId: false };

    const now = Date.now();
    const recent = this._recentGifts();
    const at = recent.get(key);
    if (at != null && now - Number(at) < DEDUPE_TTL_MS) {
      this.seen.set(key, true);
      return { fresh: false, noId: false };
    }

    this.seen.set(key, true);
    while (this.seen.size > DEDUPE_LRU_SIZE) {
      this.seen.delete(this.seen.keys().next().value);
    }
    recent.set(key, now);
    this._saveRecentGifts(recent, now);
    return { fresh: true, noId: false };
  }

  _recentGifts() {
    try {
      const raw = this.store.getMeta?.('gift:recent');
      return new Map(Object.entries(JSON.parse(raw ?? '{}')));
    } catch {
      return new Map();
    }
  }

  _saveRecentGifts(map, now) {
    const out = {};
    for (const [key, at] of map) {
      if (now - Number(at) < DEDUPE_TTL_MS) out[key] = Number(at);
    }
    const keys = Object.keys(out);
    if (keys.length > DEDUPE_LRU_SIZE) {
      keys
        .sort((a, b) => out[a] - out[b])
        .slice(0, keys.length - DEDUPE_LRU_SIZE)
        .forEach((key) => delete out[key]);
    }
    this.store.setMeta?.('gift:recent', JSON.stringify(out));
  }
}

function clampCap(value, cap) {
  return Math.max(0, Math.min(cap, Math.trunc(value)));
}
