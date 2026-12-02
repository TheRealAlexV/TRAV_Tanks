// Turn engine (PLAN.md 5.3, 5.4): owns the clock, the acting player, the pass
// counter and the steal. Pure logic: no sockets, no real clock, no game state.
// Commands leave through onCommand(tankIndex, msg); overlay state leaves
// through onEvent(name, payload).

import { parse } from './grammar.mjs';
import { STATE_STALE_MS, FIRE_CONFIRM_MS } from './config.mjs';

/** A normal turn, in milliseconds. */
export const TURN_MS = 30_000;
/** Longest a turn may grow through Roses. */
export const MAX_TURN_MS = 60_000;
/** Milliseconds per Rose (five Roses = 10s). */
export const ROSE_MS = 2_000;
/** Consecutive timeouts before the engine fires for the player. */
export const PASS_LIMIT = 3;
/** Steals a player may spend per match. */
export const MAX_STEALS = 3;
/** How long a paid Future Encounter may wait for the buyer's next usable turn. */
export const PENDING_STEAL_MS = 180_000;
/** Power forced on an enemy tank during a steal. */
export const FORCED_POWER = 100;
/** The forfeit shot: straight down, minimum power. */
export const FORFEIT_AIM = 2;
export const FORFEIT_POWER = 10;
/** Grace past the turn's own deadline before the watchdog acts on a stuck tank. */
export const STALL_MARGIN_MS = 5_000;
/** Forfeit-fire attempts before the watchdog unseats the human and lets the bot play. */
export const STALL_RETRIES = 2;
/** Spacing between watchdog attempts, so a stall never turns into a command flood. */
export const STALL_RETRY_MS = 2_000;

/** Tank index per team. */
const TANK = { A: 0, B: 1 };

const other = (team) => (team === 'A' ? 'B' : 'A');
const noop = () => {};

export class TurnEngine {
  /**
   * @param {{ledger: any, seats: any, now?: () => number,
   *          onCommand?: (tankIndex: number, msg: object) => void,
   *          onGameCommand?: (tankIndex: number, msg: object) => void,
   *          onEvent?: (name: string, payload: object) => void,
   *          config?: object}} deps
   */
  constructor({ ledger, seats, now = Date.now, onCommand = noop, onGameCommand = null, onEvent = noop, config = {} } = {}) {
    this.ledger = ledger;
    this.seats = seats;
    this.now = now;
    this.onCommand = onCommand;
    // Watchdog commands name a game tank index, not an engine one, and must not
    // be re-mapped by the bridge's engine -> game translation.
    this.onGameCommand = onGameCommand ?? onCommand;
    this.onEvent = onEvent;

    this.cfg = {
      turnMs: TURN_MS,
      maxTurnMs: MAX_TURN_MS,
      roseMs: ROSE_MS,
      passLimit: PASS_LIMIT,
      maxSteals: MAX_STEALS,
      pendingStealMs: PENDING_STEAL_MS,
      currency: 'coins',
      firstTeam: 'A',
      stallMarginMs: STALL_MARGIN_MS,
      stallRetries: STALL_RETRIES,
      stallRetryMs: STALL_RETRY_MS,
      staleMs: STATE_STALE_MS,
      fireConfirmMs: FIRE_CONFIRM_MS,
      ...config,
    };

    this.team = null; // whose tank is acting
    this.player = null; // owner of the turn
    this.stealing = null; // {stealer, lockedPower|null}
    this.turnStartedAt = null;
    this.turnMs = 0;
    this.deadline = null;
    this.running = false;
    this.firing = false; // a fire is waiting on the game's ack
    this._stalled = false; // guards the broke-team forfeit bounce

    this.state = null; // last game state frame the ticker saw
    this.stateAt = null; // Date.now() when that frame arrived (from the client)
    this.gate = { connected: true, stateAt: null }; // last tick's playability inputs
    this.gameKey = null; // `${round}:${turn}` of the last AIMING frame
    this.stallSince = null; // when the current AIMING turn was first seen
    this.stalled = null; // {key, since, tank, attempts, nextAt, escalated}
    this.recoveries = 0; // watchdog recoveries this match (soak report)
    this.frozenSince = null; // start of a paused/offline window (clock frozen)
    this._lastFrozen = null; // dedupe clock_frozen events
    this.desyncKey = null; // last turn key reported as team-disagreeing
    this.turnCurrency = this.cfg.currency; // currency this turn was bought in
    this.pendingFire = null; // a sent shot awaiting ack or an AIMING edge
    this.fireWaitSince = null; // when the ack timed out; bounds the hold
    this.awaitingEdge = false; // fire acked, next turn waits for the game edge

    this.passes = 0; // consecutive timeouts
    this.steals = new Map(); // player id -> steals spent this match
    // Paid Future Encounters waiting for a usable turn. Map id -> {purchaseId,
    // at, expiresAt, reason}. Never cleared on a refusal: the bridge refunds it
    // when `steal_expired` fires.
    this.pendingSteals = new Map();
    this.lastStealRefusal = null;
    this.ignored = 0; // chat from non-controlling viewers
    this.nonce = 0;
  }

