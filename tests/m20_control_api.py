#!/usr/bin/env python3
"""M20 acceptance test: the control API as a contract.

Run: python3 tests/m20_control_api.py < /dev/null

Starts a real server on a free port (never 8090, never the production
instance) with the harness from ``tests/m9_operator.py``, and the real Node
bridge in a throwaway ledger directory for the seat case.  Drives everything
over the WebSocket with the stdlib client from ``tests/m2_panel.py``.

Covered, one printed PASS/FAIL line each:

  1. a command sent before ``auth``, and a command after a wrong token, is
     refused and leaves the server-owned state untouched;
  2. a viewer's ``seat``/``kick``/``credits``/``reset`` are each refused and
     leave the state untouched;
  3. a bridge socket cannot ``seat`` (operator-only verb), and an operator
     ``seat`` through the real bridge puts the viewer on the roster and into a
     turn;
  4. aim + power + fire for the seated viewer's turn is accepted, and the
     following state frames show the shot resolved;
  5. the documented behaviour of out-of-range aim and of the ``fire`` nonce,
     plus a real steering refusal (``paused``) that leaves the game running;
  6. ``effect kind=shell`` loads the named shell and ``selected_shell``
     reflects it; an unknown key is refused and leaves the shell in place;
  7. ``layout`` partial-merges panes, ignores unknown ids, refuses a
     non-boolean, and each 0x03 frame's ``layout`` matches the change;
  8. a 0x01 full frame's header is 120x33 landscape and 120x27 portrait, and
     portrait frames carry no alphanumeric cells.

Contract notes, so this test pins what the code documents rather than a
wish: a socket starts as a viewer and may always *read* ``state`` (docs/
CONTROL-API.md section 1-2).  Ledger verbs are operator-only and relayed to
the bridge; a bridge socket is not allowed to send them (section 2, section
6).  Steering is operator or bridge only, so the seated viewer's turn is
fired by the operator/bridge on the viewer's behalf (section 2, worked
example).  ``aim`` clamps the angle to 2..178 and ``fire`` ignores ``nonce``
(section 5); there is no refusal for either, so this test proves the
documented acceptance/clamp instead of inventing a refusal code.

No third-party packages.  Exit 0 on success.
"""
from __future__ import annotations

import json
import socket
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))
sys.path.insert(0, str(ROOT / "tests"))

from m2_panel import WSClient                                  # noqa: E402
from m9_operator import (                                       # noqa: E402
    BRIDGE_TOKEN, Harness, TOKEN, ask_state, recv_acks, recv_json,
    recv_state, wait_phase,
)

CELL = 14
LAND_COLS, LAND_ROWS = 120, 33
PORT_ROWS = 27
VIEWER = "m20-seated-viewer"
SHELL = "eventhorizon"
PANES = ("hud", "players", "notice", "shells", "rules")

CHECKS: list[str] = []
FAILURES: list[str] = []


def check(name: str, condition, detail: str = "") -> None:
    if condition:
        CHECKS.append(name)
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}{(': ' + detail) if detail else ''}")


def recv_full(client: WSClient, timeout: float = 8.0):
    """The next 0x01 frame as ``(cols, rows, records)``."""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError("no 0x01 full frame arrived in time")
        msg = client.recv_message(left)
        if msg is None:
            continue
        opcode, payload = msg
        if opcode == 0x2 and payload and payload[0] == 0x01:
            return payload[1], payload[2], payload[3:]


def recv_delta(client: WSClient, timeout: float = 2.0):
    """The next 0x02 delta's cell records, or None when none arrives."""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        msg = client.recv_message(left)
        if msg is None:
            return None
        opcode, payload = msg
        if opcode == 0x2 and payload and payload[0] == 0x02:
            return payload[1:]


