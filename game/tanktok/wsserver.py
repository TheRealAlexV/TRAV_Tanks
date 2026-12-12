"""Single-threaded RFC6455 WebSocket panel server for tanktok.

One ``selectors`` loop, non-blocking sockets, stdlib only.  The select timeout
is the pacer: the game is stepped at 30 Hz from ``time.monotonic()``, never
slept.  Cells come from ``Arena.io.frames`` (``ControlIO.present``), state from
``Arena.state()``.  No threads, no asyncio.

Routes:

    GET /            index.html
    GET /game        index.html (WebSocket upgrade here; ?portrait=1 asks for
                     text-free frames for this client only, ?portrait=0 pins it
                     to landscape regardless of the operator layout default)
    GET /control     control.html, the operator console
    GET /play        play.html, the operator test-play page (mouse or phone;
                     it drives one tank through takeover, never the ledger)
    GET /renderer.js renderer.js'

Operator auth: a socket is an operator when it presents the configured token,
either as ``?op=<token>`` on the upgrade or as ``{"t":"auth","token":...}`` as
its first frame.  The console may instead claim a single-use ticket, minted
only when ``GET /control?format=json`` arrives with the reverse proxy's
non-empty ``X-Auth-Request-Email`` header.  Peer address is irrelevant, because
behind nginx every peer is the gateway.  With no token configured no socket is
an operator at all: the server is closed, not open, and local development
passes ``--operator-token``.

Roles: every socket starts as ``viewer``, which may read the grid and the state
and nothing else.  ``aim``/``power``/``fire``/``unseat`` are accepted from
``operator`` only, and from the ``bridge`` socket, which presents
``TANKTOK_BRIDGE_TOKEN`` in ``{"t":"auth","role":"bridge","token":...}``.
No role, no control: an unconfigured bridge token never makes a viewer a
controller.  Ledger commands (``seat``/``kick``/``credits``/``reset``) are
relayed to that bridge as ``{"t":"control","id":n,...}`` and answered with
``{"t":"control_result",...}``.

The upgrade is same-origin checked when the client sends ``Origin`` (browsers and
OBS do; the Node bridge does not), so a page on another site cannot open the
socket through a viewer's browser.

Each client gets a full 0x01 snapshot built from the live screen at the moment
it connects, then deltas from that point on.  Slow clients are buffered up to
``MAX_OUTBOUND`` and dropped once over it (logged once).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import secrets
import selectors
import socket
import sqlite3
import struct
import sys
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote, urlsplit

from tanks.config import HUD_BOTTOM_ROWS, HUD_TOP_ROWS, MAX_HP, ROUNDS_TO_WIN
from tanks.scenes.battle import BattleScene

from . import bots, effects, operator as opauth, protocol
from .arena import Arena

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# Steps per wall-clock second. Unset = 30 Hz (real time). A soak test sets a
# higher rate so a round costs milliseconds instead of seconds.
DT = 1.0 / float(os.environ.get("TANKTOK_HZ", "30"))
# Bot think delay in WALL seconds (BotDriver compares against the loop's
# monotonic clock). Unset = the BotConfig default, 3-7s. A soak sets it low so a
# turn costs milliseconds; the live stream wants the human-ish pause.
BOT_DELAY = float(os.environ.get("TANKTOK_BOT_DELAY", "0") or 0)
STATE_INTERVAL = 1.0 / 4.0
# A finished match goes back on air by itself after this long (no dead air).
# Beat between a finished match and the next one. Unset = 8s.
RESTART_DELAY = float(os.environ.get("TANKTOK_RESTART_DELAY", "8"))
# Commands are tiny JSON. A larger frame is not a message, it is an attack or a
# bug: drop that client at the framing layer instead of buffering or parsing it.
MAX_INBOUND = 64 * 1024
MAX_OUTBOUND = 1 << 20
HEADER_LIMIT = 64 * 1024
# 128 sockets covers 4-8 OBS sources plus a burst of viewer browsers with room
# to spare; the cap exists so one flood cannot exhaust the CT's fds and heap.
MAX_CLIENTS = 128

WEB_ROOT = Path(__file__).resolve().parent / "web"
STATIC = {
    "/": "index.html",
    "/index.html": "index.html",
    "/game": "index.html",
    "/renderer.js": "renderer.js",
    "/turn": "turn.html",
    "/roster": "roster.html",
    "/shells": "shells.html",
    "/rules": "rules.html",
    "/overlay.css": "overlay.css",
    "/overlay.js": "overlay.js",
    "/control": "control.html",
    "/control.html": "control.html",
    "/play": "play.html",
    "/play.html": "play.html",
    "/play.js": "play.js",
}
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}
REASONS = {200: "OK", 204: "No Content", 400: "Bad Request", 403: "Forbidden",
           404: "Not Found", 503: "Service Unavailable"}

# Socket roles.  A socket starts as a ``viewer``: it can read the grid and the
# state, nothing else.  ``operator`` is the console (token in ``operator.py``).
# ``bridge`` is the Node process that owns the credits ledger; it presents
# ``TANKTOK_BRIDGE_TOKEN`` as its first frame and is the only other socket that
# may drive the tank.  No token, no role: an unconfigured bridge token never
# promotes viewers to controllers.
ROLE_VIEWER = "viewer"
ROLE_BRIDGE = "bridge"
ROLE_OPERATOR = "operator"

# Ledger commands travel over the socket to the bridge, which owns the ledger.
CONTROL_COMMANDS = frozenset({"seat", "kick", "credits", "reset", "ffa"})
CONTROL_TIMEOUT = 2.0          # seconds a waiting operator waits for the bridge
# The simulator's actions (see bridge/sim.mjs). The bridge validates each one;
# the server only insists on a known verb before spending a round trip.
SIM_ACTIONS = frozenset({"gift", "chat", "like", "follow", "join", "share",
                         "subscribe", "fill", "clear"})
# Diag history lives in the bridge's sqlite database, read-only.  A missing or
# locked file is not a server error: the query answers ``no-history``.
DIAG_DB = "/opt/tanktok/data/tanktok.db"
# Session picker: the console lists what the server has (names and opaque ids,
# never a secret) and claims one with a short-lived single-use ticket.  The
# ticket is minted only on the /control route, the same route the console page
# is served from and the one the deployment puts behind OAuth.  A ticket never
# reaches the token: claiming one promotes the socket, it does not disclose.
TICKET_TTL = 90.0              # seconds from mint to claim
MAX_TICKETS = 64               # live tickets; older ones are pruned on mint

# Operator commands change the game.  Authorisation is by token (see
# ``operator.py``), never by peer address: through the nginx proxy every peer is
# the CT gateway, so an address check would refuse the panel and cannot tell a
# LAN viewer from the operator.  A viewer, whoever it is, may not aim, set power
# or fire at all: those three are accepted from an ``operator`` or ``bridge``
# socket only, and a viewer's command is refused with ``refused-role``.
OPERATOR_COMMANDS = frozenset({
    "pause", "resume", "takeover", "release", "inject", "mode",
    "seat", "kick", "credits", "reset", "effect", "overlay", "layout",
    "bots", "botcfg", "match", "rules", "diag", "stream", "sim", "pricing",
})
# Pricing modes ``pricing`` accepts.  `normal` bills the real gift price;
# `flat1` is the owner's test economy (every gift banks one coin).  The bridge
# owns the mode and its persisted file; this list is the game-side gate so a
# bad field is refused before anything is forwarded.
PRICING_MODES = ("normal", "flat1")
# The portrait overlay set: which panes the operator is showing.  This is panel
# state, not an OBS scene: the server tells the overlays what was asked for and
# never arranges anything itself.  Pane ids are fixed; unknown ones are ignored.
LAYOUT_PANES = ("hud", "players", "notice", "shells", "rules")
REFUSE_LOG_INTERVAL = 5.0     # seconds between log lines for the same refusal
# At most one refusal detail line per (client, command, reason) per second; the
# rest are counted and summarised in one rollup when the window closes.
REFUSAL_LOG_INTERVAL = 1.0
# A benched tank that produced no accepted control for this long is abandoned,
# not slow. The bridge's own turn is 30s (MAX_TURN_MS), rose-extendable to 60s,
# so this must stay above that plus margin: a viewer who pays for Roses and then
# thinks for 35s must not be botted while their clock is still running. At 90s
# this is a genuine last resort for a dead bridge, not the primary turn breaker.
STALL_BOUND = float(os.environ.get("TANKTOK_STALL_BOUND", "90"))
# How long a result/interlude screen may sit before the journal names it.
IDLE_LOG_DELAY = float(os.environ.get("TANKTOK_IDLE_LOG_DELAY", "15"))


def _clean_token(value) -> str | None:
    """An empty token is no token; whitespace is never part of a secret."""
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _query_token(query: str) -> str | None:
    """The ``?op=<token>`` credential, if present.  Never logged."""
    for part in query.split("&"):
        name, sep, value = part.partition("=")
        if sep and name == "op":
            return unquote(value)
    return None

def _query_flag(query: str, name: str) -> bool | None:
    """A per-client switch on the upgrade URL, e.g. ``?portrait=1``.

    ``None`` means the URL said nothing, so the operator layout default keeps
    applying; ``False`` is an explicit landscape, and it outranks that default.
    """
    for part in query.split("&"):
        key, _sep, value = part.partition("=")
        if unquote(key) != name:
            continue
        value = unquote(value).strip().lower()
        return value not in ("0", "false", "no", "off")
    return None


def _wants_json(headers: dict, query: str) -> bool:
    """Does this HTTP request ask for the session listing, not the page?

    The console fetches ``/control?format=json`` with ``Accept:
    application/json``; either signal is enough, so ``curl -H 'Accept:
    application/json'`` works too.  The route stays ``/control`` so it sits in
    the same nginx location, behind the same OAuth gate as the page.
    """
    if b"application/json" in headers.get(b"accept", b"").lower():
        return True
    return _query_flag(query, "format") is True


def _frame(opcode: int, payload: bytes) -> bytes:
    """One unmasked, final WebSocket frame (server -> client)."""
    n = len(payload)
    head = bytearray([0x80 | opcode])
    if n < 126:
        head.append(n)
    elif n < 65536:
        head.append(126)
        head += struct.pack(">H", n)
    else:
        head.append(127)
        head += struct.pack(">Q", n)
    return bytes(head) + payload


class Client:
    __slots__ = (
        "sock", "addr", "rbuf", "outbuf", "ws", "ready", "needs_full",
        "close_after", "closed", "frag", "frag_op", "write_reg", "operator",
        "role", "portrait",
    )

    def __init__(self, sock: socket.socket, addr) -> None:
        self.sock = sock
        self.addr = addr
        self.rbuf = bytearray()
        self.outbuf = bytearray()
        self.ws = False          # upgraded to WebSocket
        self.ready = False       # may receive cell frames
        self.needs_full = True
        self.close_after = False
        self.closed = False
        self.frag = None         # partial text/continuation message
        self.frag_op = None
        self.write_reg = False
        self.operator = False     # authenticated with the operator token
        self.role = ROLE_VIEWER   # viewer | bridge | operator (see _set_role)
        # Per-client render mode: None follows the operator layout default,
        # True asks for text-free frames, False keeps full landscape chrome.
        self.portrait: bool | None = None


class Server:
    def __init__(self, arena: Arena, host: str = "127.0.0.1", port: int = 8090,
                 mode: str = "two", log=print, token: str | None = None,
                 bridge_token: str | None = None) -> None:
        self.arena = arena
        self.host = host
        self.port = int(port)
        self.mode = mode
        self.log = log
        # Resolve the tokens once, at startup: argv, env, then the file.
        self.token = opauth.load_token() if token is None else _clean_token(token)
        self.bridge_token = (opauth.load_bridge_token() if bridge_token is None
                             else _clean_token(bridge_token))
        # Belt and braces: whatever a caller logs, neither token reaches it.
        self.log = (lambda text, _out=log: _out(opauth.scrub(
            opauth.scrub(str(text), self.token), self.bridge_token)))
        # One live match per process, so one session.  Its id is opaque and
        # stable for the process lifetime; the token itself never leaves here.
        self.session_id = "op-" + secrets.token_urlsafe(9)
        self._tickets: dict[str, tuple[float, str]] = {}
        self._listing_refused_at = 0.0
        self.paused = False
        self.takeover: int | None = None   # tank index the operator drives directly
        self.takeover_owner: Client | None = None  # operator socket that set it
        self.bridge: Client | None = None  # the authenticated bridge socket
        self._control_seq = 0
        self._pending: dict[int, dict] = {}
        self.clients: list[Client] = []
        self.selector = selectors.DefaultSelector()
        self.running = False
        self.listener: socket.socket | None = None
        self._last_state_json: str | None = None
        self._last_state_at = 0.0
        # Overlay: keys the bridge published with {"t":"overlay"}. Merged into every
        # 0x03 state so the overlays read one frame, never a second channel.
        # Sticky state, not a heartbeat: only a match end/restart or an operator
        # reset clears it, so silence never blanks a live overlay.
        self.overlay: dict = {}
        self._notice_seen: tuple | None = None
        # Layout: which portrait panes the operator shows.  Always on the 0x03
        # frame (additive key) so a pane reads it from the same frame it already
        # parses; operator-only to change, defaults to everything visible.
        self.layout: dict = {"force": False, "portrait": False, "demo": False,
                             "panes": {pane: True for pane in LAYOUT_PANES}}
        self._refused_at: dict[str, float] = {}
        self._refusal_log: dict[tuple, dict] = {}
        # Rules ticker: operator-owned strings, persisted so a restart keeps the
        # last list.  Loaded once here; the state frame carries a copy every time.
        self.rules_file = opauth.rules_path()
        try:
            self.rules = opauth.load_rules(path=self.rules_file)
        except opauth.BadRules as exc:
            self.log(f"rules file invalid: {exc}; using defaults")
            self.rules = list(opauth.DEFAULT_RULES)
        self.rng = random.Random()
        self.clock = time.monotonic()     # the clock the loop (or a test) drives
        # Bots: one driver per tank index, and whether it currently holds the seat.
        self._bots: list = []
        self._bot_attached: list[bool] = []
        self._bot_turn: int | None = None
        # Operator runtime controls. ``bots_on`` is a global play/pause for bot
        # driving and survives round rebuilds; ``bot_cfg`` is the live tunable set
        # every existing driver reads on its next turn; ``match_cfg`` is the
        # current game's desired settings, applied when the next round rebuilds.
        self.bots_on = True
        self.bot_cfg = self._default_bot_cfg()
        self.match_cfg = {"hp": MAX_HP, "rounds_to_win": ROUNDS_TO_WIN,
                          "wind_mode": "roll"}
        self._finished_at: float | None = None
        # Liveness: when each tank last produced an accepted control, when its
        # bot was benched, and the stalled turn the game-side watchdog is timing.
        self._last_control: dict[int, float] = {}
        self._control_key: dict[int, tuple] = {}
        self._bench_at: dict[int, float] = {}
        self._stall_key: tuple | None = None
        self._stall_since: float | None = None
        self.stall_bound = STALL_BOUND
        # Observability: last phase tuple seen, and a long interlude/result timer.
        self._phase_seen: tuple | None = None
        self._idle_phase: str | None = None
        self._idle_since: float | None = None
        self._idle_logged = False
        # Diag: the newest events the bridge reported, a ring buffer in memory so
        # the console has a tail even when sqlite is unavailable, and the stream
        # the operator last selected (the bridge persists it too).
        self.diag_db = os.environ.get("TANKTOK_DB") or DIAG_DB
        self._diag: deque[dict] = deque(maxlen=protocol.DIAG_RING)
        self._diag_stream = "default"
        self._diag_seq = 0
        self._diag_dropped = 0         # malformed frames; counted, never logged
        # Pricing mode: the bridge owns the ledger, so the mode it reports is
        # what 0x03 says.  "normal" is the only safe default before a bridge
        # announces; the bridge re-announces its persisted mode on every connect.
        self._pricing_mode = "normal"

    # ``paused`` lives on the Arena so every state frame carries it (B5).
    @property
    def paused(self) -> bool:
        return self.arena.paused

    @paused.setter
    def paused(self, value: bool) -> None:
        self.arena.paused = bool(value)

    # -- lifetime ---------------------------------------------------------
    def serve_forever(self) -> None:
        self._start_match(self.mode)
        self.arena.step(1)  # the first flush is a full frame; also builds screen.back

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((self.host, self.port))
        except OSError:
            listener.close()
            raise
        listener.listen(16)
        listener.setblocking(False)
        self.listener = listener
        self.port = listener.getsockname()[1]
        self.selector.register(listener, selectors.EVENT_READ, None)
        self.running = True

        self.log(f"tanktok M2 panel: http://{self.host}:{self.port}/game")
        self.log(f"  websocket:   ws://{self.host}:{self.port}/game")
        self.log(f"  static:      http://{self.host}:{self.port}/")
        if self.token:
            self.log("operator: token auth enabled")
        else:
            self.log("operator: disabled (no token)")
        if self.bridge_token:
            self.log("bridge: token auth enabled")
        else:
            self.log("bridge: token auth disabled; no socket can drive without a role")

        next_step = time.monotonic()
        try:
            while self.running:
                self.clock = time.monotonic()
                timeout = max(0.0, next_step - self.clock)
                for key, mask in self.selector.select(timeout):
                    if key.data is None:
                        self._accept(listener)
                    else:
                        self._service(key.data, mask)

                now = time.monotonic()
                self.clock = now
                while now >= next_step:
                    if not self.paused:
                        self.arena.step(1)
                        effects.restore_if_spent(self.arena)
                        self._drain_frames()
                        self._bot_runtime(now)      # after the step, on the same clock
                    self._observe(now)
                    # Even a paused match must reach its auto-restart at the end:
                    # otherwise pause on the result screen is dead air forever.
                    self._watch_match(now)
                    next_step += DT
                    if now - next_step > 0.5:      # fell far behind: skip, do not burst
                        next_step = now + DT
                        break
                    now = time.monotonic()
                if self.paused:
                    # Do not replay the skipped frames on resume; the clock restarts
                    # from now.  State keeps flowing at 4 Hz so the panel is alive.
                    next_step = time.monotonic() + DT

                self._push_state(now)
                self._expire_pending(now)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self.running = False
        for client in list(self.clients):
            self._drop(client, "server shutdown", quiet=True)
        if self.listener is not None:
            try:
                self.selector.unregister(self.listener)
            except (KeyError, ValueError):
                pass
            try:
                self.listener.close()
            except OSError:
                pass
            self.listener = None
        try:
            self.selector.close()
        except OSError:
            pass

    # -- the game -> panels seam -----------------------------------------
    def portrait_for(self, client: Client) -> bool:
        """This client's render mode: its URL switch, else the operator default."""
        if client.portrait is not None:
            return client.portrait
        return bool(self.layout["portrait"])

    def _portrait_view(self, rows: int) -> tuple[int, int]:
        """The field band a portrait client gets: ``(top, height)`` in rows.

        The arena renders the one landscape grid, so the battle scene already
        knows where the battlefield starts and how tall it is; a portrait
        client is sent exactly those rows, rebased to 0.  Outside a battle
        (a scene swap) the same 3+3 chrome bands are assumed.
        """
        layout = getattr(getattr(self.arena, "battle", None), "layout", None)
        top = getattr(layout, "fy", None)
        height = getattr(layout, "frows", None)
        if not isinstance(top, int) or not isinstance(height, int) or height <= 0 or top < 0:
            height = max(1, rows - HUD_TOP_ROWS - HUD_BOTTOM_ROWS)
            top = (rows - height) // 2
        top = max(0, min(top, rows - 1))
        height = max(1, min(height, rows - top))
        return top, height

    def _drain_frames(self) -> None:
        for cols, rows, full, payload in self.arena.io.drain():
            if full:
                plain = protocol.encode_full(cols, rows, payload)
                stripped = None
                for client in list(self.clients):
                    if client.ready and client.ws:
                        if self.portrait_for(client):
                            if stripped is None:
                                top, height = self._portrait_view(rows)
                                stripped = protocol.encode_full(
                                    cols, height,
                                    protocol.portrait_records(payload, top, height))
                            self._send_binary(client, stripped)
                        else:
                            self._send_binary(client, plain)
                        client.needs_full = False
            elif payload:
                plain = protocol.encode_delta(payload)
                stripped = None
                for client in list(self.clients):
                    if not (client.ready and client.ws):
                        continue
                    # A client still waiting for its first full frame must never
                    # see a delta painted onto an empty grid (a connect during a
                    # scene swap used to blank the overlay for a whole round).
                    if client.needs_full and not self._snapshot(client):
                        continue
                    if self.portrait_for(client):
                        if stripped is None:
                            top, height = self._portrait_view(rows)
                            band = protocol.portrait_records(payload, top, height)
                            # Chrome-only deltas (header/HUD text) vanish when
                            # the band is cropped; there is nothing to send.
                            stripped = protocol.encode_delta(band) if band else b""
                        if stripped:
                            self._send_binary(client, stripped)
                    else:
                        self._send_binary(client, plain)

    def _snapshot(self, client: Client) -> bool:
        """Send the live grid as 0x01 so a client starts from a real frame.

        Returns False (leaving ``needs_full`` set) when the screen is not built,
        e.g. mid scene swap, so the caller can defer instead of sending deltas.
        """
        cols, rows = self.arena.io.size()
        try:
            records = protocol.pack_cells(self.arena.app.screen.back)
            if self.portrait_for(client):
                top, height = self._portrait_view(rows)
                records = protocol.portrait_records(records, top, height)
                rows = height
            msg = protocol.encode_full(cols, rows, records)
        except (ValueError, IndexError, TypeError) as exc:     # screen not built yet
            self.log(f"snapshot deferred: {exc}")
            client.needs_full = True
            return False
        client.needs_full = False
        self._send_binary(client, msg)
        return True

    # -- match lifecycle, bots and stale overlay data ----------------------
    def _start_match(self, mode: str) -> None:
        """Enter a fresh match and throw away everything scoped to the old one."""
        # Takeover is a live-session grip. A new match must not inherit it: after
        # a finished-match auto-restart it locked every viewer out of the panel
        # with no visible cause.
        if self.takeover is not None:
            self.log(f"takeover: cleared on match start (tank {self.takeover})")
            self.takeover = None
            self.takeover_owner = None
        self.mode = mode
        self.arena.start(mode, hp=self.match_cfg["hp"],
                         target=self.match_cfg["rounds_to_win"],
                         wind=self._wind_value(self.match_cfg["wind_mode"]))
        # ``start`` stages its scene behind a fade; land it now, while this thread
        # owns the arena, so ``battle`` is the new scene and not the old one.
        transition = getattr(self.arena.app, "transition", None)
        scene = getattr(transition, "scene", None)
        if scene is not None:
            self.arena.app.transition = None
            try:
                self.arena.app._swap(scene)
            except Exception as exc:
                self.log(f"mode switch: scene swap failed: {exc}")
        top = self.arena.app.stack[-1] if self.arena.app.stack else None
        if not isinstance(top, BattleScene):
            # ``app.goto`` silently drops a scene while a fade is already in
            # flight, so the swap above can land the *old* screen. The arena then
            # has no world to describe, every state frame fails, and the match is
            # frozen while the process still looks healthy. Land the new battle
            # scene ourselves.
            self.log(f"match: landing the new battle scene (top was {type(top).__name__})")
            self.arena.app.transition = None
            self.arena.app._swap(BattleScene(self.arena.app, self.arena.session))
        if self.arena.app.stack:
            self.arena.battle = self.arena.app.stack[-1]
        self._last_state_json = None
        self._finished_at = None
        self._last_control.clear()
        self._control_key.clear()
        self._bench_at.clear()
        self._stall_key = None
        self._stall_since = None
        self._phase_seen = None
        self._idle_phase = None
        self._idle_since = None
        self._idle_logged = False
        self._clear_overlay("match restart")
        self._attach_bots()

    def _attach_bots(self) -> None:
        """Two Teams has no local tanks, so every seat needs a driver (B2).

        Single Team keeps the game's own AI on the enemy tank (``modes.py`` builds it
        that way), so no bot is seated there on purpose.
        """
        self._bots = []
        self._bot_turn = None
        # Turn key a tank's bench was taken in. A bench outlives its turn when
        # the game cannot advance (a refused fire leaves the human unable to
        # shoot), so the bench must be re-armed at every turn start.
        self._bench_key = {}
        if self.mode != "two":
            self._bot_attached = []
            return
        self._bots = [
            bots.BotDriver(self.arena, index, self._bot_config())
            for index in (0, 1)
        ]
        # A seat an operator is holding stays empty: a bot must never fight a human.
        # ``bots_on`` persists across rebuilds, so a round cannot silently re-enable
        # bot play an operator turned off.
        self._bot_attached = [self.bots_on and self.takeover != index
                              for index in (0, 1)]

    @staticmethod
    def _turn_key(state: dict) -> tuple | None:
        """The turn a state frame is asking for, or None when it asks for none."""
        if state.get("phase") != "AIMING" or state.get("turn") is None:
            return None
        return (state.get("round"), state.get("turn"))

    @staticmethod
    def _default_bot_cfg() -> dict:
        """Bot tunables, seeded from the BotConfig defaults and TANKTOK_BOT_DELAY."""
        delay = BOT_DELAY if BOT_DELAY > 0 else 0.0
        return {
            "delay_min": delay if delay > 0 else 3.0,
            "delay_max": delay if delay > 0 else 7.0,
            "error_deg": 4.0,
            "power_jitter": 3.0,
            "skill_min": 0.5,
            "skill_max": 1.5,
        }

    def _bot_config(self) -> bots.BotConfig:
        cfg = bots.BotConfig(seed=0)
        cfg.error_deg = self.bot_cfg["error_deg"]
        cfg.power_jitter = self.bot_cfg["power_jitter"]
        cfg.skill_range = (self.bot_cfg["skill_min"], self.bot_cfg["skill_max"])
        cfg.min_delay = self.bot_cfg["delay_min"]
        cfg.max_delay = self.bot_cfg["delay_max"]
        return cfg

    def _human_drive(self, index: int | None) -> None:
        """An operator took this tank's seat for this turn: bench its bot."""
        if index is None or not 0 <= index < len(self._bots):
            return
        if self._bot_attached[index]:
            self._bot_attached[index] = False
            try:
                key = self._turn_key(self.arena.state())
            except Exception:
                key = None
            self._bench_key[index] = key
            self._bench_at[index] = self.clock
            self.log(f"bot: tank {index} detached (human took the seat)")

    def _control_queue(self):
        """The battle scene's inbound control queue, or None when there is none."""
        try:
            net = self.arena.session.config.net
        except Exception:
            return None
        return net if hasattr(net, "inbox") else None

    def _unstall(self) -> int:
        """Unblock control flow for the tank the game is waiting on.

        Two things can leave a turn with no actor. The bench (an accepted aim
        detaches the bot for the rest of the turn), and a stale queue entry: the
        scene stops reading its inbox at the first ``fire`` that names another
        tank, so one mis-timed shot blocks every later command, including the
        bot's own. Both are cleared here, and a ``skip`` forces the stalled tank's
        turn to forfeit so the match moves on whatever the queue held.
        """
        net = self._control_queue()
        if net is None:
            return 0
        try:
            state = self.arena.state()
        except Exception:
            return 0
        current = state.get("turn")
        dropped = 0
        if state.get("phase") == "AIMING" and current is not None:
            for msg in list(getattr(net, "inbox", ())):
                if msg.get("t") in ("aim", "power", "fire", "skip") and msg.get("i") != current:
                    net.inbox.remove(msg)
                    dropped += 1
            net.inbox.append({"t": "skip", "i": current})
        return dropped

    def _unseat(self, index: int | None) -> bool:
        """Put the bot back and force the stalled turn forward.

        A bench taken by an accepted aim is only undone when the turn ends, so a
        game that refuses the human's fire leaves a tank nobody drives. This is
        the deterministic way out: re-attach the bot, clear anything that blocks
        the control queue, and skip the turn the game is stuck on.
        """
        if index is None or not 0 <= index < len(self._bots):
            return False
        if self.takeover == index:          # an operator holds that seat on purpose
            return False
        dropped = self._unstall()
        self._bench_key.pop(index, None)
        reattached = not self._bot_attached[index]
        if reattached:
            self._bot_attached[index] = True
        self.log(
            f"bot: tank {index} re-attached (stall: human unseated)"
            if reattached
            else f"bot: tank {index} skip forced (stall, {dropped} stale control dropped)"
        )
        return True

    def _seat_back(self, index: int) -> None:
        """Hand a taken-over tank back to its bot, this turn included.

        Clearing ``takeover`` alone only lets the bot back in at the next turn
        boundary, so a released tank stayed undriven for the rest of its turn
        and the stall watchdog had to force a skip. The bot keeps its own
        per-turn stage, so re-attaching here simply lets it finish the turn it
        had already started.
        """
        if not 0 <= index < len(self._bot_attached):
            return
        self._bench_key.pop(index, None)
        if not self._bot_attached[index]:
            self._bot_attached[index] = True
            self.log(f"bot: tank {index} re-attached (operator released it)")

    def _bot_runtime(self, now: float) -> None:
        """Step every attached bot once, and hand a seat back at the next turn."""
        if not self._bots or not self.bots_on:
            return
        try:
            state = self.arena.state()
        except Exception:
            return
        key = self._turn_key(state)
        turn = key[1] if key is not None else None
        if key != self._bot_turn:
            self._bot_turn = key
            # Scoped to its turn: a bench taken in an earlier turn is over, and a
            # tank that is not the one the game is waiting on has no human owner
            # in this turn either. Both get their bot back.
            for index in range(len(self._bots)):
                if self._bot_attached[index] or self.takeover == index:
                    continue
                if index == turn and self._bench_key.get(index) == key:
                    continue                # the human is driving this turn
                self._bot_attached[index] = True
                self._bench_key.pop(index, None)
                self.log(f"bot: tank {index} re-attached (turn over)")
        for index, driver in enumerate(self._bots):
            if self._bot_attached[index]:
                try:
                    driver.tick(now)
                except RuntimeError:
                    pass        # the turn moved under us; the next step re-reads state

    def _observe(self, now: float) -> None:
        """Journal what the operator needs at 2am: phase moves, long idles, stalls."""
        self._flush_refusals(now)
        try:
            state = self.arena.state()
        except Exception:
            return
        key = (state.get("phase"), state.get("round"), state.get("turn"))
        if key != self._phase_seen:
            old = self._phase_seen
            self._phase_seen = key
            self.log(f"match: phase {old[0] if old else '-'} -> {key[0]} "
                     f"round={key[1]} turn={key[2]}")
        phase = state.get("phase")
        if phase in ("INTERLUDE", "RESULT"):
            if self._idle_phase != phase:
                self._idle_phase, self._idle_since, self._idle_logged = phase, now, False
            elif not self._idle_logged and now - self._idle_since >= IDLE_LOG_DELAY:
                self._idle_logged = True
                self.log(f"match: {phase} for {now - self._idle_since:.0f}s "
                         f"round={state.get('round')} turn={state.get('turn')}; "
                         f"waiting on operator")
        else:
            self._idle_phase = None
            self._idle_since = None
            self._idle_logged = False
        self._watch_stall(now, state)

    def _watch_stall(self, now: float, state: dict) -> None:
        """Recover a turn whose only actor vanished with the bridge.

        A human aim benches the bot for the rest of the turn. If the bridge then
        dies, nothing in the game re-arms it: the phase stays AIMING forever.
        Fire only when this turn's tank has no bot, no operator takeover, and no
        accepted control for ``stall_bound`` seconds. Idempotent: re-attaching
        the bot clears the condition, so the same turn cannot recover twice.
        """
        if self.mode != "two" or not self._bots:
            # Single team has no bot seat to re-arm, but a human-driven turn can
            # still be abandoned; fall through and queue the skip for it.
            if not self._control_key:
                return
        if self.paused or self.takeover is not None:
            self._stall_key = None
            self._stall_since = None
            return
        key = self._turn_key(state)
        if key is None:
            self._stall_key = None
            self._stall_since = None
            return
        index = key[1]
        # A bot holding the seat is the actor: its own delay is legitimate.
        if 0 <= index < len(self._bot_attached) and self._bot_attached[index]:
            self._stall_key = None
            self._stall_since = None
            return
        human = self._bench_key.get(index) == key or self._control_key.get(index) == key
        if not human:
            return                  # nobody has driven this turn: not our failure
        if self._stall_key != key:
            self._stall_key = key
            self._stall_since = max(now,
                                    self._last_control.get(index, now),
                                    self._bench_at.get(index, now))
        if now - self._stall_since < self.stall_bound:
            return
        self._stall_key = None
        self._stall_since = None
        reattached = False
        if 0 <= index < len(self._bot_attached):
            reattached = not self._bot_attached[index]
            self._bot_attached[index] = True
        self._bench_key.pop(index, None)
        self._bench_at.pop(index, None)
        self._last_control[index] = now
        self._unstall()             # drop stale queue entries and queue the skip
        self.log(f"stall: tank {index} turn {key} recovered reason=no-control "
                 f"({self.stall_bound:.0f}s); "
                 f"{'bot re-attached' if reattached else 'no bot seat'}, skip queued")
        self._push_state(now)

    def _watch_match(self, now: float) -> None:
        """Restart a finished match after a short beat, so the stream never idles (S4)."""
        try:
            finished = bool(self.arena.state().get("finished"))
        except Exception:
            # The result scene has no battle world to describe, so ``state``
            # raises once the match has landed on it. That is finished, not
            # unknown: returning here left the arena on the result screen for
            # ever, and every later state frame with it.
            if not getattr(self.arena.session, "over", False):
                return
            finished = True
        if not finished:
            self._finished_at = None
            return
        if self._finished_at is None:
            self._finished_at = now
            self._clear_overlay("match end")
        elif now - self._finished_at >= RESTART_DELAY:
            # A paused result screen is dead air at 2am, when nobody is there to
            # press resume. A new match is a fresh control state, so clear pause
            # as part of the auto-restart and say so.
            if self.paused:
                self.log("match: restarting after finished while paused (clearing pause)")
                self.paused = False
            else:
                self.log("match: restarting after finished")
            self._start_match(self.mode)

    def _clear_overlay(self, reason: str) -> None:
        """Drop the overlay on an explicit event; silence alone never clears it."""
        if self.overlay:
            self.overlay.clear()
            self.log(f"overlay: cleared ({reason})")
            self._last_state_json = None

    def layout_payload(self) -> dict:
        """A copy of the layout block: a frame never hands out live state."""
        return {"force": self.layout["force"],
                "portrait": bool(self.layout["portrait"]),
                "demo": bool(self.layout.get("demo", False)),
                "panes": dict(self.layout["panes"])}

    def state_payload(self, now: float | None = None, diag: bool = False) -> dict:
        """One state frame: the arena's view, the bridge overlay, and server truth.

        ``diag`` adds the operator diagnostics tail (``diag``, ``diag_stream``).
        It is opt-in because those 50 events are the only big part of the frame,
        and only the console reads them; a viewer's 4 Hz push keeps its old size.
        """
        state = self.arena.state()
        if self.overlay:
            state.update(self.overlay)
        # Wallet balance travels beside credits. The bridge owns the coin ledger, so
        # its value wins; a frame from an older bridge falls back to credits, which
        # ARE the coin balance outside FFA (currency "likes" there, so 0 otherwise).
        viewers = state.get("viewers")
        if isinstance(viewers, list):
            cleaned = []
            for viewer in viewers:
                if not isinstance(viewer, dict):
                    continue
                viewer = dict(viewer)          # never mutate the bridge's live payload
                if "coins" not in viewer:
                    viewer["coins"] = int(viewer.get("credits") or 0) if state.get("currency") != "likes" else 0
                cleaned.append(viewer)
            state["viewers"] = cleaned
        # Simulator arming: the console shows one badge while fake viewers are
        # on the roster. Two fields only, so every 0x03 frame stays small.
        state["sim"] = {
            "enabled": True,
            "fake_viewers": sum(
                1 for viewer in (state.get("viewers") or [])
                if isinstance(viewer, dict)
                and str(viewer.get("id", "")).startswith("sim-")),
        }
        # Server-owned keys win over the overlay: a bridge must not be able to
        # forge the pause flag or claim a bot seat it does not hold.
        state["paused"] = bool(self.paused)
        state["bots"] = list(self._bot_attached)
        state["bots_on"] = bool(self.bots_on)
        state["bot_cfg"] = dict(self.bot_cfg)
        state["match_cfg"] = {"hp": self.match_cfg["hp"],
                              "rounds_to_win": self.match_cfg["rounds_to_win"],
                              "wind_mode": self.match_cfg["wind_mode"]}
        # The operator-owned rules list, in display order. Server truth, so the
        # overlay cannot forge it; a copy, so a frame never hands out live state.
        state["rules"] = list(self.rules)
        # The live aim/power of the tank whose turn it is, read from the same staged
        # slot the aim/power commands write and ``_control``'s fire resolves, so the
        # HUD can never disagree with the shot. Omitted between rounds, like ``wind``.
        battle = self.arena.battle
        current = getattr(battle, "current", None)
        if (current is not None and getattr(battle, "world", None) is not None
                and self._round_active()):
            try:
                slot = self.arena._slot(current)
                state["aim"] = int(round(slot["angle"]))
                state["power"] = int(round(slot["power"]))
            except Exception:
                pass
        # Unconditional, additive: the portrait panes read it from the frame they
        # already parse, and the shape does not depend on anyone having touched it.
        state["layout"] = self.layout_payload()
        # The bridge must not bill a turn an operator is driving by hand. Only
        # present while a takeover is active, so the base frame shape is stable.
        if self.takeover is not None:
            state["takeover"] = self.takeover
        # A notice already on the frame becomes one event, exactly once per text:
        # panes show each id once and rank kinds themselves, so this is not sequenced.
        notice = state.get("notice")
        if isinstance(notice, dict) and notice.get("text"):
            key = (notice.get("for"), notice.get("text"))
            if key != self._notice_seen:
                self._notice_seen = key
                self.arena.event("notice", str(notice["text"]))
        elif notice is None:
            self._notice_seen = None
        # Diag: the newest 50 events (a low-priority safety net; the live push is
        # the primary path) and which stream the operator selected, with the
        # per-stream tail the ring buffer can prove was seen.  Copies, so a frame
        # never hands out live state; the event dicts are json-ready already.
        # Operator-only: the tail is the one big part of a frame, and a viewer has
        # no use for (or right to) the chat/gift detail it carries.
        if diag:
            state["diag"] = [dict(ev) for ev in list(self._diag)[-protocol.DIAG_TAIL:]]
            state["diag_stream"] = {"id": self._diag_stream,
                                    "observed": self._diag_observed()}
        # Which economy is live.  Carried for every client, not just the console:
        # a flat1 gift banks one coin, so the frame itself says the economy is a
        # test one rather than leaving a viewer to infer it from odd balances.
        state["pricing"] = {"mode": self._pricing_mode}
        return state

    def _diag_observed(self) -> list[dict]:
        """Per stream: newest ts seen and how many events, from the ring buffer."""
        seen: dict[str, dict] = {}
        for event in self._diag:
            name = event.get("stream") or ""
            entry = seen.get(name)
            if entry is None:
                seen[name] = {"stream": name, "lastTs": event.get("ts") or 0,
                              "count": 1}
                continue
            entry["count"] += 1
            ts = event.get("ts") or 0
            if ts > entry["lastTs"]:
                entry["lastTs"] = ts
        return sorted(seen.values(), key=lambda item: (-item["lastTs"],
                                                       item["stream"]))

    def advance(self, seconds: float) -> float:
        """Step ``seconds`` of virtual time exactly as the live loop does.

        The live loop paces this on ``time.monotonic()``; a test calls ``advance`` to
        run a match with no wall-clock wait.  Returns the new virtual clock.
        """
        for _ in range(max(1, int(round(seconds / DT)))):
            if not self.paused:
                self.arena.step(1)
                effects.restore_if_spent(self.arena)
                self._bot_runtime(self.clock)
            self._observe(self.clock)
            self._watch_match(self.clock)
            self.clock += DT
        return self.clock

    def _push_state(self, now: float) -> None:
        try:
            state = self.state_payload(now)
        except Exception as exc:               # a scene swap mid-frame: keep the last one
            self.log(f"state unavailable: {exc}")
            return
        text = json.dumps(state, separators=(",", ":"), ensure_ascii=False)
        if text != self._last_state_json or now - self._last_state_at >= STATE_INTERVAL:
            self._last_state_json = text      # the event-less shape: an event is a one-off
            ready = [c for c in self.clients if c.ready and c.ws]
            if ready:
                item = self.arena.take_event()
                if item is not None:
                    # One happening per frame, in id order. Panes dedupe by id and rank
                    # kinds themselves; the server never sequences or merges them.
                    state["event"] = item
                    text = json.dumps(state, separators=(",", ":"), ensure_ascii=False)
            self._last_state_at = now
            msg = bytes((protocol.STATE,)) + text.encode("utf-8")
            operators = [c for c in ready if c.role == ROLE_OPERATOR]
            for client in ready:
                if client.role != ROLE_OPERATOR:
                    self._send_binary(client, msg)
            if operators:
                # The console alone gets the diagnostics tail.  Rebuilt from the
                # same state dict, so the two frames can never disagree.
                full = dict(state)
                full["diag"] = [dict(ev) for ev in
                                list(self._diag)[-protocol.DIAG_TAIL:]]
                full["diag_stream"] = {"id": self._diag_stream,
                                       "observed": self._diag_observed()}
                op_text = json.dumps(full, separators=(",", ":"),
                                     ensure_ascii=False)
                op_msg = bytes((protocol.STATE,)) + op_text.encode("utf-8")
                for client in operators:
                    self._send_binary(client, op_msg)

    # -- socket plumbing --------------------------------------------------
    def _accept(self, listener: socket.socket) -> None:
        try:
            sock, addr = listener.accept()
        except (BlockingIOError, InterruptedError):
            return
        except OSError as exc:
            self.log(f"accept failed: {exc}")
            return
        if len(self.clients) >= MAX_CLIENTS:
            try:
                sock.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                             b"Connection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
            self.log(f"client {addr[0]}:{addr[1]} refused: connection cap {MAX_CLIENTS} reached")
            return
        sock.setblocking(False)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        client = Client(sock, addr)
        self.clients.append(client)
        self.selector.register(sock, selectors.EVENT_READ, client)
        self.log(f"client {addr[0]}:{addr[1]} connected (role={client.role})")

    def _service(self, client: Client, mask: int) -> None:
        """One client's readiness. Any failure here drops that client only."""
        try:
            self._service_one(client, mask)
        except Exception as exc:  # noqa: BLE001 - one socket must not kill the panel
            self.log(f"client {client.addr[0]}:{client.addr[1]} fault: "
                     f"{type(exc).__name__}; dropped")
            self._drop(client, "internal error")

    def _service_one(self, client: Client, mask: int) -> None:
        if client.closed:
            return
        if mask & selectors.EVENT_WRITE:
            self._flush(client)
        if client.closed or not (mask & selectors.EVENT_READ):
            return
        try:
            data = client.sock.recv(65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self._drop(client, "recv error")
            return
        if not data:
            self._drop(client, "closed by peer")
            return
        client.rbuf += data
        if not client.ws:
            self._handshake(client)
        if client.ws and not client.closed:
            self._read_ws(client)

    def _send_text(self, client: Client, message: str) -> None:
        """One text WebSocket frame."""
        self._send(client, _frame(0x1, message.encode("utf-8")))

    def _send_binary(self, client: Client, message: bytes) -> None:
        """One protocol message inside an unmasked binary WebSocket frame."""
        self._send(client, _frame(0x2, message))

    def _send(self, client: Client, data: bytes) -> None:
        if client.closed:
            return
        client.outbuf += data
        if len(client.outbuf) > MAX_OUTBOUND:
            self._drop(client, "outbound buffer overflow")
            return
        self._flush(client)

    def _flush(self, client: Client) -> None:
        if client.closed:
            return
        if client.outbuf:
            try:
                sent = client.sock.send(client.outbuf)
                if sent:
                    del client.outbuf[:sent]
            except (BlockingIOError, InterruptedError):
                pass
            except OSError:
                self._drop(client, "send error")
                return
        if client.outbuf:
            self._want_write(client, True)
        else:
            self._want_write(client, False)
            if client.close_after:
                self._drop(client, "response sent")

    def _want_write(self, client: Client, want: bool) -> None:
        if client.write_reg == want or client.closed:
            return
        client.write_reg = want
        events = selectors.EVENT_READ | (selectors.EVENT_WRITE if want else 0)
        try:
            self.selector.modify(client.sock, events, client)
        except (KeyError, ValueError, OSError):
            pass

    def _drop(self, client: Client, why: str, quiet: bool = False) -> None:
        if client.closed:
            return
        client.closed = True
        try:
            self.selector.unregister(client.sock)
        except (KeyError, ValueError, OSError):
            pass
        try:
            client.sock.close()
        except OSError:
            pass
        try:
            self.clients.remove(client)
        except ValueError:
            pass
        if client is self.bridge:
            self.bridge = None
        # Takeover freezes the bridge clock and the stall watchdog ignores the
        # tank, so an operator who closes the console used to leave the arena in
        # AIMING for the rest of the match. Release it with the socket that set it.
        if self.takeover is not None and (
            client is self.takeover_owner
            or (self.takeover_owner is None and client.role == ROLE_OPERATOR)
        ):
            tank = self.takeover
            self.takeover = None
            self.takeover_owner = None
            self.log(f"takeover: released on operator socket drop (tank {tank})")
        if not quiet:
            self.log(f"client {client.addr[0]}:{client.addr[1]} "
                     f"(role={client.role}) dropped: {why}")

    def _session_name(self) -> str:
        """A name an operator recognises, built from non-secret fields only."""
        return f"tanktok · {self.mode} match · port {self.port}"

    def _sessions(self) -> list[dict]:
        """The sessions this server can offer: names and opaque ids, no secrets.

        One process holds one live match, so this is honestly zero (no operator
        token configured, nothing to choose) or one.  It never invents entries.
        """
        if not self.token:
            return []
        return [{"id": self.session_id, "name": self._session_name()}]

    def _prune_tickets(self, now: float) -> None:
        for ticket, (expires, _sid) in list(self._tickets.items()):
            if now > expires:
                del self._tickets[ticket]

    def _mint_ticket(self, now: float) -> str | None:
        if not self.token:
            return None
        self._prune_tickets(now)
        while len(self._tickets) >= MAX_TICKETS:
            del self._tickets[next(iter(self._tickets))]
        ticket = secrets.token_urlsafe(24)
        self._tickets[ticket] = (now + TICKET_TTL, self.session_id)
        return ticket

    def _claim_ticket(self, presented, now: float) -> str | None:
        """Spend a ticket once; return its session id, or ``None``."""
        if not isinstance(presented, str) or not presented:
            return None
        entry = self._tickets.pop(presented, None)   # single use, even if stale
        if entry is None or not self.token:
            return None
        expires, session_id = entry
        if now > expires or session_id != self.session_id:
            return None
        return session_id

    def _sessions_http(self, client: Client, headers: dict) -> None:
        if not self._origin_ok(headers):
            self._http(client, 403, b'{"ok":false,"reason":"cross-origin"}',
                       "application/json; charset=utf-8")
            return
        # Minting a ticket is auth, so it needs proof from the reverse proxy.
        # Cookie-gate the page in nginx and have oauth2-proxy set this header;
        # the app never trusts a peer address, an Origin, X-Forwarded-* or a
        # query parameter for this decision.  No header, no ticket.
        if not headers.get(b"x-auth-request-email", b"").strip():
            now = time.monotonic()
            if now - self._listing_refused_at >= REFUSE_LOG_INTERVAL:
                self._listing_refused_at = now
                self.log("session listing refused: the request carries no "
                         "X-Auth-Request-Email; no ticket minted")
            body = json.dumps({
                "ok": False,
                "reason": "auth-required",
                "message": "the operator page requires a signed-in session",
            }).encode("utf-8")
            self._http(client, 403, body, "application/json; charset=utf-8")
            return
        now = time.monotonic()
        sessions = []
        for session in self._sessions():
            entry = dict(session)
            entry["ticket"] = self._mint_ticket(now)
            sessions.append(entry)
        body = json.dumps({"ok": True, "sessions": sessions}).encode("utf-8")
        self._http(client, 200, body, "application/json; charset=utf-8")

    # -- HTTP + handshake -------------------------------------------------
    def _authorise(self, client: Client, presented) -> bool:
        """Token decides, and only the token.

        There is no address fallback: with no operator token configured no
        socket is an operator, so a misconfigured deploy is closed rather than
        open. Local development passes ``--operator-token``.
        """
        return bool(self.token) and opauth.matches(self.token, presented)

    def _origin_ok(self, headers: dict) -> bool:
        """Browsers must connect from the page's own origin.

        A missing ``Origin`` means a non-browser client (the Node bridge, a
        native probe), which carries no ambient cookie/console authority; those
        still face token auth. A present one must match the Host the client
        dialled, so another site cannot ride a viewer's browser into the socket.
        """
        origin = headers.get(b"origin")
        if not origin:
            return True
        host = headers.get(b"host", b"").strip().decode("latin-1").lower()
        try:
            netloc = urlsplit(origin.decode("latin-1")).netloc.lower()
        except ValueError:
            return False
        return bool(netloc) and netloc == host

    def _handshake(self, client: Client) -> None:
        end = client.rbuf.find(b"\r\n\r\n")
        if end < 0:
            if len(client.rbuf) > HEADER_LIMIT:
                self._drop(client, "request header too large")
            return
        head = bytes(client.rbuf[:end])
        del client.rbuf[:end + 4]

        lines = head.split(b"\r\n")
        try:
            method, target, _version = lines[0].decode("latin-1").split(" ", 2)
        except ValueError:
            self._http(client, 400, b"bad request")
            return
        headers = {}
        for line in lines[1:]:
            if b":" in line:
                name, value = line.split(b":", 1)
                headers[name.strip().lower()] = value.strip()

        path, _, query = target.partition("?")
        upgrade = headers.get(b"upgrade", b"").lower()
        key = headers.get(b"sec-websocket-key")

        if path == "/game" and b"websocket" in upgrade and key:
            if not self._origin_ok(headers):
                self._http(client, 403, b"cross-origin websocket refused")
                return
            accept = base64.b64encode(hashlib.sha1(key + GUID).digest()).decode("ascii")
            response = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
            self._set_role(client, ROLE_OPERATOR if self._authorise(client, _query_token(query))
                           else ROLE_VIEWER)
            client.portrait = _query_flag(query, "portrait")
            client.ws = True
            client.ready = True
            self.log(f"client {client.addr[0]}:{client.addr[1]} websocket open ({client.role})")
            self._send(client, response)
            self._snapshot(client)
            # State goes out on connect, not only on the next change: an OBS
            # source opened mid-stream must paint live overlay data at once.
            self._push_state(self.clock)
            return

        if method == "GET" and path == "/control" and _wants_json(headers, query):
            self._sessions_http(client, headers)
            return

        if method != "GET":
            self._http(client, 400, b"only GET is served")
            return
        name = STATIC.get(path)
        if name is None and path.startswith("/m/"):
            # Portrait pane set: one browser source per pane, served straight out
            # of web/m. Flat directory only, so a request cannot climb out of it.
            rel = path[3:]
            if rel and "/" not in rel and ".." not in rel and Path(rel).suffix in CONTENT_TYPES:
                name = "m/" + rel
        if name is None:
            self._http(client, 404, b"not found")
            return
        try:
            body = (WEB_ROOT / name).read_bytes()
        except OSError:
            self._http(client, 404, b"missing web asset")
            return
        self._http(client, 200, body, CONTENT_TYPES.get(Path(name).suffix,
                                                         "application/octet-stream"))

    def _http(self, client: Client, status: int, body: bytes,
              content_type: str = "text/plain; charset=utf-8") -> None:
        head = (
            f"HTTP/1.1 {status} {REASONS.get(status, 'Error')}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        client.close_after = True
        self._send(client, head + body)

    # -- WebSocket framing ------------------------------------------------
    def _read_ws(self, client: Client) -> None:
        while not client.closed:
            buf = client.rbuf
            if len(buf) < 2:
                return
            b1, b2 = buf[0], buf[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            offset = 2
            if length == 126:
                if len(buf) < 4:
                    return
                length = struct.unpack_from(">H", buf, 2)[0]
                offset = 4
            elif length == 127:
                if len(buf) < 10:
                    return
                length = struct.unpack_from(">Q", buf, 2)[0]
                offset = 10
            if length > MAX_INBOUND:
                self._drop(client, "inbound frame too large")
                return
            mask_key = None
            if masked:
                if len(buf) < offset + 4:
                    return
                mask_key = bytes(buf[offset:offset + 4])
                offset += 4
            total = offset + length
            if len(buf) < total:
                return
            payload = bytes(buf[offset:total])
            del client.rbuf[:total]
            if mask_key is not None:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            self._on_frame(client, opcode, fin, payload)

    def _on_frame(self, client: Client, opcode: int, fin: bool, payload: bytes) -> None:
        if opcode == 0x8:                      # close
            self._send(client, _frame(0x8, b""))
            client.close_after = True
            self._flush(client)
            return
        if opcode == 0x9:                      # ping
            self._send(client, _frame(0xA, payload))
            return
        if opcode == 0xA:                      # pong
            return
        if opcode in (0x1, 0x2):
            if not fin:
                client.frag = bytearray(payload)
                client.frag_op = opcode
                return
            if opcode == 0x1:
                self._command(client, payload)
            return
        if opcode == 0x0:                      # continuation
            if client.frag is None:
                self._drop(client, "unexpected continuation frame")
                return
            client.frag += payload
            if len(client.frag) > MAX_INBOUND:
                self._drop(client, "inbound message too large")
                return
            if fin:
                data = bytes(client.frag)
                kind = client.frag_op
                client.frag = client.frag_op = None
                if kind == 0x1:
                    self._command(client, data)
            return
        self._drop(client, f"unsupported opcode 0x{opcode:x}")

    # -- commands ---------------------------------------------------------
    def _refuse(self, client: Client, reason: str) -> None:
        now = time.monotonic()
        addr_str = f"{client.addr[0]}:{client.addr[1]}"
        last = self._refused_at.get(addr_str, 0.0)
        if now - last >= REFUSE_LOG_INTERVAL:
            self._refused_at[addr_str] = now
            self.log(f"client {addr_str} command refused: {reason}")

    def _command(self, client: Client, data: bytes) -> None:
        """Parse and execute one text frame; a bad frame drops that client only."""
        try:
            self._handle_command(client, data)
        except Exception as exc:  # noqa: BLE001 - RecursionError included
            self.log(f"client {client.addr[0]}:{client.addr[1]} command fault: "
                     f"{type(exc).__name__}; dropped")
            self._drop(client, "bad command")

    def _handle_command(self, client: Client, data: bytes) -> None:
        try:
            command = protocol.parse_command(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
            self.log(f"client {client.addr[0]}:{client.addr[1]} sent an invalid command; dropped")
            self._drop(client, "invalid command")
            return

        kind = command.get("t")

        if kind == "auth":
            self._authenticate(client, command)
            return

        if kind == "control_result":
            # Only the bridge answers a pending ledger command.
            if client.role != ROLE_BRIDGE:
                self._reply(client, {"ok": False, "reason": "refused-role", "cmd": kind})
                return
            self._complete_control(command)
            return

        if kind == "sim" and client.role == ROLE_BRIDGE:
            # The bridge's answer to an operator's simulated event: relayed
            # unchanged to the op that asked, never treated as a new request.
            self._complete_sim(command)
            return

        if kind == "diag" and client.role == ROLE_BRIDGE:
            # A live diag event from the bridge: validate, keep, forward. Never a
            # reply and never a raise; a malformed frame is dropped and counted.
            self._accept_diag(command)
            return

        if kind == "stream" and client.role == ROLE_BRIDGE:
            # The bridge's answer to an operator's selection: unchanged, to the
            # operators only, and a successful id becomes the remembered one.
            self._stream_result(command)
            return

        if kind == "pricing" and client.role == ROLE_BRIDGE:
            # The bridge's pricing answer, or its re-announcement after a
            # restart: the mode it reports is the ledger's real mode, so it
            # becomes the field every 0x03 carries.
            self._pricing_result(command)
            return

        if kind in OPERATOR_COMMANDS and client.role != ROLE_OPERATOR:
            # The bridge owns the overlay and every game effect (special round,
            # shell menu, Money Gun heal); nothing else operator-only is its job.
            if not (client.role == ROLE_BRIDGE and kind in ("overlay", "effect")):
                self._refuse(client, f"unauthorised operator command '{kind}'")
                self._reply(client, {"ok": False, "reason": "refused-auth", "cmd": kind})
                return

        if kind == "state":
            self._send_binary(client, protocol.encode_state(
                self.state_payload(diag=(client.role == ROLE_OPERATOR))))
        elif kind == "overlay":
            payload = command.get("data")
            if isinstance(payload, dict):
                self.overlay.update(payload)
                self._push_state(self.clock)
        elif kind == "effect":
            reply = self._effect(command)
            self._send_text(client, json.dumps(reply, separators=(",", ":")))
        elif kind in ("aim", "power", "fire"):
            index = self._command_index(command)
            if not self._may_control(client):
                self._refuse(client, f"role '{client.role}' may not drive the tank")
                detail = self._control_refusal(command, index)
                detail["reason"] = "refused-role"
                self._reply(client, detail)
                return
            ok = bool(self._control(command, client))
            # One immediate reply per control command (B1): without it a dropped
            # shot is indistinguishable from a queued one for the caller.  A
            # refusal carries the game's phase and turn, so the journal explains
            # itself instead of ending in "no reason".
            reply = {"ok": ok, "cmd": kind, "i": index}
            if not ok:
                reply = self._control_refusal(command, index)
            else:
                self._human_drive(index)
            self._reply(client, reply)
        elif kind == "unseat":
            if not self._may_control(client):
                self._refuse(client, f"role '{client.role}' may not unseat a tank")
                self._reply(client, {"ok": False, "cmd": kind, "reason": "refused-role"})
                return
            index = self._command_index(command)
            ok = self._unseat(index)
            self._reply(client, {"ok": ok, "cmd": kind, "i": index})
        elif kind in CONTROL_COMMANDS:
            self._relay_control(client, kind, command)
        elif kind in ("pause", "resume", "takeover", "release", "inject", "mode",
                      "layout", "bots", "botcfg", "match"):
            self._reply(client, self._operate(client, kind, command))
        elif kind == "rules":
            self._rules_command(client, command)
        elif kind == "diag":
            self._diag_query(client, command)
        elif kind == "stream":
            self._stream_command(client, command)
        elif kind == "pricing":
            self._pricing_command(client, command)
        elif kind == "sim":
            self._relay_sim(client, command)

    def _reply(self, client: Client, payload: dict) -> None:
        self._send_text(client, json.dumps(payload, separators=(",", ":")))

    # -- roles and the bridge relay ----------------------------------------
    def _set_role(self, client: Client, role: str) -> None:
        changed = client.role != role
        client.role = role
        client.operator = role == ROLE_OPERATOR
        if changed:
            self.log(f"client {client.addr[0]}:{client.addr[1]} role={role}")

    def _authenticate(self, client: Client, command: dict) -> None:
        """First-frame promotion: ``role: bridge`` or the operator token."""
        if command.get("role") == ROLE_BRIDGE:
            ok = bool(self.bridge_token) and opauth.matches(
                self.bridge_token, command.get("token"))
            if ok:
                self._set_role(client, ROLE_BRIDGE)
                self.bridge = client
                self.log(f"client {client.addr[0]}:{client.addr[1]} authenticated as bridge")
            else:
                self._refuse(client, "bridge token refused")
            self._reply(client, {"ok": ok, "role": client.role})
            return

        # Session picker path: an opaque single-use ticket, never the token.
        # The ticket is minted on /control (the OAuth-gated route) moments
        # before, so possession means "this browser loaded the console".
        if "ticket" in command:
            session_id = self._claim_ticket(command.get("ticket"), time.monotonic())
            wanted = command.get("session")
            ok = session_id is not None and wanted in (None, session_id)
            if ok:
                self._set_role(client, ROLE_OPERATOR)
                self.log(f"client {client.addr[0]}:{client.addr[1]} authenticated "
                         f"with a session ticket ({self._session_name()})")
            else:
                self._refuse(client, "session ticket refused")
            reply = {"ok": ok, "operator": client.operator}
            if ok:
                reply["session"] = {"id": session_id, "name": self._session_name()}
            self._reply(client, reply)
            return

        # Operator path: the token is the only credential.
        ok = self._authorise(client, command.get("token"))
        if ok:
            self._set_role(client, ROLE_OPERATOR)
        self._reply(client, {"ok": ok, "operator": client.operator})

    def _may_control(self, client: Client) -> bool:
        """Only an authenticated operator or bridge drives the tank.

        There is deliberately no fail-open branch: an unset bridge token means
        no bridge identity exists, not that every viewer becomes a controller.
        """
        return client.role in (ROLE_OPERATOR, ROLE_BRIDGE)

    def _relay_control(self, client: Client, kind: str, command: dict) -> None:
        """Forward ``seat``/``kick``/``credits``/``reset`` to the bridge.

        No reply goes to the operator here: the bridge owns the ledger, so its
        answer is the only truthful one.  The pending id never leaves the server.
        """
        if self.bridge is None or self.bridge.closed:
            self._reply(client, {"ok": False, "reason": "no-bridge", "cmd": kind})
            return
        self._control_seq += 1
        cid = self._control_seq
        payload = {k: v for k, v in command.items() if k not in ("t", "id")}
        payload.update({"t": "control", "id": cid, "cmd": kind})
        self._pending[cid] = {
            "client": client,
            "cmd": kind,
            "expires": time.monotonic() + CONTROL_TIMEOUT,
        }
        self._send_text(self.bridge, json.dumps(payload, separators=(",", ":")))

    def _relay_sim(self, client: Client, command: dict) -> None:
        """Forward one simulator action to the bridge, which owns the event.

        The frame reaches the bridge exactly as the console wrote it (minus
        ``t``), plus the server's pending id so the answer can be matched back.
        The pending id never leaves the server.
        """
        action = command.get("action")
        if not isinstance(action, str) or action not in SIM_ACTIONS:
            self._reply(client, {"t": "sim", "ok": False, "reason": "bad-field:action"})
            return
        if self.bridge is None or self.bridge.closed:
            self._reply(client, {"t": "sim", "ok": False, "action": action,
                                 "reason": "no-bridge"})
            return
        self._control_seq += 1
        cid = self._control_seq
        payload = {k: v for k, v in command.items() if k not in ("t", "id")}
        payload.update({"t": "sim", "id": cid})
        self._pending[cid] = {
            "client": client,
            "cmd": "sim",
            "sim": True,
            "action": action,
            "expires": time.monotonic() + CONTROL_TIMEOUT,
        }
        self._send_text(self.bridge, json.dumps(payload, separators=(",", ":")))

    def _complete_sim(self, command: dict) -> None:
        """Route the bridge's simulator answer to the operator that asked."""
        try:
            cid = int(command.get("id"))
        except (TypeError, ValueError):
            return
        entry = self._pending.pop(cid, None)
        if entry is None or not entry.get("sim"):
            return
        client = entry["client"]
        if client.closed:
            return
        reply = {k: v for k, v in command.items() if k != "id"}
        reply["t"] = "sim"
        reply.setdefault("action", entry.get("action"))
        reply["ok"] = bool(command.get("ok"))
        self._reply(client, reply)

    def _complete_control(self, command: dict) -> None:
        try:
            cid = int(command.get("id"))
        except (TypeError, ValueError):
            return
        entry = self._pending.pop(cid, None)
        if entry is None:                 # unknown, stale or already timed out
            return
        client = entry["client"]
        if client.closed:
            return
        reply = {"ok": bool(command.get("ok")), "cmd": entry["cmd"]}
        detail = command.get("detail")
        if detail is not None:
            reply["detail"] = detail
        self._reply(client, reply)
        # An operator reset is an explicit end: the ledger is starting over, so
        # the stale roster must not keep painting until the bridge republishes.
        if entry["cmd"] == "reset" and reply["ok"]:
            self._clear_overlay("operator reset")
            self._push_state(self.clock)

    def _expire_pending(self, now: float) -> None:
        for cid, entry in list(self._pending.items()):
            if now < entry["expires"]:
                continue
            del self._pending[cid]
            client = entry["client"]
            if not client.closed:
                if entry.get("sim"):
                    self._reply(client, {"t": "sim", "ok": False, "action":
                                         entry.get("action"),
                                         "reason": "bridge-timeout"})
                else:
                    self._reply(client, {"ok": False, "reason": "bridge-timeout",
                                         "cmd": entry["cmd"]})

    # -- diag: the bridge's event feed and the operator's history query ----
    def _accept_diag(self, command: dict) -> None:
        """Keep one bridge diag event, then push it live to every operator.

        A malformed frame is not an error: it is counted and dropped.  Its
        contents are never logged, only the count of frames that failed.
        """
        event = protocol.normalise_diag_event(command.get("ev"))
        if event is None:
            self._diag_dropped += 1
            return
        if not event["id"]:
            self._diag_seq += 1
            event["id"] = f"diag-{event['ts']}-{self._diag_seq}"
        self._diag.append(event)
        self._push_diag(event)

    def _push_diag(self, event: dict) -> None:
        """Live frame to operators only: never a viewer, never the bridge."""
        payload = json.dumps({"t": "diag", "ev": event, "live": True},
                             separators=(",", ":"), ensure_ascii=False)
        frame = _frame(0x1, payload.encode("utf-8"))
        for client in list(self.clients):
            if (client.ws and not client.closed
                    and client.role == ROLE_OPERATOR):
                self._send(client, frame)

    def _diag_query(self, client: Client, command: dict) -> None:
        """Operator history query: sqlite read-only, or the ring buffer's no-data."""
        qid = command.get("id")
        reply = {"t": "diag", "id": qid}
        try:
            found = self._diag_read(command)
        except Exception:                     # noqa: BLE001 - never a 500
            found = None
        if found is None:
            reply.update({"ok": False, "reason": "no-history"})
        else:
            events, next_before = found
            reply.update({"ok": True, "events": events,
                          "nextBefore": next_before, "count": len(events)})
        self._send_text(client, json.dumps(reply, separators=(",", ":"),
                                           ensure_ascii=False))

    @staticmethod
    def _diag_limit(command: dict) -> int:
        limit = command.get("limit")
        if isinstance(limit, bool) or not isinstance(limit, int):
            return 100
        return max(1, min(500, limit))

    def _diag_read(self, command: dict):
        """(events, nextBefore) from the bridge's sqlite, or None if unreadable."""
        path = self.diag_db
        if not path or not os.path.isfile(path):
            return None
        where: list[str] = []
        args: list = []
        kinds = command.get("kinds")
        if isinstance(kinds, list):
            wanted = [kind for kind in kinds
                      if isinstance(kind, str) and kind in protocol.DIAG_KINDS]
            if not wanted:
                return [], None               # a filter that matches nothing
            where.append("kind IN (%s)" % ",".join("?" * len(wanted)))
            args.extend(wanted)
        for name, column in (("since", "ts >= ?"), ("before", "ts < ?")):
            value = command.get(name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            where.append(column)
            args.append(int(value))
        text = command.get("q")
        if isinstance(text, str) and text:
            pattern = "%" + (text.lower().replace("\\", "\\\\")
                             .replace("%", "\\%").replace("_", "\\_")) + "%"
            where.append("(lower(user_name) LIKE ? ESCAPE '\\'"
                         " OR lower(detail) LIKE ? ESCAPE '\\')")
            args.extend((pattern, pattern))
        user = command.get("user")
        if isinstance(user, (str, int)) and not isinstance(user, bool):
            where.append("user_id = ?")
            args.append(user)
        limit = self._diag_limit(command)
        sql = "SELECT * FROM events"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY ts DESC, id DESC LIMIT ?"
        args.append(limit + 1)                # one extra tells us there is more
        try:
            uri = Path(path).resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False,
                                   timeout=1.0)
        except sqlite3.Error:
            return None
        try:
            cursor = conn.execute(sql, args)
            columns = [item[0] for item in cursor.description or ()]
            rows = cursor.fetchall()
        except sqlite3.Error:
            return None
        finally:
            conn.close()
        events = [self._diag_row(columns, row) for row in rows[:limit]]
        next_before = events[-1]["ts"] if len(rows) > limit and events else None
        return events, next_before

    @staticmethod
    def _diag_row(columns: list[str], row) -> dict:
        record = dict(zip(columns, row))
        detail = record.get("detail")
        if isinstance(detail, str):
            try:
                detail = json.loads(detail)
            except ValueError:
                detail = {"text": detail}
        elif not isinstance(detail, dict):
            detail = {}
        kind = record.get("kind")
        outcome = record.get("outcome")
        return {
            "id": record.get("id"),
            "ts": record.get("ts") or 0,
            "kind": kind if kind in protocol.DIAG_KINDS else "unknown",
            "stream": record.get("stream") or "",
            "user": {"id": record.get("user_id") or "",
                     "name": record.get("user_name") or ""},
            "detail": detail,
            "outcome": outcome if outcome in protocol.DIAG_OUTCOMES else "none",
            "reason": record.get("reason") or "",
        }

    def _stream_command(self, client: Client, command: dict) -> None:
        """Relay a stream selection to the bridge; the bridge's answer comes back."""
        wanted = command.get("id")
        if not isinstance(wanted, str) or not wanted:
            self._reply(client, {"t": "stream", "ok": False, "id": wanted,
                                 "reason": "bad-args"})
            return
        self._diag_stream = wanted            # remembered even before the answer
        if self.bridge is None or self.bridge.closed:
            self._reply(client, {"t": "stream", "ok": False, "id": wanted,
                                 "reason": "no-bridge"})
            return
        self._reply(self.bridge, {"t": "stream", "id": wanted})

    def _stream_result(self, command: dict) -> None:
        """The bridge's stream answer: to operators only, id remembered on success."""
        reply: dict = {"t": "stream", "ok": bool(command.get("ok"))}
        wanted = command.get("id")
        if isinstance(wanted, str):
            reply["id"] = wanted
            if reply["ok"]:
                self._diag_stream = wanted
        reason = command.get("reason")
        if isinstance(reason, str):
            reply["reason"] = reason
        payload = json.dumps(reply, separators=(",", ":"))
        for client in list(self.clients):
            if (client.ws and not client.closed
                    and client.role == ROLE_OPERATOR):
                self._send_text(client, payload)

    def _pricing_command(self, client: Client, command: dict) -> None:
        """Relay a pricing-mode change to the bridge; the bridge owns the mode.

        The field is validated here as well as in the bridge, so a bad mode is
        refused before anything is remembered or forwarded: a refused frame
        changes nothing at all.
        """
        mode = command.get("mode")
        if mode not in PRICING_MODES:
            self._reply(client, {"t": "pricing", "ok": False,
                                 "reason": "bad-field:mode"})
            return
        if self.bridge is None or self.bridge.closed:
            self._reply(client, {"t": "pricing", "ok": False, "mode": mode,
                                 "reason": "no-bridge"})
            return
        # Remembered by the bridge only on a real switch; it answers, and the
        # answer is relayed to every operator (see ``_pricing_result``).
        self._reply(self.bridge, {"t": "pricing", "mode": mode})

    def _pricing_result(self, command: dict) -> None:
        """The bridge's pricing answer or its restart announcement.

        The mode is always remembered (that is what 0x03 reports), but only a
        frame that carries ``ok`` is an answer to a waiting operator and is
        relayed to the operators.  A bare ``{t:"pricing", mode}`` is the
        bridge's announcement on connect: relaying that would hand an operator
        a reply to a request it never sent.
        """
        mode = command.get("mode")
        ok = command.get("ok") is not False and mode in PRICING_MODES
        if ok and mode != self._pricing_mode:
            self._pricing_mode = mode
            self.log(f"pricing mode={mode}")
            self._push_state(self.clock)   # panes see it without waiting a tick
        if "ok" not in command:
            return                          # announcement: nothing to answer
        reply: dict = {"t": "pricing", "ok": ok}
        if mode in PRICING_MODES:
            reply["mode"] = mode
        reason = command.get("reason")
        if isinstance(reason, str):
            reply["reason"] = reason
        elif not ok:
            reply["reason"] = "bad-field:mode"
        payload = json.dumps(reply, separators=(",", ":"))
        for client in list(self.clients):
            if (client.ws and not client.closed
                    and client.role == ROLE_OPERATOR):
                self._send_text(client, payload)

    # -- console commands ---------------------------------------------------
    def _operate(self, client: Client, kind: str, command: dict) -> dict:
        if kind == "pause":
            self.paused = True
            return {"ok": True, "paused": True}
        if kind == "resume":
            self.paused = False
            return {"ok": True, "paused": False}
        if kind == "takeover":
            index = self._tank_index(command)
            if index is None:
                return {"ok": False, "reason": "bad-args"}
            self.takeover = index
            self.takeover_owner = client
            self._human_drive(index)
            return {"ok": True, "takeover": index}
        if kind == "release":
            tank = self.takeover
            self.takeover = None
            self.takeover_owner = None
            if tank is not None:
                self._seat_back(tank)
            return {"ok": True, "takeover": None, "release": tank}
        if kind == "inject":
            return self._inject(command)
        if kind == "mode":
            return self._set_mode(command)
        if kind == "layout":
            return self._set_layout(command)
        if kind == "bots":
            return self._set_bots(command)
        if kind == "botcfg":
            return self._set_botcfg(command)
        if kind == "match":
            return self._set_match(command)
        # Unknown / un-routed console command: refuse instead of pretending.
        return {"ok": False, "reason": "unknown-command", "cmd": kind}

    def _set_layout(self, command: dict) -> dict:
        """Merge one operator layout command; a refused batch changes nothing.

        A partial ``panes`` map merges into the current one, an unknown pane id is
        ignored, and a value that is not a boolean refuses the whole command, so
        the panel never half-applies a typo.
        """
        panes = command.get("panes", {})
        if panes is None:
            panes = {}
        if not isinstance(panes, dict):
            return {"ok": False, "reason": "bad-args", "cmd": "layout",
                    "layout": self.layout_payload()}
        updates: dict[str, bool] = {}
        for name, value in panes.items():
            if name not in self.layout["panes"]:
                continue                      # a pane id this build does not have
            if not isinstance(value, bool):
                return {"ok": False, "reason": "bad-args", "cmd": "layout",
                        "layout": self.layout_payload()}
            updates[name] = value
        force = command.get("force", self.layout["force"])
        if not isinstance(force, bool):
            return {"ok": False, "reason": "bad-args", "cmd": "layout",
                    "layout": self.layout_payload()}
        portrait = command.get("portrait", self.layout["portrait"])
        if not isinstance(portrait, bool):
            return {"ok": False, "reason": "bad-args", "cmd": "layout",
                    "layout": self.layout_payload()}
        demo = command.get("demo", self.layout.get("demo", False))
        if not isinstance(demo, bool):
            return {"ok": False, "reason": "bad-args", "cmd": "layout",
                    "layout": self.layout_payload()}
        self.layout["force"] = force
        self.layout["portrait"] = portrait
        self.layout["demo"] = demo
        self.layout["panes"].update(updates)
        # A default render mode for clients that did not ask for one. The arena
        # itself stays in the landscape world: a per-client switch outranks this
        # and both canvases must show the same live match.
        self._push_state(self.clock)          # panes see it without waiting a tick
        return {"ok": True, "cmd": "layout", "layout": self.layout_payload()}

    def _rules_command(self, client: Client, command: dict) -> None:
        """Replace or read the operator-owned rules list.

        ``{"t":"rules"}`` is a read; ``{"t":"rules","list":[...]}`` replaces the
        whole list.  Every entry is checked before anything is written, so a
        refused command leaves the current list exactly as it was.
        """
        if "list" not in command:
            self._reply(client, {"t": "rules", "ok": True,
                                 "list": list(self.rules)})
            return
        try:
            rules = opauth.clean_rules(command.get("list"))
        except opauth.BadRules as exc:
            if exc.index is None:
                self.log(f"rules refused: {exc}")
            else:
                self.log(f"rules refused: entry {exc.index}: {exc}")
            self._reply(client, {"t": "rules", "ok": False,
                                 "reason": "bad-field:list"})
            return
        try:
            opauth.save_rules(rules, path=self.rules_file)
        except OSError as exc:
            self.log(f"rules write failed: {exc.strerror or exc}")
            self._reply(client, {"t": "rules", "ok": False,
                                 "reason": "persist-failed"})
            return
        self.rules = rules
        self.log(f"rules updated count={len(rules)}")   # never the contents
        self._push_state(self.clock)                    # next 0x03 carries them
        self._reply(client, {"t": "rules", "ok": True, "count": len(rules)})

    # -- runtime controls: bots, bot tuning, current match settings --------
    @staticmethod
    def _is_number(value) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    @staticmethod
    def _is_int(value) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    @staticmethod
    def _wind_value(mode) -> float | None:
        """Map ``wind_mode`` to ``wind_override``: None rolls, 0.0 is off, a float pins."""
        if mode == "roll":
            return None
        if mode == "off":
            return 0.0
        return float(mode)

    def _match_payload(self) -> dict:
        return {"hp": self.match_cfg["hp"],
                "rounds_to_win": self.match_cfg["rounds_to_win"],
                "wind_mode": self.match_cfg["wind_mode"]}

    def _set_bots(self, command: dict) -> dict:
        """Global on/off for bot play. Off stalls a vacant turn on purpose."""
        on = command.get("on")
        if not isinstance(on, bool):
            return {"ok": False, "reason": "bad-field:on", "cmd": "bots",
                    "field": "on", "bots_on": bool(self.bots_on)}
        self.bots_on = on
        if on:
            self._reattach_bots()
        else:
            # Release every seat now: a bot must not fire a stage it already queued.
            self._bot_attached = [False] * len(self._bot_attached)
        self.log(f"bots: {'on' if on else 'off'}")
        self._push_state(self.clock)
        return {"ok": True, "cmd": "bots", "bots_on": bool(self.bots_on)}

    def _reattach_bots(self) -> None:
        """Hand every vacant tank back to its bot, sparing a human's current turn."""
        if not self._bots:
            return
        try:
            state = self.arena.state()
        except Exception:
            state = {}
        key = self._turn_key(state)
        turn = key[1] if key is not None else None
        for index in range(len(self._bots)):
            if self.takeover == index:
                continue
            if index == turn and self._bench_key.get(index) == key:
                continue                    # a human is driving this turn
            self._bot_attached[index] = True
            self._bench_key.pop(index, None)

    BOTCFG_RANGES = {
        "delay_min": (0.0, 60.0),
        "delay_max": (0.0, 60.0),
        "error_deg": (0.0, 30.0),
        "power_jitter": (0.0, 30.0),
        "skill_min": (0.0, 3.0),
        "skill_max": (0.0, 3.0),
    }

    def _botcfg_refusal(self, name: str) -> dict:
        return {"ok": False, "reason": f"bad-field:{name}", "cmd": "botcfg",
                "field": name, "bot_cfg": dict(self.bot_cfg)}

    def _set_botcfg(self, command: dict) -> dict:
        """Tune bot behaviour at runtime, partial and validated as a whole.

        Nothing is applied unless every supplied field validates; existing drivers
        read the merged config on their next aim/power/fire, with no re-attach.
        """
        candidate = dict(self.bot_cfg)
        for name, (low, high) in self.BOTCFG_RANGES.items():
            if name not in command:
                continue
            value = command[name]
            if not self._is_number(value) or not (low <= float(value) <= high):
                return self._botcfg_refusal(name)
            candidate[name] = float(value)
        if candidate["delay_min"] > candidate["delay_max"]:
            return self._botcfg_refusal("delay_min")
        if candidate["skill_min"] > candidate["skill_max"]:
            return self._botcfg_refusal("skill_min")
        self.bot_cfg = candidate
        self._apply_bot_cfg()
        self.log("botcfg: " + " ".join(f"{k}={candidate[k]:g}"
                                       for k in self.BOTCFG_RANGES))
        self._push_state(self.clock)
        return {"ok": True, "cmd": "botcfg", "bot_cfg": dict(self.bot_cfg)}

    def _apply_bot_cfg(self) -> None:
        """Push the live tunables into drivers that already exist."""
        for driver in self._bots:
            cfg = driver.cfg
            cfg.error_deg = self.bot_cfg["error_deg"]
            cfg.power_jitter = self.bot_cfg["power_jitter"]
            cfg.skill_range = (self.bot_cfg["skill_min"], self.bot_cfg["skill_max"])
            cfg.min_delay = self.bot_cfg["delay_min"]
            cfg.max_delay = self.bot_cfg["delay_max"]

    def _match_refusal(self, name: str) -> dict:
        return {"ok": False, "reason": f"bad-field:{name}", "cmd": "match",
                "field": name, "match_cfg": self._match_payload()}

    def _set_match(self, command: dict) -> dict:
        """Stage settings for the current game at the next round rebuild.

        A round in flight is refused outright: changing HP under a live shot is not
        a thing. Between rounds the settings are staged on the session's config, and
        the next BattleScene build reads them.
        """
        if self._round_active():
            return {"ok": False, "reason": "round-in-progress", "cmd": "match",
                    "when": "between rounds"}
        candidate = dict(self.match_cfg)
        if "hp" in command:
            value = command["hp"]
            if not self._is_int(value) or not (1 <= value <= 5):
                return self._match_refusal("hp")
            candidate["hp"] = value
        if "rounds_to_win" in command:
            value = command["rounds_to_win"]
            if not self._is_int(value) or not (1 <= value <= 5):
                return self._match_refusal("rounds_to_win")
            candidate["rounds_to_win"] = value
        if "wind" in command:
            value = command["wind"]
            if isinstance(value, str):
                if value not in ("off", "roll"):
                    return self._match_refusal("wind")
            elif not self._is_int(value) or not (-9 <= value <= 9):
                return self._match_refusal("wind")
            candidate["wind_mode"] = value
        self.match_cfg = candidate
        self._apply_match_to_session()
        self.log("match: hp={hp} rounds_to_win={rounds_to_win} wind={wind_mode}".format(
            **candidate))
        self._push_state(self.clock)
        return {"ok": True, "cmd": "match", "applied": "next-round",
                "match_cfg": self._match_payload()}

    def _apply_match_to_session(self) -> None:
        """Stage hp/target/wind on the session so the next round build uses them."""
        session = self.arena.session
        if session is None:
            return
        try:
            config = session.config
            config.target = self.match_cfg["rounds_to_win"]
            config.players = [replace(p, hp=self.match_cfg["hp"])
                              for p in config.players]
            session.wind_override = self._wind_value(self.match_cfg["wind_mode"])
        except Exception as exc:                    # a session shape we do not know
            self.log(f"match: could not stage settings for the next round: {exc}")

    @staticmethod
    def _command_index(command: dict) -> int | None:
        """The tank a control command names, exactly as ``_control`` reads it."""
        try:
            return int(command.get("i"))
        except (TypeError, ValueError):
            return None

    def _tank_index(self, command: dict) -> int | None:
        """``i``, else ``team``, else the operator's takeover, else current turn."""
        battle = self.arena.battle
        world = getattr(battle, "world", None)
        if world is None:
            return None
        if command.get("i") is not None:
            try:
                index = int(command["i"])
            except (TypeError, ValueError):
                return None
        elif command.get("team") is not None:
            try:
                team = int(command["team"])
            except (TypeError, ValueError):
                return None
            match = [t for t in world.tanks if t.team == team]
            if not match:
                return None
            index = match[0].index
        elif self.takeover is not None:
            index = self.takeover
        elif getattr(battle, "current", None) is not None:
            index = battle.current.index
        else:
            return None
        if not any(t.index == index for t in world.tanks):
            return None
        return index

    def _inject(self, command: dict) -> dict:
        parsed = opauth.parse_grammar(command.get("text"))
        if not parsed:
            return {"ok": False, "reason": "bad-text"}
        index = self._tank_index(command)
        if index is None:
            return {"ok": False, "reason": "bad-args"}
        applied: list[str] = []
        if "aim" in parsed and self._control({"t": "aim", "i": index, "a": parsed["aim"]}):
            applied.append("aim")
        if "power" in parsed and self._control({"t": "power", "i": index, "p": parsed["power"]}):
            applied.append("power")
        if parsed.get("fire") and self._control({"t": "fire", "i": index}):
            applied.append("fire")
        if not applied:
            return {"ok": False, "reason": "not-aiming", "index": index}
        # The operator drove this tank through the same control seam the bridge
        # uses, so the bot must sit the rest of the turn out (B2's hand-over rule).
        self._human_drive(index)
        return {"ok": True, "index": index, "applied": applied, "parsed": parsed}

    def _round_active(self) -> bool:
        """True while a battle scene is on top, so a mode switch would cut a round."""
        battle = self.arena.battle
        return battle is not None and self.arena.app.stack[-1] is battle

    def _set_mode(self, command: dict) -> dict:
        value = command.get("value")
        if value not in ("single", "two"):
            return {"ok": False, "reason": "bad-mode"}
        if self._round_active():
            return {"ok": False, "reason": "round-in-progress"}
        try:
            self._start_match(value)
        except (ValueError, RuntimeError) as exc:
            return {"ok": False, "reason": f"start-failed: {exc}"}
        self.takeover = None
        self.takeover_owner = None
        return {"ok": True, "mode": value, "restarted": True}

    def _effect(self, command: dict) -> dict:
        effect_kind = command.get("kind")
        if effect_kind == "heal":
            try:
                index = int(command["i"])
                amount = int(command.get("amount", 1))
            except (KeyError, TypeError, ValueError):
                return {"ok": False, "healed": 0, "hp": None, "max_hp": None, "reason": "bad-args"}
            return effects.heal(self.arena, index, amount)
        elif effect_kind == "shell":
            try:
                index = int(command["i"])
                key = str(command["key"])
            except (KeyError, TypeError, ValueError):
                return {"ok": False, "key": None, "previous": None, "name": None, "reason": "bad-args"}
            # The numbered slot is the open Shell Menu's own page position; without
            # a menu (operator load) the player's saved loadout has a single slot.
            n = 1
            menu = self.overlay.get("shell_menu") if isinstance(self.overlay, dict) else None
            for item in (menu or {}).get("shells") or []:
                if isinstance(item, dict) and item.get("key") == key:
                    n = int(item.get("n") or 1)
                    break
            self.arena.note_shell_slot(index, key, n)
            return effects.load_shell(self.arena, index, key)
        elif effect_kind == "special":
            return effects.special_round(self.arena, self.rng)
        else:
            return {"ok": False, "reason": f"unknown-kind: {effect_kind}"}

    def _control_refusal(self, command: dict, index: int | None) -> dict:
        """Why a control command was refused, in the game's own words.

        A bare ``{"ok": false}`` is undiagnosable from the bridge journal.  The
        ``phase`` and ``turn`` here are exactly what ``Arena.state()`` reports,
        i.e. the values the caller's last state frame carried, so the journal
        line and the caller's own log can be compared without guessing.
        """
        try:
            state = self.arena.state()
        except Exception:
            state = {}
        phase = state.get("phase")
        turn = state.get("turn")
        if self.paused:
            reason = "paused"
        elif state.get("finished"):
            reason = "finished"
        elif phase != "AIMING":
            reason = "not-aiming"
        else:
            reason = "not-your-turn"
        return {"ok": False, "cmd": command.get("t"), "i": index,
                "reason": reason, "phase": phase, "turn": turn}

    def _flush_refusal(self, entry: dict) -> None:
        """Summarise a closed window; never called with nothing suppressed."""
        if not entry["suppressed"]:
            return
        self.log(f"control: refused {entry['cmd']} i={entry['i']} "
                 f"reason={entry['reason']} suppressed={entry['suppressed']}")
        entry["suppressed"] = 0

    def _flush_refusals(self, now: float) -> None:
        """Close every refusal window that aged out, then forget it.

        Deleting the entry bounds the map by the keys that misbehaved in the
        last second, not by every client that ever did. The next refusal for
        that key is a first occurrence again and logs immediately.
        """
        for key, entry in list(self._refusal_log.items()):
            if now - entry["at"] < REFUSAL_LOG_INTERVAL:
                continue
            self._flush_refusal(entry)
            del self._refusal_log[key]

    def _refuse_control(self, client: Client | None, command: dict, index,
                        reason: str) -> bool:
        """Bounded refusal log: first occurrence now, the rest counted.

        Keyed by (client, command, reason) so one flooding socket cannot bury a
        distinct failure from another client, and one rollup per closed window
        keeps the journal O(keys/s), never O(refusals).
        """
        try:
            phase = self.arena.state().get("phase")
        except Exception:
            phase = None
        cmd = command.get("t")
        now = self.clock
        key = (id(client) if client is not None else None, cmd, reason)
        entry = self._refusal_log.get(key)
        if entry is not None and now - entry["at"] < REFUSAL_LOG_INTERVAL:
            entry["suppressed"] += 1
            return False
        if entry is not None:
            self._flush_refusal(entry)      # close the old window first
        self._refusal_log[key] = {"at": now, "suppressed": 0,
                                  "cmd": cmd, "i": index, "reason": reason}
        self.log(f"control refused: {cmd} i={index} reason={reason} phase={phase}")
        return False

    def _control(self, command: dict, client: Client | None = None) -> bool:
        """Turn a panel command into the game's own aim/power/fire messages."""
        try:
            index = int(command.get("i"))
        except (TypeError, ValueError):
            return self._refuse_control(client, command, command.get("i"), "bad-index")
        # A paused match is not stepping: taking a shot now would queue it out
        # of sight, so refuse it and say "paused".
        if self.paused:
            return self._refuse_control(client, command, index, "paused")
        # A viewer's steering is refused before this point, so only an operator
        # or the bridge reaches here; a takeover still pins it to one tank.
        if client is not None and not client.operator and self.takeover is not None:
            return self._refuse_control(client, command, index, "takeover")
        if client is not None and client.operator and self.takeover is not None \
                and index != self.takeover:
            return self._refuse_control(client, command, index, "takeover-other")
        battle = self.arena.battle
        if battle is None or getattr(battle, "world", None) is None:
            return self._refuse_control(client, command, index, "no-battle")
        current = getattr(battle, "current", None)
        phase = getattr(battle, "phase", None)
        if current is None or current.index != index or phase is None or phase.name != "AIMING":
            return self._refuse_control(client, command, index, "not-aiming")
        try:
            if battle._control(current) != "remote":
                return self._refuse_control(client, command, index, "not-remote")
        except Exception as exc:
            return self._refuse_control(client, command, index, f"error: {exc}")

        slot = self.arena._pending.setdefault(index, {"angle": current.angle, "power": current.power})
        angle = _clamp(command.get("a"), slot["angle"], 2.0, 178.0)
        power = _clamp(command.get("p"), slot["power"], 1.0, 100.0)
        slot["angle"], slot["power"] = angle, power

        if command.get("t") == "fire":
            self.arena.net.push("fire", index, {"a": angle, "p": power})
        else:
            self.arena.net.push("aim", index, {"a": angle, "p": power})
        self._last_control[index] = self.clock
        try:
            self._control_key[index] = (self.arena.session.round_no, current.index)
        except Exception:
            pass
        return True


def _clamp(value, default: float, low: float, high: float) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return float(default)
    return max(low, min(high, value))


def serve(arena: Arena, host: str = "127.0.0.1", port: int = 8090,
          mode: str = "two", log=print, token: str | None = None,
          bridge_token: str | None = None) -> None:
    """Build a Server and run it until interrupted.

    ``token`` and ``bridge_token`` are normally left as ``None`` so the server
    resolves them from argv, the environment or the token files at startup.
    """
    Server(arena, host=host, port=port, mode=mode, log=log, token=token,
           bridge_token=bridge_token).serve_forever()