  /** Who the chat belongs to right now. */
  controller() {
    return this.stealing ? this.stealing.stealer : this.player;
  }

  /** Milliseconds left on the turn, 0 when idle. */
  remaining() {
    if (!this.running) return 0;
    return Math.max(0, this.deadline - this.now());
  }

  /** Begin the match on `team`. */
  start(team = this.cfg.firstTeam) {
    this.passes = 0;
    this.stealing = null;
    this.pendingFire = null;
    this.fireWaitSince = null;
    this.frozenSince = null;
    // Three steals is a per-MATCH allowance: a new match hands them back, a
    // new round in the same match does not (see startRound).
    this.steals.clear();
    return this._beginTurn(team);
  }

  /** New round after an elimination. Credits and steals are untouched. */
  startRound() {
    this.passes = 0;
    this.stealing = null;
    this.pendingFire = null;
    this.fireWaitSince = null;
    this.frozenSince = null;
    return this._beginTurn(this.team ?? this.cfg.firstTeam);
  }

  /** Operator reset: stop the clock and drop the live turn and the steals. */
  reset() {
    for (const id of [...this.pendingSteals.keys()]) this._expirePendingSteal(id, 'reset');
    this.running = false;
    this.deadline = null;
    this.turnStartedAt = null;
    this.turnMs = 0;
    this.player = null;
    this.team = null;
    this.stealing = null;
    this.pendingFire = null;
    this.fireWaitSince = null;
    this.awaitingEdge = false;
    this.passes = 0;
    this.steals.clear();
    this.stalled = null;
    this.frozenSince = null;
    this._lastFrozen = null;
    this.onEvent('match_reset', {});
  }

  /** Elimination or round end: stop the clock and wait. */
  roundEnded() {
    this.running = false;
    this.deadline = null;
    this.turnStartedAt = null;
    this.turnMs = 0;
    this.stealing = null;
    this.pendingFire = null;
    this.fireWaitSince = null;
    this.awaitingEdge = false;
    this.frozenSince = null;
    this.stalled = null;
    this.onEvent('round_ended', { team: this.team, player: this.player });
  }

