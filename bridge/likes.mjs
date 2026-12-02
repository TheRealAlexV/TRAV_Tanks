// Likes arrive in storms (500+/s). Do not write per event: the store runs with
// synchronous=FULL, so every stray write is an fsync, and the old path did a
// SELECT+UPDATE, a setMeta and a publishOverlay for every single like. Bank
// them in memory and let the 250ms ticker flush one batched update instead.

export class LikeBank {
  /**
   * @param {{ledger: any, store: any, limit?: number,
   *          onSpecial?: (at: number, total: number) => void}} deps
   */
  constructor({ ledger, store, limit = 1000, onSpecial = () => {}, credits = () => true, onCredit = () => {} } = {}) {
    this.ledger = ledger;
    this.store = store;
    this.limit = Math.max(1, Number(limit) || 1000);
    this.onSpecial = onSpecial;
    // Free For All: likes are money. When off, likes only feed the Special
    // Round counter and must not seat or bank a credit.
    this.credits = typeof credits === 'function' ? credits : () => Boolean(credits);
    this.onCredit = onCredit;
    this.perUser = new Map(); // user_id -> likes since the last flush
    this.total = 0; // likes since the last flush
    this.flushes = 0; // ticks that wrote something
    this.applies = 0; // batched balance writes (one per viewer per tick)
  }

  /** Bank one like event. No I/O. */
  add(userId, count) {
    const n = Math.max(0, Math.trunc(Number(count) || 0));
    if (!userId || n === 0) return;
    const id = String(userId);
    this.perUser.set(id, (this.perUser.get(id) ?? 0) + n);
    this.total += n;
  }

  /**
   * One tick: one balance write per distinct viewer, one meta write, one
   * Special Round check. Returns how many Special Rounds crossed.
   */
  flush() {
    if (this.total === 0) return 0;
    const batch = this.total;
    const users = this.perUser;
    this.total = 0;
    this.perUser = new Map();

    const credited = [];
    if (this.credits()) {
      for (const [id, n] of users) {
        this.ledger.applyLikes(id, n);
        this.applies += 1;
        credited.push(id);
      }
    }
    if (credited.length) this.onCredit(credited);

    const before = Number(this.store.getMeta('likes:total') ?? 0);
    const after = before + batch;
    this.store.setMeta('likes:total', String(after));

    const crossed = Math.floor(after / this.limit) - Math.floor(before / this.limit);
    for (let k = 1; k <= crossed; k += 1) {
      const at = (Math.floor(after / this.limit) - k) * this.limit + this.limit;
      this.onSpecial(at, after);
    }
    this.flushes += 1;
    return crossed;
  }
}
