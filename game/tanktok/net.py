"""Our in-process stand-in for the game's LAN peer link.

``BattleScene`` uses ``session.config.net`` for exactly this surface (read from
``tanks/scenes/battle.py`` and ``tanks/scenes/rounds.py``):

    pump()                      called every frame
    take("quit") -> list        truthy when a quit message is waiting
    dead -> bool
    peek("aim", "fire", "skip") -> dict | None   oldest matching message, not removed
    drop(msg) -> None           remove one message returned by peek
    send(dict) -> None          game -> peer
    close() -> None

``peek()`` returning ``None`` is the blocking seam: ``_net_tick`` breaks out of its
loop and the turn does not advance. That is exactly the behaviour we rely on.

Incoming messages are the same dicts the real NetLink carries:
    {"t": "aim",  "i": index, "a": angle, "p": power}
    {"t": "fire", "i": index, "a": angle, "p": power}
    {"t": "skip", "i": index}
    {"t": "ready"}  /  {"t": "quit"}  /  {"t": "map", ...}
"""
from __future__ import annotations

from collections import deque


class Net:
    """A single-seat loopback link: our controller writes to ``inbox``, the game writes to ``outbox``."""

    MAX_INBOX = 256

    def __init__(self) -> None:
        # Bounded: a stuck turn must not let a flood of refused commands grow
        # the queue forever. Oldest entries go first, the live command stays.
        self.inbox: deque = deque(maxlen=self.MAX_INBOX)
        self.outbox: deque = deque()
        self.dead = False
        self.closed = False

    # -- controller side -----------------------------------------------------
    def push(self, kind: str, i=None, payload=None) -> dict:
        """Queue a message for the game, the way a remote peer's packet would arrive."""
        msg = {"t": kind}
        if i is not None:
            msg["i"] = int(i)
        if payload:
            msg.update(payload)
        self.inbox.append(msg)
        return msg

    # -- game side -----------------------------------------------------------
    def send(self, obj: dict) -> None:
        self.outbox.append(dict(obj))

    def pump(self) -> None:
        pass

    def take(self, *kinds) -> list:
        hits = [m for m in self.inbox if m.get("t") in kinds]
        if hits:
            self.inbox = deque(m for m in self.inbox if m.get("t") not in kinds)
        return hits

    def peek(self, *kinds):
        for m in self.inbox:
            if m.get("t") in kinds:
                return m
        return None

    def drop(self, msg) -> None:
        try:
            self.inbox.remove(msg)
        except ValueError:
            pass

    def close(self) -> None:
        self.closed = True