  /**
   * Drive the clock. Call from a timer; tests call it by hand.
   * `state` is the game's last state frame: the watchdog needs it to know which
   * tank the game is waiting on, and refuses to act while the game is paused.
   * `opts.connected` / `opts.stateAt` come from the game client: a disconnected
   * socket or a stale frame freezes billing and the watchdog instead of
   * charging a player for a turn that could not be played.
   */
  tick(state = null, opts = {}) {
    const now = this.now();
    const connected = opts.connected !== false;
    const stateAt = opts.stateAt ?? null;
    this.gate = { connected, stateAt };
    // Expiry is wall-clock, not playable-time: a paused or dead bridge must not
    // keep a paid steal alive forever.
    this._expirePendingSteals(now);

    const frozen = this._frozenReason(state, now, connected, stateAt);
    if (frozen) {
      if (this.running) this._freeze(now);
      if (frozen !== this._lastFrozen) {
        this.onEvent('clock_frozen', { reason: frozen, team: this.team });
        this._lastFrozen = frozen;
      }
      return false;
    }
    if (this._lastFrozen) {
      this._thaw(now);
      this._lastFrozen = null;
    }

    this._observe(state);
    if (!this.running) return this._watchdog();

    // A turn whose team the game is not aiming at cannot be played. Reset it
    // instead of billing it or bouncing to the other team.
    const aimTeam = this._aimingTeam();
    if (this.state && this.state.phase !== 'AIMING') {
      this.onEvent('turn_deferred', { team: this.team, reason: 'not_aiming', phase: this.state.phase });
      this.roundEnded();
      return false;
    }
    if (aimTeam != null && aimTeam !== this.team) {
      this._noteDesync(aimTeam, now);
      this.roundEnded();
      return false;
    }

    if (this.pendingFire) {
      const since = this.fireWaitSince ?? this.pendingFire.at ?? now;
      if (now - since > this.cfg.fireConfirmMs) {
        this._releaseUnconfirmedFire(now);
        return true;
      }
    }

    const remaining = this.deadline - now;
    if (remaining > 0 || this.pendingFire) {
      this.onEvent('turn_tick', { remaining: Math.max(0, remaining) });
      return false;
    }
    this.onEvent('turn_tick', { remaining: 0 });
    this._timeout();
    return true;
  }

  /** Why a tick must not move the clock, or null when it is playable. */
  _frozenReason(state, now, connected, stateAt) {
    if (!connected) return 'disconnected';
    if (state && state.paused === true) return 'paused';
    const takeover = state?.takeover;
    if (takeover != null && this.team != null && Number(takeover) === TANK[this.team]) return 'takeover';
    if (stateAt != null && now - stateAt > this.cfg.staleMs) return 'stale';
    return null;
  }

  /** Remember when a paused/offline window began. The deadline is corrected on thaw. */
  _freeze(now) {
    if (this.frozenSince == null) this.frozenSince = now;
  }

  /** Give the frozen time back: a 30 s turn is 30 s of playable time. */
  _thaw(now) {
    if (this.frozenSince == null) return;
    const delta = now - this.frozenSince;
    this.frozenSince = null;
    if (this.running && this.deadline != null) this.deadline += delta;
    if (this.turnStartedAt != null) this.turnStartedAt += delta;
    if (this.stallSince != null) this.stallSince += delta;
    this.stalled = null;
  }

  /** The team the game says it is aiming at, or null. */
  _aimingTeam() {
    const s = this.state;
    if (!s || s.phase !== 'AIMING' || s.turn == null) return null;
    return Number(s.turn) === 0 ? 'A' : 'B';
  }

  /** Report a team/state disagreement once per turn key. */
  _noteDesync(aimTeam, now) {
    const key = `${this.state?.round}:${this.state?.turn}`;
    if (key === this.desyncKey) return;
    this.desyncKey = key;
    this.onEvent('turn_desync', { key, team: this.team, aiming: aimTeam, at: now });
  }

  /** Roses from the acting player: +2s each, +10s for five. */
  roses(playerId, count = 5) {
    if (!this.running) return 0;
    if (!playerId || String(playerId) !== this.controller()) return 0;
    const before = this.turnMs;
    const want = this.cfg.roseMs * Math.max(0, Number(count) || 0);
    this.turnMs = Math.min(this.cfg.maxTurnMs, before + want);
    this.deadline = this.turnStartedAt + this.turnMs;
    const added = this.turnMs - before;
    if (added > 0) {
      this.onEvent('turn_extended', { player: this.player, added, deadline: this.deadline });
    }
    return added;
  }

