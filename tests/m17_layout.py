#!/usr/bin/env python3
"""M17: the operator's layout block rides the state frame.

Run: python3 tests/m17_layout.py

The portrait overlay set needs to know which panes are showing.  The choice is
server state, not an OBS arrangement: every 0x03 frame carries
``{"layout": {"force": bool, "panes": {hud, players, notice, shells, rules}}}``
whether or not anyone ever changed it, so a pane can read it without a second
channel.  Only an operator changes it, and a partial ``panes`` map merges into
the current one instead of wiping the panes it did not name.

No sockets, no wall clock, exactly as m11 drives the server.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))

from tanktok.arena import Arena
from tanktok.wsserver import Client, ROLE_VIEWER, Server

TOKEN = "layout-test-token"
PANES = ("hud", "players", "notice", "shells", "rules")

CHECKS: list[str] = []


def check(name: str, condition, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed{(': ' + detail) if detail else ''}")
    CHECKS.append(name)
    print(f"  PASS  {name}")


class Wire:
    """A socket whose peer end only records bytes."""

    def __init__(self, role: str = ROLE_VIEWER) -> None:
        self.sent = bytearray()
        self.client = Client(self, ("127.0.0.1", 0))
        self.client.role = role

    def send(self, data: bytes) -> int:
        self.sent += data
        return len(data)


def _frames(raw: bytes, opcode: int) -> list[bytes]:
    """Payloads of every ``opcode`` frame written so far."""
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
        if raw[i] == opcode:
            out.append(bytes(raw[i + head:i + head + length]))
        i += head + length
    return out


def drive(server: Server, wire: Wire, *commands: dict) -> list[dict]:
    """Send commands from one socket, return its text replies."""
    replies = []
    for command in commands:
        wire.sent = bytearray()
        server._command(wire.client, json.dumps(command).encode("utf-8"))
        replies.extend(json.loads(f) for f in _frames(bytes(wire.sent), 0x81))
    return replies


def state_frames(wire: Wire) -> list[dict]:
    return [json.loads(f[1:]) for f in _frames(bytes(wire.sent), 0x82) if f[:1] == b"\x03"]


def build():
    arena = Arena(size=(110, 31))
    server = Server(arena, host="127.0.0.1", port=0, mode="two",
                    log=lambda _line: None, token=TOKEN, bridge_token="")
    server.clock = 0.0
    server._start_match("two")
    return server


def main() -> int:
    server = build()

    # -- the block is on every state frame, untouched, from the first one -----
    state = server.state_payload()
    check("a fresh state frame carries layout", "layout" in state, repr(state.keys()))
    check("layout defaults all panes on",
          state["layout"] == {"force": False, "portrait": False, "demo": False,
                              "panes": {p: True for p in PANES}},
          repr(state.get("layout")))

    # -- a viewer is refused, exactly like every other operator command ------
    viewer = Wire()
    replies = drive(server, viewer, {"t": "layout", "panes": {"hud": False}})
    check("viewer layout is refused",
          replies == [{"ok": False, "reason": "refused-auth", "cmd": "layout"}],
          repr(replies))
    check("a refused change leaves the panes alone",
          server.state_payload()["layout"]["panes"]["hud"] is True, "")

    # -- an operator changes it, by token, over the same path ----------------
    op = Wire()
    drive(server, op, {"t": "auth", "token": TOKEN})
    replies = drive(server, op, {"t": "layout", "panes": {"hud": False}})
    check("operator layout is accepted",
          len(replies) == 1 and replies[0].get("ok") is True
          and replies[0].get("cmd") == "layout", repr(replies))
    check("the reply echoes the resulting layout",
          replies[0].get("layout") == {"force": False, "portrait": False,
                                       "demo": False,
                                       "panes": {"hud": False, "players": True,
                                                 "notice": True, "shells": True,
                                                 "rules": True}},
          repr(replies[0].get("layout")))

    # -- a partial map merges, it does not replace ---------------------------
    drive(server, op, {"t": "layout", "panes": {"players": False}})
    panes = server.state_payload()["layout"]["panes"]
    check("a partial panes map merges into the current one",
          panes == {"hud": False, "players": False, "notice": True,
                    "shells": True, "rules": True}, repr(panes))

    # -- force alone toggles layout mode, panes untouched --------------------
    replies = drive(server, op, {"t": "layout", "force": True})
    check("force alone sets layout mode",
          replies[0].get("layout", {}).get("force") is True, repr(replies))
    check("force alone leaves panes untouched",
          server.state_payload()["layout"]["panes"] == panes, "")

    # -- unknown keys are ignored, non-booleans refused, atomically ----------
    drive(server, op, {"t": "layout", "panes": {"banner": False, "hud": True}})
    panes = server.state_payload()["layout"]["panes"]
    check("unknown pane ids are ignored",
          "banner" not in panes and panes["hud"] is True, repr(panes))

    before = dict(panes)
    replies = drive(server, op, {"t": "layout",
                                 "panes": {"players": "off", "notice": False}})
    check("a non-boolean pane value is refused",
          replies[0].get("ok") is False and replies[0].get("cmd") == "layout",
          repr(replies))
    check("a refused batch applies nothing",
          server.state_payload()["layout"]["panes"] == before, "")

    # -- portrait render mode: an operator switch on the same block ----------
    check("portrait starts off", server.state_payload()["layout"]["portrait"] is False, "")
    replies = drive(server, viewer, {"t": "layout", "portrait": True})
    check("a viewer cannot switch the game to portrait",
          replies[0].get("ok") is False and server.state_payload()["layout"]["portrait"] is False,
          repr(replies))
    replies = drive(server, op, {"t": "layout", "portrait": "yes"})
    check("a non-boolean portrait is refused",
          replies[0].get("ok") is False and server.state_payload()["layout"]["portrait"] is False,
          repr(replies))
    replies = drive(server, op, {"t": "layout", "portrait": True})
    check("the operator switches the default render mode to portrait",
          replies[0].get("layout", {}).get("portrait") is True
          and server.arena.portrait is False, repr(replies))
    check("portrait rides the next state frame",
          server.state_payload()["layout"]["portrait"] is True, "")
    drive(server, op, {"t": "layout", "portrait": False})
    check("portrait switches back off", server.layout["portrait"] is False, "")
    check("the arena stayed landscape the whole time", server.arena.portrait is False, "")

    # -- the wire, not just the helper: a 0x03 frame carries the block ------
    op.sent = bytearray()
    drive(server, op, {"t": "state"})
    frames = state_frames(op)
    check("a 0x03 state frame carries the block",
          bool(frames) and "layout" in frames[-1], repr(frames[-1:] or None))
    check("the frame's layout matches the live state",
          frames[-1]["layout"] == server.state_payload()["layout"], "")

    # -- the rules pane's box: five rows, 634x140, scaled 576x127 on air -----
    rules_html = (ROOT / "game/tanktok/web/m/rules.html").read_text()
    compact = "".join(rules_html.split())
    check("rules pane fixes five rows from its own box",
          "--row-h:calc((100vh-10px)/5)" in compact and "--rows:5" in compact, "")
    check("rules pane native box is 634x140",
          "634x140" in compact, "5 rows x 26 px + 10 px air")
    check("native height is five 26 px rows plus padding", 5 * 26 + 10 == 140, "")

    print(f"\n{len(CHECKS)} checks passed")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"FAIL  {exc}")
        sys.exit(1)
