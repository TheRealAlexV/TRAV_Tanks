#!/usr/bin/env python3
"""M18: portrait render mode drops the in-canvas chrome and grows the field.

Run: python3 tests/m18_portrait.py

The game page is a fixed 120x33 character-cell grid (6x12 px cells).  In the
default landscape mode the battle scene reserves 3 rows above (header: names,
round, wins) and 3 rows below (HUD: angle, power, shell, wind, keycaps) and
draws a 27-row field between them.  Portrait mode (operator layout switch) omits
both bands and gives all 33 rows to the field, and draws no text at all: names,
banners, damage numbers, nameplates and the wind chip are gone, so the canvas is
pure field art and the overlay panes own every readout.

This test pins the geometry and the chrome strings, both modes, and the per-round
scene rebuild path (a fresh BattleScene on the same session keeps the mode).  It
is stdlib only and headless: an Arena is stepped by hand, exactly as m1 does.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))

from tanktok.arena import Arena
from tanks.scenes.battle import BattleScene

CELL_H = 12
STEPS = 60          # 2.0 s at DT=1/30: past the 1.8 s intro, settled in AIMING

CHECKS: list[str] = []

def check(name: str, condition, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed{(': ' + detail) if detail else ''}")
    CHECKS.append(name)
    print(f"  PASS  {name}")

def rows_text(back, y0: int, y1: int) -> str:
    return "\n".join("".join((c[0] or " ") for c in row) for row in back[y0:y1])

def text_calls(arena) -> int:
    """Draw one more frame and count Screen.text/Screen.center calls."""
    from tanks.screen import Screen
    count = [0]
    real_text, real_center = Screen.text, Screen.center

    def wrap(fn):
        def counted(self, *args, **kwargs):
            count[0] += 1
            return fn(self, *args, **kwargs)
        return counted

    Screen.text, Screen.center = wrap(real_text), wrap(real_center)
    try:
        arena.step(1)
    finally:
        Screen.text, Screen.center = real_text, real_center
    return count[0]

def render(portrait: bool):
    arena = Arena(size=(120, 33))
    arena.portrait = portrait
    arena.start("two", seed=1234)
    arena.step(STEPS)
    return arena, arena.battle.layout, arena.app.screen.back

def main() -> int:
    # -- landscape: the chrome bands and the 27-row field, unchanged --------
    land, land_L, land_back = render(False)
    try:
        check("landscape field starts below the 3-row header",
              (land_L.fy, land_L.frows) == (3, 27), f"fy={land_L.fy} frows={land_L.frows}")
        check("landscape viewport is 27 rows = 324 px",
              land_L.frows * CELL_H == 324, str(land_L.frows * CELL_H))
        check("landscape header carries TEAM A",
              "TEAM A" in rows_text(land_back, 0, 3), "")
        check("landscape HUD carries the control keycaps",
              "POWER" in rows_text(land_back, land_L.fy + land_L.frows, 33), "")
    finally:
        land.close()

    # -- portrait: no chrome, field takes all rows -------------------------
    port, port_L, port_back = render(True)
    try:
        check("portrait field starts at the top row",
              (port_L.fy, port_L.frows) == (0, 33), f"fy={port_L.fy} frows={port_L.frows}")
        check("the field grew by exactly the 6 chrome rows",
              port_L.frows - land_L.frows == 3 + 3
              and port_L.frows * CELL_H - land_L.frows * CELL_H == 72,
              f"{land_L.frows} -> {port_L.frows} rows")
        check("portrait viewport is the whole grid = 396 px",
              port_L.fy == 0 and port_L.fy + port_L.frows == 33, "")
        check("portrait has no header row", "TEAM A" not in rows_text(port_back, 0, 3), "")
        check("portrait has no HUD row",
              "POWER" not in rows_text(port_back, port_L.fy + port_L.frows - 3, 33)
              and "SPACE" not in rows_text(port_back, 30, 33), "")
        check("portrait has no wind chip", "WIND" not in rows_text(port_back, 0, 33), "")
        stray = sorted({c[0] for row in port_back for c in row if c[0] and c[0].isalnum()})
        check("portrait field has no text glyphs", not stray, "".join(stray))
        n = text_calls(port)
        check("portrait draw makes zero text/center calls", n == 0, str(n))

        # -- the per-round rebuild: a fresh BattleScene keeps the mode ------
        rebuilt = BattleScene(port.app, port.session)
        rebuilt.enter()
        check("a rebuilt battle scene (next round) stays portrait",
              (rebuilt.layout.fy, rebuilt.layout.frows) == (0, 33),
              f"fy={rebuilt.layout.fy} frows={rebuilt.layout.frows}")

        # -- the live switch: Arena.portrait reaches the running session ----
        port.portrait = False
        check("Arena.portrait reaches the live session",
              getattr(port.session, "portrait", None) is False, "")
    finally:
        port.close()

    print(f"\n{len(CHECKS)} checks passed")
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"FAIL  {exc}")
        sys.exit(1)