  /** Route one chat message from a viewer into the turn. */
  feed(playerId, text) {
    const controller = this.controller();
    if (!this.running || !playerId || String(playerId) !== String(controller)) {
      this.ignored += 1;
      return false;
    }

    const cmd = parse(text);
    if (Object.keys(cmd).length === 0) {
      this.ignored += 1;
      return false;
    }

    const tank = TANK[this.team];
    let applied = false;

    if (cmd.aim != null) {
      this.onCommand(tank, { t: 'aim', i: tank, a: cmd.aim });
      applied = true;
    }
    // A steal on an enemy tank pins the power; chat cannot move it.
    if (cmd.power != null && this.stealing?.lockedPower == null) {
      this.onCommand(tank, { t: 'power', i: tank, p: cmd.power });
      applied = true;
    }
    if (cmd.shell != null) {
      // The Shell Menu lives outside the turn engine; announce the pick.
      this.onEvent('shell_selected', { player: this.player, shell: cmd.shell });
      applied = true;
    }
    if (cmd.fire) {
      // _fire returns the game's verdict (a promise when the ack is async).
      return this._fire();
    }
    return applied;
  }

  /**
   * Spend one steal on the acting tank for the rest of this turn.
   * @param {string} stealerId
   * @param {{forcePower?: number, purchase?: boolean}} [opts] `purchase` means a
   *   Future Encounter gift already paid the price, so no balance is required.
   * @returns {boolean} false when refused
   */
  steal(stealerId, { forcePower, purchase = false } = {}) {
    const id = String(stealerId);
    if (!this.running || !this.player) return this._refuseSteal(id, 'no_turn');
    if ((this.steals.get(id) ?? 0) >= this.cfg.maxSteals) return this._refuseSteal(id, 'limit');

    const team = this.ledger.get?.(id)?.team ?? null;
    if (!team) return this._refuseSteal(id, 'unseated');
    // A steal hijacks the ACTING tank, so only the opposing team may take it.
    // The old `team !== this.team` test allowed a teammate to steal their own
    // side's turn, which robbed a paying player and handed out a free shot.
    if (team === this.team) return this._refuseSteal(id, 'same_team');
    // A controller who cannot pay for a turn must never take one: that is the
    // dead state (an actor who cannot shoot) the watchdog exists to undo.
    if (!purchase && this.ledger.balance?.(id, this.turnCurrency) < 1) {
      return this._refuseSteal(id, 'broke');
    }

    const lockedPower = forcePower ?? FORCED_POWER;

    this.steals.set(id, (this.steals.get(id) ?? 0) + 1);
    this.stealing = { stealer: id, lockedPower };
    this.lastStealRefusal = null;

    const tank = TANK[this.team];
    this.onCommand(tank, { t: 'power', i: tank, p: lockedPower });
    this.onEvent('steal_started', {
      stealer: id,
      player: this.player,
      team: this.team,
      forcePower: lockedPower,
    });
    return true;
  }

  // --- internals -----------------------------------------------------------

  _refuseSteal(id, reason) {
    this.lastStealRefusal = reason;
    this.onEvent('steal_refused', { player: id, reason });
    return false;
  }

  /**
   * Spend a Future Encounter that was already paid for.
   *
   * A gift can land between turns, from an unseated viewer, on the acting
   * team's own turn, or at the per-match cap. The first three are temporary:
   * the purchase is queued and fires on the buyer's next usable turn. The cap
   * is permanent for the match, so the bridge refunds it at once.
   * @param {string} stealerId
   * @param {{purchaseId?: string|null}} [opts]
   * @returns {{delivered?: true, queued?: true, refused?: string, purchaseId?: string|null}}
   */
  purchaseSteal(stealerId, { purchaseId = null } = {}) {
    const id = String(stealerId);
    if (this.pendingSteals.has(id)) return { queued: true, purchaseId };
    if (this.steal(id, { purchase: true })) return { delivered: true, purchaseId };
    const reason = this.lastStealRefusal;
    if (reason === 'limit') return { refused: reason, purchaseId };

    const expiresAt = this.now() + this.cfg.pendingStealMs;
    this.pendingSteals.set(id, { purchaseId, at: this.now(), expiresAt, reason });
    this.onEvent('steal_queued', { player: id, purchaseId, reason, expiresAt });
    return { queued: true, purchaseId, expiresAt };
  }

