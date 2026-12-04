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

    @property
    def portrait(self) -> bool:
        return self._portrait

    @portrait.setter
    def portrait(self, value: bool) -> None:
        """Portrait render mode. Applies to the live session's next BattleScene build
        (the next round or a restart): the field takes the header/HUD rows, so the
        battlefield itself is rebuilt that size rather than resized mid-match."""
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

    def start(self, mode: str, seed: int = 1234) -> "Arena":
        """Build and enter a match. ``mode`` is "two" or "single"."""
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
        cfg = modes.ArenaConfig(self.app, self.net, seed, portrait=self._portrait)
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
        return {
            "mode": session.config.mode,
            "phase": phase,
            "turn": battle.current.index,
            "round": session.round_no,
            "wins": list(session.wins),
            "wind": world.wind,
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

    def winner(self) -> int:
        return self.session.champion
