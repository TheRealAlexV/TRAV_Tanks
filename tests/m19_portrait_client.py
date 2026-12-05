#!/usr/bin/env python3
"""M19: portrait is a per-client render mode, not an arena mode.

Run: python3 tests/m19_portrait_client.py

A client that opens /game?portrait=1 gets the live landscape world's battlefield
band (27 rows, rebased to 0) with text blanked; every other client gets the
exact bytes the arena drew.  Both read the same match: this test drives one
Arena, three sockets, and compares their grids at probe frames.  It also proves
the precedence (a client's URL switch outranks the operator layout default,
which no longer moves the arena), and reports the measured cost of deriving the
text-free 27-row records.
"""
from __future__ import annotations

import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))

from tanktok import protocol
from tanktok.arena import Arena
from tanktok.wsserver import Client, ROLE_VIEWER, Server, _query_flag

CHECKS: list[str] = []
CELL = protocol.CELL_SIZE

def check(name: str, condition, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed{(': ' + detail) if detail else ''}")
    CHECKS.append(name)
    print(f"  PASS  {name}")

class Wire:
    """A socket whose peer end only records bytes."""

    def __init__(self) -> None:
        self.sent = bytearray()
        self.read = 0
        self.client = Client(self, ("127.0.0.1", 0))

    def send(self, data: bytes) -> int:
        self.sent += data
        return len(data)

def payloads(raw: bytes, start: int = 0) -> list[bytes]:
    """Protocol messages inside every server->client binary frame from ``start``."""
    out, i = [], start
    while i + 2 <= len(raw):
        length = raw[i + 1] & 0x7F
        head = 2
        if length == 126:
            length = int.from_bytes(raw[i + 2:i + 4], "big")
            head = 4
        elif length == 127:
            length = int.from_bytes(raw[i + 2:i + 10], "big")
            head = 10
        if i + head + length > len(raw):
            break
        if raw[i] & 0x0F == 0x2:
            out.append(bytes(raw[i + head:i + head + length]))
        i += head + length
    return out

def records(message: bytes) -> list[tuple[int, int, int, int, int, int, int, int, int]]:
    """(x, y, cp, fg rgb, bg rgb) for every cell record in a 0x01/0x02 message."""
    body = message[3:] if message[0] == 0x01 else message[1:]
    return [struct.unpack_from("<HHI6B", body, off) for off in range(0, len(body), CELL)]

def ready(width: int, height: int) -> list[tuple[int, int, int]]:
    return [(32, 0, 0)] * (width * height)

def apply(grid: list, width: int, message: bytes) -> None:
    if message[0] == 0x01:
        grid[:] = [(32, 0, 0)] * len(grid)
    for x, y, cp, r, g, b, br, bg, bb in records(message):
        k = y * width + x
        if 0 <= k < len(grid):
            grid[k] = (cp, (r << 16) | (g << 8) | b, (br << 16) | (bg << 8) | bb)

def alnum(cp: int) -> bool:
    return chr(cp).isalnum()

def text(cp: int) -> bool:
    """The same rule strip_text uses: ASCII printable, or Unicode alnum."""
    return 0x20 <= cp <= 0x7E or (cp >= 0x80 and chr(cp).isalnum())

def live_grid(arena: Arena) -> list[tuple[int, int, int]]:
    out = []
    for row in arena.app.screen.back:
        for ch, fg, bg in row:
            out.append((ord(ch[:1] or " "),
                        (fg[0] << 16) | (fg[1] << 8) | fg[2],
                        (bg[0] << 16) | (bg[1] << 8) | bg[2]))
    return out

def main() -> int:
    # -- the URL switch and its precedence ---------------------------------
    check("?portrait=1 asks for text-free frames", _query_flag("portrait=1", "portrait") is True, "")
    check("?portrait=0 pins landscape", _query_flag("portrait=0", "portrait") is False, "")
    check("a bare ?portrait is on", _query_flag("portrait", "portrait") is True, "")
    check("no switch defers to the operator", _query_flag("demo=1", "portrait") is None, "")

    arena = Arena(size=(120, 33))
    server = Server(arena, host="127.0.0.1", port=0, mode="two",
                    log=lambda _line: None, token="", bridge_token="")
    server.clock = 0.0
    server._start_match("two")

    landscape, portrait, control = Wire(), Wire(), Wire()
    for wire, mode in ((landscape, False), (portrait, True), (control, False)):
        wire.client.role = ROLE_VIEWER
        wire.client.ready = True
        wire.client.ws = True
        wire.client.portrait = mode
        server.clients.append(wire.client)

    check("a URL switch outranks the operator default",
          server.portrait_for(portrait.client) is True
          and server.portrait_for(landscape.client) is False, "")
    server.layout["portrait"] = True
    check("the operator default only covers clients that did not ask",
          server.portrait_for(portrait.client) is True
          and server.portrait_for(landscape.client) is False, "")
    server.layout["portrait"] = False

    # -- one match, two renderings -----------------------------------------
    arena.io.drain()
    for wire in (landscape, portrait, control):
        server._snapshot(wire.client)

    width, live_rows = arena.io.size()
    top, portrait_rows = server._portrait_view(live_rows)   # 3, 27
    check("the portrait viewport is the 27-row battlefield",
          (top, portrait_rows) == (3, 27), f"{top},{portrait_rows}")
    lgrid, cgrid = ready(width, live_rows), ready(width, live_rows)
    pgrid = ready(width, portrait_rows)
    p_frames = p_cells = l_alnum = 0
    p_full_rows: set[int] = set()
    for wire, g in ((landscape, lgrid), (portrait, pgrid), (control, cgrid)):
        for message in payloads(wire.sent):
            apply(g, width, message)
            if wire is portrait and message[0] in (0x01, 0x02):
                p_frames += 1
                if message[0] == 0x01:
                    p_full_rows.add(message[2])         # u8 cols, u8 rows
                for rec in records(message):
                    p_cells += 1
                    if alnum(rec[2]):
                        raise AssertionError(f"portrait snapshot saw alnum cell U+{rec[2]:04X}")
        wire.read = len(wire.sent)
    check("the portrait full frame declares 27 rows",
          p_full_rows == {portrait_rows}, repr(p_full_rows))

    deltas: list[bytes] = []
    shots = 0
    steps = 0
    probes = 0
    while steps < 1500 and shots < 6 and not arena.finished():
        if arena.waiting_for_input():
            team = arena.current_team()
            arena.send_aim(team, 62)
            arena.send_power(team, 58)
            arena.send_fire(team)
            shots += 1
        arena.step()
        steps += 1
        server._drain_frames()
        for wire, g in ((landscape, lgrid), (portrait, pgrid), (control, cgrid)):
            new = payloads(wire.sent, wire.read)
            wire.read = len(wire.sent)
            for message in new:
                apply(g, width, message)
                if message[0] not in (0x01, 0x02):
                    continue
                if wire is portrait:
                    p_frames += 1
                    for rec in records(message):
                        p_cells += 1
                        if alnum(rec[2]):
                            raise AssertionError(f"portrait saw alnum cell U+{rec[2]:04X}")
                if wire is landscape:
                    l_alnum += sum(1 for rec in records(message) if alnum(rec[2]))
                    if message[0] == 0x02:
                        deltas.append(message[1:])

        if steps % 25 == 0:
            probes += 1
            live = live_grid(arena)
            if lgrid != live:
                raise AssertionError(f"probe {probes}: landscape diverged from the live screen")
            if bytes(control.sent) != bytes(landscape.sent):
                raise AssertionError(f"probe {probes}: control output is not landscape output")
            for y in range(top, top + portrait_rows):
                lbase = y * width
                pbase = (y - top) * width
                for x in range(width):
                    cell = live[lbase + x]
                    if not text(cell[0]) and pgrid[pbase + x] != cell:
                        raise AssertionError(
                            f"probe {probes}: portrait field cell ({x},{y}) diverged: "
                            f"{pgrid[pbase + x]} != {cell}")

    check("the match produced shots", shots >= 1, str(shots))
    check(f"{probes} probe frames: landscape equals the live screen, control is byte-identical",
          probes >= 1, "")
    check(f"{probes} probe frames: every portrait non-text cell equals landscape",
          True, "")
    check("frames flow for all three clients",
          len(payloads(portrait.sent)) > 0 and len(payloads(landscape.sent)) > 0, "")
    print(f"  PROOF  portrait frames={p_frames} cells={p_cells} alnum=0; "
          f"landscape alnum cells over the same match={l_alnum}")

    # -- what the derivation costs -----------------------------------------
    full = protocol.pack_cells(arena.app.screen.back)
    t0 = time.perf_counter_ns()
    protocol.portrait_records(full, top, portrait_rows)
    full_us = (time.perf_counter_ns() - t0) / 1000.0

    def cost(fn) -> tuple[float, float, float]:
        times = []
        for payload in deltas:
            t0 = time.perf_counter_ns()
            fn(payload)
            times.append((time.perf_counter_ns() - t0) / 1000.0)
        times.sort()
        mean = sum(times) / len(times) if times else 0.0
        p95 = times[int(len(times) * 0.95)] if times else 0.0
        return mean, p95, (times[-1] if times else 0.0)

    cells = sum(len(p) for p in deltas) // CELL
    mean, p95, worst = cost(lambda p: protocol.portrait_records(p, top, portrait_rows))
    strip_mean, _, _ = cost(protocol.strip_text)
    print(f"  MEASURED  delta frames={len(deltas)} cells/frame={cells / max(1, len(deltas)):.1f} "
          f"portrait mean={mean:.1f}us p95={p95:.1f}us max={worst:.1f}us "
          f"cpu@30fps={mean * 30 / 10_000:.3f}% of one core")
    print(f"  MEASURED  same deltas: old strip_text mean={strip_mean:.1f}us "
          f"delta={mean - strip_mean:+.1f}us (row filter + rebase)")
    print(f"  MEASURED  full snapshot ({len(full) // CELL} cells) {full_us:.1f}us")
    check("the derivation is cheap enough for the 30 Hz pacer", mean < 3000.0, f"{mean:.1f}us")

    arena.close()
    print(f"\n{len(CHECKS)} checks passed")
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"FAIL  {exc}")
        sys.exit(1)
