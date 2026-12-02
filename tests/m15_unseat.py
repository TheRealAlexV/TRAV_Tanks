#!/usr/bin/env python3
"""M15 bench scope: a benched tank gets its bot back at the next turn, and the
bridge's stall watchdog can unseat a human outright.

Run: python3 tests/m15_unseat.py

An accepted ``aim`` benches that tank's bot for the turn. Before this, the bench
was sticky: the bot only returned when the turn index changed, so a game that
refused the human's fire left a tank nobody drove, for ever. Covers:
  1. the bench is scoped to its turn: a new turn start re-attaches the bot even
     when the phase never left AIMING;
  2. the ``unseat`` command from the bridge/bridge role re-attaches at once and
     forces the stalled turn forward;
  3. a viewer socket cannot unseat;
  4. an operator takeover seat is never handed to a bot behind the operator.

Exit 0 on success.
"""
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))

from tanktok.arena import Arena
from tanktok.wsserver import ROLE_OPERATOR, ROLE_VIEWER, Client, Server

CHECKS: list[str] = []


def check(name: str, condition, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed{(': ' + detail) if detail else ''}")
    CHECKS.append(name)
    print(f"  PASS  {name}")


class Wire:
    def __init__(self) -> None:
        self.sent = bytearray()
        self.client = Client(self, ("127.0.0.1", 0))

    def send(self, data) -> int:
        self.sent += data
        return len(data)


def frames(raw: bytes):
    out, i = [], 0
    while i + 2 <= len(raw):
        opcode = raw[i] & 0x0F
        length = raw[i + 1] & 0x7F
        head = 2
        if length == 126:
            if i + 4 > len(raw):
                break
            length = int.from_bytes(raw[i + 2:i + 4], "big")
            head = 4
        elif length == 127:
            if i + 10 > len(raw):
                break
            length = int.from_bytes(raw[i + 2:i + 10], "big")
            head = 10
        if i + head + length > len(raw):
            break
        out.append((opcode, raw[i + head:i + head + length]))
        i += head + length
    return out, raw[i:]


def build(mode: str = "two", bridge_token: str | None = None):
    logs: list[str] = []
    arena = Arena(size=(110, 31))
    server = Server(arena, host="127.0.0.1", port=0, mode=mode,
                    log=logs.append, token="", bridge_token=bridge_token)
    server.clock = 0.0
    server._start_match(mode)
    return server, arena, logs


def command(server: Server, wire: Wire, payload: dict) -> list[dict]:
    wire.sent.clear()
    server._command(wire.client, json.dumps(payload).encode("utf-8"))
    decoded, _ = frames(bytes(wire.sent))
    return [json.loads(body) for opcode, body in decoded if opcode == 0x1]


def advance_until(server: Server, predicate, limit: float, step: float = 0.1) -> bool:
    end = server.clock + limit
    while server.clock < end:
        if predicate():
            return True
        server.advance(step)
    return bool(predicate())


def aiming(server: Server) -> bool:
    return server.state_payload().get("phase") == "AIMING"


def test_bench_is_scoped_to_the_turn():
    print("\n1. a bench ends with its turn, not with the next phase change")
    server, arena, logs = build("two")
    check("both tanks start with a bot", server._bot_attached == [True, True])

    won = advance_until(server, lambda: aiming(server), 30)
    check("the first turn is AIMING", won, server.state_payload().get("phase"))
    tank = server.state_payload()["turn"]

    server._human_drive(tank)
    check("an accepted aim benches that tank", server._bot_attached[tank] is False)
    check("the bench records its turn", tank in server._bench_key)

    # The human never fires, so the game cannot advance on its own: this is the
    # frozen state. Force the turn forward (as the watchdog does) and check the
    # bench does not survive into the next turn.
    server._unstall()
    back = advance_until(server, lambda: server._bot_attached[tank] is True, 60)
    check("the next turn start re-attaches the bot", back, repr(logs[-4:]))
    check("the bench was logged as turn over",
          any(f"tank {tank} re-attached (turn over)" in l for l in logs), repr(logs[-4:]))


def test_unseat_command():
    print("\n2. the bridge can unseat a human and force the turn forward")
    server, arena, logs = build("two")
    wire = Wire()
    wire.client.role = ROLE_OPERATOR
    wire.client.operator = True
    advance_until(server, lambda: aiming(server), 30)
    tank = server.state_payload()["turn"]
    server._human_drive(tank)
    check("the tank is benched", server._bot_attached[tank] is False)

    acks = command(server, wire, {"t": "unseat", "i": tank})
    check("the unseat is acknowledged", any(a.get("cmd") == "unseat" and a.get("ok") for a in acks),
          repr(acks))
    check("the bot is back at once", server._bot_attached[tank] is True)
    check("the unseat is logged",
          any("re-attached (stall: human unseated)" in l for l in logs), repr(logs[-3:]))

    moved = advance_until(server, lambda: not aiming(server), 30)
    check("the stalled turn moves on", moved, server.state_payload().get("phase"))


def test_viewer_cannot_unseat():
    print("\n3. a viewer socket cannot unseat")
    server, arena, logs = build("two", bridge_token="bridge-secret")
    wire = Wire()
    wire.client.role = ROLE_VIEWER
    advance_until(server, lambda: aiming(server), 30)
    tank = server.state_payload()["turn"]
    server._human_drive(tank)
    acks = command(server, wire, {"t": "unseat", "i": tank})
    check("the viewer is refused", any(a.get("ok") is False for a in acks), repr(acks))
    check("the bench is untouched", server._bot_attached[tank] is False)


def test_operator_takeover_is_never_botted():
    print("\n4. an operator seat is never handed to a bot")
    server, arena, logs = build("two")
    advance_until(server, lambda: aiming(server), 30)
    tank = server.state_payload()["turn"]
    server.takeover = tank
    server._bot_attached[tank] = False
    wire = Wire()
    wire.client.role = ROLE_OPERATOR
    wire.client.operator = True
    acks = command(server, wire, {"t": "unseat", "i": tank})
    check("the unseat is refused while an operator holds the seat",
          any(a.get("ok") is False for a in acks), repr(acks))
    check("no bot was put behind the operator", server._bot_attached[tank] is False)


if __name__ == "__main__":
    try:
        test_bench_is_scoped_to_the_turn()
        test_unseat_command()
        test_viewer_cannot_unseat()
        test_operator_takeover_is_never_botted()
        print(f"\nOK: {len(CHECKS)} checks")
    except Exception:
        traceback.print_exc()
        print(f"\nFAILED after {len(CHECKS)} checks")
        sys.exit(1)