  /** Fire queued steals whose buyer can act on the turn that just began. */
  _applyPendingSteals(team) {
    if (!this.pendingSteals.size) return;
    const now = this.now();
    for (const [id, pending] of [...this.pendingSteals]) {
      if (now >= pending.expiresAt) {
        this._expirePendingSteal(id, 'expired');
        continue;
      }
      const buyerTeam = this.ledger.get?.(id)?.team ?? null;
      // Unseated: wait (the refund seats them if it expires). Their own team's
      // turn cannot be hijacked; the next opposing turn is their window.
      if (!buyerTeam || buyerTeam === team) continue;
      if ((this.steals.get(id) ?? 0) >= this.cfg.maxSteals) {
        this._expirePendingSteal(id, 'limit');
        continue;
      }
      if (this.steal(id, { purchase: true })) {
        this.pendingSteals.delete(id);
        this.onEvent('steal_delivered', { player: id, purchaseId: pending.purchaseId, team });
      }
    }
  }

  _expirePendingSteals(now) {
    if (!this.pendingSteals.size) return;
    for (const [id, pending] of [...this.pendingSteals]) {
      if (now >= pending.expiresAt) this._expirePendingSteal(id, 'expired');
    }
  }

  _expirePendingSteal(id, reason) {
    const pending = this.pendingSteals.get(id);
    if (!pending) return;
    this.pendingSteals.delete(id);
    this.onEvent('steal_expired', { player: id, purchaseId: pending.purchaseId, reason });
  }

  _nonce() {
    this.nonce += 1;
    return this.nonce;
  }

  _beginTurn(team) {
    this.team = team;
    this.stealing = null;

    const next = this.seats.nextPlayer(team, this.seats.roster(), this.cfg.currency);
    if (!next) {
      // Nobody on this team can pay. Send the forfeit shot (straight down,
      // minimum power) for this tank so the game advances, then wait: the
      // game's own AIMING edge starts the other team's turn. Never bounce here
      // — a bounce begins a turn nobody can act on and burns a credit per pass,
      // which is exactly how the arena drained five seats to zero and froze.
      this.player = null;
      this.running = false;
      this.deadline = null;
      this.turnStartedAt = null;
      this.turnMs = 0;
      this.onEvent('no_credits', { team });
      const tank = TANK[team];
      // A tank the game's own bot is driving needs no help: it shoots on its
      // own and the round advances. A forfeit here would bench that bot and
      // fire a min-power dud, which is how two broke teams froze a whole match.
      if (this._botDrives(tank)) {
        this.onEvent('bot_turn', { team, tank });
        return null;
      }
      this._afterForfeit(team, this._forfeit(tank));
      return null;
    }

    this.player = String(next);
    this.running = true;
    // A turn is bought in the currency it starts with: an `ffa` toggle mid-turn
    // must not switch what the fire/timeout settles against.
    this.turnCurrency = this.cfg.currency;
    this.pendingFire = null;
    this.fireWaitSince = null;
    this.awaitingEdge = false;
    this.turnMs = this.cfg.turnMs;
    this.turnStartedAt = this.now();
    this.deadline = this.turnStartedAt + this.turnMs;
    this.onEvent('turn_started', { player: this.player, team, deadline: this.deadline });
    // A paid steal queued from a previous turn fires the moment this turn can
    // use it (the buyer's next opposing turn), never silently later.
    this._applyPendingSteals(team);
    return this.player;
  }

  /** Swallow a watchdog command's ack: nothing waits on it, and a rejected
   * promise from a game that is already refusing everything is not an error. */
  _settle(res) {
    if (res && typeof res.then === 'function') res.then(noop, noop);
    return res;
  }

  /** True when the game reports its own bot driving that tank right now. */
  _botDrives(tank) {
    const bots = this.state?.bots;
    return Array.isArray(bots) && bots[Number(tank)] === true;
  }

