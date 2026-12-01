#!/usr/bin/env python3
"""M7 game-side effects test: heal, shell grants, restore, Special Round, refusals.

Run: python3 tests/m7_effects.py

Stdlib only, no sleeps, no tty. Every effect is exercised against a real two-teams
``Arena`` (the same one tests/m1_headless.py plays), and the last case proves that calling
``restore_if_spent`` on every frame leaves an untouched match bit-for-bit identical to a
match without it: same winner, same shot count, same round wins.
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))
sys.path.insert(0, str(ROOT / "tests"))

import tanktok  # noqa: F401  (puts the vendored tree on sys.path)
from tanktok import effects as fx
from tanktok.arena import Arena

import m1_headless  # reuse its deterministic ballistic solver; module import is side-effect free


def _aiming(arena: Arena, cap: int = 5000) -> None:
    steps = 0
    while not arena.waiting_for_input() and not arena.finished() and steps < cap:
        arena.step()
        steps += 1
    assert arena.waiting_for_input(), "game never reached a remote AIMING turn"


def _tank_state(arena: Arena, index: int) -> dict:
    return arena.state()["tanks"][index]


def _close(arena: Arena) -> None:
    arena.close()


def case_heal() -> str:
    arena = Arena().start("two", seed=1234)
    try:
        _aiming(arena)
        tank = arena.battle.world.tanks[0]
        assert tank.hp == tank.max_hp, "a fresh tank should be at full hp"

        out = fx.heal(arena, 0)
        assert out == {"ok": False, "healed": 0, "hp": tank.max_hp, "max_hp": tank.max_hp,
                       "reason": "full"}, out
        assert tank.hp == tank.max_hp, "refused heal on a full tank must not change hp"

        tank.hp = 1
        out = fx.heal(arena, 0)
        assert out["ok"] and out["healed"] == 1 and tank.hp == 2, out
        assert tank.hp == _tank_state(arena, 0)["hp"], "state() must agree with the tank"

        out = fx.heal(arena, 0, 99)
        assert out["ok"] and tank.hp == tank.max_hp and out["healed"] == 1, out
        assert _tank_state(arena, 0)["hp"] == tank.max_hp, "heal must cap at max_hp"

        before = tank.hp
        out = fx.heal(arena, 0, 5)
        assert not out["ok"] and out["reason"] == "full" and tank.hp == before, out
        return f"heal: 1 -> 2 -> capped at {tank.max_hp}"
    finally:
        _close(arena)


def case_heal_destroyed() -> str:
    arena = Arena().start("two", seed=1234)
    try:
        _aiming(arena)
        tank = arena.battle.world.tanks[1]
        tank.hp, tank.destroyed = 0, True
        out = fx.heal(arena, 1, 5)
        assert not out["ok"] and out["reason"] == "destroyed", out
        assert tank.hp == 0 and tank.destroyed, "a destroyed tank must not be healed"

        tank.destroyed = False                       # hp 0 alone is still dead
        out = fx.heal(arena, 1, 5)
        assert not out["ok"] and out["reason"] == "destroyed", out
        return "heal: destroyed tank refused both with and without the flag"
    finally:
        _close(arena)


def case_load_and_restore() -> str:
    arena = Arena().start("two", seed=1234)
    try:
        _aiming(arena)
        index = arena.state()["turn"]
        tank = arena.battle.world.tanks[index]
        previous = _tank_state(arena, index)["ammo"]
        key = "eventhorizon" if previous != "eventhorizon" else "quasar"

        out = fx.load_shell(arena, index, key)
        assert out["ok"] and out["key"] == key and out["previous"] == previous, out
        assert _tank_state(arena, index)["ammo"] == key, "load_shell must show in state()"
        assert arena.battle.banner is not None and out["name"] in arena.battle.banner.text, \
            "the shell's display name should be bannered"

        # No wipe: a premium hit must not end the round before the shell can be restored.
        for t in arena.battle.world.tanks:
            t.max_hp = t.hp = 99

        team = _tank_state(arena, index)["team"]
        arena.send_aim(team, tank.angle)
        arena.send_power(team, 60.0)
        arena.send_fire(team)

        restored = False
        for _ in range(900):
            arena.step()
            fx.restore_if_spent(arena)
            if _tank_state(arena, index)["ammo"] == previous:
                restored = True
                break
        assert restored, f"previous shell {previous!r} never came back after firing"

        again = fx.restore_if_spent(arena)
        assert again["ok"] and again["restored"] == [], "restore_if_spent must be idempotent"
        assert _tank_state(arena, index)["ammo"] == previous, "a second call must not change ammo"
        return f"load_shell: {previous} -> {key} -> fired -> {previous} (idempotent)"
    finally:
        _close(arena)


def case_special_round() -> str:
    arena = Arena().start("two", seed=1234)
    try:
        _aiming(arena)
        out = fx.special_round(arena, random.Random(7))
        assert out["ok"], out
        assert len(out["keys"]) == 2, out
        assert all(k in fx.PREMIUM_KEYS for k in out["keys"]), out
        loaded = [_tank_state(arena, t.index)["ammo"] for t in arena.battle.world.tanks]
        assert loaded == out["keys"], (loaded, out["keys"])
        assert arena.battle.banner is not None, "the Special Round must be announced"
        return f"special_round: both tanks loaded {out['keys']}"
    finally:
        _close(arena)


def case_unknown_key() -> str:
    arena = Arena().start("two", seed=1234)
    try:
        _aiming(arena)
        before = [_tank_state(arena, i)["ammo"] for i in (0, 1)]
        out = fx.load_shell(arena, 0, "not-a-real-shell")
        assert not out["ok"] and out["reason"] == "unknown-key", out
        assert [_tank_state(arena, i)["ammo"] for i in (0, 1)] == before, \
            "an unknown key must leave the tank untouched"
        fx.restore_if_spent(arena)
        assert [_tank_state(arena, i)["ammo"] for i in (0, 1)] == before, \
            "a refused load must not leave a grant behind"
        return "unknown key: refused, tank ammo unchanged, no grant created"
    finally:
        _close(arena)


def case_finished_scene() -> str:
    arena = Arena().start("two", seed=1234)
    try:
        _aiming(arena)
        scene = arena.battle
        scene.finished = True                        # the game's own end-of-battle flag
        before = [_tank_state(arena, i) for i in (0, 1)]
        banner_before = scene.banner

        results = [
            fx.heal(arena, 0, 5),
            fx.load_shell(arena, 0, "eventhorizon"),
            fx.special_round(arena, random.Random(7)),
            fx.banner(arena, "NOPE"),
            fx.restore_if_spent(arena),
        ]
        for out in results:
            assert not out["ok"] and out["reason"] == "finished", out
        assert [_tank_state(arena, i) for i in (0, 1)] == before, \
            "no effect may change a finished battle"
        assert scene.banner is banner_before, "banner must not be replaced on a finished scene"
        return "finished scene: all 5 effects refused with reason 'finished', nothing changed"
    finally:
        _close(arena)


def _play(seed: int, effects: bool):
    arena = Arena().start("two", seed=seed)
    try:
        shots = 0
        while not arena.finished() and shots < 200:
            if effects:
                fx.restore_if_spent(arena)
            if arena.waiting_for_input():
                angle, power = m1_headless._aim(arena.battle)
                team = arena.current_team()
                arena.send_aim(team, angle)
                arena.send_power(team, power)
                arena.send_fire(team)
                shots += 1
            arena.step()
        assert arena.finished(), "the match did not reach a winner"
        return arena.winner(), shots, tuple(arena.session.wins)
    finally:
        _close(arena)


def case_untouched_match() -> str:
    plain = _play(1234, effects=False)
    watched = _play(1234, effects=True)
    assert plain == watched, f"restore_if_spent perturbed the match: {plain} vs {watched}"
    return f"full match identical with and without the per-frame hook: {watched}"


def main() -> int:
    cases = [
        case_heal,
        case_heal_destroyed,
        case_load_and_restore,
        case_special_round,
        case_unknown_key,
        case_finished_scene,
        case_untouched_match,
    ]
    for case in cases:
        print(f"PASS {case.__name__}: {case()}")
    print(f"\nAll {len(cases)} M7 effect cases passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
