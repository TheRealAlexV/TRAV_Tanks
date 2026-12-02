#!/usr/bin/env python3
"""Money Gun end to end on the game side: one real Arena, one real socket.

Run: python3 tests/m13_money_gun.py

The bridge sends ``{"t":"effect","kind":"heal","i":<tank>,"amount":1}`` for a
500-coin Money Gun (bridge/tests/moneygun.mjs pins that frame). This test feeds
that exact frame to a real ``Server`` + ``Arena`` and watches the real tank's
hearts: 2 -> 3, and no further. The second gun at 3/3 must be refused as
"full" without raising and without moving any other tank.

A socket cannot land a guaranteed hit, so the two-heart tank is forged the way
m8_wiring.py forges battle damage -- on the arena the server is really serving.

Stdlib only, no tty, no sleeps in the match loop.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))
sys.path.insert(0, str(ROOT / "tests"))

import m8_wiring  # noqa: E402  (its module import has no side effects)

WSClient = m8_wiring.WSClient
free_port = m8_wiring.free_port
start_server = m8_wiring.start_server
state_until = m8_wiring.state_until

# The frame the bridge sends for a Money Gun: one heart, to the gifter's tank.
MONEY_GUN_FRAME = {"t": "effect", "kind": "heal", "i": 0, "amount": 1}


def case_money_gun(server, c1, c2) -> str:
    st = state_until(c2, lambda s: s.get("phase") == "AIMING", 10.0)
    tank = server.arena.battle.world.tanks[0]
    other = server.arena.battle.world.tanks[1]
    assert st["tanks"][0]["hp"] == tank.max_hp == 3, "a fresh tank should be full"

    tank.hp = 2                                  # the hit a socket cannot land on demand
    other_hp = other.hp
    c1.send_json(MONEY_GUN_FRAME)
    reply = c1.recv_reply(5.0)
    assert reply["ok"] is True and reply["healed"] == 1, reply
    assert reply["hp"] == 3 and reply["max_hp"] == 3, reply
    assert tank.hp == 3, f"real tank hp after one Money Gun: {tank.hp}"
    assert reply["hp"] <= reply["max_hp"], "a heal never passes max_hp"

    st = state_until(c2, lambda s: s["tanks"][0]["hp"] == 3, 5.0)
    assert st["tanks"][0]["hp"] == 3, st["tanks"][0]

    # Second Money Gun at 3/3: refused "full", no error, no other heart moved.
    c1.send_json(MONEY_GUN_FRAME)
    reply = c1.recv_reply(5.0)
    assert reply["ok"] is False and reply["reason"] == "full", reply
    assert reply["healed"] == 0 and reply["hp"] == 3, reply
    assert tank.hp == 3, "the no-op heal must not touch the tank"
    assert other.hp == other_hp, "the other team's tank is untouched"

    st = c2.recv_state(5.0)
    assert st["tanks"][0]["hp"] == 3 and st["tanks"][1]["hp"] == other_hp, st["tanks"]
    return ("money gun: hp 2 -> 3 from amount 1 (never past max_hp 3); "
            "second gun at 3/3 refused 'full' and changed nothing")


def main() -> int:
    port = free_port()
    server, thread = start_server(port)
    c1 = WSClient("127.0.0.1", port, "/game?op=" + m8_wiring.TOKEN)
    c2 = WSClient("127.0.0.1", port)
    try:
        line = case_money_gun(server, c1, c2)
        print(f"  PASS  {line}")
        print("\n1/1 checks passed")
        return 0
    finally:
        c1.close()
        c2.close()
        server.running = False
        thread.join(timeout=3)
        try:
            server.arena.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
