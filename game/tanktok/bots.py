"""Bots: a driver that plays one tank through the same external seam a viewer uses.

A bot never calls into the game. It reads ``Arena.state()``, decides, and queues the
same ``aim`` / ``power`` (an ``aim`` carrying a new power) / ``fire`` messages a chat
viewer's controller sends. The one exception is the aim solver, which the plan puts in
our arena code on purpose (PLAN 5.11): it needs the real projectile physics, so it asks
the vendored ``PhysicsEngine`` for a trajectory. No game mutation happens outside the
net seam.

Timing is driven by a host loop's virtual clock: ``tick(now)`` emits at most one action
per call, so a turn looks like aiming (aim, then power, then fire) instead of one jump.
There is no sleep, thread or wall clock here.

The ballistic solver is the one already proven by ``tests/m1_headless.py``; this module
imports it instead of duplicating it.
"""
from __future__ import annotations

import importlib
import math
import random
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class BotConfig:
    """Tunables from PLAN 5.11. ``seed`` makes a match reproducible."""

    error_deg: float = 4.0
    power_jitter: float = 3.0
    skill_range: tuple[float, float] = (0.5, 1.5)
    min_delay: float = 3.0
    max_delay: float = 7.0
    targeted: bool = False
    seed: Optional[int] = None
    # When targeted, the chance that tank 0's side is the round's destined winner.
    # None means 50/50.
    win_bias: Optional[float] = None


def needs_bot(seat_map):
    """Which tank indices are vacant, as a pure function.

    ``seat_map`` maps tank index -> ``(seated, credits)``. A tank is vacant when nobody
    is seated in it with a credit to spend, so a lone human leaves the other seat to a
    bot and an empty match is bot vs bot. Pure: it reads the mapping and nothing else.

    >>> needs_bot({0: (True, 3), 1: (True, 2)})
    []
    >>> needs_bot({0: (True, 3), 1: (False, 0)})
    [1]
    >>> needs_bot({0: (False, 0), 1: (False, 0)})
    [0, 1]
    """
    active = [i for i, value in seat_map.items() if _seated_with_credit(value)]
    return sorted(i for i in seat_map if i not in active)


def _seated_with_credit(value) -> bool:
    if isinstance(value, dict):
        return bool(value.get("seated")) and int(value.get("credits", 0)) > 0
    seated, credits = value
    return bool(seated) and int(credits) > 0


# ---------------------------------------------------------------------------
# The ballistic solver: reuse M1's, never a second implementation.
# ---------------------------------------------------------------------------
_SOLVER = None


def _solver():
    global _SOLVER
    if _SOLVER is None:
        tests = Path(__file__).resolve().parents[2] / "tests"
        if str(tests) not in sys.path:
            sys.path.insert(0, str(tests))
        _SOLVER = importlib.import_module("m1_headless")._aim
    return _SOLVER


