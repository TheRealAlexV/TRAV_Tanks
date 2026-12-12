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
     portrait frames carry no alphanumeric cells;
  9. the runtime controls: a viewer is refused ``bots``/``botcfg``/``match`` and
     ``layout.demo``; ``bots off`` stops bot fire and survives a rebuild;
     ``botcfg`` validates by field and reaches a live driver; ``match`` refuses
     mid-round and stages hp/rounds/wind for the next round; a live frame carries
     non-absent wind; ``layout.demo`` sets ``demo:true`` in the 0x03 frame;
  10. ``rules``: an operator replace lands in the next ``0x03`` frame, a viewer
      is refused, every invalid shape refuses the whole command with nothing
      applied, an empty list is accepted, and the list is persisted under the
      ``TANKTOK_RULES_FILE`` temp path.
  11. ``diag``/``stream``: a bridge diag frame reaches an operator and not a
      viewer, a malformed one is dropped without closing the bridge, the
      history query honours every filter against a seeded sqlite, a missing
      database answers ``no-history``, a viewer is refused, and a ``stream``
      selection relays and lands in ``diag_stream``.
  12. ``pricing``: the test-economy switch.  A viewer is refused; an unknown
      mode is refused with ``bad-field:mode`` and changes nothing; an operator
      switch relays to the bridge, comes back to the operator, and the next
      ``0x03`` reports ``pricing.mode`` as ``flat1``.
  13. ``sim``: the event simulator.  Only the operator may send one; each event
      action answers ``ok`` and becomes a real envelope (a simulated gift is
      ``applied`` with ``detail.sim`` on its diag row); ``fill`` seats N with 10
      credits and ``fill team=any`` balances the sides; ``fill count`` 0/41/
      non-numeric refuses with nobody seated; ``clear`` removes every ``sim-``
      viewer and leaves a real one; a simulated chat fires for the controller
      and is ``ignored/not-controller`` for anyone else; the 0x03 frame carries
      ``sim {enabled, fake_viewers}``.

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

import http.client
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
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
from tanktok.arena import Arena                                 # noqa: E402
from tanktok import operator as opauth                          # noqa: E402
from tanktok.wsserver import Server                             # noqa: E402
from tanks.scenes.rounds import RoundResultScene                # noqa: E402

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


def recv_text(client: WSClient, timeout: float = 3.0):
    """The next text JSON object, skipping binary frames; None on timeout."""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        msg = client.recv_message(left)
        if msg is None:
            continue
        opcode, payload = msg
        if opcode != 0x1:
            continue
        try:
            return json.loads(payload.decode("utf-8"))
        except ValueError:
            continue

def recv_diag(client: WSClient, timeout: float = 3.0):
    """The next live diag push, or None."""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        obj = recv_text(client, left)
        if obj is None:
            return None
        if obj.get("t") == "diag" and obj.get("live") is True:
            return obj

def recv_stream(client: WSClient, timeout: float = 3.0):
    """The next ``t:"stream"`` frame, or None."""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        obj = recv_text(client, left)
        if obj is None:
            return None
        if obj.get("t") == "stream":
            return obj


def recv_pricing(client: WSClient, timeout: float = 3.0):
    """The next ``t:"pricing"`` frame, or None."""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        obj = recv_text(client, left)
        if obj is None:
            return None
        if obj.get("t") == "pricing":
            return obj

def recv_sim(client: WSClient, timeout: float = 6.0):
    """The next ``t:"sim"`` answer, skipping every other text frame."""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError("no sim answer arrived in time")
        obj = recv_text(client, left)
        if obj is None:
            continue
        if obj.get("t") == "sim":
            return obj

def recv_until(client: WSClient, predicate, timeout: float = 8.0):
    """The first text frame that matches ``predicate``; others are dropped."""
    deadline = time.monotonic() + timeout
    seen = []
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError(f"no matching frame in time; saw {seen[-6:]!r}")
        obj = recv_text(client, left)
        if obj is None:
            continue
        seen.append(obj.get("t") or ("state" if "phase" in obj else "?"))
        if predicate(obj):
            return obj

def diag_query(client: WSClient, filters: dict, qid: str, timeout: float = 6.0):
    """Send one history query and return the reply carrying its id."""
    command = {"t": "diag", "id": qid}
    command.update(filters)
    client.send_json(command)
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError(f"diag reply {qid} never arrived")
        obj = recv_text(client, left)
        if obj is None:
            continue
        if (obj.get("t") == "diag" and obj.get("id") == qid
                and "ok" in obj and obj.get("live") is not True):
            return obj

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