  /** One forfeit shot at a game tank index. Returns the fire's ack (or its promise). */
  _forfeit(tank) {
    const state = this.state;
    if (state && state.phase === 'AIMING' && state.turn != null
        && Number(state.turn) !== Number(tank)) {
      // The game is waiting on a different tank: this shot would be refused and
      // the aim would still bench that tank's bot. Say so, do not send it.
      this.onEvent('forfeit_skipped', { tank, waiting: Number(state.turn) });
      return false;
    }
    this.onGameCommand(tank, { t: 'aim', i: tank, a: FORFEIT_AIM });
    this.onGameCommand(tank, { t: 'power', i: tank, p: FORFEIT_POWER });
    return this.onGameCommand(tank, { t: 'fire', i: tank, nonce: this._nonce() });
  }

  /**
   * Read the game's phase. A new AIMING turn (or leaving AIMING) re-arms the
   * stall clock; paused time is not a stall and never counts down.
   */
  _observe(state) {
    if (!state || typeof state !== 'object') return;
    this.state = state;
    if (state.paused === true) {
      // tick() already refuses to call this while paused; keep the guard for
      // direct callers and never re-arm the stall clock from a paused frame.
      this.stalled = null;
      return;
    }
    const key =
      state.phase === 'AIMING' && state.turn != null ? `${state.round}:${state.turn}` : null;

    // A fired shot is settled by the game's own edge: either the phase leaves
    // AIMING or the AIMING key moves on. That is a real acknowledgement even
    // when the 500 ms ack was lost, so a slow game is never charged as a miss.
    if (this.pendingFire) {
      const firedAt = this.pendingFire.key;
      if (state.phase !== 'AIMING' || (key != null && key !== firedAt)) {
        const shot = this.pendingFire;
        this.pendingFire = null;
        this.fireWaitSince = null;
        this.gameKey = key;
        this.stalled = null;
        this.stallSince = key === null ? null : this.now();
        this.onEvent('fire_confirmed_by_state', { player: shot.player, key });
        this._settleFire(true, shot, { advance: false, edge: true });
        return;
      }
    }

    if (key === this.gameKey) return;
    this.gameKey = key;
    this.awaitingEdge = false;
    this.stalled = null;
    this.stallSince = key === null ? null : this.now();
  }

  /**
   * The invariant this engine exists to keep: the arena is never left in
   * AIMING with no actor able to advance it. If the game stays on one tank for
   * a full turn window past its deadline, retry the forfeit shot; if the game
   * still refuses it, unseat the human for that tank so the bot re-attaches and
   * plays. Bounded: `stallRetries` attempts, then the unseat, and then this
   * stall is left to the game's own watchdog.
   */
  _watchdog() {
    // Never act on a stale or missing socket: the last frame would keep saying
    // AIMING forever and the watchdog would forfeit and unseat on old data.
    if (this.gate.connected === false) {
      this.stalled = null;
      return false;
    }
    const stateAt = this.gate.stateAt;
    if (stateAt != null && this.now() - stateAt > this.cfg.staleMs) {
      this.stalled = null;
      return false;
    }
    const state = this.state;
    if (!state || state.paused === true) return false;
    if (state.phase !== 'AIMING' || state.turn == null) {
      this.stalled = null;
      return false;
    }
    // Never unseat a tank for a turn the engine should not be holding: if the
    // game is aiming at the other team, the round transition was missed.
    if (this.team != null && this._aimingTeam() !== this.team) {
      this.stalled = null;
      return false;
    }
    const key = `${state.round}:${state.turn}`;
    if (key !== this.gameKey) return false;
    const now = this.now();

    let stall = this.stalled;
    if (!stall || stall.key !== key) {
      const since = this.stallSince ?? now;
      // A live turn gets its whole (Rose-extended) clock plus the margin; an
      // idle one gets a full turn window from the moment its frame appeared.
      const limit =
        (this.running && this.deadline ? this.deadline : since + this.cfg.turnMs) +
        this.cfg.stallMarginMs;
      if (now < limit) return false;
      stall = this.stalled = {
        key,
        since,
        tank: Number(state.turn),
        attempts: 0,
        nextAt: 0,
        escalated: false,
      };
    }
    if (now < stall.nextAt) return false;
    stall.attempts += 1;
    stall.nextAt = now + this.cfg.stallRetryMs;

    if (!this._botDrives(stall.tank) && stall.attempts <= this.cfg.stallRetries) {
      this._settle(this._forfeit(stall.tank));
      this.onEvent('stall_recovered', {
        tank: stall.tank,
        key,
        reason: 'forfeit-retry',
        attempt: stall.attempts,
      });
      return true;
    }
    if (!stall.escalated) {
      stall.escalated = true;
      this.recoveries += 1;
      this.onGameCommand(stall.tank, { t: 'unseat', i: stall.tank });
      this.onEvent('stall_recovered', {
        tank: stall.tank,
        key,
        reason: 'unseated',
        attempt: stall.attempts,
      });
      return true;
    }
    return false;
  }

