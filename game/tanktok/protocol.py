"""tanktok M2 wire protocol: binary cells out, text commands in.

Server -> client, **binary** WebSocket frames.  Byte 0 is the message type:

    0x01  FULL   u8 cols, u8 rows, then the whole grid as 14-byte cell records.
                 Sent first on every connection (a fresh snapshot) and after
                 any grid resize. A client that asked for portrait receives the
                 same records with text glyphs blanked to spaces.
    0x02  DELTA  the 14-byte records for changed cells only, nothing else.
                 Exactly the payload ``ControlIO.present()`` handed over; a
                 delta is never empty. Portrait clients get the text-free
                 variant of the same records.
    0x03  STATE  UTF-8 JSON, the dict from PLAN 5.10:
                 {mode, phase, turn, round, wins, wind, map,
                  selected_shell:{n, name},
                  finished, likesToNextSpecial, tanks:[{index, team, hp,
                  max_hp, alive, ammo, charge}],
                  viewers:[{..., credits, coins}],
                  event:{kind, text, team, id, ms},
                  layout:{force, portrait, panes:{hud, players, notice, shells, rules}},
                  pricing:{mode}}
                 ``wind`` is a signed integer and is omitted between rounds;
                 ``aim`` (2..178) and ``power`` (1..100) are the live integer
                 aim/power of the tank whose turn it is, the values a shot will
                 use, and are omitted between rounds like ``wind``;
                 ``bots_on`` is the global bot play switch, ``bot_cfg`` the
                 live bot tunables and ``match_cfg`` the current game's staged
                 settings ({hp, rounds_to_win, wind_mode});
                 ``event`` is one happening at a time and is omitted when there is
                 none. ``layout`` is always present, touched or not: panes read it
                 from the frame they already parse. ``rules`` is the current
                 operator-owned rules list as an array of strings in display
                 order; an empty array means no rules. ``pricing`` is {mode}
                 with mode ``normal`` or ``flat1``: flat1 is the test economy
                 (every gift banks one coin) and is reported to every client,
                 so no flat1 charge can look like a real one. Sent at 4 Hz and
                 whenever the dict changes.

Cell record, little endian, ``struct <HHI6B``, 14 bytes::

    x   u16   column
    y   u16   row
    cp  u32   unicode codepoint of the glyph
    fg  R, G, B   foreground colour
    bg  R, G, B   background colour

Client -> server, **text** WebSocket frames, one JSON object each:

    {"t":"aim",   "i":0, "a":78}          set angle, keep the stored power
    {"t":"power", "i":0, "p":80}          set power, keep the stored angle
    {"t":"fire",  "i":0, "nonce":"..."}   fire with the last aim/power
    {"t":"state"}                         answer with one 0x03 state now

    Operator-only: ``{"t":"layout","force":true,"panes":{"hud":false}}`` merges
    the named panes (unknown ids ignored) and answers with the resulting block.
    ``{"t":"layout","portrait":true}`` switches the game canvas to the portrait
    render mode (no in-canvas chrome; the field keeps the header/HUD rows).

    Operator-only rules ticker: ``{"t":"rules","list":["...","..."]}`` replaces
    the whole list and answers ``{"t":"rules","ok":true,"count":N}``; an invalid
    list refuses the whole command with ``{"t":"rules","ok":false,
    "reason":"bad-field:list"}``.  ``{"t":"rules"}`` with no ``list`` answers
    ``{"t":"rules","ok":true,"list":[...]}``.  The list is operator-owned,
    survives restart, and travels in every 0x03 state as ``rules`` (display
    order; ``[]`` means no rules).

``i`` is the tank index from the state message, not the team.

Every helper here is pure: no socket, no game, so the format is unit-testable.
"""
from __future__ import annotations

import json
import struct

FULL = 0x01
DELTA = 0x02
STATE = 0x03

CELL = struct.Struct("<HHI6B")
CELL_SIZE = CELL.size  # 14

MAX_DIM = 255

# Commands are tiny JSON objects. Anything past this is not a legitimate
# message and must not reach json.loads: 200k nested "[" used to raise
# RecursionError out of the selector loop and kill the whole panel.
MAX_COMMAND_CHARS = 64 * 1024
MAX_DEPTH = 32