def control_slice(state: dict) -> dict:
    """The operator runtime-control keys, for a refusal that must not mutate them."""
    return {key: state.get(key) for key in
            ("bots_on", "bot_cfg", "match_cfg", "layout")}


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
        # The frame carries the live aim/power from the same slot fire resolves.
        bridge.send_json({"t": "aim", "i": index, "a": 45})
        bridge.send_json({"t": "power", "i": index, "p": 70})
        recv_acks(bridge, 2)
        state = wait_state(bridge,
                           lambda s: s.get("aim") == 45 and s.get("power") == 70,
                           timeout=6, what="aim/power in a frame")
        check("the frame carries the live aim and power (45/70)",
              state.get("aim") == 45 and state.get("power") == 70,
              repr((state.get("aim"), state.get("power"))))
        bridge.send_json({"t": "aim", "i": index, "a": 999})
        recv_acks(bridge, 1)
        state = wait_state(bridge, lambda s: s.get("aim") == 178,
                           timeout=6, what="the clamped aim in a frame")
        check("the frame reports the clamped aim (178)",
              state.get("aim") == 178, repr(state.get("aim")))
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

        # -- 7b. runtime controls: bots, botcfg, match, layout.demo -----
        # Pause so a bot cannot change hp between the two frozen snapshots.
        op.send_json({"t": "pause"})
        recv_json(op)

        # A fresh viewer: an idle socket has a backlog of older 0x03 frames, and
        # ``ask_state`` would compare two different snapshots rather than a mutation.
        probe = h.client("/game")
        clients.append(probe)

        for verb, command in (
                ("bots", {"t": "bots", "on": False}),
                ("botcfg", {"t": "botcfg", "error_deg": 2}),
                ("match", {"t": "match", "hp": 4})):
            snapshot = control_slice(ask_state(probe))
            probe.send_json(command)
            reply = recv_json(probe)
            check(f"viewer {verb} is refused with refused-auth",
                  reply.get("ok") is False and reply.get("reason") == "refused-auth"
                  and reply.get("cmd") == verb, repr(reply))
            check(f"viewer {verb} does not mutate its controls",
                  control_slice(ask_state(probe)) == snapshot, repr(reply))

        snapshot = control_slice(ask_state(probe))
        probe.send_json({"t": "layout", "demo": True})
        reply = recv_json(probe)
        check("viewer layout.demo is refused with refused-auth",
              reply.get("ok") is False and reply.get("reason") == "refused-auth"
              and reply.get("cmd") == "layout", repr(reply))
        check("viewer layout.demo does not mutate its controls",
              control_slice(ask_state(probe)) == snapshot, repr(reply))

        # Wind is on by default now: a live frame must carry it.
        state = ask_state(op)
        check("the 0x03 frame carries wind while a world exists",
              "wind" in state and isinstance(state.get("wind"), int),
              repr(state.get("wind")))

        # bots on/off reaches the frame.
        op.send_json({"t": "bots", "on": False})
        reply = recv_json(op)
        state = ask_state(op)
        check("bots off is acknowledged and reaches the frame",
              reply.get("ok") is True and reply.get("bots_on") is False
              and state.get("bots_on") is False, repr((reply, state.get("bots_on"))))
        op.send_json({"t": "bots", "on": True})
        reply = recv_json(op)
        state = ask_state(op)
        check("bots on is acknowledged and reaches the frame",
              reply.get("ok") is True and reply.get("bots_on") is True
              and state.get("bots_on") is True, repr((reply, state.get("bots_on"))))

        # botcfg: a bad field is refused by name and nothing is applied.
        before_cfg = dict(ask_state(op).get("bot_cfg") or {})
        op.send_json({"t": "botcfg", "delay_min": 2, "error_deg": 99})
        reply = recv_json(op)
        check("botcfg refuses an out-of-range field by name",
              reply.get("ok") is False
              and "error_deg" in (reply.get("reason") or "")
              and reply.get("field") == "error_deg", repr(reply))
        check("a refused botcfg does not partially apply",
              dict(ask_state(op).get("bot_cfg") or {}) == before_cfg,
              repr(ask_state(op).get("bot_cfg")))
        op.send_json({"t": "botcfg", "error_deg": 2.5,
                      "delay_min": 1, "delay_max": 2})
        reply = recv_json(op)
        cfg = ask_state(op).get("bot_cfg") or {}
        check("botcfg merges valid fields and the frame reflects them",
              reply.get("ok") is True and cfg.get("error_deg") == 2.5
              and cfg.get("delay_min") == 1 and cfg.get("delay_max") == 2,
              repr(cfg))

        # match: refused mid-flight, staged between rounds.
        op.send_json({"t": "match", "hp": 5})
        reply = recv_json(op)
        check("match is refused while a round is in flight",
              reply.get("ok") is False and reply.get("reason") == "round-in-progress",
              repr(reply))
        # The real between-rounds state, as m9 uses for ``mode``: a result scene
        # on top, so no live battle is being cut.
        result = RoundResultScene(h.arena.app, h.arena.battle)
        h.arena.app.stack.append(result)
        op.send_json({"t": "match", "hp": 4, "rounds_to_win": 3, "wind": "off"})
        reply = recv_json(op)
        session = h.arena.session
        check("match is accepted between rounds and says it applies next round",
              reply.get("ok") is True and reply.get("applied") == "next-round",
              repr(reply))
        check("match stages hp on the session for the next round",
              [p.hp for p in session.config.players] == [4, 4],
              repr([p.hp for p in session.config.players]))
        check("match stages rounds_to_win and wind for the next round",
              session.config.target == 3 and session.wind_override == 0.0,
              f"target={session.config.target} wind={session.wind_override}")
        check("match_cfg is present in the 0x03 frame",
              ask_state(op).get("match_cfg")
              == {"hp": 4, "rounds_to_win": 3, "wind_mode": "off"},
              repr(ask_state(op).get("match_cfg")))
        between = ask_state(op)
        check("aim and power are omitted between rounds",
              "aim" not in between and "power" not in between,
              repr({k: between.get(k) for k in ("aim", "power")}))
        h.arena.app.stack.remove(result)

        # layout.demo: one switch, the frame carries demo:true.
        op.send_json({"t": "layout", "demo": True})
        reply = recv_json(op)
        check("layout.demo toggles the demo flag",
              reply.get("ok") is True
              and (reply.get("layout") or {}).get("demo") is True, repr(reply))
        check("layout.demo puts demo:true in the 0x03 frame",
              (ask_state(op).get("layout") or {}).get("demo") is True,
              repr(ask_state(op).get("layout")))
        op.send_json({"t": "layout", "demo": False})
        recv_json(op)

        op.send_json({"t": "resume"})
        recv_json(op)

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


