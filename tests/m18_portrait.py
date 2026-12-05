#!/usr/bin/env python3
"""M18: a portrait frame is the 27-row battlefield, not 33 rows with blank chrome.

Run: python3 tests/m18_portrait.py

The arena renders one 120x33 character-cell grid (6x12 px cells).  In landscape
the battle scene reserves 3 rows above (header: names, round, wins) and 3 rows
below (HUD: angle, power, shell, wind, keycaps) and draws a 27-row field between
them.  A portrait client is sent only those field rows, rebased to 0 and with
every text glyph blanked, so its frame is 120x27 = 720x324 with no dead bands.
There is no second arena and no second draw: protocol.portrait_records derives
the 27-row stream from the same full-grid records.

This test pins the field geometry, the crop (row count, rebasing, no text) and
that the art cells still equal the landscape field at the same tick, plus the
per-round scene rebuild path.  It is stdlib only and headless: an Arena is
stepped by hand, exactly as m1 does.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))

from tanktok import protocol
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

def render():
    arena = Arena(size=(120, 33))
    arena.start("two", seed=1234)
    arena.step(STEPS)
    return arena, arena.battle.layout, arena.app.screen.back

def text(cp: int) -> bool:
    """The same rule protocol.strip_text applies."""
    return protocol._is_text(cp)

def main() -> int:
    # -- landscape: the chrome bands and the 27-row field, unchanged --------
    land, land_L, land_back = render()
    try:
        check("landscape field starts below the 3-row header",
              (land_L.fy, land_L.frows) == (3, 27), f"fy={land_L.fy} frows={land_L.frows}")
        check("landscape viewport is 27 rows = 324 px",
              land_L.frows * CELL_H == 324, str(land_L.frows * CELL_H))
        check("landscape header carries TEAM A",
              "TEAM A" in rows_text(land_back, 0, 3), "")
        check("landscape HUD carries the control keycaps",
              "POWER" in rows_text(land_back, land_L.fy + land_L.frows, 33), "")

        # -- the portrait stream: the field band only, 120 x 27 ------------
        top, height = land_L.fy, land_L.frows
        full = protocol.pack_cells(land_back)
        port = protocol.portrait_records(full, top, height)
        recs = [protocol.CELL.unpack_from(port, off)
                for off in range(0, len(port), protocol.CELL_SIZE)]

        check("portrait frame is 120 cols x 27 rows",
              len(recs) == 120 * height, str(len(recs)))
        check("portrait canvas is 720 x 324", 120 * 6 == 720 and height * CELL_H == 324
              and height == 27, f"{height * CELL_H} px tall")
        check("portrait rows are rebased to 0..26",
              {r[1] for r in recs} == set(range(height)),
              f"rows {min(r[1] for r in recs)}..{max(r[1] for r in recs)}")
        stray = sorted({chr(r[2]) for r in recs
                        if r[2] and text(r[2]) and chr(r[2]).isalnum()})
        check("portrait field has no text glyphs", not stray, "".join(stray))
        check("portrait stream has no wind chip",
              not any(text(r[2]) and r[2] != 32 for r in recs), "")

        # Every art cell must still be the landscape cell at the same tick.
        art = {(r[0], r[1]): r[2] for r in recs if not text(r[2])}
        bad = 0
        for (x, y), cp in art.items():
            src = land_back[y + top][x]
            if ord((src[0] or " ")[:1]) != cp:
                bad += 1
        check("portrait art equals the landscape field at the same tick", bad == 0,
              f"{bad} cells diverged")

        # -- the per-round rebuild: a fresh BattleScene keeps the geometry --
        rebuilt = BattleScene(land.app, land.session)
        rebuilt.enter()
        check("a rebuilt battle scene (next round) keeps the 27-row field",
              (rebuilt.layout.fy, rebuilt.layout.frows) == (3, 27),
              f"fy={rebuilt.layout.fy} frows={rebuilt.layout.frows}")
    finally:
        land.close()

    print(f"\n{len(CHECKS)} checks passed")
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"\nFAIL  {exc}")
        sys.exit(1)
