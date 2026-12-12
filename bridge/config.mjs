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

/**
 * TikTok gift id for "Future Encounter" (1500 diamonds, one turn steal,
 * PLAN 5.9). Verified against the live catalogue; 9978 is absent from it and
 * resolved to nothing, so the steal silently never fired. Keying the steal on
 * the gift id (not on `coins === 1000`) means a lucky 1000-coin gift can never
 * be mistaken for a steal again.
 */
export const FUTURE_ENCOUNTER_GIFT_ID = 10668;

/** TikTok gift id for "Heart Me Flex" (99 diamonds). Not keyed on; the shell
 * menu opens for any gift priced 90-199 coins, whatever its id. */
export const HEART_ME_FLEX_GIFT_ID = 10802;

/** A state frame older than this is stale: never bill or unseat on it. */
export const STATE_STALE_MS = 5_000;

/** How long an unacked fire may hold its turn before it is released unpaid. */
export const FIRE_CONFIRM_MS = 6_000;

/** Persisted dedupe window for gift event ids, surviving a bridge restart. */
export const DEDUPE_TTL_MS = 10 * 60_000;

/** How long a match may sit outside AIMING before the bridge says so. */
export const PHASE_STUCK_MS = 15_000;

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

/** Persisted runtime stream filter (overrides TIKTOK_STREAM_ID when present). */
export const DEFAULT_STREAM_FILE = '/opt/tanktok/data/stream.json';

/** Persisted pricing mode, beside the stream filter; survives a bridge restart. */
export const DEFAULT_PRICING_FILE = '/opt/tanktok/data/pricing.json';

/**
 * Pricing modes. `normal` bills the real gift price; `flat1` is the test
 * economy: every gift banks as a 1-coin gift so an owner can exercise the
 * expensive gifts (Money Gun, Future Encounter) on a real live stream without
 * minting a 500-coin balance. Named effects and the real-price gates (a Future
 * Encounter purchase, the 90-199 shell menu) still read the real price.
 */
export const PRICING_MODES = Object.freeze(['normal', 'flat1']);

/** Start-up pricing mode; the operator flips it at runtime. */
export const PRICING = 'normal';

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