def run_runtime_harness() -> None:
    """Bots on/off, live botcfg and next-round match staging on a fixed clock.

    Runs in-process (no socket thread) so ``Server.advance`` controls time exactly:
    a bot that would fire in 3-7 real seconds fires in virtual seconds here.
    """
    logs: list[str] = []
    arena = Arena(size=(120, 33))
    server = Server(arena, host="127.0.0.1", port=0, mode="two",
                    log=logs.append, token=TOKEN, bridge_token=BRIDGE_TOKEN)
    server.clock = 0.0
    server._start_match("two")
    try:
        # bots off: no bot may aim or fire, and a stalled turn must not skip.
        reply = server._operate(None, "bots", {"t": "bots", "on": False})
        check("bots off is acknowledged",
              reply.get("ok") is True and reply.get("bots_on") is False, repr(reply))
        before = [driver.shots for driver in server._bots]
        server.advance(10.0)
        after = [driver.shots for driver in server._bots]
        check("bots off stops every bot from firing", after == before,
              f"shots {before} -> {after}")
        check("bots off leaves the turn stalled rather than skipping it",
              arena.state().get("phase") == "AIMING", arena.state().get("phase"))

        # a round rebuild / new match must not silently re-enable bots.
        server._start_match("two")
        check("a new match does not silently turn bots back on",
              server.bots_on is False
              and all(attached is False for attached in server._bot_attached),
              repr(server._bot_attached))

        # bots on: a bot acts again.
        reply = server._operate(None, "bots", {"t": "bots", "on": True})
        check("bots on is acknowledged",
              reply.get("ok") is True and reply.get("bots_on") is True, repr(reply))
        server.advance(10.0)
        resumed = [driver.shots for driver in server._bots]
        check("bots on lets a bot fire again", any(shots > 0 for shots in resumed),
              repr(resumed))

        # botcfg: valid partial merge reaches an existing driver on its next turn.
        reply = server._operate(None, "botcfg", {
            "t": "botcfg", "error_deg": 1.5, "delay_min": 0.5,
            "delay_max": 1.0, "skill_min": 0.9, "skill_max": 2.0})
        check("botcfg merges valid fields and is acknowledged",
              reply.get("ok") is True, repr(reply))
        existing = server._bots[0].cfg
        check("botcfg reaches an existing bot instance live",
              existing.error_deg == 1.5 and existing.min_delay == 0.5
              and existing.max_delay == 1.0
              and existing.skill_range == (0.9, 2.0), repr(existing))
        fired_before = sum(driver.shots for driver in server._bots)
        server.advance(9.0)
        fired_after = sum(driver.shots for driver in server._bots)
        check("the tuned delay takes effect on the next bot turn",
              fired_after > fired_before, f"shots {fired_before} -> {fired_after}")

        # botcfg: one bad field refuses the whole command, no partial apply.
        prior = dict(server.bot_cfg)
        prior_driver = server._bots[0].cfg.power_jitter
        reply = server._operate(None, "botcfg", {
            "t": "botcfg", "delay_min": 2.0, "power_jitter": 99})
        check("botcfg refuses an out-of-range field by name",
              reply.get("ok") is False
              and "power_jitter" in (reply.get("reason") or "")
              and reply.get("field") == "power_jitter", repr(reply))
        check("a refused botcfg does not partially apply",
              server.bot_cfg == prior, repr(server.bot_cfg))
        check("a refused botcfg leaves the live driver untouched",
              server._bots[0].cfg.power_jitter == prior_driver,
              repr(server._bots[0].cfg.power_jitter))

        # match: refused with a live battle, staged for the next round.
        reply = server._operate(None, "match", {"t": "match", "hp": 5})
        check("match is refused while a round is in flight",
              reply.get("ok") is False and reply.get("reason") == "round-in-progress",
              repr(reply))
        # Put a non-battle scene on top: the real between-rounds state.
        battle = arena.battle
        placeholder = object()
        arena.app.stack.append(placeholder)
        try:
            reply = server._operate(None, "match", {
                "t": "match", "hp": 4, "rounds_to_win": 3, "wind": "off"})
            check("match is accepted between rounds and says it applies next round",
                  reply.get("ok") is True and reply.get("applied") == "next-round",
                  repr(reply))
            check("match stages hp on the session for the next round",
                  [p.hp for p in arena.session.config.players] == [4, 4],
                  repr([p.hp for p in arena.session.config.players]))
            check("match stages rounds_to_win and wind for the next round",
                  arena.session.config.target == 3
                  and arena.session.wind_override == 0.0,
                  f"target={arena.session.config.target} "
                  f"wind={arena.session.wind_override}")
            check("match refuses a bad field by name",
                  server._operate(None, "match", {"t": "match", "hp": 9})
                  .get("reason") == "bad-field:hp",
                  repr(server._operate(None, "match", {"hp": 9})))
        finally:
            arena.app.stack.remove(placeholder)
        check("the battle scene is still on top after staging",
              arena.app.stack[-1] is battle,
              type(arena.app.stack[-1]).__name__)
    finally:
        arena.close()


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


