"""Game-side effects for M7: healing, shell grants and the Special Round.

Everything here acts on a live :class:`tanktok.arena.Arena` (or directly on its
``BattleScene``) and is a **safe no-op returning a ``reason``** whenever the round is
over or the tank is missing/destroyed. Nothing here raises on game state and nothing
here is vendored: the base game has no healing at all, so it is added in this layer.

Shell grants are remembered per *scene* in a ``WeakKeyDictionary``: a new round builds a
new scene, so grants never leak across rounds or matches. ``restore_if_spent`` puts the
previous shell back as soon as the tank that owns the grant has fired. That is detected
without hooking the vendored fire path: while a shot is being planned and animated
(FLIGHT / IMPACT / SETTLE / DESTRUCTION / BLESSING) ``scene.current`` is still the
shooter (``tanks/scenes/battle.py:320,540-557``), so the phase leaving AIMING with that
tank current means the shell has already been read into the shot.
"""
from __future__ import annotations

import weakref
from typing import Any, Optional

from tanks.content.ammo import AMMO_BY_KEY
from tanks.ui.hud import Banner

# The premium tier, copied from the vendored ``tanks/content/ammo.py`` ``_PREMIUM_AMMOS``
# tuple (lines 139-165) so this layer does not depend on a private name. Order is the
# vendored order; membership is asserted against AMMO_BY_KEY at import below.
PREMIUM_KEYS: tuple[str, ...] = (
    "eventhorizon", "phaseshift", "armageddon", "tectonic", "quantumecho",
    "anglerlure", "foxfire", "hardlight", "paradox", "atomicbreath",
    "sporebloom", "burrower", "serpent", "constellation", "broadside",
)
assert all(k in AMMO_BY_KEY for k in PREMIUM_KEYS), "premium key drifted from the vendored ammo table"

WHITE = (235, 240, 255)
_POST_SHOT = {"FLIGHT", "IMPACT", "SETTLE", "DESTRUCTION", "BLESSING"}
# scene -> {tank index: {"prev": AmmoType, "key": str}}
_GRANTS: "weakref.WeakKeyDictionary[Any, dict]" = weakref.WeakKeyDictionary()


def _scene(arena: Any) -> Optional[Any]:
    """The battle scene behind an Arena, or the scene itself; None if there is no world."""
    scene = getattr(arena, "battle", None)
    if scene is not None and getattr(scene, "world", None) is not None:
        return scene
    if getattr(arena, "world", None) is not None:
        return arena
    return None


def _over(scene: Any) -> bool:
    return bool(
        getattr(scene, "finished", False)
        or getattr(scene, "wiped", False)
        or getattr(getattr(scene, "session", None), "over", False)
    )


def _tank(scene: Any, index: Any):
    tanks = getattr(getattr(scene, "world", None), "tanks", ())
    if not isinstance(index, int) or isinstance(index, bool):
        return None
    if not 0 <= index < len(tanks):
        return None
    return tanks[index]


def _grants(scene: Any) -> dict:
    grants = _GRANTS.get(scene)
    if grants is None:
        grants = {}
        _GRANTS[scene] = grants
    return grants


def _color(scene: Any) -> tuple:
    cur = getattr(scene, "current", None)
    color = getattr(cur, "color", None)
    return color if isinstance(color, tuple) and len(color) == 3 else WHITE


def _put(scene: Any, text: str, sub: str, color: tuple) -> bool:
    """Assign scene.banner if the scene can hold one; False if the shape differs."""
    if not hasattr(scene, "banner"):
        return False
    try:
        scene.banner = Banner(text, sub, color)
    except Exception:
        return False
    return True


def banner(arena: Any, text: str, sub: Optional[str] = None) -> dict:
    """Show a banner on the live battle. No-op with a reason if the scene cannot show one."""
    scene = _scene(arena)
    if scene is None:
        return {"ok": False, "reason": "no-scene"}
    if _over(scene):
        return {"ok": False, "reason": "finished"}
    if not _put(scene, str(text), "" if sub is None else str(sub), _color(scene)):
        return {"ok": False, "reason": "no-banner"}
    return {"ok": True, "text": str(text), "reason": ""}


