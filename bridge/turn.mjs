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

/** Tank index per team. */
const TANK = { A: 0, B: 1 };

const other = (team) => (team === 'A' ? 'B' : 'A');
const noop = () => {};

export class TurnEngine {
  /**
   * @param {{ledger: any, seats: any, now?: () => number,
   *          onCommand?: (tankIndex: number, msg: object) => void,
   *          onEvent?: (name: string, payload: object) => void,
   *          config?: object}} deps
   */
  constructor({ ledger, seats, now = Date.now, onCommand = noop, onEvent = noop, config = {} } = {}) {
    this.ledger = ledger;
    this.seats = seats;
    this.now = now;
    this.onCommand = onCommand;
    this.onEvent = onEvent;

    this.cfg = {
      turnMs: TURN_MS,
      maxTurnMs: MAX_TURN_MS,
      roseMs: ROSE_MS,
      passLimit: PASS_LIMIT,
      maxSteals: MAX_STEALS,
      currency: 'coins',
      firstTeam: 'A',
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
    this.onEvent('round_ended', { team: this.team, player: this.player });
  }

  /** Drive the clock. Call from a timer; tests call it by hand. */
  tick() {
    if (!this.running) return false;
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
  steal(stealerId, { forcePower } = {}) {
    const id = String(stealerId);
    if (!this.running || !this.player) return this._refuseSteal(id, 'no_turn');
    if ((this.steals.get(id) ?? 0) >= this.cfg.maxSteals) return this._refuseSteal(id, 'limit');

    const team = this.ledger.get?.(id)?.team ?? null;
    if (!team) return this._refuseSteal(id, 'unseated');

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
      // Nobody on this team can pay. Idle here, but do not freeze the match:
      // send the forfeit shot (straight down, minimum power) for this tank so
      // the game advances, then hand the turn to a team that can actually pay.
      this.player = null;
      this.running = false;
      this.deadline = null;
      this.turnStartedAt = null;
      this.turnMs = 0;
      this.onEvent('no_credits', { team });

      const tank = TANK[team];
      this.onCommand(tank, { t: 'aim', i: tank, a: FORFEIT_AIM });
      this.onCommand(tank, { t: 'power', i: tank, p: FORFEIT_POWER });
      this.onCommand(tank, { t: 'fire', i: tank, nonce: this._nonce() });

      // Bounce once at most, or two broke teams would recurse forever.
      const otherTeam = other(team);
      if (!this._stalled && this.seats.nextPlayer(otherTeam, this.seats.roster(), this.cfg.currency)) {
        this._stalled = true;
        try {
          this._beginTurn(otherTeam);
        } finally {
          this._stalled = false;
        }
      }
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
      const tank = TANK[team];
      this.onCommand(tank, { t: 'aim', i: tank, a: FORFEIT_AIM });
      this.onCommand(tank, { t: 'power', i: tank, p: FORFEIT_POWER });
      this.onCommand(tank, { t: 'fire', i: tank, nonce: this._nonce() });
      this.passes = 0;
      this._beginTurn(other(team));
      return;
    }

    this.onEvent('turn_ended', { reason: 'timeout', player, team });
    // Same team, next viewer with a credit, fresh turn.
    this._beginTurn(team);
  }
}

export default TurnEngine;
