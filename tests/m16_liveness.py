#!/usr/bin/env python3
"""M16 liveness test: the game survives a bridge crash, and never paints blind.

Run: python3 tests/m16_liveness.py

No sockets, no wall clock: ``Server.advance`` drives the same virtual clock the
live loop steps on. Covers the review findings:

  1. a human aim benches the bot; if the bridge then dies, the GAME re-attaches
     the bot and queues a skip by itself, with one log line naming tank, turn
     key and reason, and the match keeps running;
  2. that recovery does not fire in a normal bot-vs-bot round, while paused, or
     under operator takeover;
  3. a client connecting mid-scene-swap gets a FULL frame before any DELTA;
  4. a match restart clears operator takeover;
  5. a paused result screen still auto-restarts (and clears the pause).

Exit 0 on success.
"""
from __future__ import annotations

import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))

from tanktok import protocol
from tanktok.arena import Arena
from tanktok.wsserver import RESTART_DELAY, Client, Server

CHECKS: list[str] = []

def check(name: str, condition, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed{(': ' + detail) if detail else ''}")
    CHECKS.append(name)
    print(f"  PASS  {name}")

class Wire:
    """A peer socket that only records the bytes the server writes."""

    def __init__(self) -> None:
        self.sent = bytearray()

    def send(self, data) -> int:
        self.sent += data
        return len(data)

def frames(raw: bytes) -> list[tuple[int, bytes]]:
    """Split server->client frames into (opcode, payload); server frames are unmasked."""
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
    return out

def build(mode: str = "two"):
    logs: list[str] = []
    arena = Arena(size=(110, 31))
    server = Server(arena, host="127.0.0.1", port=0, mode=mode,
                    log=logs.append, token="", bridge_token="")
    server.clock = 0.0
    server._start_match(mode)
    for driver in server._bots:
        driver.cfg.min_delay = driver.cfg.max_delay = 0.05
    return server, arena, logs

def advance_until(server: Server, predicate, limit: float, step: float = 0.1) -> bool:
    end = server.clock + limit
    while server.clock < end:
        if predicate():
            return True
        server.advance(step)
    return bool(predicate())

def stalling(logs: list[str]) -> list[str]:
    return [line for line in logs if line.startswith("stall:")]

def waiting_turn(server: Server):
    state = server.state_payload()
    return state, (state["round"], state["turn"])

# -- 1. bridge death with a human benched ---------------------------------
def test_bridge_death_recovers():
    print("\n1. a dead bridge does not freeze a human-benched turn")
    server, _arena, logs = build()
    try:
        check("a turn comes up for the watchdog to guard",
              advance_until(server, lambda: server.state_payload()["phase"] == "AIMING", 20))
        state, key = waiting_turn(server)
        index = state["turn"]
        check("the turn's bot starts attached", server._bot_attached[index])
        server._human_drive(index)          # the last thing the bridge ever sends
        check("the human's aim benched the bot", not server._bot_attached[index])
        server.stall_bound = 1.0

        server.advance(0.5)
        check("the watchdog waits out the bound", not stalling(logs), repr(stalling(logs)))
        server.advance(1.0)
        recovered = stalling(logs)
        check("the game recovers by itself within one bound", len(recovered) == 1,
              repr(recovered))
        check("the line names tank, turn key and reason",
              f"stall: tank {index} turn {key}" in recovered[0]
              and "reason=no-control" in recovered[0], recovered[0])
        check("the bot is re-attached", server._bot_attached[index])

        server.advance(2.0)                 # same turn cannot recover twice
        check("recovery is idempotent", len(stalling(logs)) == 1, repr(stalling(logs)))
        moved = advance_until(
            server,
            lambda: (server.state_payload()["round"],
                     server.state_payload()["turn"]) != key,
            30)
        check("the match keeps running after the skip", moved,
              f"still on {key} after 30 virtual seconds")
    finally:
        server.arena.close()

# -- 2. the watchdog stays quiet when it should ----------------------------
def test_quiet_cases():
    print("\n2. no false recovery in normal play, while paused or taken over")
    server, _arena, logs = build()
    try:
        server.stall_bound = 0.2
        played = advance_until(server, lambda: all(b.shots > 0 for b in server._bots), 60)
        check("both bots played normally", played)
        check("bot-vs-bot never trips the watchdog", not stalling(logs), repr(stalling(logs)))

        state, _key = waiting_turn(server)
        index = state["turn"]
        server._human_drive(index)
        server.paused = True
        server.advance(5.0)
        check("paused never trips the watchdog", not stalling(logs), repr(stalling(logs)))
        check("the paused turn is untouched", not server._bot_attached[index])

        server.paused = False
        server._human_drive(index)
        server.takeover = index
        server.advance(5.0)
        check("operator takeover never trips the watchdog", not stalling(logs),
              repr(stalling(logs)))
        check("the taken-over turn is untouched", not server._bot_attached[index])
        server.takeover = None
    finally:
        server.arena.close()

# -- 2b. single team: no bot to re-arm, but the skip still recovers -------
def test_single_mode_recovers():
    print("\n2b. a human-driven single-team turn recovers with a skip, no bot seat")
    server, _arena, logs = build("single")
    try:
        check("a single-team turn comes up",
              advance_until(server, lambda: server.state_payload()["phase"] == "AIMING", 20))
        index = server.state_payload()["turn"]
        check("the human's aim is accepted",
              server._control({"t": "aim", "i": index, "a": 45, "p": 50}))
        server.stall_bound = 1.0
        server.advance(2.0)
        recovered = stalling(logs)
        check("the game queues a skip without a bot seat",
              len(recovered) == 1 and "no bot seat" in recovered[0], repr(recovered))
        check("the single-team match moves on",
              server.state_payload()["turn"] != index or
              server.state_payload()["phase"] != "AIMING")
    finally:
        server.arena.close()

# -- 2c. refusal log is bounded, not silenced ------------------------------
def test_refusal_throttle():
    print("\n2c. a refusal flood logs once, rolls up the rest, never hides a peer")
    server, _arena, logs = build()
    try:
        server.paused = True
        flooder = Client(Wire(), ("127.0.0.1", 1))
        peer = Client(Wire(), ("127.0.0.1", 2))
        for _ in range(50):
            server._control({"t": "aim", "i": 0, "a": 45, "p": 50}, flooder)
        details = [line for line in logs if line.startswith("control refused:")]
        check("one client floods and gets exactly one detail line",
              len(details) == 1, repr(details))
        server._control({"t": "fire", "i": 1, "p": 50}, peer)
        details = [line for line in logs if line.startswith("control refused:")]
        check("a distinct client is not throttled by the flood",
              len(details) == 2, repr(details))
        server.advance(1.1)                 # close the window
        rollups = [line for line in logs if line.startswith("control: refused")]
        check("the suppressed count is rolled up once",
              len(rollups) == 1 and "suppressed=49" in rollups[0], repr(rollups))
    finally:
        server.arena.close()

# -- 3. full frame before any delta ---------------------------------------
def test_full_frame_first():
    print("\n3. a client connecting mid-scene-swap gets FULL before DELTA")
    server, arena, logs = build()
    try:
        arena.step(1)                       # build screen.back
        arena.io.drain()
        wire = Wire()
        client = Client(wire, ("127.0.0.1", 0))
        client.ws = client.ready = True
        client.needs_full = True
        server.clients.append(client)

        real = protocol.pack_cells
        protocol.pack_cells = lambda _cells: (_ for _ in ()).throw(ValueError("screen not built"))
        try:
            sent = server._snapshot(client)
        finally:
            protocol.pack_cells = real
        check("a mid-swap snapshot is deferred", not sent and client.needs_full)
        check("no frame is painted blind", not wire.sent)

        payload = protocol.pack_cells(arena.app.screen.back)
        cols, rows = arena.io.size()
        arena.io.frames.append((cols, rows, False, payload))
        server._drain_frames()
        got = frames(bytes(wire.sent))
        kinds = [msg[0] for _opcode, msg in got]
        check("the first protocol frame is FULL",
              kinds and kinds[0] == protocol.FULL, repr(kinds))
        check("the delta follows the full frame",
              protocol.DELTA in kinds, repr(kinds))
        check("the client is no longer waiting for a full frame", not client.needs_full)
        check("the deferral was logged", any("snapshot deferred" in line for line in logs))
    finally:
        server.arena.close()

# -- 4. takeover does not survive a restart -------------------------------
def test_takeover_cleared():
    print("\n4. a match restart clears operator takeover")
    server, _arena, logs = build()
    try:
        server.takeover = 1
        server._start_match("two")
        check("takeover is cleared", server.takeover is None)
        check("the clear is logged",
              any("takeover: cleared on match start (tank 1)" in line for line in logs),
              repr([line for line in logs if "takeover:" in line]))
    finally:
        server.arena.close()

# -- 5. a paused result screen still restarts -----------------------------
def test_paused_result_restarts():
    print("\n5. a paused result screen is not dead air")
    server, _arena, logs = build()
    try:
        finished = advance_until(server, lambda: server.state_payload()["finished"], 600, 0.2)
        check("the match reached 'finished'", finished)
        server.paused = True
        server.advance(RESTART_DELAY + 3.0)
        check("a paused finished match still restarts",
              not server.state_payload()["finished"])
        check("the restart cleared the pause", server.paused is False)
        check("the paused restart is logged",
              any("restarting after finished while paused" in line for line in logs),
              repr([line for line in logs if "restarting" in line]))
    finally:
        server.arena.close()

# -- 6. the game watchdog is a last resort, above a rose-extended turn ------
def test_stall_bound_allows_roses():
    print("\n6. a rose-extended (35s+) human turn is not botted")
    from tanktok.wsserver import STALL_BOUND
    check("the default bound clears the bridge's 60s rose-extended turn",
          STALL_BOUND >= 90, f"STALL_BOUND={STALL_BOUND}")
    server, _arena, logs = build()
    try:
        check("a turn comes up",
              advance_until(server, lambda: server.state_payload()["phase"] == "AIMING", 20))
        index = server.state_payload()["turn"]
        server._human_drive(index)
        check("the human's aim benched the bot", not server._bot_attached[index])
        server.advance(35.0)               # paid 5 Roses, still thinking
        check("no bot takeover at 35s", not stalling(logs), repr(stalling(logs)))
        check("the human keeps the tank", not server._bot_attached[index])
    finally:
        server.arena.close()

# -- 7. an operator socket drop releases takeover ---------------------------
def test_operator_drop_releases_takeover():
    print("\n7. closing the operator console releases takeover")
    server, _arena, logs = build()
    left, right = socket.socketpair()
    try:
        client = Client(left, ("127.0.0.1", 65001))
        server._set_role(client, "operator")
        server.clients.append(client)
        check("takeover accepted",
              server._operate(client, "takeover", {"i": 0}).get("ok") is True)
        check("takeover is held", server.takeover == 0)
        server._drop(client, "operator closed the console")
        check("takeover released with the socket", server.takeover is None)
        check("the log names the tank",
              any("released on operator socket drop (tank 0)" in line for line in logs),
              repr(logs[-4:]))
    finally:
        try:
            right.close()
        except OSError:
            pass
        server.arena.close()

def main() -> int:
    print("M16 liveness")
    for test in (test_bridge_death_recovers, test_quiet_cases, test_single_mode_recovers,
                 test_refusal_throttle, test_full_frame_first, test_takeover_cleared,
                 test_paused_result_restarts, test_stall_bound_allows_roses,
                 test_operator_drop_releases_takeover):
        test()
    print(f"\nOK: {len(CHECKS)} checks")
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"\nFAIL: {exc}")
        sys.exit(1)
