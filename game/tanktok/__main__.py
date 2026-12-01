"""``python3 -m tanktok --port 8090 --mode two``: start the panel and serve it.

Run from the ``game/`` directory (or put it on PYTHONPATH) so ``tanktok`` is
importable.  The process prints the browser URL and then blocks in the
single-threaded selectors loop until Ctrl-C.
"""
from __future__ import annotations

import argparse

from .arena import Arena
from .wsserver import serve


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tanktok", description="tanktok M2 game panel")
    parser.add_argument("--port", type=int, default=8090, help="TCP port (default 8090)")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    parser.add_argument("--mode", default="two", choices=("two", "single"),
                        help="arena mode (default two)")
    parser.add_argument("--operator-token", dest="operator_token", default=None,
                        metavar="TOKEN",
                        help="operator console token (a token on the command line "
                             "is visible in ps; prefer TANKTOK_OPERATOR_TOKEN or "
                             "/etc/tanktok/operator.token)")
    parser.add_argument("--bridge-token", dest="bridge_token", default=None,
                        metavar="TOKEN",
                        help="bridge socket token (a token on the command line is "
                             "visible in ps; prefer /etc/tanktok/bridge.env)")
    args = parser.parse_args(argv)

    arena = Arena(size=(120, 33))
    try:
        serve(arena, host=args.host, port=args.port, mode=args.mode,
              token=args.operator_token, bridge_token=args.bridge_token)
    except OSError as exc:
        print(f"tanktok: cannot listen on {args.host}:{args.port}: {exc}")
        return 1
    finally:
        arena.io.drain()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