# Diag events, bridge -> server -> operator console.  ``kind`` is what the
# platform did; an unrecognised kind is still shown, as ``unknown``, because
# hiding it would make the console lie about the traffic it saw.  ``outcome``
# says what the bridge did with it; anything unrecognised reads ``none``.
DIAG_KINDS = ("gift", "chat", "like", "follow", "join", "share", "subscribe",
              "unknown")
DIAG_OUTCOMES = ("applied", "ignored", "refused", "none")
DIAG_RING = 2000              # events kept in memory
DIAG_TAIL = 50                # newest events repeated in every state frame


def _diag_text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _diag_ms(value) -> int | None:
    """A timestamp in integer milliseconds, or None when it is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = int(value)
    return value if value >= 0 else None


def normalise_diag_event(raw) -> dict | None:
    """One loosely-validated diag event, or None when ``raw`` is not an object.

    The server never trusts the bridge's shape: every field is coerced or
    defaulted here, so a later frame cannot raise and a state frame can never
    carry a value the console has to defend against.
    """
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind")
    if kind not in DIAG_KINDS:
        kind = "unknown"
    outcome = raw.get("outcome")
    if outcome not in DIAG_OUTCOMES:
        outcome = "none"
    user = raw.get("user")
    if not isinstance(user, dict):
        user = {}
    detail = raw.get("detail")
    if not isinstance(detail, dict):
        detail = {}
    event = {
        "id": raw.get("id") if isinstance(raw.get("id"), (str, int))
              and not isinstance(raw.get("id"), bool) else "",
        "ts": _diag_ms(raw.get("ts")),
        "kind": kind,
        "stream": _diag_text(raw.get("stream")),
        "user": {"id": user.get("id") if isinstance(user.get("id"), (str, int))
                 and not isinstance(user.get("id"), bool) else "",
                 "name": _diag_text(user.get("name"))},
        "detail": detail,
        "outcome": outcome,
        "reason": _diag_text(raw.get("reason")),
    }
    if event["ts"] is None:
        event["ts"] = 0
    return event


def _nesting_too_deep(text: str) -> bool:
    """Depth of []/{} outside strings, without parsing."""
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                return True
        elif ch in "]}":
            depth -= 1
    return False


def _check_dim(name: str, value: int) -> int:
    value = int(value)
    if not 0 < value <= MAX_DIM:
        raise ValueError(f"{name} must be 1..{MAX_DIM}, got {value}")
    return value


def encode_full(cols: int, rows: int, records: bytes) -> bytes:
    """0x01: dimensions followed by the complete grid's records."""
    records = bytes(records)
    if len(records) % CELL_SIZE:
        raise ValueError("full-frame payload is not a whole number of cell records")
    return bytes((FULL, _check_dim("cols", cols), _check_dim("rows", rows))) + records


def _is_text(cp: int) -> bool:
    """The one text rule shared by strip_text and portrait_records.

    Text is what the terminal renderer writes with ``Screen.text``; the field
    art is block and geometric glyphs, none of them ASCII, so an ASCII
    printable codepoint is text, and a non-ASCII codepoint is only text when it
    is alphanumeric.  Box drawing / geometric art is never text.
    """
    if 0x2500 <= cp <= 0x25FF:
        return False
    return 0x20 <= cp <= 0x7E or (cp >= 0x80 and chr(cp).isalnum())


def strip_text(records: bytes) -> bytes:
    """Return the same cell records with every text glyph blanked to a space.

    A portrait client shares the live landscape world, so its frame is derived
    from the one render instead of being drawn a second time.  Colour is left
    alone: the space paints nothing, and the cell keeps the background the draw
    had already merged under the glyph.
    """
    out = bytearray(records)
    for off in range(0, len(out), CELL_SIZE):
        cp = out[off + 4] | out[off + 5] << 8 | out[off + 6] << 16 | out[off + 7] << 24
        if _is_text(cp):
            out[off + 4:off + 8] = b" \x00\x00\x00"
    return bytes(out)


