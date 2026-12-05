"""Mode builders: the two M1 controller modes, built with the game's own constructors.

Both modes make every tank that the controller must drive report ``"remote"`` from
``BattleScene._control`` while leaving the AI tanks genuinely local to the process.
``_control`` (tanks/scenes/battle.py:179-186) is:

    if cfg.net is None:  "ai" if t.is_ai else "local"
    if t.is_ai:          "ai" if cfg.my_owner == 0 else "remote"
    return               "local" if t.owner == cfg.my_owner else "remote"

Two Teams: seats have owner 0 and 1, this machine sits in no seat (my_owner=2), so
both non-AI tanks are remote.

Single Team: the mission AI foes must stay local ("ai") to keep the match alive, and
that needs my_owner == 0. The one non-AI human is therefore seated with owner=1, so
it alone is remote.
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from tanks.config import MAX_HP
from tanks.content.missions import MISSIONS
from tanks.match.sessions import MatchConfig, MatchSession, PlayerSetup, build_mission_session
from tanks.scenes.battle import BattleScene
from tanks.settings import Difficulty

# Plain RGB literals (PlayerSetup wants RGB tuples; no save-file colour lookup).
_A_TANK, _A_SHOT = (90, 230, 160), (200, 255, 200)
_B_TANK, _B_SHOT = (255, 150, 90), (255, 210, 180)


@dataclass
class ArenaConfig:
    """Everything a mode builder needs from the Arena."""

    app: object
    net: object
    seed: int
    target: int = 2          # rounds needed to take the match (the game's ROUNDS_TO_WIN)
    hp: int = MAX_HP
    portrait: bool = False   # drop in-canvas chrome; the field keeps the header/HUD rows
    wind: float | None = None   # wind_override: None rolls, a float pins (0.0 = off)


def build_two_teams(cfg: ArenaConfig) -> MatchSession:
    """Two tanks, one per team; both driven from outside through ``cfg.net``."""
    p0 = PlayerSetup("TEAM A", "A", _A_TANK, _A_SHOT, False, team=0, owner=0, hp=cfg.hp)
    p1 = PlayerSetup("TEAM B", "B", _B_TANK, _B_SHOT, False, team=1, owner=1, hp=cfg.hp)
    mc = MatchConfig(
        [p0, p1], False, Difficulty.NORMAL, "lan",
        target=cfg.target, label="BEST OF", net=cfg.net, my_owner=2,
    )
    session = MatchSession(mc, None, cfg.seed)
    session.wind_override = cfg.wind     # None rolls (wind is on by default)
    session.portrait = cfg.portrait      # read by BattleScene._layout/_draw_hud at build
    cfg.app.goto(BattleScene(cfg.app, session))
    return session


def build_single_team(cfg: ArenaConfig) -> MatchSession:
    """One non-AI human tank (remote) vs one AI foe (local), via a mission session."""
    tame = next(m for m in MISSIONS if m.kind == "2v1")
    mission = replace(
        tame,
        name="M1 DRILL",
        stages=1,
        target=cfg.target,
        fail_at=cfg.target,
        enemies=1,
        enemy_hp=cfg.hp,
        hp=cfg.hp,
        map_key=None,
        rewards=(),
    )
    human = PlayerSetup("PLAYER", "YOU", _A_TANK, _A_SHOT, False, team=0, owner=1, hp=cfg.hp)
    session = build_mission_session(
        cfg.app, mission, [cfg.app.save.loadout(0)],
        humans=[human], net=cfg.net, my_owner=0, seed=cfg.seed, go=False,
    )
    session.wind_override = cfg.wind     # must be set before BattleScene._build reads it
    session.portrait = cfg.portrait      # read by BattleScene._layout/_draw_hud at build
    cfg.app.goto(BattleScene(cfg.app, session))
    return session


BUILDERS = {"two": build_two_teams, "single": build_single_team}