def run_sim_harness() -> int:
    """Items 12-16: the event simulator, with no TikTok anywhere.

    Every action becomes a real envelope inside the bridge, so the ledger, the
    turn engine and the diagnostics rows are the ones a live frame makes. Only
    the operator may send one.
    """
    h = Harness(token=TOKEN, bridge_token=BRIDGE_TOKEN)
    clients: list[WSClient] = []
    try:
        h.start_bridge()
        op = h.client("/game?op=" + TOKEN)
        clients.append(op)
        viewer = h.client("/game")
        clients.append(viewer)

        state = ask_state(op)
        sim = state.get("sim")
        check("0x03 carries the simulator block, two fields only",
              isinstance(sim, dict) and set(sim) == {"enabled", "fake_viewers"}
              and sim.get("enabled") is True and sim.get("fake_viewers") == 0,
              repr(sim))

        viewer.send_json({"t": "sim", "action": "join", "user": "eve"})
        reply = recv_json(viewer)
        check("a viewer's sim action is refused-auth",
              reply.get("ok") is False and reply.get("reason") == "refused-auth",
              repr(reply))

        # -- bad counts refuse with no partial effect -------------------
        for bad in (0, 41, "abc"):
            op.send_json({"t": "sim", "action": "fill", "count": bad,
                          "team": "any", "prefix": "bad"})
            reply = recv_sim(op)
            check(f"fill count={bad!r} is refused, bad-field:count",
                  reply.get("ok") is False
                  and reply.get("reason") == "bad-field:count", repr(reply))
        state = ask_state(op)
        check("a refused fill seats nobody",
              state.get("sim", {}).get("fake_viewers") == 0
              and not any(str(v.get("id", "")).startswith("sim-")
                          for v in (state.get("viewers") or [])),
              repr(state.get("viewers")))

        # -- fill -------------------------------------------------------
        op.send_json({"t": "sim", "action": "fill", "count": 6,
                      "team": "any", "prefix": "m20"})
        reply = recv_sim(op)
        seated = reply.get("seated") or []
        check("fill seats six with ids, names and teams",
              reply.get("ok") is True and reply.get("count") == 6
              and [s.get("id") for s in seated]
              == [f"sim-m20-{i}" for i in range(1, 7)]
              and all(isinstance(s.get("name"), str) and s.get("name")
                      for s in seated)
              and all(s.get("team") in ("A", "B") for s in seated),
              repr(reply))
        state = ask_state(op)
        sim_viewers = [v for v in (state.get("viewers") or [])
                       if str(v.get("id", "")).startswith("sim-")]
        check("the filled viewers are on the roster with 10 credits",
              len(sim_viewers) == 6
              and all(v.get("credits") == 10 for v in sim_viewers),
              repr(sim_viewers))
        check("fill team=any is balanced, three a side",
              [v.get("team") for v in sim_viewers].count(0) == 3
              and [v.get("team") for v in sim_viewers].count(1) == 3,
              repr([v.get("team") for v in sim_viewers]))
        check("the state counts the fake viewers",
              state.get("sim", {}).get("fake_viewers") == 6,
              repr(state.get("sim")))

        op.send_json({"t": "sim", "action": "clear"})
        reply = recv_sim(op)
        state = ask_state(op)
        check("clear removes every simulated viewer",
              reply.get("ok") is True and reply.get("removed") == 6
              and state.get("sim", {}).get("fake_viewers") == 0
              and not any(str(v.get("id", "")).startswith("sim-")
                          for v in (state.get("viewers") or [])),
              f"reply={reply!r} sim={state.get('sim')!r}")

        # A real viewer, seated with no credits so no simulated turn can pick
        # them as controller; clear must leave them alone.
        op.send_json({"t": "seat", "user": VIEWER})
        reply = recv_until(op, lambda o: o.get("cmd") == "seat")
        op.send_json({"t": "credits", "user": VIEWER, "amount": 0,
                      "mode": "set"})
        recv_until(op, lambda o: o.get("cmd") == "credits")
        check("the real viewer is seated alongside the simulator",
              reply.get("ok") is True, repr(reply))

        # -- every event action answers ok ------------------------------
        actions = [
            {"action": "gift", "user": "alice", "gift": "Rose",
             "giftId": 5655, "coins": 1, "repeat": 1},
            {"action": "chat", "user": "alice", "text": "hello"},
            {"action": "like", "user": "alice", "count": 100},
            {"action": "follow", "user": "alice"},
            {"action": "join", "user": "alice"},
            {"action": "share", "user": "alice"},
            {"action": "subscribe", "user": "alice"},
        ]
        for cmd in actions:
            op.send_json({"t": "sim", **cmd})
            reply = recv_sim(op)
            check(f"operator sim {cmd['action']} answers ok",
                  reply.get("ok") is True and reply.get("action") == cmd["action"]
                  and str(reply.get("user", "")).startswith("sim-"),
                  repr(reply))

        # -- the diagnostics row is badged, not faked -------------------
        op.send_json({"t": "sim", "action": "gift", "user": "badge",
                      "gift": "Rose", "giftId": 5655, "coins": 1,
                      "repeat": 1})
        event = recv_until(
            op,
            lambda o: o.get("t") == "diag" and o.get("live") is True
            and (o.get("ev") or {}).get("kind") == "gift"
            and ((o.get("ev") or {}).get("user") or {}).get("id") == "sim-badge")
        ev = event.get("ev") or {}
        check("a simulated gift's diag row carries detail.sim",
              (ev.get("detail") or {}).get("sim") is True
              and ev.get("outcome") == "applied", repr(ev))
        check("the simulated gift answer is ok too",
              recv_sim(op).get("ok") is True)

        # -- controller chat fires; a non-controller is recorded --------
        state = wait_state(op, lambda s: s.get("phase") == "AIMING",
                           timeout=30, what="the game asking for a shot")
        team = "A" if state.get("turn") == 0 else "B"
        op.send_json({"t": "sim", "action": "fill", "count": 2,
                      "team": team, "prefix": "ctl"})
        reply = recv_sim(op)
        check("fill honours an explicit team",
              reply.get("ok") is True
              and all(s.get("team") == team
                      for s in reply.get("seated") or []), repr(reply))

        op.send_json({"t": "sim", "action": "gift", "user": "trigger",
                      "gift": "Rose", "giftId": 5655, "coins": 1,
                      "repeat": 1})
        recv_sim(op)
        state = wait_state(
            op,
            lambda s: s.get("phase") == "AIMING"
            and str((s.get("turn_viewer") or {}).get("id", "")).startswith("sim-"),
            timeout=30, what="a simulated viewer's turn")
        controller = (state.get("turn_viewer") or {}).get("id")
        others = [v.get("id") for v in (state.get("viewers") or [])
                  if str(v.get("id", "")).startswith("sim-")
                  and v.get("id") != controller]
        check("a simulated gift starts the turn of a simulated viewer",
              str(controller).startswith("sim-"), repr(controller))

        if others:
            other = others[0]
            op.send_json({"t": "sim", "action": "chat",
                          "user": str(other)[len("sim-"):], "text": "a:45 p:70"})
            event = recv_until(
                op,
                lambda o: o.get("t") == "diag" and o.get("live") is True
                and (o.get("ev") or {}).get("kind") == "chat"
                and ((o.get("ev") or {}).get("user") or {}).get("id") == other)
            ev = event.get("ev") or {}
            check("a simulated chat from a non-controller is ignored/not-controller",
                  ev.get("outcome") == "ignored"
                  and ev.get("reason") == "not-controller", repr(ev))
            check("that chat still answers ok",
                  recv_sim(op).get("ok") is True)

        round_at = state.get("round")
        turn_at = state.get("turn")
        op.send_json({"t": "sim", "action": "chat",
                      "user": str(controller)[len("sim-"):],
                      "text": "a:45 p:70 fire!"})
        recv_sim(op)
        moved = wait_state(
            op,
            lambda s: s.get("phase") != "AIMING"
            or s.get("turn") != turn_at or s.get("round") != round_at,
            timeout=15, what="the simulated controller's shot")
        check("a simulated chat from the controller fires a shot",
              (moved.get("phase") != "AIMING"
               or moved.get("turn") != turn_at
               or moved.get("round") != round_at), repr(moved.get("phase")))

        # -- clear with a real viewer on the roster ---------------------
        state = ask_state(op)
        sim_before = [v.get("id") for v in (state.get("viewers") or [])
                      if str(v.get("id", "")).startswith("sim-")]
        op.send_json({"t": "sim", "action": "clear"})
        reply = recv_sim(op)
        state = ask_state(op)
        after = [v.get("id") for v in (state.get("viewers") or [])]
        check("clear removes only sim ids, leaving the real viewer",
              reply.get("removed") == len(sim_before)
              and VIEWER in after
              and not any(str(v).startswith("sim-") for v in after)
              and state.get("sim", {}).get("fake_viewers") == 0,
              f"reply={reply!r} after={after!r}")
    finally:
        for client in clients:
            client.close()
        h.stop()
    return h.port

