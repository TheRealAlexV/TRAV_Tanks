// Shell Menu (PLAN.md 5.7, reward map 5.6, load mechanism 1.2): a ~100-coin
// gift pins nine premium shells to the gifter's chat numbers for 20 seconds.
// Pure logic: injectable clock and RNG, no sockets, no game state. The overlay
// reads shell_menu / shell_selected / menu_queued through onEvent; the caller
// loads the chosen key with `tank.ammo = AMMO_BY_KEY[key]` (1.2).

/** Window a menu stays open, in milliseconds. */
export const MENU_MS = 20_000;
/** Shells per page, numbered 1..9. `0` pages forward. */
export const PAGE_SIZE = 9;

// The game's premium set, in game order: tanks/content/ammo.py
// `_PREMIUM_AMMOS` (15 shells) followed by `SECRET_AMMOS` (2 shells), minus
// `blessing`: upstream it is a one-shot kill, so selling it for 90 coins would
// end the round half the time. 16 keys. Do not rename by hand: this list is the
// menu contract with the game's AMMO_BY_KEY lookup.
export const PREMIUM_KEYS = Object.freeze([
  'eventhorizon',
  'phaseshift',
  'armageddon',
  'tectonic',
  'quantumecho',
  'anglerlure',
  'foxfire',
  'hardlight',
  'paradox',
  'atomicbreath',
  'sporebloom',
  'burrower',
  'serpent',
  'constellation',
  'broadside',
  'glyph',
]);

const noop = () => {};

export class ShellMenu {
  /**
   * @param {{now?: () => number, random?: () => number,
   *          onEvent?: (name: string, payload: object) => void}} deps
   */
  constructor({ now = Date.now, random = Math.random, onEvent = noop } = {}) {
    this.now = now;
    this.random = random;
    this.onEvent = onEvent;
    this.menu = null; // {viewer, page, windowMs, expiresAt}
    this.queue = []; // gifts waiting for the open menu, arrival order
    this.ignored = 0; // chat that could not reach the open menu
  }

  /** A gift arrives. Returns the menu view, or null when it was queued. */
  open(viewerId, { page = 0, windowMs = MENU_MS } = {}) {
    const gift = { viewer: String(viewerId), page, windowMs };
    if (this.menu) {
      this.queue.push(gift);
      this.onEvent('menu_queued', { viewer: gift.viewer });
      return null;
    }
    return this.#start(gift);
  }

  /**
   * Chat from `viewerId`: `0` pages forward, `1..9` picks that shell.
   * Returns the shell key when the menu resolved, otherwise null.
   */
  choose(viewerId, n) {
    this.tick(); // settle an expired window before reading it
    const m = this.menu;
    if (!m || m.viewer !== String(viewerId)) {
      this.ignored += 1;
      return null;
    }
    if (n === 0) {
      m.page = this.#wrap(m.page + 1);
      this.onEvent('shell_menu', this.#view());
      return null;
    }
    if (!Number.isInteger(n) || n < 1 || n > PAGE_SIZE) {
      this.ignored += 1;
      return null;
    }
    const key = this.#pageKeys(m.page)[n - 1];
    if (!key) {
      this.ignored += 1; // last page is short
      return null;
    }
    this.#resolve(key, 'choice');
    return key;
  }

  /** Advance the clock. Expiry picks at random so the gift is never wasted. */
  tick() {
    const m = this.menu;
    if (m && this.now() >= m.expiresAt) {
      const keys = PREMIUM_KEYS;
      this.#resolve(keys[Math.floor(this.random() * keys.length) % keys.length], 'expired');
    }
    return this.pending();
  }

  /** What the overlay should draw for `viewerId`, or null. */
  pendingFor(viewerId) {
    const p = this.pending();
    return p && p.viewer === String(viewerId) ? p : null;
  }

  /** View of the open menu; numbers are `{n, key}` in page order. */
  pending() {
    return this.menu ? this.#view() : null;
  }

  #view() {
    const m = this.menu;
    const numbers = this.#pageKeys(m.page).map((key, i) => ({ n: i + 1, key }));
    return { viewer: m.viewer, page: m.page, numbers, expiresAt: m.expiresAt };
  }

  #pageKeys(page) {
    const start = page * PAGE_SIZE;
    return PREMIUM_KEYS.slice(start, start + PAGE_SIZE);
  }

  #pages() {
    return Math.ceil(PREMIUM_KEYS.length / PAGE_SIZE);
  }

  #wrap(page) {
    const pages = this.#pages();
    return ((page % pages) + pages) % pages;
  }

  #start(gift) {
    this.menu = {
      viewer: gift.viewer,
      page: this.#wrap(gift.page),
      expiresAt: this.now() + gift.windowMs,
    };
    this.onEvent('shell_menu', this.#view());
    return this.#view();
  }

  #resolve(key, how) {
    const m = this.menu;
    this.menu = null;
    this.onEvent('shell_selected', { viewer: m.viewer, key, page: m.page, how });
    const next = this.queue.shift();
    if (next) this.#start(next);
  }
}