def heal(arena: Any, index: int, amount: int = 1) -> dict:
    """Give a tank ``amount`` hearts, capped at max_hp.

    Refused for a finished round, a missing index, a destroyed tank, a full tank and a
    non-positive amount. Returns ``{ok, healed, hp, max_hp, reason}``.
    """
    scene = _scene(arena)
    if scene is None:
        return {"ok": False, "healed": 0, "hp": None, "max_hp": None, "reason": "no-scene"}
    if _over(scene):
        return {"ok": False, "healed": 0, "hp": None, "max_hp": None, "reason": "finished"}
    tank = _tank(scene, index)
    if tank is None:
        return {"ok": False, "healed": 0, "hp": None, "max_hp": None, "reason": "no-tank"}
    hp, max_hp = int(tank.hp), int(tank.max_hp)
    if tank.destroyed or hp <= 0:
        return {"ok": False, "healed": 0, "hp": hp, "max_hp": max_hp, "reason": "destroyed"}
    if hp >= max_hp:
        return {"ok": False, "healed": 0, "hp": hp, "max_hp": max_hp, "reason": "full"}
    if not isinstance(amount, int) or amount <= 0:
        return {"ok": False, "healed": 0, "hp": hp, "max_hp": max_hp, "reason": "bad-amount"}
    healed = min(amount, max_hp - hp)
    tank.hp = hp + healed
    _put(scene, f"+{healed} \u2665 {tank.name}", f"{tank.hp}/{max_hp} HEARTS", tank.color)
    return {"ok": True, "healed": healed, "hp": tank.hp, "max_hp": max_hp, "reason": ""}


def load_shell(arena: Any, index: int, key: str) -> dict:
    """Load ``key`` into a tank, remembering its old shell for ``restore_if_spent``.

    Returns ``{ok, key, previous, name}``; unknown keys and bad state are refused and
    leave the tank untouched.
    """
    scene = _scene(arena)
    if scene is None:
        return {"ok": False, "key": None, "previous": None, "name": None, "reason": "no-scene"}
    if _over(scene):
        return {"ok": False, "key": None, "previous": None, "name": None, "reason": "finished"}
    tank = _tank(scene, index)
    if tank is None:
        return {"ok": False, "key": None, "previous": None, "name": None, "reason": "no-tank"}
    ammo = AMMO_BY_KEY.get(key) if isinstance(key, str) else None
    if ammo is None:
        return {"ok": False, "key": None, "previous": None, "name": None, "reason": "unknown-key"}
    previous = tank.ammo
    grants = _grants(scene)
    if index not in grants:                      # first grant wins: restore to the original
        grants[index] = {"prev": previous, "key": ammo.key}
    tank.ammo = ammo
    _put(scene, ammo.name, "SHELL LOADED", tank.color)
    arena.event("shell", f"SHELL {arena.shell_slot(index, ammo.key):02d} · {ammo.name}", tank.team)
    return {"ok": True, "key": ammo.key, "previous": previous.key, "name": ammo.name, "reason": ""}


def restore_if_spent(arena: Any) -> dict:
    """Put back every granted shell whose tank has already fired. Safe every frame, idempotent."""
    scene = _scene(arena)
    if scene is None:
        return {"ok": False, "restored": [], "reason": "no-scene"}
    if _over(scene):
        return {"ok": False, "restored": [], "reason": "finished"}
    grants = _GRANTS.get(scene)
    if not grants:
        return {"ok": True, "restored": [], "reason": ""}
    phase = getattr(getattr(scene, "phase", None), "name", "")
    shooter = getattr(getattr(scene, "current", None), "index", None)
    tiles = getattr(getattr(scene, "world", None), "tanks", ())
    restored = []
    for index in list(grants):
        grant = grants[index]
        tank = tiles[index] if 0 <= index < len(tiles) else None
        if not (phase in _POST_SHOT and shooter == index):
            continue
        if tank is not None and tank.ammo.key == grant["key"]:
            tank.ammo = grant["prev"]
            arena.event("shell", f"SHELL {arena.shell_slot(index, tank.ammo.key):02d} · {tank.ammo.name}", tank.team)
            restored.append(index)
        del grants[index]
    return {"ok": True, "restored": restored, "reason": ""}


def special_round(arena: Any, rng: Any) -> dict:
    """Load a random premium shell into both tanks. Symmetric: one roll per tank, no side bias."""
    scene = _scene(arena)
    if scene is None:
        return {"ok": False, "keys": [], "reason": "no-scene"}
    if _over(scene):
        return {"ok": False, "keys": [], "reason": "finished"}
    live = [t for t in getattr(getattr(scene, "world", None), "tanks", ()) if not t.destroyed and t.hp > 0][:2]
    if not live:
        return {"ok": False, "keys": [], "reason": "no-tank"}
    keys = []
    names = []
    for tank in live:
        key = rng.choice(PREMIUM_KEYS)
        out = load_shell(arena, tank.index, key)
        if not out["ok"]:
            return {"ok": False, "keys": keys, "reason": out["reason"]}
        keys.append(out["key"])
        names.append(out["name"])
    _put(scene, "SPECIAL ROUND", "  \u00b7  ".join(names), _color(scene))
    return {"ok": True, "keys": keys, "reason": ""}