  /**
   * Hand the turn to the other team once a forfeit shot has actually landed.
   * When the game refuses the shot nothing advances here: bouncing anyway
   * starts a turn whose every command is refused, which is how five seats were
   * drained to zero and the arena froze. The game's AIMING edge starts the next
   * turn instead, and the watchdog unseats a human it will not let shoot.
   */
  _afterForfeit(team, res) {
    const bounce = (ok) => {
      if (ok === false || this._stalled || this.team !== team) return false;
      const nextTeam = other(team);
      if (!this.seats.nextPlayer(nextTeam, this.seats.roster(), this.cfg.currency)) return false;
      this._stalled = true;
      try {
        this._beginTurn(nextTeam);
      } finally {
        this._stalled = false;
      }
      return true;
    };
    if (res && typeof res.then === 'function') return res.then(bounce, () => false);
    return bounce(res);
  }

  _fire() {
    // A shot already sent and not yet confirmed owns the turn: never send a
    // second one while the first may still run.
    if (this.pendingFire) return false;
    const tank = TANK[this.team];
    const shot = {
      tank,
      player: this.player,
      team: this.team,
      wasStealing: !!this.stealing,
      key: this.gameKey,
      at: this.now(),
    };

    const res = this.onCommand(tank, { t: 'fire', i: tank, nonce: this._nonce() });
    if (res && typeof res.then === 'function') {
      this.firing = true;
      this.pendingFire = shot;
      return res
        .then((ok) => this._fireAck(ok, shot))
        .catch(() => this._fireAck(null, shot))
        .finally(() => { this.firing = false; });
    }
    // A synchronous verdict (tests, or a socket that refused before sending):
    // false keeps the turn; true charges and advances on the legacy path.
    return this._settleFire(res !== false, shot, { advance: true });
  }

  /**
   * A real ack ends and charges the turn. An explicit refusal (false) keeps the
   * turn for a retry. An UNKNOWN verdict (null, a lost/slow ack) is held: the
   * state frame's AIMING edge, or the bounded wait in tick, decides, because a
   * timeout is not proof the game refused the shot.
   */
  _fireAck(ok, shot) {
    if (!this.pendingFire) return false;
    if (ok === false) {
      this.pendingFire = null;
      this.fireWaitSince = null;
      this.onEvent('fire_refused', { player: shot.player, team: shot.team });
      return false;
    }
    if (ok !== true) {
      this.fireWaitSince = this.now();
      this.onEvent('fire_unacked', { player: shot.player, team: shot.team, key: shot.key });
      return false;
    }
    this.pendingFire = null;
    this.fireWaitSince = null;
    return this._settleFire(true, shot, { advance: false });
  }

