"""Headless control IO: the game's own WebTerminalIO with a queue instead of a page.

``tanks.terminal.WebTerminalIO`` is already the headless shape we want (no tty, no
curses): cells are pushed out through a callback and keys are pushed in. Subclassing
it keeps the full interface ``Application`` expects and buys two things for free:

* ``tanks.audio.clients.make_audio`` returns ``NullAudio`` for any WebTerminalIO
  instance, so no helper process is ever spawned.
* the base class owns ``redraw_requested``, ``set_margin``, ``resize``, ``write`` and
  the key parser, so nothing has to be re-stated here.

What we change: ``present()`` is captured into ``frames`` instead of being handed to a
browser, and the instance never opens stdin/stdout/curses.

Interface ``Application`` + ``InputManager`` + ``Screen`` actually use on the term:
    size() -> (cols, rows)
    read_keys() -> list[str]
    present(cols, rows, full, data: bytes) -> None
    write(text: str) -> None
    resize(cols, rows) -> None
    redraw_requested: bool            (attribute)
    cell_output = True                (class attribute; Screen.flush checks it)
    set_margin(color) -> None         (TerminalIO base)
    start() / stop()                  (used by ``with term:``)
"""
from __future__ import annotations

from collections import deque

from tanks.terminal import WebTerminalIO


class ControlIO(WebTerminalIO):
    """A WebTerminalIO whose frames land in ``frames`` and whose keys come from a queue."""

    cell_output = True

    def __init__(self, size: tuple[int, int] = (110, 31)) -> None:
        self.frames: deque = deque()          # (cols, rows, full, payload bytes), in order
        self.read_calls = 0                   # how often the game polled input
        super().__init__(self._capture, None, size)

    def _capture(self, cols: int, rows: int, full: bool, data: bytes) -> None:
        self.frames.append((cols, rows, bool(full), data))

    def read_keys(self) -> list:
        # Parent parses the internal buffer only; it never touches sys.stdin.
        self.read_calls += 1
        return super().read_keys()

    def drain(self) -> list:
        """Return every frame captured so far and clear the queue."""
        out = list(self.frames)
        self.frames.clear()
        return out

    def latest(self):
        return self.frames[-1] if self.frames else None
