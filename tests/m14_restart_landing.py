#!/usr/bin/env python3
"""M14 restart landing: a restarted match must show a battle, not the old screen.

Run: python3 tests/m14_restart_landing.py

``Application.goto`` silently drops a scene while a fade is already in flight, so
the restart beat could swap the *old* result screen back onto the stack. The
arena then had no world: ``state()`` raised on every frame, no state reached the
bridge, and the match sat there for ever while the process looked healthy. That
is one of the ways the arena froze mid-stream.

Covers the two seams that keep it from happening:
  1. ``_start_match`` lands a BattleScene even when a stale fade owns the swap;
  2. once a match is finished, ``_watch_match`` gets the next one on air, with
     state frames flowing again.

Exit 0 on success.
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))

from tanktok.arena import Arena
from tanks.scenes.battle import BattleScene
from tanktok.wsserver import Server

CHECKS: list[str] = []


def check(name: str, condition, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed{(': ' + detail) if detail else ''}")
    CHECKS.append(name)
    print(f"  PASS  {name}")


def build(mode: str = "two"):
    logs: list[str] = []
    arena = Arena(size=(110, 31))
    server = Server(arena, host="127.0.0.1", port=0, mode=mode,
                    log=logs.append, token="", bridge_token="")
    server.clock = 0.0
    server._start_match(mode)
    return server, arena, logs


def advance_until(server: Server, predicate, limit: float, step: float = 0.1) -> bool:
    end = server.clock + limit
    while server.clock < end:
        if predicate():
            return True
        server.advance(step)
    return bool(predicate())


class StaleFade:
    """The scene ``goto`` refused to replace: it keeps the app's transition busy."""

    def __init__(self, app) -> None:
        self.scene = app.stack[-1]
        self.done = False


def test_restart_lands_a_battle_scene():
    print("\n1. a restart lands a battle scene even while a fade is in flight")
    server, arena, logs = build("two")
    arena.session.config.target = 1

    reached = advance_until(
        server,
        lambda: type(arena.app.stack[-1]).__name__ == "MatchResultScene",
        400,
    )
    check("the first match reached its result screen", reached,
          f"top is {type(arena.app.stack[-1]).__name__}")

    # Exactly the live race: the restart fires while a fade still owns ``goto``.
    arena.app.transition = StaleFade(arena.app)
    server._start_match("two")
    arena.app.transition = None

    top = arena.app.stack[-1]
    check("the stack shows a battle, not the old screen", isinstance(top, BattleScene),
          f"top is {type(top).__name__}")
    state = arena.state()
    check("state() describes the new match", isinstance(state, dict) and "finished" in state,
          repr(state)[:120])
    check("the new match is not finished", state.get("finished") is False)
    check("the landing was logged", any("landing the new battle scene" in l for l in logs),
          repr([l for l in logs if l.startswith("match:")][-2:]))

    ran = advance_until(server, lambda: arena.state().get("phase") in ("AIMING", "FLIGHT"), 20)
    check("the new match plays", ran, arena.state().get("phase"))


def test_finished_match_restarts_with_state_flowing():
    print("\n2. a finished match restarts and state keeps flowing")
    server, arena, logs = build("two")
    arena.session.config.target = 1

    done = advance_until(server, lambda: server.state_payload()["finished"], 400)
    check("the match reached 'finished'", done)
    before = len([l for l in logs if l.startswith("match:")])
    restarted = advance_until(
        server, lambda: len([l for l in logs if l.startswith("match:")]) > before, 15)
    check("a restart is logged", restarted, repr(logs[-3:]))
    check("the restarted stack is a battle", isinstance(arena.app.stack[-1], BattleScene),
          type(arena.app.stack[-1]).__name__)
    fresh = server.state_payload()
    check("state frames describe the new match", fresh.get("finished") is False, repr(fresh)[:120])
    check("no frame is reported unavailable",
          not any("state unavailable" in l for l in logs[-5:]), repr(logs[-3:]))


if __name__ == "__main__":
    try:
        test_restart_lands_a_battle_scene()
        test_finished_match_restarts_with_state_flowing()
        print(f"\nOK: {len(CHECKS)} checks")
    except Exception:
        traceback.print_exc()
        print(f"\nFAILED after {len(CHECKS)} checks")
        sys.exit(1)