def run_listing_harness() -> int:
    """The console session listing is behind the proxy's auth header."""
    harness = Harness(token=TOKEN, bridge_token=BRIDGE_TOKEN)
    port = harness.port

    def http_get(path: str, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", path, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read().decode("utf-8", "replace")
        finally:
            conn.close()

    def claim(session_id: str, ticket: str) -> dict:
        client = WSClient("127.0.0.1", port, "/game")
        try:
            client.send_json({"t": "auth", "session": session_id, "ticket": ticket})
            return recv_json(client, timeout=5.0)
        finally:
            client.sock.close()

    try:
        # 1. the header oauth2-proxy sets after login -> a usable ticket.
        status, body = http_get(
            "/control?format=json",
            {"X-Auth-Request-Email": "operator@example.invalid"})
        listing = json.loads(body) if status == 200 else {}
        sessions = listing.get("sessions") or []
        check("the listing answers with the proxy auth header",
              status == 200 and len(sessions) == 1, f"status {status} body {body!r}")
        check("the listing carries names and ids, never the token",
              sessions and "token" not in body.lower(), body[:200])
        reply = claim(sessions[0]["id"], sessions[0]["ticket"]) if sessions else {}
        check("the minted ticket authenticates as operator",
              reply.get("ok") is True and reply.get("operator") is True, repr(reply))

        # 2. no header -> 403, and nothing was minted.
        before = len(harness.server._tickets)
        status, body = http_get("/control?format=json")
        payload = json.loads(body) if body else {}
        check("the listing without the proxy auth header is refused",
              status == 403, f"status {status} body {body!r}")
        check("the refusal is auth-required and says a session is needed",
              payload.get("reason") == "auth-required"
              and "signed-in" in (payload.get("message") or ""), body)
        check("a refused listing mints no ticket",
              len(harness.server._tickets) == before,
              f"{before} -> {len(harness.server._tickets)}")

        # 3. no fallback: not X-Forwarded-*, not the user header alone, not a
        #    query parameter, not an Origin.  A forged client header cannot be
        #    told apart here, so the doc requirement carries it (checked next).
        fallbacks = [
            ("X-Forwarded-Email is not accepted",
             {"X-Forwarded-Email": "operator@example.invalid"}, "/control?format=json"),
            ("X-Auth-Request-User alone is not accepted",
             {"X-Auth-Request-User": "operator"}, "/control?format=json"),
            ("a query parameter is not accepted", {},
             "/control?format=json&email=operator%40example.invalid"),
            ("an Origin, an empty header, and loopback are not accepted",
             {"X-Auth-Request-Email": "   ", "Origin": f"http://127.0.0.1:{port}"},
             "/control?format=json"),
        ]
        for name, headers, path in fallbacks:
            status, _body = http_get(path, headers)
            check(name, status == 403, f"status {status}")
        check("no refused variant minted a ticket",
              len(harness.server._tickets) == before,
              f"{before} -> {len(harness.server._tickets)}")

        doc = (ROOT / "docs" / "CONTROL-API.md").read_text()
        source = (ROOT / "game" / "tanktok" / "wsserver.py").read_text().lower()
        check("the doc requires stripping inbound X-Auth-Request-* at the vhost",
              "strip any inbound `x-auth-request-*`" in doc.lower(),
              "docs/CONTROL-API.md lost the strip requirement")
        check("the doc says the token paths need no header",
              "with no header" in doc and "?op=<token>" in doc, "")
        start = source.index("def _sessions_http")
        listing_src = source[start:source.index("\n    def ", start + 10)]
        listing_code = "\n".join(line for line in listing_src.splitlines()
                                 if not line.strip().startswith("#"))
        check("the decision reads only X-Auth-Request-Email and no fallback",
              listing_code.count('headers.get(b"x-auth-request-email"') == 1
              and "x-forwarded" not in listing_code
              and "x-auth-request-user" not in listing_code
              and "_query" not in listing_code,
              "a header or fallback read was added to _sessions_http")

        # The token paths stay independent of the gate, with no header.
        before = len(harness.server._tickets)
        client = harness.client("/game")
        try:
            client.send_json({"t": "auth", "token": TOKEN})
            reply = recv_json(client)
        finally:
            client.sock.close()
        check("the token frame still authenticates with no proxy header",
              reply.get("ok") is True and reply.get("operator") is True, repr(reply))
        check("a token auth mints no ticket",
              len(harness.server._tickets) == before)

        op = harness.client("/game?op=" + TOKEN)
        try:
            op.send_json({"t": "pause"})
            reply = recv_json(op)
            op.send_json({"t": "resume"})
            recv_json(op)
        finally:
            op.sock.close()
        check("the ?op= upgrade still authenticates with no proxy header",
              reply.get("ok") is True and reply.get("paused") is True, repr(reply))
        status, _body = http_get("/control?format=json")
        check("a token auth does not open the listing to the next request",
              status == 403, f"status {status}")
        return port
    finally:
        harness.stop()


def run_rules_harness() -> None:
    print("\n-- rules: operator-owned ticker --")
    tmpdir = tempfile.mkdtemp(prefix="m20-rules-")
    rules_file = os.path.join(tmpdir, "rules.json")
    previous = os.environ.get("TANKTOK_RULES_FILE")
    os.environ["TANKTOK_RULES_FILE"] = rules_file
    harness = Harness(token=TOKEN, bridge_token="")
    try:
        op = harness.client("/game?op=" + TOKEN)
        viewer = harness.client("/game")
        try:
            state = ask_state(op)
            check("the default rules match the pane's current wording",
                  state.get("rules") == list(opauth.DEFAULT_RULES),
                  repr(state.get("rules")))
            check("rules is an array of strings",
                  isinstance(state.get("rules"), list) and
                  all(isinstance(rule, str) for rule in state["rules"]),
                  repr(state.get("rules")))

            op.send_json({"t": "rules", "list": ["Zebra rule", "Yak rule"]})
            reply = recv_json(op)
            check("operator replace answers ok with the count",
                  reply == {"t": "rules", "ok": True, "count": 2}, repr(reply))
            check("the replace is in the next 0x03 frame",
                  ask_state(op).get("rules") == ["Zebra rule", "Yak rule"])
            log_text = "\n".join(harness.logs)
            check("a replace logs one line with the count only",
                  "rules updated count=2" in log_text and
                  "Zebra rule" not in log_text, log_text)

            op.send_json({"t": "rules"})
            reply = recv_json(op)
            check("a no-list query reads the current list",
                  reply == {"t": "rules", "ok": True,
                            "list": ["Zebra rule", "Yak rule"]}, repr(reply))

            viewer.send_json({"t": "rules", "list": ["hijack"]})
            reply = recv_json(viewer)
            check("a viewer's rules replace is refused-auth",
                  reply == {"ok": False, "reason": "refused-auth",
                            "cmd": "rules"}, repr(reply))
            check("the viewer's refused replace changed nothing",
                  ask_state(op).get("rules") == ["Zebra rule", "Yak rule"])

            current = ["Zebra rule", "Yak rule"]
            invalid = (
                ("a non-array list", {"t": "rules", "list": "nope"}, None),
                ("a non-string entry", {"t": "rules", "list": ["fine", 7]}, 1),
                ("an over-long entry", {"t": "rules", "list": ["x" * 121]}, 0),
                ("a 51-entry list", {"t": "rules",
                                     "list": [f"r{i}" for i in range(51)]}, 50),
                ("a partial-bad list", {"t": "rules",
                                        "list": ["fine", "x" * 121]}, 1),
            )
            for label, command, index in invalid:
                op.send_json(command)
                reply = recv_json(op)
                check(f"{label} refuses with bad-field:list",
                      reply == {"t": "rules", "ok": False,
                                "reason": "bad-field:list"}, repr(reply))
                check(f"{label} leaves the list unchanged",
                      ask_state(op).get("rules") == current)

            log_text = "\n".join(harness.logs)
            check("the log names each offending index",
                  all(f"rules refused: entry {index}" in log_text
                      for index in (0, 1, 50)), log_text)
            check("no refused rule text reaches the log",
                  "x" * 121 not in log_text, "rule contents were logged")

            with open(rules_file, encoding="utf-8") as handle:
                persisted = json.load(handle)
            check("the accepted list is persisted atomically at the env path",
                  persisted == {"rules": ["Zebra rule", "Yak rule"]},
                  repr(persisted))

            op.send_json({"t": "rules", "list": []})
            reply = recv_json(op)
            check("an empty list is accepted",
                  reply == {"t": "rules", "ok": True, "count": 0}, repr(reply))
            check("an empty list clears the state's rules",
                  ask_state(op).get("rules") == [])
        finally:
            op.close()
            viewer.close()
    finally:
        harness.stop()
        if previous is None:
            os.environ.pop("TANKTOK_RULES_FILE", None)
        else:
            os.environ["TANKTOK_RULES_FILE"] = previous
        shutil.rmtree(tmpdir, ignore_errors=True)


def run_diag_harness() -> None:
    print("\n-- diag: live push, history query, stream selection --")
    tmpdir = tempfile.mkdtemp(prefix="m20-diag-")
    db_path = os.path.join(tmpdir, "tanktok.db")
    seeded = sqlite3.connect(db_path)
    try:
        seeded.execute(
            "CREATE TABLE events (id TEXT PRIMARY KEY, ts INTEGER, kind TEXT,"
            " stream TEXT, user_id TEXT, user_name TEXT, detail TEXT,"
            " outcome TEXT, reason TEXT)")
        seeded.executemany(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)",
            [
                ("e1", 1000, "gift", "account-a", "12345", "Marcus",
                 json.dumps({"text": "rose"}), "applied", ""),
                ("e2", 2000, "gift", "account-a", "12345", "Marcus",
                 json.dumps({"text": "lucky"}), "applied", ""),
                ("e3", 1000, "chat", "account-a", "12345", "Marcus",
                 json.dumps({"text": "hello"}), "none", ""),
                ("e4", 3000, "gift", "account-b", "999", "Other",
                 json.dumps({"text": "marcus fan"}), "applied", ""),
                ("e5", 500, "like", "account-b", "12345", "Marcus",
                 json.dumps({}), "ignored", ""),
            ])
        seeded.commit()
    finally:
        seeded.close()

    previous = os.environ.get("TANKTOK_DB")
    os.environ["TANKTOK_DB"] = db_path
    harness = Harness(token=TOKEN, bridge_token=BRIDGE_TOKEN)
    try:
        op = harness.client("/game?op=" + TOKEN)
        viewer = harness.client("/game")
        bridge = harness.client("/game")
        try:
            bridge.send_json({"t": "auth", "role": "bridge",
                              "token": BRIDGE_TOKEN})
            reply = recv_json(bridge)
            check("the diag harness gets an authenticated bridge socket",
                  reply.get("ok") is True and reply.get("role") == "bridge",
                  repr(reply))

            # -- live event: operator yes, viewer and bridge no ------------
            bridge.send_json({"t": "diag", "ev": {
                "id": "live-1", "ts": 1000, "kind": "gift",
                "stream": "account-a", "user": {"id": "12345", "name": "Marcus"},
                "detail": {"gift": "rose"}, "outcome": "applied"}})
            push = recv_diag(op, timeout=3.0)
            check("a bridge diag frame is forwarded live to the operator",
                  push is not None and push.get("ev", {}).get("id") == "live-1"
                  and push.get("live") is True, repr(push))
            check("the live diag push is not sent to a viewer",
                  recv_diag(viewer, timeout=0.5) is None)
            check("the live diag push is not sent back to the bridge",
                  recv_text(bridge, timeout=0.4) is None)

            # -- malformed frame: dropped, socket stays open ---------------
            bridge.send_json({"t": "diag", "ev": "not-an-object"})
            check("a malformed diag frame is counted and dropped",
                  eventually(lambda: harness.server._diag_dropped >= 1),
                  f"dropped={harness.server._diag_dropped}")
            check("the malformed frame's contents never reach the log",
                  "not-an-object" not in "\n".join(harness.logs))
            bridge.send_json({"t": "diag", "ev": {
                "id": "live-2", "ts": 1001, "kind": "chat",
                "stream": "account-a", "user": {"id": "12345", "name": "Marcus"},
                "detail": {"text": "hi"}, "outcome": "none"}})
            push = recv_diag(op, timeout=3.0)
            check("the bridge socket survives a malformed frame",
                  push is not None and push.get("ev", {}).get("id") == "live-2",
                  repr(push))

            state = ask_state(op)
            check("the state frame's diag tail carries the newest events",
                  [ev.get("id") for ev in state.get("diag") or []] ==
                  ["live-1", "live-2"], repr((state.get("diag") or [])[-2:]))
            check("a viewer's state frame carries no diag tail",
                  "diag" not in ask_state(viewer))
            check("diag_stream reports the observed bridge account",
                  any(item.get("stream") == "account-a" and item.get("count") == 2
                      for item in (state.get("diag_stream") or {}).get("observed", [])),
                  repr(state.get("diag_stream")))

            # -- history query against the seeded sqlite -------------------
            reply = diag_query(op, {"kinds": ["gift"], "user": "12345"}, "q1")
            check("kinds and user filter the seeded history",
                  reply.get("ok") is True and
                  [ev.get("id") for ev in reply.get("events") or []] == ["e2", "e1"]
                  and reply.get("count") == 2 and reply.get("nextBefore") is None,
                  repr(reply))

            reply = diag_query(op, {"q": "MARCUS", "limit": 2}, "q2")
            check("q matches user_name case-insensitively and limit caps the page",
                  [ev.get("id") for ev in reply.get("events") or []] == ["e4", "e2"]
                  and reply.get("nextBefore") == 2000, repr(reply))

            reply = diag_query(op, {"q": "marcus", "limit": 2,
                                    "before": 2000}, "q3")
            check("nextBefore pages the older matches",
                  [ev.get("id") for ev in reply.get("events") or []] == ["e3", "e1"]
                  and reply.get("nextBefore") == 1000, repr(reply))

            reply = diag_query(op, {"since": 1500}, "q4")
            check("since bounds the history by ts",
                  [ev.get("id") for ev in reply.get("events") or []] == ["e4", "e2"],
                  repr(reply))

            reply = diag_query(op, {"before": 2000}, "q5")
            check("before bounds the history by ts",
                  [ev.get("id") for ev in reply.get("events") or []] == ["e3", "e1", "e5"],
                  repr(reply))

            reply = diag_query(op, {"user": "999"}, "q6")
            check("user matches user_id exactly",
                  [ev.get("id") for ev in reply.get("events") or []] == ["e4"]
                  and reply["events"][0]["user"]["name"] == "Other", repr(reply))

            reply = diag_query(op, {"limit": 1}, "q7")
            check("limit is honoured and nextBefore names the next page",
                  [ev.get("id") for ev in reply.get("events") or []] == ["e4"]
                  and reply.get("nextBefore") == 3000, repr(reply))

            reply = diag_query(op, {"kinds": ["gift"], "q": "lucky"}, "q8")
            check("q also matches the detail JSON text",
                  [ev.get("id") for ev in reply.get("events") or []] == ["e2"],
                  repr(reply))

            reply = diag_query(op, {"limit": 9000}, "q9")
            check("limit clamps to the 1..500 range",
                  reply.get("ok") is True and len(reply.get("events") or []) == 5,
                  repr(reply))

            # -- missing database answers no-history -----------------------
            keep = harness.server.diag_db
            harness.server.diag_db = os.path.join(tmpdir, "absent.db")
            try:
                reply = diag_query(op, {}, "q10")
            finally:
                harness.server.diag_db = keep
            check("a missing database answers no-history, not an exception",
                  reply == {"t": "diag", "id": "q10", "ok": False,
                            "reason": "no-history"}, repr(reply))

            # -- a viewer may not query ------------------------------------
            viewer.send_json({"t": "diag", "id": "vq"})
            reply = recv_json(viewer)
            check("a viewer's diag query is refused-auth",
                  reply.get("ok") is False and reply.get("reason") == "refused-auth"
                  and reply.get("cmd") == "diag", repr(reply))

            # -- stream selection relays and is remembered -----------------
            op.send_json({"t": "stream", "id": "account-b"})
            relayed = recv_text(bridge, timeout=3.0)
            check("an operator stream selection is relayed to the bridge",
                  relayed == {"t": "stream", "id": "account-b"}, repr(relayed))
            bridge.send_json({"t": "stream", "ok": True, "id": "account-b"})
            answer = recv_stream(op, timeout=3.0)
            check("the bridge's stream answer reaches the operator",
                  answer == {"t": "stream", "ok": True, "id": "account-b"},
                  repr(answer))
            state = ask_state(op)
            check("the selected stream is remembered in diag_stream",
                  (state.get("diag_stream") or {}).get("id") == "account-b",
                  repr(state.get("diag_stream")))
            check("diag_stream keeps the other observed account",
                  any(item.get("stream") == "account-a"
                      for item in (state.get("diag_stream") or {}).get("observed", [])),
                  repr(state.get("diag_stream")))

            viewer.send_json({"t": "stream", "id": "account-a"})
            reply = recv_json(viewer)
            check("a viewer's stream selection is refused-auth",
                  reply.get("ok") is False and reply.get("reason") == "refused-auth"
                  and reply.get("cmd") == "stream", repr(reply))
        finally:
            op.close()
            viewer.close()
            bridge.close()
    finally:
        harness.stop()
        if previous is None:
            os.environ.pop("TANKTOK_DB", None)
        else:
            os.environ["TANKTOK_DB"] = previous
        shutil.rmtree(tmpdir, ignore_errors=True)


