// Turn engine (PLAN.md 5.3, 5.4): owns the clock, the acting player, the pass
// counter and the steal. Pure logic: no sockets, no real clock, no game state.
// Commands leave through onCommand(tankIndex, msg); overlay state leaves
// through onEvent(name, payload).

import { parse } from './grammar.mjs';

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
      currency: 'coins',
      firstTeam: 'A',
      stallMarginMs: STALL_MARGIN_MS,
      stallRetries: STALL_RETRIES,
      stallRetryMs: STALL_RETRY_MS,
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
    this.gameKey = null; // `${round}:${turn}` of the last AIMING frame
    this.stallSince = null; // when the current AIMING turn was first seen
    this.stalled = null; // {key, since, tank, attempts, nextAt, escalated}
    this.recoveries = 0; // watchdog recoveries this match (soak report)

    this.passes = 0; // consecutive timeouts
    this.steals = new Map(); // player id -> steals spent this match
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
    return this._beginTurn(team);
  }

  /** New round after an elimination. Credits are untouched. */
  startRound() {
    this.passes = 0;
    this.stealing = null;
    return this._beginTurn(this.team ?? this.cfg.firstTeam);
  }

  /** Elimination or round end: stop the clock and wait. */
  roundEnded() {
    this.running = false;
    this.deadline = null;
    this.stealing = null;
    this.stalled = null;
    this.onEvent('round_ended', { team: this.team, player: this.player });
  }

  /**
   * Drive the clock. Call from a timer; tests call it by hand.
   * `state` is the game's last state frame: the watchdog needs it to know which
   * tank the game is waiting on, and refuses to act while the game is paused.
   */
  tick(state = null) {
    this._observe(state);
    if (!this.running) return this._watchdog();
    const remaining = this.deadline - this.now();
    if (remaining > 0) {
      this.onEvent('turn_tick', { remaining });
      return false;
    }
    this.onEvent('turn_tick', { remaining: 0 });
    this._timeout();
    return true;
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
   * @returns {boolean} false when refused
   */
  steal(stealerId, { forcePower, paid = false } = {}) {
    const id = String(stealerId);
    if (!this.running || !this.player) return this._refuseSteal(id, 'no_turn');
    if ((this.steals.get(id) ?? 0) >= this.cfg.maxSteals) return this._refuseSteal(id, 'limit');

    const team = this.ledger.get?.(id)?.team ?? null;
    if (!team) return this._refuseSteal(id, 'unseated');
    // A controller who cannot pay for a turn must never take one: that is the
    // dead state (an actor who cannot shoot) the watchdog exists to undo.
    if (!paid && this.ledger.balance?.(id, this.cfg.currency) < 1) return this._refuseSteal(id, 'broke');

    const enemy = team !== this.team;
    const lockedPower = enemy ? (forcePower ?? FORCED_POWER) : null;

    this.steals.set(id, (this.steals.get(id) ?? 0) + 1);
    this.stealing = { stealer: id, lockedPower };

    if (enemy) {
      const tank = TANK[this.team];
      this.onCommand(tank, { t: 'power', i: tank, p: lockedPower });
    }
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
    this.onEvent('steal_refused', { player: id, reason });
    return false;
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
    this.turnMs = this.cfg.turnMs;
    this.turnStartedAt = this.now();
    this.deadline = this.turnStartedAt + this.turnMs;
    this.onEvent('turn_started', { player: this.player, team, deadline: this.deadline });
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
      this.stallSince = this.now();
      this.stalled = null;
      return;
    }
    const key =
      state.phase === 'AIMING' && state.turn != null ? `${state.round}:${state.turn}` : null;
    if (key === this.gameKey) return;
    this.gameKey = key;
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
    const state = this.state;
    if (!state || state.paused === true) return false;
    if (state.phase !== 'AIMING' || state.turn == null) {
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
    if (this.firing) return false; // already waiting on the last shot's ack
    const tank = TANK[this.team];
    const shot = {
      tank,
      player: this.player,
      team: this.team,
      wasStealing: !!this.stealing,
    };

    const res = this.onCommand(tank, { t: 'fire', i: tank, nonce: this._nonce() });
    if (res && typeof res.then === 'function') {
      // The ack decides: charge and advance only when the game took the shot.
      this.firing = true;
      return res
        .then((ok) => this._settleFire(ok !== false, shot))
        .catch(() => this._settleFire(true, shot))
        .finally(() => { this.firing = false; });
    }
    return this._settleFire(res !== false, shot);
  }

  /** Apply a fire result. A refused shot costs nothing and keeps the turn. */
  _settleFire(ok, { player, team, wasStealing }) {
    if (!ok) {
      // The game was not AIMING or not this tank's turn. Do not charge, do not
      // advance: leave the turn running so the viewer can fire again.
      this.onEvent('fire_refused', { player, team });
      return false;
    }
    // 5.9: the stolen player does not lose their turn, so a steal spends nobody.
    if (player && !wasStealing) this.ledger.spend(player, this.cfg.currency);

    this.passes = 0;
    this.stealing = null;
    this.running = false;
    this.onEvent('turn_ended', { reason: 'fire', player, team });
    this._beginTurn(other(team));
    return true;
  }

  _timeout() {
    const team = this.team;
    const player = this.player;
    const wasStealing = !!this.stealing;

    this.running = false;
    this.stealing = null;

    if (wasStealing) {
      // 5.9: the victim was hijacked, so they lose neither credit nor a pass.
      this.onEvent('turn_ended', { reason: 'steal_over', player, team });
      this._beginTurn(team);
      return;
    }

    // A missed turn is not free.
    if (player) this.ledger.spend(player, this.cfg.currency);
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