def portrait_records(records: bytes, top: int, height: int) -> bytes:
    """The field band ``top .. top+height`` with rows rebased to 0 and text blanked.

    A portrait client is sent the one landscape render's battlefield rows only:
    the 3-row header and 3-row HUD are chrome the vertical canvas does not have,
    so dropping them here is what makes the portrait frame 120x27 (720x324)
    instead of 120x33 with 72 blank pixels.  Filtering, y rebasing and the text
    strip happen in a single pass, so a portrait delta still costs one scan of
    the changed cells rather than a second world render.
    """
    if len(records) % CELL_SIZE:
        raise ValueError("portrait payload is not a whole number of cell records")
    top = max(0, int(top))
    end = top + max(0, int(height))
    out = bytearray(records)                 # compact in place: no per-cell alloc
    w = 0
    for off in range(0, len(out) - CELL_SIZE + 1, CELL_SIZE):
        y = out[off + 2] | out[off + 3] << 8
        if not top <= y < end:
            continue
        if w != off:
            out[w:w + CELL_SIZE] = out[off:off + CELL_SIZE]
        dy = y - top
        out[w + 2] = dy & 0xFF
        out[w + 3] = dy >> 8
        cp = out[w + 4] | out[w + 5] << 8 | out[w + 6] << 16 | out[w + 7] << 24
        if _is_text(cp):
            out[w + 4:w + 8] = b" \x00\x00\x00"
        w += CELL_SIZE
    del out[w:]
    return bytes(out)


def encode_delta(records: bytes) -> bytes:
    """0x02: changed-cell records only. Deliberately no count or dimensions."""
    records = bytes(records)
    if not records or len(records) % CELL_SIZE:
        raise ValueError("delta payload must be one or more whole cell records")
    return bytes((DELTA,)) + records


def encode_state(state: dict) -> bytes:
    """0x03: compact UTF-8 JSON."""
    text = json.dumps(state, separators=(",", ":"), ensure_ascii=False)
    return bytes((STATE,)) + text.encode("utf-8")


def pack_cells(back) -> bytes:
    """Pack a live ``Screen.back`` grid (rows of ``(ch, fg, bg)``) as records.

    This is what a full frame carries for every cell, including blanks, so a
    client can start from any frame without knowing what came before.
    """
    out = []
    append = out.append
    for y, row in enumerate(back):
        for x, (ch, fg, bg) in enumerate(row):
            append(CELL.pack(
                x, y, ord((ch or " ")[:1]),
                _clamp(fg[0]), _clamp(fg[1]), _clamp(fg[2]),
                _clamp(bg[0]), _clamp(bg[1]), _clamp(bg[2]),
            ))
    return b"".join(out)


def _clamp(value) -> int:
    return max(0, min(255, int(value)))


def split_message(data: bytes):
    """Decode one server->client message.

    Returns ``(kind, cols, rows, payload)``.  For STATE, payload is the raw
    UTF-8 bytes; for FULL/DELTA it is the cell records.  Raises ValueError on
    a malformed frame.
    """
    if not data:
        raise ValueError("empty message")
    kind = data[0]
    if kind == FULL:
        if len(data) < 3:
            raise ValueError("truncated full frame")
        cols, rows = data[1], data[2]
        records = data[3:]
        if len(records) % CELL_SIZE:
            raise ValueError("full frame is not a whole number of records")
        return kind, cols, rows, records
    if kind == DELTA:
        records = data[1:]
        if not records or len(records) % CELL_SIZE:
            raise ValueError("delta is not one or more whole records")
        return kind, None, None, records
    if kind == STATE:
        return kind, None, None, data[1:]
    raise ValueError(f"unknown message type 0x{kind:02x}")


def iter_cells(records: bytes):
    """Yield ``(x, y, cp, fr, fg_, fb, br, bg_, bb)`` for each 14-byte record."""
    for off in range(0, len(records) - CELL_SIZE + 1, CELL_SIZE):
        yield CELL.unpack_from(records, off)


def parse_command(text: str) -> dict:
    """Parse one client text message into a command dict."""
    if len(text) > MAX_COMMAND_CHARS:
        raise ValueError(f"command over {MAX_COMMAND_CHARS} characters")
    if _nesting_too_deep(text):
        raise ValueError(f"command nested deeper than {MAX_DEPTH}")
    try:
        obj = json.loads(text)
    except RecursionError:
        raise ValueError("command nested too deeply") from None
    if not isinstance(obj, dict) or not isinstance(obj.get("t"), str):
        raise ValueError("command must be a JSON object with a string 't'")
    return obj