def wait_pricing(client: WSClient, wanted: str, timeout: float = 5.0):
    """Poll 0x03 until ``pricing.mode`` is ``wanted``; frames can be buffered.

    The console socket keeps receiving pushes, so the first STATE after a
    switch may have been generated before it. Poll rather than assume.
    """
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        state = ask_state(client)
        last = (state.get("pricing") or {}).get("mode")
        if last == wanted:
            return state
    return {"pricing": {"mode": last}}

def run_pricing_harness() -> None:
    print("\n-- pricing: operator switch, refusals, 0x03 --")
    harness = Harness(token=TOKEN, bridge_token=BRIDGE_TOKEN)
    try:
        op = harness.client("/game?op=" + TOKEN)
        viewer = harness.client("/game")
        bridge = harness.client("/game")
        try:
            bridge.send_json({"t": "auth", "role": "bridge",
                              "token": BRIDGE_TOKEN})
            reply = recv_json(bridge)
            check("pricing: the harness gets an authenticated bridge socket",
                  reply.get("ok") is True and reply.get("role") == "bridge",
                  repr(reply))

            state = ask_state(op)
            check("pricing: 0x03 reports normal before anyone switches",
                  (state.get("pricing") or {}).get("mode") == "normal",
                  repr(state.get("pricing")))

            # -- a viewer may not touch the economy ---------------------
            viewer.send_json({"t": "pricing", "mode": "flat1"})
            reply = recv_json(viewer)
            check("pricing: a viewer is refused with refused-auth",
                  reply.get("ok") is False
                  and reply.get("reason") == "refused-auth"
                  and reply.get("cmd") == "pricing", repr(reply))
            time.sleep(0.4)
            state = wait_pricing(op, "normal")
            check("pricing: the viewer's refusal changed nothing",
                  (state.get("pricing") or {}).get("mode") == "normal",
                  repr(state.get("pricing")))

            # -- an unknown mode is refused before anything moves -------
            op.send_json({"t": "pricing", "mode": "cheap"})
            reply = recv_json(op)
            check("pricing: an unknown mode refuses with bad-field:mode",
                  reply == {"t": "pricing", "ok": False,
                            "reason": "bad-field:mode"}, repr(reply))
            check("pricing: a refused mode never reaches the bridge",
                  recv_text(bridge, 0.4) is None,
                  "the bridge received a frame it should not have")
            time.sleep(0.4)
            state = wait_pricing(op, "normal")
            check("pricing: the refused mode changed nothing",
                  (state.get("pricing") or {}).get("mode") == "normal",
                  repr(state.get("pricing")))

            # -- the operator switches: relay, answer, remembered --------
            op.send_json({"t": "pricing", "mode": "flat1"})
            relayed = recv_json(bridge)
            check("pricing: the operator's switch reaches the bridge",
                  relayed == {"t": "pricing", "mode": "flat1"}, repr(relayed))
            bridge.send_json({"t": "pricing", "ok": True, "mode": "flat1"})
            answer = recv_pricing(op)
            check("pricing: the bridge's answer comes back to the operator",
                  answer == {"t": "pricing", "ok": True, "mode": "flat1"},
                  repr(answer))
            state = wait_pricing(op, "flat1")
            check("pricing: the next 0x03 reports flat1",
                  (state.get("pricing") or {}).get("mode") == "flat1",
                  repr(state.get("pricing")))
            check("pricing: the change is logged exactly once",
                  harness.logs.count("pricing mode=flat1") == 1,
                  repr([line for line in harness.logs if "pricing" in line]))

            # -- back to normal through the same path --------------------
            op.send_json({"t": "pricing", "mode": "normal"})
            relayed = recv_json(bridge)
            check("pricing: normal is a legal mode too",
                  relayed == {"t": "pricing", "mode": "normal"}, repr(relayed))
            bridge.send_json({"t": "pricing", "ok": True, "mode": "normal"})
            answer = recv_pricing(op)
            check("pricing: the switch back is acknowledged",
                  answer == {"t": "pricing", "ok": True, "mode": "normal"},
                  repr(answer))
            state = wait_pricing(op, "normal")
            check("pricing: 0x03 follows the switch back to normal",
                  (state.get("pricing") or {}).get("mode") == "normal",
                  repr(state.get("pricing")))
        finally:
            op.close()
            viewer.close()
            bridge.close()
    finally:
        harness.stop()

def main() -> int:
    started = time.monotonic()
    ports: list[int] = []
    try:
        ports.append(run_control_harness())
        run_runtime_harness()
        ports.append(run_listing_harness())
        ports.append(run_seat_harness())
        ports.append(run_sim_harness())
        run_rules_harness()
        run_diag_harness()
        run_pricing_harness()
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
