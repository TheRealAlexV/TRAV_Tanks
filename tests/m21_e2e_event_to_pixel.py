#!/usr/bin/env python3
"""M21 entry point: run the Node end-to-end proof and pass its exit code.

The bridge harness, the game's binary WebSocket state frames and Chrome's
DevTools protocol all live comfortably in Node, so the proof itself is
``m21_e2e_event_to_pixel.mjs``.  This wrapper keeps the suite's usual command
shape:

    timeout 180 python3 tests/m21_e2e_event_to_pixel.py < /dev/null
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    return subprocess.call(["node", str(HERE / "m21_e2e_event_to_pixel.mjs")], cwd=HERE.parent)


if __name__ == "__main__":
    sys.exit(main())