  /** Apply a fire result. A refused shot costs nothing and keeps the turn. */
  _settleFire(ok, shot, { advance = true, edge = false } = {}) {
    const { player, team, wasStealing } = shot;
    if (!ok) {
      this.onEvent('fire_refused', { player, team });
      return false;
    }
    // 5.9: the stolen player does not lose their turn, so a steal spends nobody.
    if (player && !wasStealing) this._charge(player, this.turnCurrency, 'fire', shot.key);

    this.passes = 0;
    this.stealing = null;
    this.pendingFire = null;
    this.fireWaitSince = null;
    this.running = false;
    this.deadline = null;
    this.onEvent('turn_ended', { reason: 'fire', player, team, edge });
    // The game's AIMING edge starts the next turn (index.mjs), not this ack:
    // the ack fires on enqueue, seconds before the next tank is aimable.
    if (advance) this._beginTurn(other(team));
    else this.awaitingEdge = true;
    return true;
  }

  /** One charge, logged with its reason so a disputed charge is provable. */
  _charge(player, currency, reason, key) {
    const ok = this.ledger.spend(player, currency);
    if (!ok) {
      this.onEvent('spend_failed', { user: player, currency, reason, key });
      return false;
    }
    this.onEvent('charge_recorded', { user: player, currency, amount: 1, reason, key });
    return true;
  }

  /** A shot that never acked and never left AIMING: release it unpaid. */
  _releaseUnconfirmedFire(now) {
    const shot = this.pendingFire;
    if (!shot) return;
    this.pendingFire = null;
    this.fireWaitSince = null;
    this.awaitingEdge = false;
    this.running = false;
    this.deadline = null;
    this.turnStartedAt = null;
    this.turnMs = 0;
    this.onEvent('turn_ended', { reason: 'fire_unconfirmed', player: shot.player, team: shot.team });
    this.onEvent('charge_skipped', { user: shot.player, key: shot.key, reason: 'unconfirmed', at: now });
    // Dropping the turn here left the arena in AIMING until the game's own
    // watchdog (or the next round) moved it: up to a full dead turn on stream.
    // Send the forfeit the timeout path uses; if the game already advanced it
    // refuses harmlessly and the AIMING edge starts the next turn.
    if (this.state?.phase === 'AIMING') {
      this._settle(this._afterForfeit(shot.team, this._forfeit(TANK[shot.team])));
    }
  }

  _timeout() {
    const team = this.team;
    const player = this.player;
    const wasStealing = !!this.stealing;
    const now = this.now();

    // HARD RULE: a timeout never spends a credit whose preceding state was
    // paused, stale, disconnected, under operator takeover, unowned, or for a
    // team the game is not aiming at. Those turns were not playable.
    // (The frozen check lives in tick(), which returns before this call; there
    // is deliberately no deadline-extension branch here: moving `deadline`
    // without `turnStartedAt` lets roses() recompute the clock backwards.)
    const aimTeam = this._aimingTeam();
    if (this.state && (aimTeam === null || aimTeam !== this.team)) {
      this.onEvent('timeout_deferred', {
        team,
        reason: aimTeam === null ? 'not_aiming' : 'other_team',
      });
      this.roundEnded();
      return;
    }
    if (!player) {
      this.onEvent('timeout_deferred', { team, reason: 'unowned' });
      this.roundEnded();
      return;
    }

    this.running = false;
    this.stealing = null;
    this.pendingFire = null;
    this.fireWaitSince = null;

    if (wasStealing) {
      // 5.9: the victim was hijacked, so they lose neither credit nor a pass.
      this.onEvent('turn_ended', { reason: 'steal_over', player, team });
      this._beginTurn(team);
      return;
    }

    // A missed turn is not free.
    this._charge(player, this.turnCurrency, 'timeout', this.gameKey);
    this.passes += 1;

    if (this.passes >= this.cfg.passLimit) {
      this.onEvent('turn_ended', { reason: 'forfeit', player, team });
      this.passes = 0;
      this.player = null;
      this.deadline = null;
      this.turnStartedAt = null;
      this.turnMs = 0;
      // Only a shot the game accepted hands the turn on (see _afterForfeit).
      this._afterForfeit(team, this._forfeit(TANK[team]));
      return;
    }

    this.onEvent('turn_ended', { reason: 'timeout', player, team });
    // Same team, next viewer with a credit, fresh turn.
    this._beginTurn(team);
  }
}

export default TurnEngine;