class BotDriver:
    """One tank, played from outside the game on a virtual clock."""

    #: virtual seconds between aim, power and fire, so the shot looks aimed.
    stage_gap: float = 0.35

    def __init__(self, arena, tank_index: int, cfg: BotConfig) -> None:
        self.arena = arena
        self.tank_index = int(tank_index)
        self.cfg = cfg
        self.rng = random.Random(f"bot:{cfg.seed}:{self.tank_index}" if cfg.seed is not None else None)
        self.shots = 0
        self.fallback_used = 0
        self.notes: list[str] = []

        self._round = None
        self._skill = 1.0
        self._destined = None
        self._turn_key = None
        self._seen_turn = None
        self._serial = 0            # monotonic turn counter, so a tank's later turns differ
        self._stage = None          # None | "aim" | "power" | "fire" | "done"
        self._due = 0.0
        self._angle = 0.0
        self._power = 60.0
        self._fired = set()

    # -- host entry ----------------------------------------------------------
    def next_ready(self) -> Optional[float]:
        """Virtual time of the next pending action, or None if there is none.

        A host loop can jump its clock to this instant instead of stepping idle frames.
        """
        if self._stage in (None, "done"):
            return None
        return self._due

    def tick(self, now: float) -> bool:
        """Advance the bot. Returns True if it queued a message this call."""
        state = self.arena.state()
        if state["finished"]:
            self._stage = None
            return False

        rnd = state["round"]
        if rnd != self._round:
            self._new_round(rnd, state)

        # Count every observed turn change, so two turns by the same tank in one round
        # are still two different keys.
        if state["turn"] != self._seen_turn:
            self._seen_turn = state["turn"]
            self._serial += 1
        key = (rnd, self._serial)

        tank = _tank_entry(state, self.tank_index)
        aiming = state["phase"] == "AIMING" and state["turn"] == self.tank_index
        if not aiming or not tank or not tank["alive"]:
            # Not our turn (or dead): drop any half-finished aim so it cannot leak.
            self._stage = None
            self._turn_key = None
            return False
        if key != self._turn_key:
            self._turn_key = key
            self._fired.discard(key)
            self._stage = "aim"
            self._due = now + self.rng.uniform(self.cfg.min_delay, self.cfg.max_delay)
            return False

        if self._stage in (None, "done") or now + 1e-9 < self._due:
            return False

        team = tank["team"]
        if self._stage == "aim":
            self._angle, self._power = self._choose_shot()
            self.arena.send_aim(team, self._angle)
            self._stage, self._due = "power", now + self.stage_gap
            return True
        if self._stage == "power":
            self.arena.send_power(team, self._power)
            self._stage, self._due = "fire", now + self.stage_gap
            return True
        if self._stage == "fire":
            if key in self._fired:          # never fire twice for one turn
                self._stage = "done"
                return False
            self.arena.send_fire(team)
            self._fired.add(key)
            self.shots += 1
            self._stage = "done"
            return True
        return False

    # -- round bookkeeping ---------------------------------------------------
    def _new_round(self, rnd: int, state: dict) -> None:
        self._round = rnd
        self._skill = self.rng.uniform(*self.cfg.skill_range)
        self._destined = self._draw_destined(rnd, len(state["tanks"]))
        self._turn_key = None
        self._seen_turn = None
        self._serial = 0
        self._stage = None
        self._fired.clear()

    def _draw_destined(self, rnd: int, n_tanks: int) -> Optional[int]:
        """The round's intended winner, or None when not targeted / not two tanks.

        Drawn with probability ``win_bias`` that tank 0's side is destined, else the
        other side. A separate stream keyed by seed and match round keeps both bots in
        a match agreeing on the same winner.
        """
        if not self.cfg.targeted or n_tanks != 2:
            return None
        bias = 0.5 if self.cfg.win_bias is None else self.cfg.win_bias
        seed_str = f"targeted:{self.cfg.seed}" if self.cfg.seed is not None else None
        draw = random.Random(seed_str).random() if seed_str else self.rng.random()
        return 0 if draw < bias else 1

    # -- aiming --------------------------------------------------------------
    def _choose_shot(self) -> tuple[float, float]:
        if self.cfg.targeted and self._destined is not None:
            # Fair play: there is no destined-side winner branch. BOTH sides — the
            # round's "destined" seat and its opponent — aim the same competent,
            # wind-solved shot with the same tight error budget, so the destined-side
            # win rate is decided by play, not by the draw (the 50/50 contract).
            # The tight shot is what stops the wind grazing either opening exchange,
            # so rounds still resolve promptly and a paying viewer stays engaged.
            angle, power = self._winner_shot()
            sigma, jitter = 0.15, 0.2
        else:
            angle, power = self._base_shot()
            sigma = self.cfg.error_deg / max(self._skill, 1e-6)
            jitter = self.cfg.power_jitter
        angle += self.rng.gauss(0.0, sigma)
        power += self.rng.gauss(0.0, jitter)
        return max(1.0, min(179.0, angle)), max(1.0, min(100.0, power))

    def _winner_shot(self) -> tuple[float, float]:
        """A competent shot, centred on the foe with the round's real wind.

        In targeted mode both seats use this (no seat gets a winner branch); it is
        what keeps the wind from grazing either opening exchange, so rounds still
        resolve promptly instead of stalling.
        """
        battle = getattr(self.arena, "battle", None)
        if battle is None or battle.current.index != self.tank_index:
            return self._default_shot()
        base = self._base_shot()
        centred = self._refine_centred(battle, base[0], base[1])
        return centred if centred is not None else base

    def _refine_centred(self, battle, base_angle: float,
                        base_power: float) -> Optional[tuple[float, float]]:
        """Land the shot nearest the foe's centre, with the round's actual wind.

        ``_base_shot`` is wind-compensated but returns the first candidate that
        hits, which under wind can graze the tank edge and leave the destined
        side's own small error to decide the round. Take that known hitting angle
        and sweep it in 0.1-degree steps, keeping the impact with the most margin
        on each side. The base angle is a hit, so the centre is inside the sweep.
        """
        from tanks.battle.physics import ImpactKind

        world = battle.world
        me = battle.current
        foes = [t for t in world.tanks if t.team != me.team and t.alive]
        if not foes:
            return None
        foe = min(foes, key=lambda t: abs(t.x - me.x))
        phys, g = world.physics, world.physics.cfg.gravity
        base_deg = float(base_angle) if me.facing > 0 else 180.0 - float(base_angle)
        power, midy = float(base_power), foe.y + foe.height / 2.0

        def impact_at(deg, pw):
            deg = max(2.0, min(88.0, deg))
            angle = deg if me.facing > 0 else 180.0 - deg
            launch = phys.make_launch(me.launch_origin(angle), angle, pw, g, world.wind)
            imp = phys.trace(launch, world.owner_probe(me.index),
                             dt=0.02, max_time=10.0).impact
            return imp, angle

        def sweep(centre_deg, pw, span):
            best, near = None, None
            for i in range(-span, span + 1):              # 0.1-degree steps
                imp, angle = impact_at(centre_deg + i * 0.1, pw)
                score = abs(imp.x - foe.x) + abs(imp.y - midy)
                if imp.kind is ImpactKind.TANK:
                    if best is None or score < best[0]:
                        best = (score, angle, pw)
                elif near is None or score < near[0]:
                    near = (score, angle, pw)              # closest blast still damages
            return best, near

        best, near = sweep(base_deg, power, 40)           # +/- 4 degrees around the hit
        if best is not None:
            return float(best[1]), float(best[2])

        # The base angle was a hit in the AI's model but not under the live probe
        # (wind can push the shell into a hill in front). Search every viable
        # power and arc against the real probe, then centre that. If no direct hit
        # exists, land as close as possible so the blast still reaches the tank.
        dx = abs(foe.x - me.x)
        closest = near
        for pw in (100, 85, 70, 55, 40):
            v = phys.speed_for(pw)
            s = g * dx / (v * v)
            if s >= 1.0:
                continue
            theta = math.degrees(0.5 * math.asin(s))
            for base in (theta, 90.0 - theta):
                hit, near = sweep(base, pw, 120)          # +/- 12 degrees
                if hit is not None:
                    fine, _ = sweep(hit[1] if me.facing > 0 else 180.0 - hit[1], pw, 20)
                    return float((fine or hit)[1]), float(pw)
                if near is not None and (closest is None or near[0] < closest[0]):
                    closest = near
        if closest is not None:
            return float(closest[1]), float(closest[2])
        return None

    def _base_shot(self) -> tuple[float, float]:
        """Aim at the enemy tank's current x with M1's solver; coarse-sweep on failure."""
        battle = getattr(self.arena, "battle", None)
        if battle is None or battle.current.index != self.tank_index:
            return self._default_shot()
        try:
            solved = _solver()(battle)
        except Exception as exc:       # defensive: the solver should not raise
            self._note_fallback(f"solver raised {exc!r}")
            solved = None
        if solved is not None:
            return float(solved[0]), float(solved[1])
        swept = self._coarse_sweep(battle)
        if swept is not None:
            return swept
        return self._default_shot()

    def _coarse_sweep(self, battle) -> Optional[tuple[float, float]]:
        from tanks.battle.ai import ModelProbe
        from tanks.battle.physics import ImpactKind

        world = battle.world
        me = battle.current
        foes = [t for t in world.tanks if t.team != me.team and t.alive]
        if not foes:
            return None
        foe = min(foes, key=lambda t: abs(t.x - me.x))
        phys, g = world.physics, world.physics.cfg.gravity
        midy = foe.y + foe.height / 2.0
        best = None
        for deg in range(15, 86, 5):
            angle = deg if me.facing > 0 else 180.0 - deg
            for power in range(30, 101, 10):
                launch = phys.make_launch(me.launch_origin(angle), angle, power, g, world.wind)
                impact = phys.trace(launch, ModelProbe(world.terrain, foe, True),
                                    dt=0.05, max_time=10.0).impact
                if impact.kind is ImpactKind.TANK:
                    return float(angle), float(power)
                miss = math.hypot(impact.x - foe.x, impact.y - midy)
                if best is None or miss < best[0]:
                    best = (miss, float(angle), float(power))
        return None if best is None else (best[1], best[2])

    def _default_shot(self) -> tuple[float, float]:
        me = self.arena.battle.current
        return (45.0 if me.facing > 0 else 135.0), 100.0

    def _note_fallback(self, why: str) -> None:
        self.fallback_used += 1
        line = f"[bot {self.tank_index}] solver did not converge ({why}); coarse sweep"
        self.notes.append(line)
        if self.fallback_used == 1:
            print(line, file=sys.stderr)


def _tank_entry(state: dict, index: int) -> Optional[dict]:
    for tank in state["tanks"]:
        if tank["index"] == index:
            return tank
    return None
