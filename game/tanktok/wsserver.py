"""Single-threaded RFC6455 WebSocket panel server for tanktok.

One ``selectors`` loop, non-blocking sockets, stdlib only.  The select timeout
is the pacer: the game is stepped at 30 Hz from ``time.monotonic()``, never
slept.  Cells come from ``Arena.io.frames`` (``ControlIO.present``), state from
``Arena.state()``.  No threads, no asyncio.

Routes:

    GET /            index.html
    GET /game        index.html (WebSocket upgrade here)
    GET /control     control.html, the operator console
    GET /renderer.js renderer.js'

Operator auth: a socket is an operator when it presents the configured token,
either as ``?op=<token>`` on the upgrade or as ``{"t":"auth","token":...}`` as
its first frame.  Peer address is irrelevant, because behind nginx every peer is
the gateway.  With no token configured no socket is an operator at all: the
server is closed, not open, and local development passes ``--operator-token``.

Roles: every socket starts as ``viewer`` (read-only).  ``aim``/``power``/``fire``/
``unseat`` are accepted from ``operator`` and from the ``bridge`` socket, which
presents ``TANKTOK_BRIDGE_TOKEN`` in ``{"t":"auth","role":"bridge","token":...}``.
No role, no control: an unconfigured bridge token no longer makes viewers
controllers.  Ledger commands (``seat``/``kick``/``credits``/``reset``) are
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
import selectors
import socket
import struct
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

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

# Operator commands change the game.  Authorisation is by token (see
# ``operator.py``), never by peer address: through the nginx proxy every peer is
# the CT gateway, so an address check would refuse the panel and cannot tell a
# LAN viewer from the operator.  Ordinary viewers may only aim, power and fire
# the tank whose turn it is, and only while no operator has taken it over.
OPERATOR_COMMANDS = frozenset({
    "pause", "resume", "takeover", "release", "inject", "mode",
    "seat", "kick", "credits", "reset", "effect", "overlay",
})
REFUSE_LOG_INTERVAL = 5.0     # seconds between log lines for the same refusal
CONTROL_REFUSE_LOG_INTERVAL = 1.0   # seconds between refusal lines for one tank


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
        "role",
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
        self.paused = False
        self.takeover: int | None = None   # tank index the operator drives directly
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
        self._refused_at: dict[str, float] = {}
        self._control_refused_at: dict[int, float] = {}
        self.rng = random.Random()
        self.clock = time.monotonic()     # the clock the loop (or a test) drives
        # Bots: one driver per tank index, and whether it currently holds the seat.
        self._bots: list = []
        self._bot_attached: list[bool] = []
        self._bot_turn: int | None = None
        self._finished_at: float | None = None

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
                while not self.paused and now >= next_step:
                    self.arena.step(1)
                    effects.restore_if_spent(self.arena)
                    self._drain_frames()
                    self._bot_runtime(now)      # after the step, on the same clock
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
    def _drain_frames(self) -> None:
        for cols, rows, full, payload in self.arena.io.drain():
            if full:
                msg = protocol.encode_full(cols, rows, payload)
                for client in list(self.clients):
                    if client.ready and client.ws:
                        self._send_binary(client, msg)
            elif payload:
                msg = protocol.encode_delta(payload)
                for client in list(self.clients):
                    if client.ready and client.ws:
                        self._send_binary(client, msg)

    def _snapshot(self, client: Client) -> None:
        """Send the live grid as 0x01 so a new client starts from a real frame."""
        cols, rows = self.arena.io.size()
        try:
            records = protocol.pack_cells(self.arena.app.screen.back)
            msg = protocol.encode_full(cols, rows, records)
        except (ValueError, IndexError) as exc:     # screen not built yet
            self.log(f"snapshot deferred: {exc}")
            client.needs_full = True
            return
        client.needs_full = False
        self._send_binary(client, msg)

    # -- match lifecycle, bots and stale overlay data ----------------------
    def _start_match(self, mode: str) -> None:
        """Enter a fresh match and seat a bot wherever nobody has a controller."""
        self.mode = mode
        self.arena.start(mode)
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
        self._bot_attached = [self.takeover != index for index in (0, 1)]

    @staticmethod
    def _turn_key(state: dict) -> tuple | None:
        """The turn a state frame is asking for, or None when it asks for none."""
        if state.get("phase") != "AIMING" or state.get("turn") is None:
            return None
        return (state.get("round"), state.get("turn"))

    @staticmethod
    def _bot_config() -> bots.BotConfig:
        cfg = bots.BotConfig(seed=0)
        if BOT_DELAY > 0:
            cfg.min_delay = BOT_DELAY
            cfg.max_delay = BOT_DELAY
        return cfg

    def _human_drive(self, index: int | None) -> None:
        """A viewer took this tank's seat for this turn: bench its bot."""
        if index is None or not 0 <= index < len(self._bots):
            return
        if self._bot_attached[index]:
            self._bot_attached[index] = False
            try:
                key = self._turn_key(self.arena.state())
            except Exception:
                key = None
            self._bench_key[index] = key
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

    def _bot_runtime(self, now: float) -> None:
        """Step every attached bot once, and hand a seat back at the next turn."""
        if not self._bots:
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
        elif not self.paused and now - self._finished_at >= RESTART_DELAY:
            self.log("match: restarting after finished")
            self._start_match(self.mode)

    def _clear_overlay(self, reason: str) -> None:
        """Drop the overlay on an explicit event; silence alone never clears it."""
        if self.overlay:
            self.overlay.clear()
            self.log(f"overlay: cleared ({reason})")
            self._last_state_json = None

    def state_payload(self, now: float | None = None) -> dict:
        """One state frame: the arena's view, the bridge overlay, and server truth."""
        state = self.arena.state()
        if self.overlay:
            state.update(self.overlay)
        # Server-owned keys win over the overlay: a bridge must not be able to
        # forge the pause flag or claim a bot seat it does not hold.
        state["paused"] = bool(self.paused)
        state["bots"] = list(self._bot_attached)
        return state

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
            self._last_state_json = text
            self._last_state_at = now
            msg = bytes((protocol.STATE,)) + text.encode("utf-8")
            for client in list(self.clients):
                if client.ready and client.ws:
                    self._send_binary(client, msg)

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
        self.log(f"client {addr[0]}:{addr[1]} connected")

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
        if not quiet:
            self.log(f"client {client.addr[0]}:{client.addr[1]} dropped: {why}")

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
            client.ws = True
            client.ready = True
            self.log(f"client {client.addr[0]}:{client.addr[1]} websocket open ({client.role})")
            self._send(client, response)
            self._snapshot(client)
            # State goes out on connect, not only on the next change: an OBS
            # source opened mid-stream must paint live overlay data at once.
            self._push_state(self.clock)
            return

        if method != "GET":
            self._http(client, 400, b"only GET is served")
            return
        name = STATIC.get(path)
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

        if kind in OPERATOR_COMMANDS and client.role != ROLE_OPERATOR:
            # The bridge owns the overlay and every game effect (special round,
            # shell menu, Money Gun heal); nothing else operator-only is its job.
            if not (client.role == ROLE_BRIDGE and kind in ("overlay", "effect")):
                self._refuse(client, f"unauthorised operator command '{kind}'")
                self._reply(client, {"ok": False, "reason": "refused-auth", "cmd": kind})
                return

        if kind == "state":
            self._send_binary(client, protocol.encode_state(self.state_payload()))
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
                self._log_control_refusal(index, reply)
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
        elif kind in ("pause", "resume", "takeover", "release", "inject", "mode"):
            self._reply(client, self._operate(kind, command))

    def _reply(self, client: Client, payload: dict) -> None:
        self._send_text(client, json.dumps(payload, separators=(",", ":")))

    # -- roles and the bridge relay ----------------------------------------
    @staticmethod
    def _set_role(client: Client, role: str) -> None:
        client.role = role
        client.operator = role == ROLE_OPERATOR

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
                self._reply(client, {"ok": False, "reason": "bridge-timeout",
                                     "cmd": entry["cmd"]})

    # -- console commands ---------------------------------------------------
    def _operate(self, kind: str, command: dict) -> dict:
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
            self._human_drive(index)
            return {"ok": True, "takeover": index}
        if kind == "release":
            self.takeover = None
            return {"ok": True, "takeover": None}
        if kind == "inject":
            return self._inject(command)
        if kind == "mode":
            return self._set_mode(command)
        # Unknown / un-routed console command: refuse instead of pretending.
        return {"ok": False, "reason": "unknown-command", "cmd": kind}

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
        # The operator drove this tank through the same seam a viewer uses, so the
        # bot must sit the rest of the turn out (B2's hand-over rule).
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

    def _log_control_refusal(self, index: int | None, detail: dict) -> None:
        """One line per second per tank, so a runaway cannot flood the journal."""
        now = time.monotonic()
        key = -1 if index is None else int(index)
        last = self._control_refused_at.get(key)
        if last is not None and now - last < CONTROL_REFUSE_LOG_INTERVAL:
            return
        self._control_refused_at[key] = now
        self.log(f"control refused: {detail.get('cmd')} i={detail.get('i')} "
                 f"reason={detail.get('reason')} phase={detail.get('phase')} "
                 f"turn={detail.get('turn')}")

    def _control(self, command: dict, client: Client | None = None) -> bool:
        """Turn a panel command into the game's own aim/power/fire messages."""
        try:
            index = int(command.get("i"))
        except (TypeError, ValueError):
            return False
        # A paused match is not stepping: taking a shot now would queue it out
        # of sight, so refuse it and say "paused".
        if self.paused:
            return False
        # A viewer may only steer while no operator has taken the tank over.
        if client is not None and not client.operator and self.takeover is not None:
            return False
        if client is not None and client.operator and self.takeover is not None \
                and index != self.takeover:
            return False
        battle = self.arena.battle
        if battle is None or getattr(battle, "world", None) is None:
            return False
        current = getattr(battle, "current", None)
        phase = getattr(battle, "phase", None)
        if current is None or current.index != index or phase is None or phase.name != "AIMING":
            return False
        try:
            if battle._control(current) != "remote":
                return False
        except Exception:
            return False

        slot = self.arena._pending.setdefault(index, {"angle": current.angle, "power": current.power})
        angle = _clamp(command.get("a"), slot["angle"], 2.0, 178.0)
        power = _clamp(command.get("p"), slot["power"], 1.0, 100.0)
        slot["angle"], slot["power"] = angle, power

        if command.get("t") == "fire":
            self.arena.net.push("fire", index, {"a": angle, "p": power})
        else:
            self.arena.net.push("aim", index, {"a": angle, "p": power})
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
