#!/usr/bin/env python3
"""M12 sticky overlay: the overlay payload is state, not a heartbeat that expires.

   1. an overlay published once is still painted 30s later (the old server cleared
      it after OVERLAY_TTL = 5s of silence);
   2. a client that connects 20s after the last publish receives the current
      overlay in the first 0x03 frame the server pushes on connect;
   3. only an explicit event clears it: a match restart and an operator reset.

Run: python3 tests/m12_overlay_sticky.py

Exit 0 on success.
"""
from __future__ import annotations

import json
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))
sys.path.insert(0, str(ROOT / "tests"))

from m10_runtime import Wire, advance_until, build, check, send       # noqa: E402
from m8_wiring import TOKEN, WSClient, free_port, start_server        # noqa: E402

OVERLAY = {"viewers": [{"name": "LATE_PUBLISH", "team": 0, "credits": 4242}],
           "credits": 4242}


# -- 1. silence does not expire the overlay --------------------------------
def test_survives_silence():
    print("\n1. overlay keys survive 30s of bridge silence")
    server, arena, logs = build("two")
    try:
        wire = Wire()
        send(server, wire, {"t": "overlay", "data": OVERLAY})
        state = server.state_payload()
        check("the overlay is merged into the state",
              state.get("credits") == 4242 and state.get("viewers"),
              repr({k: state.get(k) for k in ("credits", "viewers")}))

        for mark in (4.0, 6.0, 30.0):
            while server.clock < mark:
                server.advance(0.5)
            state = server.state_payload()
            check(f"the overlay is still live after {mark:.0f}s of silence",
                  state.get("credits") == 4242 and state.get("viewers"),
                  repr({k: state.get(k) for k in ("credits", "viewers")}))
        check("silence is never logged as a clear",
              not [line for line in logs if "cleared" in line],
              repr([line for line in logs if line.startswith("overlay:")]))
    finally:
        arena.close()


# -- 2. a late client gets the state on connect ----------------------------
def test_late_client_on_connect():
    print("\n2. a client connecting 20s after the last change is served on connect")
    port = free_port()
    server, thread = start_server(port)
    c1 = c2 = None
    try:
        c1 = WSClient("127.0.0.1", port, "/game?op=" + TOKEN)
        c1.send_json({"t": "overlay", "data": OVERLAY})
        deadline = time.monotonic() + 5
        state = None
        while time.monotonic() < deadline:
            state = c1.recv_state(2.0)
            if state.get("credits") == 4242:
                break
        check("the first client sees the published overlay",
              state is not None and state.get("credits") == 4242, repr(state))

        time.sleep(20.0)                       # bridge silent for 20s, no changes

        started = time.monotonic()
        c2 = WSClient("127.0.0.1", port)
        late = c2.recv_state(2.0)              # no {"t": "state"} request sent
        elapsed = time.monotonic() - started
        check("a late client is handed a state frame on connect, unprompted",
              elapsed < 2.0, f"{elapsed:.3f}s")
        names = [str(v.get("name")) for v in (late.get("viewers") or [])]
        check("that frame carries the current overlay, not an empty one",
              "LATE_PUBLISH" in names and late.get("credits") == 4242,
              repr({k: late.get(k) for k in ("credits", "viewers")}))
    finally:
        for client in (c1, c2):
            if client is not None:
                client.close()
        server.running = False
        thread.join(timeout=3)
        try:
            server.arena.close()
        except Exception:
            pass


# -- 3. explicit events clear it -------------------------------------------
def test_cleared_on_events():
    print("\n3. only an explicit event clears the overlay")
    server, arena, logs = build("two")
    try:
        wire = Wire()
        send(server, wire, {"t": "overlay", "data": OVERLAY})
        server._start_match("two")
        state = server.state_payload()
        check("a match restart clears the overlay",
              "credits" not in state and "viewers" not in state,
              repr({k: state.get(k) for k in ("credits", "viewers")}))

        send(server, wire, {"t": "overlay", "data": OVERLAY})
        check("the bridge can publish again after the restart",
              server.state_payload().get("credits") == 4242, "")
        server._pending[1] = {"client": wire.client, "cmd": "reset",
                              "expires": server.clock + 5}
        server._complete_control({"id": 1, "ok": True})
        state = server.state_payload()
        check("an operator reset clears the overlay",
              "credits" not in state and "viewers" not in state,
              repr({k: state.get(k) for k in ("credits", "viewers")}))
        check("both clears are logged with their reason",
              logs.count("overlay: cleared (match restart)") == 1
              and logs.count("overlay: cleared (operator reset)") == 1,
              repr([line for line in logs if line.startswith("overlay:")]))
    finally:
        arena.close()


def main() -> int:
    try:
        test_survives_silence()
        test_late_client_on_connect()
        test_cleared_on_events()
    except AssertionError as exc:
        print(f"\nFAIL: {exc}")
        return 1
    except Exception:
        traceback.print_exc()
        return 1
    print("\nPASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
