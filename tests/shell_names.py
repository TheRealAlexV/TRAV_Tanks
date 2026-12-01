#!/usr/bin/env python3
"""Drift check: the shell names hardcoded in bridge/index.mjs against the vendored table.

    python3 tests/shell_names.py

bridge/index.mjs keeps a hand-copied map of the premium shell keys -> overlay
names (a generated runtime dependency would be worse than the copy). This test
is what keeps the copy honest: it parses the premium + secret ammo blocks out of
vendor/terminaltanks/tanks/content/ammo.py and the SHELL_NAMES map out of
bridge/index.mjs, and exits non-zero listing

  * keys present in one side and not the other,
  * keys whose name differs,
  * keys whose name is missing or empty.

Exit 0 when they agree.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS_PATH = ROOT / "bridge" / "index.mjs"


def ammo_path() -> Path:
    """The vendored ammo table, wherever the vendor tree actually lives."""
    preferred = ROOT / "vendor" / "terminaltanks" / "tanks" / "content" / "ammo.py"
    if preferred.is_file():
        return preferred
    hits = sorted((ROOT / "vendor").glob("*/tanks/content/ammo.py"))
    if hits:
        return hits[0]
    raise SystemExit(f"FAIL: ammo.py not found under {ROOT / 'vendor'}")


# One ammo definition: AmmoType("key", "NAME", ...) or the _A("key", "NAME", ...) alias.
AMMO_RE = re.compile(r'(?:AmmoType|_A)\(\s*"([a-z0-9_]+)"\s*,\s*"((?:[^"\\]|\\.)*)"')
# One entry of the JS map: key: "NAME",  (single quotes allowed too)
JS_RE = re.compile(r'([a-z][a-z0-9_]*)\s*:\s*(?:"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\')')


def block(text: str, start_marker: str, end_markers=(")", "])")) -> str:
    """The source lines from start_marker to the line that closes its literal."""
    start = text.index(start_marker)
    lines = text[start:].splitlines()
    kept = [lines[0]]
    for line in lines[1:]:
        kept.append(line)
        if line.strip() in end_markers:
            break
    return "\n".join(kept)


def ammo_names(text: str) -> dict[str, str]:
    names: dict[str, str] = {}
    for marker in ("SECRET_AMMOS", "_PREMIUM_AMMOS"):
        for key, name in AMMO_RE.findall(block(text, marker)):
            names[key] = name.replace('\\"', '"')
    return names


def js_names(text: str) -> dict[str, str]:
    names: dict[str, str] = {}
    for key, dq, sq in JS_RE.findall(
        block(text, "const SHELL_NAMES = Object.freeze({", end_markers=("});",))
    ):
        name = dq if dq else sq
        names[key] = name.replace('\\"', '"').replace("\\'", "'")
    return names


def main() -> int:
    source = ammo_path().read_text(encoding="utf-8")
    js = JS_PATH.read_text(encoding="utf-8")

    want = ammo_names(source)
    got = js_names(js)

    # Deliberately not for sale: `blessing` is an instant kill upstream, so it
    # is dropped from both the 90-coin menu and SHELL_NAMES. Keep this in sync
    # with the comment in bridge/menu.mjs.
    for key in {"blessing"}:
        want.pop(key, None)
        got.pop(key, None)

    problems: list[str] = []

    for key in sorted(want.keys() - got.keys()):
        problems.append(f"missing from bridge/index.mjs SHELL_NAMES: {key} ({want[key]})")
    for key in sorted(got.keys() - want.keys()):
        problems.append(f"not in ammo.py any more: {key} ({got[key]})")
    for key in sorted(want.keys() & got.keys()):
        if not want[key].strip():
            problems.append(f"no display name in ammo.py: {key}")
        if not got[key].strip():
            problems.append(f"no display name in bridge/index.mjs: {key}")
        if want[key].strip() and got[key].strip() and want[key] != got[key]:
            problems.append(f'name mismatch for {key}: ammo.py "{want[key]}" != index.mjs "{got[key]}"')

    if problems:
        print(f"FAIL: shell names drift ({len(problems)} problem(s))")
        for problem in problems:
            print(f"  - {problem}")
        return 1

    print(f"OK: {len(want)} shell names agree with {ammo_path().relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
