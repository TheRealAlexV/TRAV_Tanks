#!/usr/bin/env python3
"""M10 runtime test: the match keeps playing when nobody is watching.

Run: python3 tests/m10_runtime.py

No sockets, no wall clock: the server object is driven by ``Server.advance``, the
same path the live loop's step block uses, on a virtual clock.  Covers the four
runtime defects the pre-air review found:

  1. B2: with no bridge attached both tanks fire on their own and the round
     advances (the arena never shows a still frame);
  2. B2: a fire from the control path benches that tank's bot for the rest of the
     turn, the bot does not shoot again, and the hand-over is logged;
  3. B2: the seat is handed back to the bot when the turn ends;
  4. S4: after ``finished`` a fresh match starts by itself, ~8s later;
  5. S6: overlay keys stop painting the screen 5s after the last publish, and the
     clear is logged once, not once per frame.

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
from tanktok.wsserver import ROLE_OPERATOR, Client, Server

CHECKS: list[str] = []


def check(name: str, condition, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed{(': ' + detail) if detail else ''}")
    CHECKS.append(name)
    print(f"  PASS  {name}")


# -- harness ---------------------------------------------------------------
class Wire:
    """An operator socket whose peer end only records bytes.

    ``_reply`` writes a real unmasked text frame, so acks are decoded from the
    wire and not from an intercepted method: this is the contract B1 promises.
    """

    def __init__(self) -> None:
        self.sent = bytearray()
        self.client = Client(self, ("127.0.0.1", 0))
        self.client.role = ROLE_OPERATOR
        self.client.operator = True

    # the only socket verb the server uses on a healthy connection
    def send(self, data) -> int:
        self.sent += data
        return len(data)

    def acks(self) -> list[dict]:
        """Every queued text frame, decoded, then cleared."""
        frames, rest = _frames(bytes(self.sent))
        self.sent = bytearray(rest)
        return [json.loads(f) for f in frames]


def _frames(raw: bytes):
    """Split server->client frames into (payloads, leftover). Server frames are unmasked."""
    out, i = [], 0
    while i + 2 <= len(raw):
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
        if raw[i] == 0x81:                      # FIN + text
            out.append(raw[i + head:i + head + length])
        i += head + length
    return out, raw[i:]


def build(mode: str = "two"):
    logs: list[str] = []
    arena = Arena(size=(110, 31))
    server = Server(arena, host="127.0.0.1", port=0, mode=mode,
                    log=logs.append, token="", bridge_token="")
    server.clock = 0.0
    server._start_match(mode)
    return server, arena, logs


def send(server: Server, wire: Wire, command: dict) -> None:
    server._command(wire.client, json.dumps(command).encode("utf-8"))


def advance_until(server: Server, predicate, limit: float, step: float = 0.1) -> bool:
    """Step virtual time until ``predicate()`` is true. Returns whether it happened."""
    end = server.clock + limit
    while server.clock < end:
        if predicate():
            return True
        server.advance(step)
    return bool(predicate())


# -- 1. an empty stream still plays ----------------------------------------
def test_bots_play():
    print("\n1. with no bridge, both tanks fire and the round advances")
    server, arena, logs = build("two")
    try:
        check("a bot is seated on both tanks in two-team mode",
              server.state_payload()["bots"] == [True, True],
              repr(server.state_payload()["bots"]))
        fired = advance_until(server, lambda: all(b.shots > 0 for b in server._bots), 60)
        check("both tanks fired on their own within 60 virtual seconds", fired,
              repr([b.shots for b in server._bots]))
        moved_on = advance_until(
            server, lambda: (sum(server.state_payload()["wins"]) >= 1
                             or server.state_payload()["round"] >= 2), 120)
        state = server.state_payload()
        check("the round advanced with no viewer input", moved_on,
              f"round={state['round']} wins={state['wins']}")
    finally:
        arena.close()


# -- 2/3. hand-over --------------------------------------------------------
def test_hand_over():
    print("\n2. a bridge fire benches that tank's bot for the rest of the turn")
    server, arena, logs = build("two")
    try:
        wire = Wire()
        ready = advance_until(
            server, lambda: (server.state_payload()["phase"] == "AIMING"
                             and server.state_payload()["turn"] == 0), 60)
        check("tank 0 came up as the aiming tank", ready)

        before = server._bots[0].shots
        send(server, wire, {"t": "aim", "i": 0, "a": 92})
        send(server, wire, {"t": "fire", "i": 0})
        acks = wire.acks()
        check("aim and fire each answered one ack",
              [a.get("cmd") for a in acks] == ["aim", "fire"], repr(acks))
        check("the captured fire was accepted",
              all(a.get("ok") is True and a.get("i") == 0 for a in acks), repr(acks))

        check("tank 0's bot is detached at once",
              server.state_payload()["bots"] == [False, True],
              repr(server.state_payload()["bots"]))
        check("the hand-over is logged once",
              logs.count("bot: tank 0 detached (human took the seat)") == 1,
              repr([line for line in logs if line.startswith("bot:")]))

        server.advance(1.0)
        check("the bot did not fire a second shot for that turn",
              server._bots[0].shots == before,
              f"{before} -> {server._bots[0].shots}")

        print("\n3. the seat goes back to the bot when the turn ends")
        again = advance_until(
            server, lambda: (server.state_payload()["phase"] == "AIMING"
                             and server.state_payload()["turn"] == 0), 60)
        check("tank 0 came up for its next turn", again)
        check("tank 0's bot is re-attached",
              server.state_payload()["bots"][0] is True,
              repr(server.state_payload()["bots"]))
        check("the re-attach is logged once",
              logs.count("bot: tank 0 re-attached (turn over)") == 1,
              repr([line for line in logs if line.startswith("bot:")]))
    finally:
        arena.close()


# -- 4. no dead air after the match ---------------------------------------
def test_restart_after_finish():
    print("\n4. a finished match restarts by itself")
    server, arena, logs = build("two")
    try:
        done = advance_until(server, lambda: server.state_payload()["finished"], 400, 0.1)
        check("the match reached 'finished'", done)
        finished_at = server.clock

        server.advance(7.0)
        check("no restart while the result screen is still fresh",
              not any(line.startswith("match:") for line in logs),
              repr([line for line in logs if line.startswith("match:")]))

        restarted = advance_until(
            server, lambda: any(line.startswith("match:") for line in logs), 4.0, 0.25)
        check("a restart is logged within ~9s of 'finished'", restarted,
              f"waited {server.clock - finished_at:.1f}s")
        # The beat is measured from the frame the server first saw ``finished``,
        # which is at most one sampling step before this clock reading.
        check("the restart waited the 8s beat",
              7.8 <= server.clock - finished_at <= 9.2,
              f"{server.clock - finished_at:.2f}s")
        check("the restart log line is exact",
              "match: restarting after finished" in logs,
              repr([line for line in logs if line.startswith("match:")]))

        state = server.state_payload()
        check("the new match starts from a clean scoreboard",
              state["round"] == 1 and state["wins"] == [0, 0] and not state["finished"],
              f"round={state['round']} wins={state['wins']} finished={state['finished']}")
        check("both bots are back in their seats",
              state["bots"] == [True, True], repr(state["bots"]))
    finally:
        arena.close()


# -- 5. stale overlay ------------------------------------------------------
def test_overlay_expiry():
    print("\n5. overlay keys expire 5s after the last publish")
    server, arena, logs = build("two")
    try:
        wire = Wire()
        send(server, wire, {"t": "overlay",
                            "data": {"viewers": [{"name": "ALICE"}], "credits": 7}})
        state = server.state_payload()
        check("the overlay is merged into the state",
              state.get("credits") == 7 and state.get("viewers"),
              repr({k: state.get(k) for k in ("credits", "viewers")}))

        server.advance(4.0)
        state = server.state_payload()
        check("the overlay is still live before 5s", state.get("credits") == 7,
              repr(state.get("credits")))

        server.advance(2.0)
        state = server.state_payload()
        check("the overlay keys are gone after 6s of silence",
              "credits" not in state and "viewers" not in state,
              repr({k: state.get(k) for k in ("credits", "viewers")}))
        check("the clear is logged exactly once",
              logs.count("overlay: cleared after 5s of silence") == 1,
              repr([line for line in logs if line.startswith("overlay:")]))

        server.advance(5.0)
        server.state_payload()
        check("no repeat clear line on later frames",
              logs.count("overlay: cleared after 5s of silence") == 1,
              repr([line for line in logs if line.startswith("overlay:")]))
    finally:
        arena.close()


def main() -> int:
    try:
        test_bots_play()
        test_hand_over()
        test_restart_after_finish()
        test_overlay_expiry()
    except AssertionError as exc:
        print(f"\nFAIL: {exc}")
        return 1
    except Exception:
        traceback.print_exc()
        return 1
    print(f"\nOK: {len(CHECKS)} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
