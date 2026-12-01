"""tanktok game package: our headless bridge around the vendored TerminalTanks.

Vendor import
-------------
The vendored tree is ``<repo>/vendor/terminaltanks`` (a git clone, never edited).
That folder holds the ``tanks`` package, so it has to be on ``sys.path`` before
anything imports ``tanks``. We do that here, once, derived from this file's
location:

    <repo>/game/tanktok/__init__.py
      parents[0] = tanktok
      parents[1] = game
      parents[2] = <repo>

Nothing else in the project inserts paths. Import ``tanktok`` (or any submodule)
first and ``tanks`` is importable.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
VENDOR_ROOT = REPO_ROOT / "vendor" / "terminaltanks"

if str(VENDOR_ROOT) not in sys.path:
    sys.path.insert(0, str(VENDOR_ROOT))

__all__ = ["REPO_ROOT", "VENDOR_ROOT"]