def wait_state(client: WSClient, predicate, timeout: float = 10.0,
               what: str = "state"):
    """Read pushed 0x03 frames, without sleeping, until ``predicate`` holds."""
    deadline = time.monotonic() + timeout
    last = None
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError(f"{what} never matched; last={last!r}")
        last = recv_state(client, min(6.0, left))
        if predicate(last):
            return last


def eventually(predicate, timeout: float = 1.0, step: float = 0.01):
    """Poll a piece of in-process state for a short, bounded window."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return None


def frozen(state: dict) -> str:
    """A comparable snapshot that ignores one-off events and the clock."""
    copy = dict(state)
    for key in ("event", "now"):
        copy.pop(key, None)
    return json.dumps(copy, sort_keys=True, ensure_ascii=False)


def is_alnum(cp: int) -> bool:
    return (0x30 <= cp <= 0x39 or 0x41 <= cp <= 0x5A or 0x61 <= cp <= 0x7A
            or (cp >= 0x80 and chr(cp).isalnum()))


def alnum_cells(records: bytes) -> list:
    found = []
    for off in range(0, len(records) - CELL + 1, CELL):
        cp = int.from_bytes(records[off + 4:off + 8], "little")
        if is_alnum(cp):
            x = int.from_bytes(records[off:off + 2], "little")
            y = int.from_bytes(records[off + 2:off + 4], "little")
            found.append((x, y, chr(cp)))
    return found


def port_listening(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        sock.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def run_control_harness() -> None:
    """Items 1, 2, 5, 6, 7, 8 and the bridge-seat refusal, without a bridge."""
    h = Harness(token=TOKEN, bridge_token=BRIDGE_TOKEN)
    clients: list[WSClient] = []
    try:
        check("server listens on a throwaway port, not 8090",
              h.port != 8090, f"port={h.port}")

        op = h.client("/game?op=" + TOKEN)
        clients.append(op)
        op.send_json({"t": "pause"})
        reply = recv_json(op)
        check("operator pauses the arena for the frozen assertions",
              reply.get("ok") is True, repr(reply))

        # -- 1. auth before/after --------------------------------------
        viewer = h.client("/game")
        clients.append(viewer)
        before = frozen(ask_state(viewer))
        viewer.send_json({"t": "layout", "panes": {"hud": False}})
        reply = recv_json(viewer)
        check("a control command before auth is refused",
              reply.get("ok") is False and reply.get("reason") == "refused-auth"
              and reply.get("cmd") == "layout", repr(reply))
        check("the pre-auth refusal did not mutate state",
              frozen(ask_state(viewer)) == before)

        wrong = h.client("/game")
        clients.append(wrong)
        wrong.send_json({"t": "auth", "token": "not-the-token"})
        reply = recv_json(wrong)
        check("a wrong token authenticates as a viewer",
              reply.get("ok") is False and reply.get("operator") is False,
              repr(reply))
        wrong.send_json({"t": "layout", "panes": {"hud": False}})
        reply = recv_json(wrong)
        check("a command after a wrong token is refused",
              reply.get("ok") is False and reply.get("reason") == "refused-auth",
              repr(reply))
        check("the wrong-token refusal did not mutate state",
              frozen(ask_state(wrong)) == before)

        # -- 2. viewer ledger verbs ------------------------------------
        for verb, command in (
                ("seat", {"t": "seat", "user": "m20-nobody"}),
                ("kick", {"t": "kick", "user": "m20-nobody"}),
                ("credits", {"t": "credits", "user": "m20-nobody",
                             "amount": 5}),
                ("reset", {"t": "reset"})):
            viewer.send_json(command)
            reply = recv_json(viewer)
            check(f"viewer {verb} is refused with refused-auth",
                  reply.get("ok") is False
                  and reply.get("reason") == "refused-auth"
                  and reply.get("cmd") == verb, repr(reply))
            check(f"viewer {verb} does not mutate state",
                  frozen(ask_state(viewer)) == before)

        op.send_json({"t": "resume"})
        reply = recv_json(op)
        check("operator resumes the arena", reply.get("ok") is True, repr(reply))

        # -- a bridge socket may not seat ------------------------------
        bridge = h.client("/game")
        clients.append(bridge)
        bridge.send_json({"t": "auth", "role": "bridge",
                          "token": BRIDGE_TOKEN})
        reply = recv_json(bridge)
        check("a bridge socket authenticates",
              reply.get("ok") is True and reply.get("role") == "bridge",
              repr(reply))
        bridge.send_json({"t": "seat", "user": "m20-nobody"})
        reply = recv_json(bridge)
        check("a bridge socket may not send seat (operator-only verb)",
              reply.get("ok") is False and reply.get("reason") == "refused-auth"
              and reply.get("cmd") == "seat", repr(reply))

        # -- 5. steer: documented clamp, optional nonce, real refusal --
        state = wait_phase(bridge, {"AIMING"}, timeout=15)
        index = state["turn"]
        round_at = state["round"]
        bridge.send_json({"t": "aim", "i": index, "a": 999})
        bridge.send_json({"t": "power", "i": index, "p": 60})
        bridge.send_json({"t": "fire", "i": index})       # nonce omitted
        acks = recv_acks(bridge, 3)
        check("an out-of-range aim is accepted (documented clamp 2..178)",
              acks[0].get("ok") is True and acks[0].get("cmd") == "aim",
              repr(acks))
        tank = h.arena.battle.world.tanks[index]
        clamped = eventually(lambda: abs(float(tank.angle) - 178.0) < 1e-6)
        check("the out-of-range aim is clamped to 178",
              clamped is not None, f"angle={getattr(tank, 'angle', None)!r}")
        check("fire without a nonce is accepted (nonce is optional)",
              acks[2].get("ok") is True and acks[2].get("cmd") == "fire",
              repr(acks))
        wait_state(bridge,
                   lambda s: s.get("phase") != "AIMING"
                   or s.get("turn") != index or s.get("round") != round_at,
                   timeout=12, what="the first shot resolving")
        check("the state frames show the first shot resolved", True)

        state = wait_state(bridge,
                           lambda s: s.get("phase") == "AIMING"
                           and (s.get("round"), s.get("turn"))
                           != (round_at, index),
                           timeout=20, what="the next aiming turn")
        index2 = state["turn"]
        round2 = state["round"]
        bridge.send_json({"t": "aim", "i": index2, "a": 90})
        bridge.send_json({"t": "power", "i": index2, "p": 55})
        bridge.send_json({"t": "fire", "i": index2,
                          "nonce": {"not": "a string"}})
        acks = recv_acks(bridge, 3)
        check("fire with a bad nonce is accepted (the nonce is not validated)",
              acks[2].get("ok") is True and acks[2].get("cmd") == "fire",
              repr(acks))
        wait_state(bridge,
                   lambda s: s.get("phase") != "AIMING"
                   or s.get("turn") != index2 or s.get("round") != round2,
                   timeout=12, what="the second shot resolving")
        check("the state frames show the second shot resolved", True)

        # A steering refusal that *does* exist on the wire.  (The docs list
        # ``bad-index`` as a ``_control`` reason, but the ack is built by
        # ``_control_refusal`` and summarises to paused/not-aiming/not-your-turn,
        # so no reply ever carries ``bad-index``; see the task report.)
        op.send_json({"t": "pause"})
        recv_json(op)
        before = ask_state(op)
        bridge.send_json({"t": "aim", "i": before.get("turn", 0), "a": 90})
        reply = recv_json(bridge)
        check("steering while paused is refused with paused",
              reply.get("ok") is False and reply.get("reason") == "paused",
              repr(reply))
        after = ask_state(op)
        check("the paused refusal does not mutate state",
              (after.get("phase"), after.get("turn"), after.get("round"))
              == (before.get("phase"), before.get("turn"),
                  before.get("round")),
              repr((before.get("phase"), before.get("turn"),
                    after.get("phase"), after.get("turn"))))
        op.send_json({"t": "resume"})
        recv_json(op)
        check("the game is still running after the refusals",
              h.server.running and h.thread.is_alive())

        # -- 6. effect kind=shell --------------------------------------
        wait_phase(op, {"AIMING"}, timeout=15)
        op.send_json({"t": "pause"})
        recv_json(op)
        state = ask_state(op)
        index = state["turn"]
        op.send_json({"t": "effect", "kind": "shell", "i": index,
                      "key": SHELL})
        reply = recv_json(op)
        check("effect kind=shell loads the named shell",
              reply.get("ok") is True and reply.get("key") == SHELL
              and bool(reply.get("name")), repr(reply))
        state = ask_state(op)
        selected = state.get("selected_shell") or {}
        check("selected_shell reflects the loaded shell",
              selected.get("name") == reply.get("name")
              and state["tanks"][index]["ammo"] == SHELL,
              repr(selected))
        op.send_json({"t": "effect", "kind": "shell", "i": index,
                      "key": "not-a-real-shell"})
        reply = recv_json(op)
        check("an unknown shell key is refused with unknown-key",
              reply.get("ok") is False
              and reply.get("reason") == "unknown-key", repr(reply))
        state = ask_state(op)
        check("the unknown shell leaves the loaded shell in place",
              (state.get("selected_shell") or {}).get("name")
              == selected.get("name")
              and state["tanks"][index]["ammo"] == SHELL,
              repr(state.get("selected_shell")))
        op.send_json({"t": "resume"})
        recv_json(op)

        # -- 7. layout partial merge -----------------------------------
        op.send_json({"t": "layout", "panes": {"hud": False}})
        reply = recv_json(op)
        panes = (reply.get("layout") or {}).get("panes") or {}
        check("layout partial-merges the named pane",
              reply.get("ok") is True and panes.get("hud") is False,
              repr(reply))
        check("layout leaves the panes it did not name",
              all(panes.get(p) is True for p in PANES if p != "hud"),
              repr(panes))
        state = ask_state(op)
        check("the 0x03 layout block matches the first change",
              state.get("layout") == reply.get("layout"),
              repr(state.get("layout")))
        last = reply.get("layout")

        op.send_json({"t": "layout",
                      "panes": {"not-a-pane": False, "rules": False}})
        reply = recv_json(op)
        panes = (reply.get("layout") or {}).get("panes") or {}
        check("layout ignores an unknown pane id",
              reply.get("ok") is True and "not-a-pane" not in panes
              and panes.get("rules") is False and panes.get("hud") is False,
              repr(reply))
        state = ask_state(op)
        check("the 0x03 layout block matches the second change",
              state.get("layout") == reply.get("layout"),
              repr(state.get("layout")))
        last = reply.get("layout")

        op.send_json({"t": "layout", "panes": {"hud": "not-a-boolean"}})
        reply = recv_json(op)
        check("layout refuses a non-boolean pane value with bad-args",
              reply.get("ok") is False and reply.get("reason") == "bad-args",
              repr(reply))
        state = ask_state(op)
        check("the refused layout does not change a pane",
              state.get("layout") == last, repr(state.get("layout")))

        # -- 8. render modes -------------------------------------------
        land = h.client("/game?portrait=0")
        clients.append(land)
        cols, rows, records = recv_full(land)
        check("a landscape 0x01 frame is 120x33",
              (cols, rows) == (LAND_COLS, LAND_ROWS)
              and len(records) == cols * rows * CELL,
              f"{cols}x{rows}, {len(records) // CELL} cells")

        port = h.client("/game?portrait=1")
        clients.append(port)
        cols, rows, records = recv_full(port)
        check("a portrait 0x01 frame is 120x27",
              (cols, rows) == (LAND_COLS, PORT_ROWS)
              and len(records) == cols * rows * CELL,
              f"{cols}x{rows}, {len(records) // CELL} cells")
        bad = alnum_cells(records)
        check("portrait 0x01 frames carry no alphanumeric cells",
              not bad, f"{len(bad)} cells, first={bad[:3]}")
        delta = recv_delta(port, timeout=2.0)
        check("portrait binary frames carry no alphanumeric cells",
              delta is None or not alnum_cells(delta),
              repr(None if delta is None else alnum_cells(delta)[:3]))
    finally:
        for client in clients:
            client.close()
        h.stop()
    return h.port


def run_seat_harness() -> int:
    """Items 3 and 4: the real bridge seats a viewer, then the turn fires."""
    h = Harness(token=TOKEN, bridge_token=BRIDGE_TOKEN)
    clients: list[WSClient] = []
    try:
        h.start_bridge()
        op = h.client("/game?op=" + TOKEN)
        clients.append(op)

        op.send_json({"t": "seat", "user": VIEWER})
        reply = recv_json(op)
        team = (reply.get("detail") or {}).get("team")
        check("operator seat round-trips through the real bridge",
              reply.get("ok") is True and reply.get("cmd") == "seat"
              and team in ("A", "B"), repr(reply))

        op.send_json({"t": "credits", "user": VIEWER, "amount": 40,
                      "mode": "set"})
        reply = recv_json(op)
        check("operator credits the seated viewer",
              reply.get("ok") is True
              and (reply.get("detail") or {}).get("coins") == 40,
              repr(reply))

        team_index = 0 if team == "A" else 1
        state = wait_state(
            op,
            lambda s: any(v.get("id") == VIEWER and v.get("team") == team_index
                          and v.get("up") is True
                          for v in (s.get("viewers") or []))
            and (s.get("turn_viewer") or {}).get("id") == VIEWER,
            timeout=30, what="the seated viewer's turn")
        check("the state shows the viewer seated on the assigned team",
              any(v.get("id") == VIEWER and v.get("team") == team_index
                  and v.get("coins") == 40
                  for v in (state.get("viewers") or [])),
              repr(state.get("viewers")))
        check("the state shows the viewer holding a turn",
              (state.get("turn_viewer") or {}).get("id") == VIEWER
              and (state.get("turn_viewer") or {}).get("team") == team_index,
              repr(state.get("turn_viewer")))

        index = state["turn"]
        round_at = state["round"]
        op.send_json({"t": "aim", "i": index, "a": 90})
        op.send_json({"t": "power", "i": index, "p": 60})
        op.send_json({"t": "fire", "i": index, "nonce": "m20-seated"})
        acks = recv_acks(op, 3)
        check("aim/power/fire for the seated viewer's turn are accepted",
              [a.get("cmd") for a in acks] == ["aim", "power", "fire"]
              and all(a.get("ok") is True and a.get("i") == index
                      for a in acks), repr(acks))
        wait_state(op,
                   lambda s: s.get("phase") != "AIMING"
                   or s.get("turn") != index or s.get("round") != round_at,
                   timeout=12, what="the seated viewer's shot resolving")
        check("the state frames show the seated viewer's shot resolved", True)
    finally:
        for client in clients:
            client.close()
        h.stop()
    return h.port


def main() -> int:
    started = time.monotonic()
    ports: list[int] = []
    try:
        ports.append(run_control_harness())
        ports.append(run_seat_harness())
        for port in ports:
            check(f"port {port} is closed after cleanup",
                  not port_listening(port))
    except Exception:                                   # noqa: BLE001
        traceback.print_exc()
        print(f"\nFAIL after {time.monotonic() - started:.1f}s "
              f"({len(FAILURES)} failed checks)")
        return 1
    if FAILURES:
        print(f"\nFAIL: {len(FAILURES)} of {len(CHECKS) + len(FAILURES)} "
              f"checks in {time.monotonic() - started:.1f}s")
        return 1
    print(f"\nOK: {len(CHECKS)} checks in {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
