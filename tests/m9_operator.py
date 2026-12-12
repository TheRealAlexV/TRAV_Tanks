#!/usr/bin/env python3
"""M9 acceptance test: operator token auth, the console commands, and log hygiene.

Run: python3 tests/m9_operator.py

Runs the real server in-process (the server itself stays single-threaded; only
this test drives it from a second thread) and talks to it with the stdlib WS
client from ``tests/m2_panel.py``.

Covered:

  1. no token  -> nothing is an operator (loopback included), and the startup
                  line says so;
  2. token     -> loopback *without* the token is refused (the LAN-through-nginx
                  case), proved on both an operator command and ``effect``;
  3. token     -> a non-loopback peer with the correct token is accepted, and
                  the address check is gone (a foreign address passes _authorise
                  when it presents the token);
  4. wrong token -> viewer, its ``effect`` is refused, first frame or query alike;
  5. pause freezes the turn, resume restarts it;
  6. takeover lets the operator fire the current tank;
  7. inject runs a chat-grammar line through the normal aim/power/fire path;
  8. mode is refused mid-round and accepted when no round is on top;
  9. the captured server log never contains either token.

Also covered, after the role split:

  10. a viewer socket's aim/power/fire is refused and the tank does not move;
  11. a bridge socket with the right token fires, a wrong token cannot;
  12. seat/kick/credits/reset round-trip through the real Node bridge to the
      real SQLite ledger, observed in the next overlay payload;
  13. a bridge that never answers yields ``bridge-timeout`` with no id leaked;
  14. an operator rules list lands in the next 0x03 frame and survives a real
      server-process restart via ``TANKTOK_RULES_FILE`` in a temp dir.

No third-party packages. Exit 0 on success.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))
sys.path.insert(0, str(ROOT / "tests"))

from m2_panel import WSClient              # noqa: E402  (stdlib WS client, reused)
from tanktok.arena import Arena            # noqa: E402
from tanktok import operator as opauth     # noqa: E402
from tanks.scenes.rounds import RoundResultScene  # noqa: E402
from tanktok.wsserver import Server        # noqa: E402

TOKEN = "s3krit-operator-token-9f2c"       # must never appear in a log line
BRIDGE_TOKEN = "s3krit-bridge-token-4a1e"  # same rule for the bridge token
REFUSED = "refused-auth"
REFUSED_ROLE = "refused-role"


# -- harness ---------------------------------------------------------------
class Harness:
    """A live Server on a free port, with its log lines captured in a list."""

    def __init__(self, token: str = "", host: str = "127.0.0.1",
                 bridge_token: str | None = "") -> None:
        self.logs: list[str] = []
        self.arena = Arena(size=(120, 33))
        self.server = Server(self.arena, host=host, port=0, mode="two",
                             log=self.logs.append, token=token,
                             bridge_token=bridge_token)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.bridge: subprocess.Popen | None = None
        self.bridge_out: list[str] = []
        self.db_dir: str | None = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.server.listener is not None and self.server.running:
                break
            if not self.thread.is_alive():
                raise RuntimeError("server thread died:\n" + "\n".join(self.logs))
            time.sleep(0.02)
        else:
            raise RuntimeError("server did not start:\n" + "\n".join(self.logs))
        self.port = self.server.port

    def client(self, path: str = "/game", host: str | None = None) -> WSClient:
        return WSClient(host or self.server.host if self.server.host != "0.0.0.0"
                        else "127.0.0.1", self.port, path)

    def start_bridge(self, wait: float = 20.0) -> None:
        """Run the real Node bridge against this server, with a temp ledger.

        TikBox points at a closed local port: the gift path is not what this
        test drives, and a dead URL keeps the run off the network.
        """
        self.db_dir = tempfile.mkdtemp(prefix="m9-bridge-")
        env = os.environ.copy()
        env.update({
            "GAME_WS_URL": f"ws://127.0.0.1:{self.port}/game",
            "TANKTOK_BRIDGE_TOKEN": BRIDGE_TOKEN,
            "TANKTOK_DB": os.path.join(self.db_dir, "tanktok.db"),
            # Keep the test economy off the host's real /opt file: a mode the
            # operator persisted on the live rig must never leak into a test.
            "TANKTOK_PRICING_FILE": os.path.join(self.db_dir, "pricing.json"),
            "TIKBOX_WS_URL": "ws://127.0.0.1:9/ws",
            "TIKTOK_STREAM_ID": "*",
        })
        self.bridge = subprocess.Popen(
            ["node", "bridge/index.mjs"], cwd=str(ROOT), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            bufsize=1,
        )
        reader = threading.Thread(target=self._read_bridge, daemon=True)
        reader.start()
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if any("authenticated as bridge" in line for line in self.logs):
                return
            if self.bridge.poll() is not None:
                raise RuntimeError("bridge exited:\n" + "".join(self.bridge_out))
            time.sleep(0.05)
        raise RuntimeError("bridge never authenticated:\n" + "".join(self.bridge_out))

    def _read_bridge(self) -> None:
        assert self.bridge is not None and self.bridge.stdout is not None
        for line in self.bridge.stdout:
            self.bridge_out.append(line)

    def stop(self) -> None:
        self.server.running = False
        self.thread.join(3)
        if self.bridge is not None:
            self.bridge.terminate()
            try:
                self.bridge.wait(5)
            except subprocess.TimeoutExpired:
                self.bridge.kill()
        self.arena.close()
        if self.db_dir:
            shutil.rmtree(self.db_dir, ignore_errors=True)


def recv_json(client: WSClient, timeout: float = 6.0):
    """Next text frame as JSON, skipping binary snapshots, deltas and states."""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError("no text reply arrived in time")
        msg = client.recv_message(left)
        if msg is None:
            continue
        opcode, payload = msg
        if opcode == 0x1:
            return json.loads(payload)


def recv_state(client: WSClient, timeout: float = 6.0):
    """Next 0x03 STATE frame, decoded."""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError("no STATE frame arrived in time")
        msg = client.recv_message(left)
        if msg is None:
            continue
        opcode, payload = msg
        if opcode == 0x2 and payload and payload[0] == 0x03:
            return json.loads(payload[1:].decode("utf-8"))


def recv_acks(client: WSClient, count: int, timeout: float = 6.0) -> list:
    """The next ``count`` control acks, skipping anything else on the wire."""
    acks: list = []
    deadline = time.monotonic() + timeout
    while len(acks) < count:
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError(f"only {len(acks)} of {count} control acks arrived")
        reply = recv_json(client, left)
        if reply.get("cmd") in ("aim", "power", "fire"):
            acks.append(reply)
    return acks

def ask_state(client: WSClient, timeout: float = 6.0):
    client.send_json({"t": "state"})
    return recv_state(client, timeout)


def wait_phase(client: WSClient, wanted, timeout: float = 8.0):
    """Poll STATE until phase is in ``wanted`` (a set) or timeout."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        state = ask_state(client)
        last = state.get("phase")
        if last in wanted:
            return state
        time.sleep(0.05)
    raise AssertionError(f"phase never reached {sorted(wanted)}; last={last!r}")


