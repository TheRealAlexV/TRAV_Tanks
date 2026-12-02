// Turn-economy constants. One place; nothing below reads a magic number.

/** Banked turns/credits a viewer may hold. Applies to the banked balance only. */
export const CAP = 10;

/** TikTok gift id for "Heart Me" (1 coin, worth +2 turns instead of the 3-coin rate). */
export const HEART_ME_GIFT_ID = 7934;

/** Turns granted by Heart Me. */
export const HEART_ME_TURNS = 2;

/** TikTok gift id for "Rose" (1 coin, +2s to the controller's clock). */
export const ROSE_GIFT_ID = 5655;

// TikTok gift id for "Money Gun" (500 coins, +1 heart to the gifter's team).
// Taken from TikTok's own gift catalogue (`live-gift-details.json`, scraped
// from the web discovery API): id 7168, diamond_count 500. That catalogue also
// lists Rose 5655 = 1 and Heart Me 7934 = 1, matching the ids above.
export const MONEY_GUN_GIFT_ID = 7168;

/** Hearts a Money Gun restores. ``effects.heal`` caps every heal at max_hp. */
export const MONEY_GUN_HEARTS = 1;

/** Coins a Future Encounter costs; it buys one turn steal (PLAN 5.9). */
export const STEAL_COINS = 1000;

/** Coins per turn for any gift after the seating gift. */
export const COINS_PER_TURN = 3;

/** Turns granted by the first gift that seats a viewer. */
export const SEAT_TURNS = 1;

/** Bounded LRU of seen gift event ids (idempotency). */
export const DEDUPE_LRU_SIZE = 2000;

/** The two currencies kept side by side per viewer. */
export const CURRENCIES = { coins: 'coins', likes: 'likes' };

/** Default store file used by the bridge process. */
export const DEFAULT_DB_PATH = new URL('../data/tanktok.db', import.meta.url).pathname;

/** Teams, in seat-balancing order. */
export const TEAMS = ['A', 'B'];

/** Which side a tie seats first, before the alternation starts. */
export const FIRST_TIE_SIDE = 'A';

/** Free For All: one like seats and one like buys a turn. */
export const FFA_SEAT_COST = 1;
export const FFA_TURN_COST = 1;

/**
 * Free For All's initial state. Runtime truth lives in the bridge (`bridge.state.ffa`,
 * flipped by the `ffa` control command); this constant is only the start-up default.
 * When FFA is on, likes switch from "Special Round counter only" to "seats + credits".
 */
export const FFA = false;
