"""Arena: a two-tank match stepped by hand, with no tty, sleep, thread or wall clock.

The game's own frame function is ``Application.step(dt)`` (tanks/app.py:252). It does
no I/O of its own: input comes from ``InputManager`` (which reads our ControlIO), audio
is NullAudio because the term is a WebTerminalIO, and drawn cells go to
``ControlIO.frames``. ``Application.frames()`` (the 30fps wall-clock loop) is never
called, so the test controls time exactly.

Turn blocking: ``BattleScene._net_tick`` peeks our Net while the current tank is
remote. No message means it breaks out of its loop and the phase stays AIMING, so
stepping the app is non-blocking and the turn does not advance. That is asserted by
``tests/m1_headless.py``.
"""
from __future__ import annotations

import random
import tempfile
import time
from pathlib import Path

from tanks.app import Application
from tanks.scenes.battle import BattleScene
from tanks.scenes.rounds import RoundResultScene
from tanks.terminal import Action, InputEvent

from . import modes
from .control_io import ControlIO
from .net import Net

DT = 1.0 / 30.0          # the game's own frame time, but stepped, not slept


class Arena:
    def __init__(self, size: tuple[int, int] = (110, 31)) -> None:
        self.io = ControlIO(size)
        self.net = Net()
        # A private save file per Arena: never read or write the user's real profile.
        # TemporaryDirectory removes the whole tree on close()/__del__, even if a match
        # aborts mid-run.
        base = Path("/tmp/opencode")
        base.mkdir(parents=True, exist_ok=True)
        self._tmpdir = tempfile.TemporaryDirectory(prefix="tanktok-m1-", dir=base)
        self._tmp = Path(self._tmpdir.name)
        self.app = Application(self.io, seed=0, save_path=self._tmp / "save.json")
        self.session = None
        self.battle = None
        self.dt = DT
        # Set by the server's pause/resume; lives here so every ``state()`` carries it,
        # whoever asks (S: a paused match must not look live to the bridge).
        self.paused = False
        self._portrait = False               # portrait render mode: no in-canvas chrome
        self._pending: dict = {}
        # Discrete happenings for the overlay panes: id increments per occurrence,
        # never per kind or per turn. The server pops one per published frame.
        self._events: list[dict] = []
        self._event_seq = 0
        self._shell_slots: dict[int, tuple[str, int]] = {}
        self.app.event_bus = self.event

    @property
    def portrait(self) -> bool:
        return self._portrait

    @portrait.setter
    def portrait(self, value: bool) -> None:
        """Portrait render mode. Applies to the live session's next BattleScene build
        (the next round or a restart): the field takes the header/HUD rows, so the
        battlefield itself is rebuilt that size rather than resized mid-match.

        The socket server no longer drives this: live portrait is a per-client
        output mode (``protocol.strip_text``) so the landscape and portrait
        canvases share one arena. Kept for a direct arena caller and m18."""
        self._portrait = bool(value)
        if self.session is not None:
            self.session.portrait = self._portrait

    # -- lifecycle -----------------------------------------------------------
    @property
    def tmp_path(self) -> Path:
        return self._tmp

    def close(self) -> None:
        """Remove this Arena's private save directory (idempotent)."""
        tmpdir, self._tmpdir = getattr(self, "_tmpdir", None), None
        if tmpdir is not None:
            tmpdir.cleanup()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def start(self, mode: str, seed: int = 1234, hp: int | None = None,
              target: int | None = None, wind: float | None = None) -> "Arena":
        """Build and enter a match. ``mode`` is "two" or "single".

        ``hp``, ``target`` and ``wind`` are the operator's current match settings;
        None keeps the mode builder's default (MAX_HP, 2, rolling wind).
        """
        if mode not in modes.BUILDERS:
            raise ValueError(f"unknown mode {mode!r}; expected one of {sorted(modes.BUILDERS)}")
        random.seed(seed)
        self.app.rng.seed(seed)
        self.net.inbox.clear()
        self.net.outbox.clear()
        self.io.drain()
        # Application.step resizes the screen from the term on its first frame; BattleScene
        # builds its world in enter(), before any step, so do that one resize now.
        cols, rows = self.app.term.size()
        if (cols, rows) != (self.app.screen.cols, self.app.screen.rows):
            self.app.screen.resize(cols, rows)
        opts: dict = {"portrait": self._portrait, "wind": wind}
        if hp is not None:
            opts["hp"] = hp
        if target is not None:
            opts["target"] = target
        cfg = modes.ArenaConfig(self.app, self.net, seed, **opts)
        self.session = modes.BUILDERS[mode](cfg)
        self.battle = self.app.stack[-1]
        return self

    def step(self, n: int = 1) -> "Arena":
        """Advance exactly ``n`` frames of ``DT`` seconds. No sleeping."""
        for _ in range(n):
            self.app.step(self.dt)
            self._auto_round()
            self._echo_ready()
            top = self.app.stack[-1]
            if isinstance(top, BattleScene):
                self.battle = top
        return self

    def finished(self) -> bool:
        return bool(self.session and self.session.over)

    # -- event stream --------------------------------------------------------
    def event(self, kind: str, text: str, team: int | None = None) -> dict:
        """Record one happening. ``id`` grows by one per occurrence, across rounds."""
        self._event_seq += 1
        item = {"kind": kind, "text": text, "team": team,
                "id": self._event_seq, "ms": int(time.time() * 1000)}
        self._events.append(item)
        del self._events[:-200]               # a pane that never connects cannot grow this
        return item

    def take_event(self) -> dict | None:
        return self._events.pop(0) if self._events else None

    def note_shell_slot(self, index: int, key: str, n: int) -> None:
        """Remember the numbered slot a menu shell was loaded from (1-based)."""
        self._shell_slots[index] = (key, max(1, int(n)))

    def shell_slot(self, index: int, key: str) -> int:
        got = self._shell_slots.get(index)
        return got[1] if got and got[0] == key else 1

    # -- the net seam --------------------------------------------------------
    def _auto_round(self) -> None:
        """Press the round-result screen's own button, the way a player would."""
        top = self.app.stack[-1]
        if isinstance(top, RoundResultScene) and not top.moved and not top.ready_me:
            if self.session.over:
                # The match result screen reads its verdict from ``wins[my_owner]``
                # when a net is attached; in two-team mode this machine sits in no
                # seat (my_owner=2), which is an IndexError.  Clear the net first so
                # the screen takes its neutral "TEAM A WINS" path.  The round screen
                # kept its own net reference (rounds.py:130), so the ready handshake
                # below still runs and the machine is still told the match is over.
                self.session.config.net = None
            top.handle(InputEvent(Action.CONFIRM))

    def _echo_ready(self) -> None:
        """The controller is also the peer: answer the game's "ready" as the other seat."""
        while self.net.outbox:
            msg = self.net.outbox.popleft()
            if msg.get("t") == "ready":
                self.net.inbox.append(dict(msg))

    # -- controller commands -------------------------------------------------
    def _tank(self, team: int):
        for t in self.battle.world.tanks:
            if t.team == team:
                return t
        raise KeyError(f"no tank on team {team}")

    def _require_turn(self, team: int):
        battle = self.battle
        tank = self._tank(team)
        if battle.phase.name != "AIMING" or battle.current.index != tank.index:
            raise RuntimeError(
                f"team {team} (tank {tank.index}) is not the aiming tank "
                f"(phase={battle.phase.name}, current={battle.current.index})"
            )
        return tank

    def _slot(self, tank) -> dict:
        return self._pending.setdefault(tank.index, {"angle": tank.angle, "power": tank.power})

    def send_aim(self, team: int, angle: float) -> None:
        tank = self._require_turn(team)
        slot = self._slot(tank)
        slot["angle"] = float(angle)
        self.net.push("aim", tank.index, {"a": slot["angle"], "p": slot["power"]})

    def send_power(self, team: int, power: float) -> None:
        tank = self._require_turn(team)
        slot = self._slot(tank)
        slot["power"] = float(power)
        self.net.push("aim", tank.index, {"a": slot["angle"], "p": slot["power"]})

    def send_fire(self, team: int) -> None:
        tank = self._require_turn(team)
        slot = self._pending.pop(tank.index, {"angle": tank.angle, "power": tank.power})
        self.net.push("fire", tank.index, {"a": slot["angle"], "p": slot["power"]})

    # -- readback ------------------------------------------------------------
    def current_team(self) -> int:
        return self.battle.current.team

    def waiting_for_input(self) -> bool:
        """True when the game is sitting in AIMING on a remote tank with nothing queued."""
        battle, cfg = self.battle, self.session.config
        if not isinstance(self.app.stack[-1], BattleScene) or battle.phase.name != "AIMING":
            return False
        tank = battle.current
        remote = cfg.net is not None and not tank.is_ai and tank.owner != cfg.my_owner
        return remote and self.net.peek("aim", "fire", "skip") is None

    def state(self) -> dict:
        session, battle = self.session, self.battle
        world = battle.world
        top = self.app.stack[-1]
        if isinstance(top, BattleScene):
            phase = battle.phase.name
        else:
            phase = "RESULT" if session.over else "INTERLUDE"
        out = {
            "mode": session.config.mode,
            "phase": phase,
            "turn": battle.current.index,
            "round": session.round_no,
            "wins": list(session.wins),
            "finished": session.over,
            "paused": bool(self.paused),
            "likesToNextSpecial": 0,          # a controller-layer counter; not in the base game
            "tanks": [
                {
                    "index": t.index,
                    "team": t.team,
                    "hp": t.hp,
                    "max_hp": t.max_hp,
                    "alive": t.alive,
                    "ammo": t.ammo.key,
                    "charge": t.charge,
                }
                for t in world.tanks
            ],
        }
        if world is not None:
            # Signed whole units, the value the physics integrates (world.wind is
            # rounded to 0.1 by the game). Omitted between rounds, when no wind is live.
            out["wind"] = int(round(world.wind))
            out["map"] = world.mapdef.name
            if isinstance(top, BattleScene):
                tank = battle.current
                out["selected_shell"] = {"n": self.shell_slot(tank.index, tank.ammo.key),
                                         "name": tank.ammo.name}
        return out

    def winner(self) -> int:
        return self.session.champion