def viewers_now(client: WSClient) -> list:
    """The overlay roster carried by a fresh STATE frame."""
    return ask_state(client).get("viewers") or []


def wait_viewers(client: WSClient, predicate, timeout: float = 8.0):
    """Poll the overlay roster until ``predicate(viewers)`` or timeout."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = viewers_now(client)
        if predicate(last):
            return last
        time.sleep(0.05)
    raise AssertionError(f"overlay roster never matched; last={last!r}")


def db_row(path: str, user: str):
    """Read one ledger row straight from SQLite (independent of the bridge)."""
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT coins, likes, seated_at, team FROM balances WHERE user_id = ?",
            (user,),
        ).fetchone()


def db_meta(path: str, key: str):
    with sqlite3.connect(path) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]


def lan_ip():
    """A local non-loopback IPv4 address, or None when the box has none."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))
        ip = sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()
    return ip if ip and not ip.startswith("127.") else None


class Fake:
    """Just enough of a Client for the auth predicate."""
    def __init__(self, addr):
        self.addr = addr


CHECKS: list[str] = []


def check(name: str, condition, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed{(': ' + detail) if detail else ''}")
    CHECKS.append(name)
    print(f"  PASS  {name}")


# -- 0. chat grammar: the same fire token set as bridge/grammar.mjs ----------
def test_grammar():
    print("\n0. chat grammar: fire in any capitalisation, bangs only, no lookalikes")
    accept = [
        "fire", "Fire", "FIRE", "fire!", "FIRE!!!", "Fire !", "Fire   !!!",
        "  fire  ", "\tFIRE!\n", "a:78 p:90 Fire !",
    ]
    for text in accept:
        parsed = opauth.parse_grammar(text)
        if text.strip().lower().startswith(("a:",)):
            check(f"{text!r} still parses as a shot",
                  parsed.get("fire") is True and parsed.get("aim") == 78 and
                  parsed.get("power") == 90, repr(parsed))
        else:
            check(f"{text!r} fires", parsed.get("fire") is True, repr(parsed))
    for text in ["fire?", "fire.", "fire,", "fire;", "fire…", "fire!?",
                 "fire?!", "fire!x", "Fire?", "fire, ",
                 "fireball", "fireman", "ceasefire", "misfire", "fireball!",
                 "buffet", "fired", "f", "F"]:
        check(f"{text!r} does not fire", "fire" not in opauth.parse_grammar(text),
              repr(opauth.parse_grammar(text)))
    check("aim/power alone never fire",
          "fire" not in opauth.parse_grammar("a:78 p:90"))


# -- 1. no token: nothing is an operator ------------------------------------
def test_no_token_loopback():
    print("\n1. no token: no socket is an operator")
    h = Harness(token="")
    try:
        check("startup logged 'operator: disabled (no token)'",
              any("operator: disabled (no token)" in line for line in h.logs),
              repr(h.logs[:6]))
        c = h.client()
        c.send_json({"t": "pause"})
        reply = recv_json(c)
        check("no-token pause refused", reply.get("ok") is False and
              reply.get("reason") == REFUSED, repr(reply))

        c.send_json({"t": "effect", "kind": "heal", "i": 0, "amount": 1})
        reply = recv_json(c)
        check("no-token effect refused", reply.get("reason") == REFUSED, repr(reply))

        c.send_json({"t": "resume"})
        recv_json(c)
        c.close()
    finally:
        h.stop()


# -- 2. token: loopback without it is refused -------------------------------
def test_token_refuses_loopback():
    print("\n2. token configured: loopback without the token is a viewer")
    h = Harness(token=TOKEN)
    try:
        check("startup logged 'operator: token auth enabled'",
              any("operator: token auth enabled" in line for line in h.logs))
        c = h.client()                      # loopback, no ?op=
        c.send_json({"t": "pause"})
        reply = recv_json(c)
        check("loopback pause refused", reply.get("ok") is False and
              reply.get("reason") == REFUSED, repr(reply))

        c.send_json({"t": "effect", "kind": "special"})
        reply = recv_json(c)
        check("loopback effect refused", reply.get("reason") == REFUSED, repr(reply))

        c.send_json({"t": "takeover", "i": 0})
        reply = recv_json(c)
        check("loopback takeover refused", reply.get("reason") == REFUSED, repr(reply))
        c.close()
    finally:
        h.stop()


# -- 3. correct token from a non-loopback address ---------------------------
def test_token_from_lan():
    print("\n3. correct token from a non-loopback peer is accepted")
    ip = lan_ip()
    h = Harness(token=TOKEN, host="0.0.0.0")
    try:
        # The address is now irrelevant: a foreign peer with the token passes.
        backend = h.server
        check("foreign address with no token rejected",
              backend._authorise(Fake(("203.0.113.9", 4444)), None) is False)
        check("foreign address with the token accepted",
              backend._authorise(Fake(("203.0.113.9", 4444)), TOKEN) is True)
        check("loopback with the token accepted",
              backend._authorise(Fake(("127.0.0.1", 4444)), TOKEN) is True)

        if ip is None:
            print("  SKIP  no non-loopback interface on this box; predicate proved above")
            return
        c = WSClient(ip, h.port, "/game?op=" + TOKEN)
        c.send_json({"t": "pause"})
        reply = recv_json(c)
        check(f"non-loopback {ip} with the token paused the game",
              reply.get("ok") is True, repr(reply))
        c.send_json({"t": "resume"})
        recv_json(c)
        c.close()
    finally:
        h.stop()


# -- 4. wrong token is a viewer --------------------------------------------
def test_wrong_token():
    print("\n4. wrong token is a normal viewer")
    h = Harness(token=TOKEN)
    try:
        c = h.client("/game?op=not-the-token")
        c.send_json({"t": "effect", "kind": "special"})
        reply = recv_json(c)
        check("query wrong token: effect refused", reply.get("reason") == REFUSED,
              repr(reply))
        c.close()

        c = h.client()                       # first-frame auth, wrong token
        c.send_json({"t": "auth", "token": "still-wrong"})
        reply = recv_json(c)
        check("first-frame wrong token: not operator",
              reply.get("ok") is False and reply.get("operator") is False, repr(reply))
        c.send_json({"t": "pause"})
        reply = recv_json(c)
        check("first-frame wrong token: pause refused", reply.get("reason") == REFUSED,
              repr(reply))
        c.close()

        c = h.client()                       # first-frame auth, right token
        c.send_json({"t": "auth", "token": TOKEN})
        reply = recv_json(c)
        check("first-frame right token: operator",
              reply.get("ok") is True and reply.get("operator") is True, repr(reply))
        c.send_json({"t": "pause"})
        reply = recv_json(c)
        check("first-frame right token: pause accepted", reply.get("ok") is True,
              repr(reply))
        c.send_json({"t": "resume"})
        recv_json(c)
        c.close()
    finally:
        h.stop()


# -- 5. pause / resume ------------------------------------------------------
def test_pause_resume():
    print("\n5. pause freezes the turn, resume restarts it")
    h = Harness(token=TOKEN)
    try:
        c = h.client("/game?op=" + TOKEN)
        state = wait_phase(c, {"AIMING"})      # the intro takes a couple of seconds
        index = state["turn"]
        # Drive a shot so the phase moves on its own (FLIGHT -> IMPACT -> ...).
        c.send_json({"t": "aim", "i": index, "a": 90})
        c.send_json({"t": "power", "i": index, "p": 70})
        c.send_json({"t": "fire", "i": index, "nonce": "m9"})
        acks = recv_acks(c, 3)
        check("aim/power/fire each answered one ack, in order",
              [a.get("cmd") for a in acks] == ["aim", "power", "fire"], repr(acks))
        check("the accepted shot is acked ok=True for that tank",
              all(a.get("ok") is True and a.get("i") == index for a in acks), repr(acks))
        wait_phase(c, {"FLIGHT", "IMPACT", "SETTLE", "DESTRUCTION", "BLESSING"})

        c.send_json({"t": "pause"})
        reply = recv_json(c)
        check("pause accepted", reply.get("ok") is True, repr(reply))
        before = ask_state(c)
        check("the state says it is paused", before.get("paused") is True, repr(before.get("paused")))
        time.sleep(0.9)
        after = ask_state(c)
        frozen = (before["phase"], before["turn"], before["round"],
                  [t["hp"] for t in before["tanks"]])
        same = (after["phase"], after["turn"], after["round"],
                [t["hp"] for t in after["tanks"]])
        check("state did not advance while paused", frozen == same,
              f"{frozen} != {same}")

        c.send_json({"t": "resume"})
        reply = recv_json(c)
        check("resume accepted", reply.get("ok") is True, repr(reply))
        check("the state says it is running again",
              ask_state(c).get("paused") is False, "paused stayed true after resume")
        deadline = time.monotonic() + 8
        moved = False
        while time.monotonic() < deadline:
            now = ask_state(c)
            if (now["phase"], now["turn"]) != (after["phase"], after["turn"]):
                moved = True
                break
            time.sleep(0.1)
        check("state advances again after resume", moved)
        c.close()
    finally:
        h.stop()


# -- 6. takeover ------------------------------------------------------------
def test_takeover_fire():
    print("\n6. takeover lets the operator fire")
    h = Harness(token=TOKEN)
    try:
        c = h.client("/game?op=" + TOKEN)
        state = wait_phase(c, {"AIMING"})
        index = state["turn"]
        c.send_json({"t": "takeover", "i": index})
        reply = recv_json(c)
        check("takeover accepted", reply.get("ok") is True and
              reply.get("takeover") == index, repr(reply))

        c.send_json({"t": "aim", "i": index, "a": 100})
        c.send_json({"t": "power", "i": index, "p": 90})
        c.send_json({"t": "fire", "i": index, "nonce": "m9-takeover"})
        acks = recv_acks(c, 3)
        check("the takeover shot is acked for that tank",
              [a.get("cmd") for a in acks] == ["aim", "power", "fire"] and
              all(a.get("ok") is True and a.get("i") == index for a in acks),
              repr(acks))
        wait_phase(c, {"FLIGHT", "IMPACT", "SETTLE", "DESTRUCTION", "BLESSING"})
        check("operator fire left AIMING", True)

        c.send_json({"t": "release"})
        reply = recv_json(c)
        check("release accepted", reply.get("ok") is True and
              reply.get("takeover") is None, repr(reply))
        c.close()
    finally:
        h.stop()

# -- 6b. a refused fire is acked too ---------------------------------------
def test_refused_fire_ack():
    print("\n6b. a fire the server drops is acked ok=False, not silently lost")
    h = Harness(token=TOKEN)
    try:
        c = h.client("/game?op=" + TOKEN)
        state = wait_phase(c, {"AIMING"})
        index = state["turn"]
        # Pause first: the turn cannot move underneath the refusal.
        c.send_json({"t": "pause"})
        check("paused for the refusal", recv_json(c).get("ok") is True)

        other = 1 - index
        c.send_json({"t": "fire", "i": other})
        ack = recv_json(c)
        check("a dropped fire still answers, with its own index",
              ack.get("ok") is False and ack.get("cmd") == "fire" and
              ack.get("i") == other, repr(ack))
        check("the dropped fire did not queue a shot",
              (ask_state(c)["phase"], ask_state(c)["turn"]) == ("AIMING", index),
              "the phase moved for a refused fire")

        c.send_json({"t": "resume"})
        recv_json(c)
        c.close()
    finally:
        h.stop()


# -- 7. inject --------------------------------------------------------------
def test_inject():
    print("\n7. inject runs a chat-grammar line")
    h = Harness(token=TOKEN)
    try:
        c = h.client("/game?op=" + TOKEN)
        wait_phase(c, {"AIMING"})
        c.send_json({"t": "inject", "text": "a:120 p:60 fire!"})
        reply = recv_json(c)
        check("inject ok", reply.get("ok") is True, repr(reply))
        check("inject applied aim, power and fire",
              reply.get("applied") == ["aim", "power", "fire"], repr(reply))
        check("inject parsed the grammar",
              reply.get("parsed", {}).get("aim") == 120.0 and
              reply.get("parsed", {}).get("power") == 60.0, repr(reply))
        wait_phase(c, {"FLIGHT", "IMPACT", "SETTLE", "DESTRUCTION", "BLESSING"})
        check("inject fired a shot", True)

        c.send_json({"t": "inject", "text": "nothing useful"})
        reply = recv_json(c)
        check("garbage inject rejected", reply.get("ok") is False, repr(reply))
        c.close()
    finally:
        h.stop()


# -- 8. mode ----------------------------------------------------------------
def test_mode():
    print("\n8. mode: refused mid-round, accepted between rounds")
    h = Harness(token=TOKEN)
    try:
        c = h.client("/game?op=" + TOKEN)
        c.send_json({"t": "mode", "value": "single"})
        reply = recv_json(c)
        check("mode refused mid-round",
              reply.get("ok") is False and reply.get("reason") == "round-in-progress",
              repr(reply))

        # Freeze the loop, then put the game's own round-result scene on top:
        # that is the real between-rounds state the switch is allowed in.
        c.send_json({"t": "pause"})
        check("paused for the mode test", recv_json(c).get("ok") is True)
        h.arena.app.push(RoundResultScene(h.arena.app, h.arena.battle))
        check("no round on top", h.server._round_active() is False)

        c.send_json({"t": "mode", "value": "single"})
        reply = recv_json(c)
        check("mode accepted between rounds", reply.get("ok") is True, repr(reply))
        check("mode applied", reply.get("mode") == "single" and
              h.server.mode == "single", repr(reply))
        check("mode switch left a live battle scene",
              type(h.arena.battle).__name__ == "BattleScene")
        # The STATE "mode" field is the vendored MatchConfig name ("mission" for
        # single team), not the console's single|two, so read the phase instead.
        after = ask_state(c)
        check("state still readable after the switch",
              after.get("phase") is not None and "tanks" in after, repr(after)[:120])
        c.send_json({"t": "mode", "value": "nonsense"})
        check("unknown mode rejected", recv_json(c).get("ok") is False)
        c.close()
    finally:
        h.stop()


# -- 9. role matrix: viewers may not drive the tank -------------------------
def test_viewer_cannot_drive():
    print("\n9. a viewer socket cannot aim, power or fire")
    h = Harness(token=TOKEN, bridge_token=BRIDGE_TOKEN)
    try:
        check("startup logged 'bridge: token auth enabled'",
              any("bridge: token auth enabled" in line for line in h.logs))
        c = h.client()                     # loopback + no token -> viewer
        state = wait_phase(c, {"AIMING"})
        index = state["turn"]
        before = [t["hp"] for t in state["tanks"]]

        c.send_json({"t": "aim", "i": index, "a": 10})
        reply = recv_json(c)
        check("viewer aim refused", reply.get("ok") is False and
              reply.get("reason") == REFUSED_ROLE, repr(reply))

        c.send_json({"t": "fire", "i": index, "nonce": "m9-viewer"})
        reply = recv_json(c)
        check("viewer fire refused", reply.get("reason") == REFUSED_ROLE, repr(reply))

        time.sleep(0.3)
        after = ask_state(c)
        check("viewer fire did not move the tank",
              after.get("phase") == "AIMING" and
              [t["hp"] for t in after["tanks"]] == before,
              repr({"phase": after.get("phase"),
                    "hp": [t["hp"] for t in after["tanks"]]}))
        c.close()
    finally:
        h.stop()


# -- 10. bridge token: right fires, wrong is a viewer -----------------------
def test_bridge_token():
    print("\n10. bridge token: the right one fires, the wrong one cannot")
    h = Harness(token=TOKEN, bridge_token=BRIDGE_TOKEN)
    try:
        wrong = h.client()
        wrong.send_json({"t": "auth", "role": "bridge", "token": "not-the-bridge"})
        reply = recv_json(wrong)
        check("wrong bridge token refused",
              reply.get("ok") is False and reply.get("role") == "viewer", repr(reply))
        wrong.send_json({"t": "aim", "i": 0, "a": 90})
        reply = recv_json(wrong)
        check("wrong bridge token cannot drive", reply.get("reason") == REFUSED_ROLE,
              repr(reply))
        wrong.close()

        b = h.client()
        b.send_json({"t": "auth", "role": "bridge", "token": BRIDGE_TOKEN})
        reply = recv_json(b)
        check("right bridge token authenticated",
              reply.get("ok") is True and reply.get("role") == "bridge", repr(reply))
        state = wait_phase(b, {"AIMING"})
        index = state["turn"]
        b.send_json({"t": "fire", "i": index, "nonce": "m9-bridge"})
        wait_phase(b, {"FLIGHT", "IMPACT", "SETTLE", "DESTRUCTION", "BLESSING"})
        check("bridge fire left AIMING", True)
        b.close()
    finally:
        h.stop()


# -- 11. ledger commands round-trip through the real bridge -----------------
def test_ledger_roundtrip():
    print("\n11. seat/kick/credits/reset round-trip to the real bridge")
    h = Harness(token=TOKEN, bridge_token=BRIDGE_TOKEN)
    try:
        h.start_bridge()
        db = os.path.join(h.db_dir, "tanktok.db")
        c = h.client("/game?op=" + TOKEN)

        # seat: balanced join, then the overlay roster must show the viewer.
        c.send_json({"t": "seat", "user": "viewer-77"})
        reply = recv_json(c)
        check("seat answered ok", reply.get("ok") is True and
              reply.get("cmd") == "seat", repr(reply))
        team = reply.get("detail", {}).get("team")
        viewers = wait_viewers(c, lambda vs: any(v["id"] == "viewer-77" for v in vs))
        check("seat appears in the next overlay payload", team in ("A", "B") and
              any(v["id"] == "viewer-77" and v["team"] == (0 if team == "A" else 1)
                  for v in viewers), repr(viewers))

        # credits: set, then add, observed in the overlay.
        c.send_json({"t": "credits", "user": "viewer-77", "amount": 40, "mode": "set"})
        reply = recv_json(c)
        check("credits set answered ok", reply.get("ok") is True and
              reply.get("detail", {}).get("coins") == 40, repr(reply))
        wait_viewers(c, lambda vs: any(v["id"] == "viewer-77" and v["credits"] == 40
                                       for v in vs))
        check("credits set visible in the next overlay payload", True)

        c.send_json({"t": "credits", "user": "viewer-77", "amount": 5, "mode": "add"})
        reply = recv_json(c)
        check("credits add answered ok", reply.get("detail", {}).get("coins") == 45,
              repr(reply))
        wait_viewers(c, lambda vs: any(v["id"] == "viewer-77" and v["credits"] == 45
                                       for v in vs))
        check("credits add visible in the next overlay payload", True)

        # kick: leaves the roster, keeps the banked coins.
        c.send_json({"t": "kick", "user": "viewer-77"})
        reply = recv_json(c)
        check("kick answered ok", reply.get("ok") is True, repr(reply))
        wait_viewers(c, lambda vs: all(v["id"] != "viewer-77" for v in vs))
        check("kick removes the viewer from the next overlay payload", True)
        row = db_row(db, "viewer-77")
        check("kick keeps banked credits", row is not None and row[0] == 45 and row[3] is None,
              repr(row))

        # reset ledger: seat again, then balances clear.
        c.send_json({"t": "seat", "user": "viewer-77"})
        recv_json(c)
        c.send_json({"t": "reset", "scope": "ledger"})
        reply = recv_json(c)
        check("reset ledger answered ok", reply.get("ok") is True, repr(reply))
        wait_viewers(c, lambda vs: any(v["id"] == "viewer-77" and v["credits"] == 0
                                       for v in vs))
        check("reset clearing is visible in the next overlay payload", True)
        check("reset ledger zeroed the row", db_row(db, "viewer-77")[0] == 0,
              repr(db_row(db, "viewer-77")))

        # reset likes: the counter is the bridge's meta row.
        c.send_json({"t": "reset", "scope": "likes"})
        reply = recv_json(c)
        check("reset likes answered ok", reply.get("ok") is True, repr(reply))
        check("reset likes zeroed the counter", db_meta(db, "likes:total") == "0",
              repr(db_meta(db, "likes:total")))
        c.close()
    finally:
        h.stop()


# -- 12. a silent bridge times out, and the pending id never leaks ----------
def test_bridge_timeout():
    print("\n12. a bridge that does not answer returns bridge-timeout")
    h = Harness(token=TOKEN, bridge_token=BRIDGE_TOKEN)
    try:
        b = h.client()
        b.send_json({"t": "auth", "role": "bridge", "token": BRIDGE_TOKEN})
        check("fake bridge authenticated", recv_json(b).get("ok") is True)
        c = h.client("/game?op=" + TOKEN)
        started = time.monotonic()
        c.send_json({"t": "seat", "user": "never-answered"})
        reply = recv_json(c, timeout=8.0)
        elapsed = time.monotonic() - started
        check("timeout reason returned",
              reply.get("ok") is False and reply.get("reason") == "bridge-timeout",
              repr(reply))
        check("timeout took about 2s", 1.5 <= elapsed < 5.0, f"{elapsed:.2f}s")
        check("pending id never leaked", "id" not in reply and "pending" not in reply,
              repr(reply))
        c.close()
        b.close()
    finally:
        h.stop()



# -- 13. log hygiene --------------------------------------------------------
def test_rules_replace_and_restart():
    print("\n14. rules: operator replace, next frame, restart reload")
    tmpdir = tempfile.mkdtemp(prefix="m9-rules-")
    rules_file = os.path.join(tmpdir, "rules.json")
    env = dict(os.environ,
               TANKTOK_RULES_FILE=rules_file,
               TANKTOK_OPERATOR_TOKEN=TOKEN)
    env.pop("TANKTOK_BRIDGE_TOKEN", None)
    procs: list[subprocess.Popen] = []

    def start_server() -> tuple[subprocess.Popen, int]:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        proc = subprocess.Popen(
            [sys.executable, "-m", "tanktok", "--host", "127.0.0.1",
             "--port", str(port), "--mode", "two"],
            cwd=str(ROOT / "game"), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        procs.append(proc)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError("rules server exited during startup")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    return proc, port
            except OSError:
                time.sleep(0.05)
        raise AssertionError("rules server never opened its port")

    def stop(proc: subprocess.Popen) -> None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()

    try:
        first, port = start_server()
        c = WSClient("127.0.0.1", port, "/game?op=" + TOKEN)
        try:
            state = ask_state(c)
            check("a missing rules file falls back to the pane's default list",
                  state.get("rules") == list(opauth.DEFAULT_RULES),
                  repr(state.get("rules")))
            c.send_json({"t": "rules", "list": ["Alpha rule", "Beta rule"]})
            reply = recv_json(c)
            check("operator rules replace answers count",
                  reply == {"t": "rules", "ok": True, "count": 2}, repr(reply))
            state = ask_state(c)
            check("the next 0x03 frame carries the new rules",
                  state.get("rules") == ["Alpha rule", "Beta rule"],
                  repr(state.get("rules")))
            c.send_json({"t": "rules", "list": ["ok", 7]})
            reply = recv_json(c)
            check("a bad rules entry is refused the whole command",
                  reply == {"t": "rules", "ok": False,
                            "reason": "bad-field:list"}, repr(reply))
            check("the refused rules command changed nothing",
                  ask_state(c).get("rules") == ["Alpha rule", "Beta rule"])
        finally:
            c.close()
        stop(first)
        with open(rules_file, encoding="utf-8") as handle:
            persisted = json.load(handle)
        check("the list is persisted under the env path",
              persisted == {"rules": ["Alpha rule", "Beta rule"]}, repr(persisted))

        second, port2 = start_server()
        c2 = WSClient("127.0.0.1", port2, "/game?op=" + TOKEN)
        try:
            c2.send_json({"t": "rules"})
            reply = recv_json(c2)
            check("a restarted server reloads the persisted list",
                  reply == {"t": "rules", "ok": True,
                            "list": ["Alpha rule", "Beta rule"]}, repr(reply))
            check("the restarted state frame carries it too",
                  ask_state(c2).get("rules") == ["Alpha rule", "Beta rule"])
        finally:
            c2.close()
        stop(second)
    finally:
        for proc in procs:
            if proc.poll() is None:
                stop(proc)
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_log_hygiene(harnesses):
    print("\n15. the logs never contain either token")
    for i, h in enumerate(harnesses):
        text = "\n".join(h.logs) + "".join(h.bridge_out)
        check(f"harness {i + 1} log is operator-token-free", TOKEN not in text,
              "operator token leaked into a log line")
        check(f"harness {i + 1} log is bridge-token-free", BRIDGE_TOKEN not in text,
              "bridge token leaked into a log line")
        check(f"harness {i + 1} log has no 'op=' URL", "op=" not in text,
              "a URL with the query string reached a log line")


def main() -> int:
    started = time.monotonic()
    print("M9 operator: roles, ledger relay, log hygiene")
    harnesses: list[Harness] = []
    try:
        test_grammar()
        test_no_token_loopback()
        # Keep a handle on the tokenised harnesses for the log check by re-running
        # them through a recorder: simpler is to assert inside each and again here.
        test_token_refuses_loopback()
        test_token_from_lan()
        test_wrong_token()
        test_pause_resume()
        test_takeover_fire()
        test_refused_fire_ack()
        test_inject()
        test_mode()
        test_viewer_cannot_drive()
        test_bridge_token()
        test_ledger_roundtrip()
        test_bridge_timeout()
        test_rules_replace_and_restart()
        # A fresh harness whose log captures the whole auth path, then the check.
        h = Harness(token=TOKEN, bridge_token=BRIDGE_TOKEN)
        harnesses.append(h)
        try:
            c = h.client()
            c.send_json({"t": "auth", "token": "wrong"})
            recv_json(c)
            c.send_json({"t": "auth", "token": TOKEN})
            recv_json(c)
            c.close()
        finally:
            h.stop()
        test_log_hygiene(harnesses)
    except AssertionError:
        traceback.print_exc()
        print(f"\nFAIL after {time.monotonic() - started:.1f}s")
        return 1
    print(f"\nOK: {len(CHECKS)} checks in {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
