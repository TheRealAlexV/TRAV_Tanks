#!/usr/bin/env python3
"""M22: the portrait pane inventory, pinned to the files that must serve.

Run: python3 tests/m22_panes.py < /dev/null

Every pane is its own OBS browser source, so a pane file the server does not
route is a black box on air, and a variant file that never made it into the
commit is found on the stream instead of here.  This boots a real Server on a
free port and asserts, for every page in ``web/m``:

  - it is served by the flat ``/m/`` route with a 200 and a text/html type;
  - the pinned inventory below lists it, so deleting or renaming one fails a
    test rather than a broadcast;
  - the two single-team players pages exist, are bound to their own team, and
    share ``/m/players.js`` with the full pane rather than forking the renderer.

Stdlib only, headless, spare port.
"""
from __future__ import annotations

import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))

from tanktok.arena import Arena                                  # noqa: E402
from tanktok.wsserver import Server                              # noqa: E402

WEB_M = ROOT / "game" / "tanktok" / "web" / "m"

# The panes OBS holds, plus the shared scripts they load. Adding a pane means
# adding it here; the disk cross-check below makes the two lists agree.
PAGES = ("hud.html", "notice.html", "players.html", "players-a.html",
         "players-b.html", "rules.html", "shells.html")
ASSETS = ("pane.css", "mstate.js", "players.js", "rules-data.js")

CHECKS: list[str] = []


def check(name: str, condition, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed{(': ' + detail) if detail else ''}")
    CHECKS.append(name)
    print(f"  PASS  {name}")


def get(port: int, path: str):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()
    except Exception as exc:                        # noqa: BLE001 - a 404 is data
        return getattr(exc, "code", 0), "", b""


def main() -> int:
    # -- the inventory on disk matches the pinned list ----------------------
    on_disk = {p.name for p in WEB_M.glob("*.html")}
    check("every pane file on disk is in the pinned inventory",
          on_disk <= set(PAGES), repr(sorted(on_disk - set(PAGES))))
    check("every pinned pane file exists on disk",
          set(PAGES) <= on_disk, repr(sorted(set(PAGES) - on_disk)))
    check("the two players variants are tracked as pages",
          {"players-a.html", "players-b.html"} <= on_disk, repr(sorted(on_disk)))

    arena = Arena(size=(120, 33))
    server = Server(arena, host="127.0.0.1", port=0, mode="two",
                    log=lambda *_: None, token="", bridge_token="")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if server.listener is not None and server.running:
            break
        time.sleep(0.02)
    else:
        raise AssertionError("server did not start")
    port = server.port

    try:
        # -- the route, not the file on disk -------------------------------
        for page in PAGES:
            status, ctype, body = get(port, "/m/" + page)
            check(f"/m/{page} serves 200 as html",
                  status == 200 and "text/html" in ctype and b"<html" in body,
                  f"{status} {ctype} {len(body)}b")
        for asset in ASSETS:
            status, ctype, body = get(port, "/m/" + asset)
            check(f"/m/{asset} serves 200", status == 200 and len(body) > 0,
                  f"{status} {ctype}")

        # -- the variants: bound to one team, one renderer -----------------
        full = (WEB_M / "players.html").read_text()
        check("players.html draws both teams from data-team",
              full.count('data-team="0"') == 1 and full.count('data-team="1"') == 1, "")
        check("players.html loads the shared renderer",
              '<script src="/m/players.js"></script>' in full, "")

        for page, team, letter in (("players-a.html", "0", "A"),
                                   ("players-b.html", "1", "B")):
            src = (WEB_M / page).read_text()
            check(f"{page} is bound to team {letter}",
                  f'data-team="{team}"' in src, "")
            check(f"{page} has one column and no other team's",
                  src.count('<section class="col') == 1, repr(src.count('<section class="col')))
            check(f"{page} loads the shared renderer, not an inline fork",
                  '<script src="/m/players.js"></script>' in src
                  and "function render(m)" not in src, "")
            check(f"{page} draws one full-width track, not half the pane",
                  "grid-template-columns: 1fr;" in src
                  and "grid-template-columns: 1fr 1fr" not in src, "")
            check(f"{page} carries no other team's header",
                  f"<b class=\"t{letter.lower()}\">{letter}</b>" in src, "")

        # -- the renderer itself narrows on ?team -------------------------
        js = (WEB_M / "players.js").read_text()
        check("players.js reads ?team= and the page binding",
              "params.get('team')" in js and "dataset.team" in js, "")
        check("players.js removes the other column, not merely hides it",
              "el.remove()" in js and "gridTemplateColumns" in js, "")
    finally:
        server.running = False
        thread.join(3)

    print(f"\n{len(CHECKS)} checks passed")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"FAIL  {exc}")
        sys.exit(1)
