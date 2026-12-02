#!/usr/bin/env python3
"""M11: a refused aim/power/fire says why, and the journal stays readable.

Run: python3 tests/m11_refusal.py

The live defect this pins down: the frame that first carries a new round is
still ``INTERLUDE`` and its ``turn`` is the tank that fired last, so a caller
that drives it is refused three times with ``{"ok": false}`` and no reason. The
ack now carries the game's phase and turn, and the server logs the same line at
most once per second per tank.

No sockets, no wall clock: ``Server.advance`` drives virtual time exactly as
the live loop does.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))

from tanktok.arena import Arena
from tanktok.wsserver import Client, ROLE_BRIDGE, Server

CHECKS: list[str] = []


def check(name: str, condition, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed{(': ' + detail) if detail else ''}")
    CHECKS.append(name)
    print(f"  PASS  {name}")


class Wire:
    """A bridge socket whose peer end only records bytes."""

    def __init__(self) -> None:
        self.sent = bytearray()
        self.client = Client(self, ("127.0.0.1", 0))
        self.client.role = ROLE_BRIDGE

    def send(self, data: bytes) -> int:
        self.sent += data
        return len(data)


def frames(raw: bytes):
    """Split server->client frames into (text payloads, leftover)."""
    out, i = [], 0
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
        if raw[i] == 0x81:
            out.append(raw[i + head:i + head + length])
        i += head + length
    return out, raw[i:]


def build():
    logs: list[str] = []
    arena = Arena(size=(110, 31))
    server = Server(arena, host="127.0.0.1", port=0, mode="two",
                    log=logs.append, token="", bridge_token="")
    server.clock = 0.0
    server._start_match("two")
    return server, arena, logs


def drive(server: Server, *commands: dict) -> list[dict]:
    wire = Wire()
    replies = []
    for command in commands:
        server._command(wire.client, json.dumps(command).encode("utf-8"))
        fs, _ = frames(bytes(wire.sent))
        wire.sent = bytearray()
        replies.extend(json.loads(f) for f in fs)
    return replies


def snapshot(arena: Arena) -> tuple:
    st = arena.state()
    battle = arena.battle
    return (st.get("round"), st.get("phase"), st.get("turn"),
            getattr(getattr(battle, "phase", None), "name", None))


def advance_to(server: Server, predicate, seconds: float = 20.0) -> bool:
    end = server.clock + seconds
    while server.clock < end:
        if predicate():
            return True
        server.advance(1 / 30.0)
    return predicate()


def main() -> int:
    # -- 1. the round-change frame refuses, and says so -----------------------
    server, arena, logs = build()
    last = snapshot(arena)
    edge = None
    for _ in range(30 * 80):
        server.advance(1 / 30.0)
        cur = snapshot(arena)
        if cur[0] != last[0]:
            edge = cur
            break
        last = cur
    check("a new round is announced while still INTERLUDE",
          edge is not None and edge[1] == "INTERLUDE", f"edge={edge}")
    replies = drive(server,
                    {"t": "aim", "i": edge[2], "a": 2},
                    {"t": "power", "i": edge[2], "p": 10},
                    {"t": "fire", "i": edge[2], "nonce": 1})
    check("aim/power/fire on that frame are refused", all(r["ok"] is False for r in replies))
    check("every refusal names a reason and the phase",
          [r.get("reason") for r in replies] == ["not-aiming"] * 3
          and [r.get("phase") for r in replies] == ["INTERLUDE"] * 3,
          f"{replies}")
    check("the ack carries the game's turn index, not a guess",
          [r.get("turn") for r in replies] == [edge[2]] * 3, f"{replies}")
    check("the server logs the same line", any(
        "control refused: aim" in line and "reason=not-aiming" in line
        and "phase=INTERLUDE" in line for line in logs), f"{logs[-3:]}")

    # -- 2. a deliberate fire during FLIGHT names the phase --------------------
    check("the game reaches AIMING",
          advance_to(server, lambda: arena.state().get("phase") == "AIMING"))
    turn = arena.state()["turn"]
    accepted = drive(server,
                     {"t": "aim", "i": turn, "a": 2},
                     {"t": "power", "i": turn, "p": 10},
                     {"t": "fire", "i": turn, "nonce": 2})
    check("the same commands are accepted while AIMING",
          all(r["ok"] is True for r in accepted), f"{accepted}")
    check("the shot leaves AIMING",
          advance_to(server, lambda: arena.state().get("phase") != "AIMING", seconds=10))
    phase = arena.state().get("phase")
    during = drive(server, {"t": "fire", "i": turn, "nonce": 3})
    check("a fire during the shot is refused with the phase",
          during[0]["ok"] is False and during[0]["reason"] == "not-aiming"
          and during[0]["phase"] == phase, f"phase={phase} ack={during}")

    # -- 3. wrong tank while aiming ------------------------------------------
    check("the game returns to AIMING",
          advance_to(server, lambda: arena.state().get("phase") == "AIMING", seconds=20))
    st = arena.state()
    other = 1 - int(st["turn"])
    wrong = drive(server, {"t": "aim", "i": other, "a": 2})
    check("driving the other tank says whose turn it is",
          wrong[0]["ok"] is False and wrong[0]["reason"] == "not-your-turn"
          and wrong[0]["phase"] == "AIMING" and wrong[0]["turn"] == st["turn"], f"{wrong}")

    # -- 4. paused -----------------------------------------------------------
    server.paused = True
    paused = drive(server, {"t": "fire", "i": int(st["turn"]), "nonce": 4})
    check("a paused game says 'paused'",
          paused[0]["ok"] is False and paused[0]["reason"] == "paused", f"{paused}")
    server.paused = False

    # -- 5. refusals are logged per client, the rest rolled up ----------------
    logs.clear()
    server.paused = True                 # both tanks refuse, so both can flood
    drive(server, *[{"t": "fire", "i": 0, "nonce": 10 + n} for n in range(5)])
    drive(server, *[{"t": "fire", "i": 1, "nonce": 20 + n} for n in range(5)])
    server.advance(1.1)                  # close both one-second windows
    server.paused = False
    lines = [line for line in logs if line.startswith("control refused:")]
    rollups = [line for line in logs if line.startswith("control: refused")]
    check("the first refusal from each client logs at once",
          len(lines) == 2, f"{lines}")
    check("the tank is named in the log line",
          any(" i=0 " in line for line in lines) and any(" i=1 " in line for line in lines),
          f"{lines}")
    check("each suppressed burst gets one rollup",
          len(rollups) == 2 and all("suppressed=4" in line for line in rollups),
          f"{rollups}")

    print(f"\n{len(CHECKS)} checks passed")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"FAIL  {exc}")
        sys.exit(1)
