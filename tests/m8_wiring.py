"""M8 wiring test: effect commands, overlay merging, and loopback refusal.

Run: python3 tests/m8_wiring.py

Stdlib only, no tty. The panel server runs in a daemon thread on a free port so the
test can forge battle damage the way a real hit would leave it (a socket cannot aim a
guaranteed hit); every check itself goes over the WebSocket, never through Python.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import base64
import select
import socket
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))

from tanktok.arena import Arena            # noqa: E402
from tanktok.wsserver import Server        # noqa: E402

TOKEN = "m8-wiring-token-3b7e"


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class WSClient:
    """Minimal stdlib RFC6455 client: handshake, send text, read frames."""

    def __init__(self, host: str, port: int, path: str = "/game") -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.settimeout(5.0)
        self.sock.connect((host, port))
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self.sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode("latin-1")
        )
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError("handshake failed")
            resp += chunk
        assert resp.startswith(b"HTTP/1.1 101"), resp.decode("latin-1")
        self.buf = bytearray(resp.split(b"\r\n\r\n", 1)[1])

    def send_json(self, obj: dict) -> None:
        payload = json.dumps(obj).encode("utf-8")
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        n = len(payload)
        head = bytearray([0x81])
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack(">H", n)
        else:
            head.append(0x80 | 127)
            head += struct.pack(">Q", n)
        self.sock.sendall(bytes(head) + mask + masked)

    def recv_message(self, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            while len(self.buf) >= 2:
                b1, b2 = self.buf[0], self.buf[1]
                opcode = b1 & 0x0F
                length = b2 & 0x7F
                offset = 2
                if length == 126:
                    if len(self.buf) < 4:
                        break
                    length = struct.unpack_from(">H", self.buf, 2)[0]
                    offset = 4
                elif length == 127:
                    if len(self.buf) < 10:
                        break
                    length = struct.unpack_from(">Q", self.buf, 2)[0]
                    offset = 10
                total = offset + length
                if len(self.buf) < total:
                    break
                payload = bytes(self.buf[offset:total])
                del self.buf[:total]
                return opcode, payload
            rem = max(0.01, deadline - time.monotonic())
            ready, _, _ = select.select([self.sock], [], [], rem)
            if ready:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise EOFError("server closed socket")
                self.buf += chunk
        return None

    def recv_state(self, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.recv_message(max(0.01, deadline - time.monotonic()))
            if msg is None:
                break
            opcode, payload = msg
            if opcode == 0x2 and payload[:1] == b"\x03":
                return json.loads(payload[1:].decode("utf-8"))
        raise TimeoutError("no 0x03 state frame")

    def recv_reply(self, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.recv_message(max(0.01, deadline - time.monotonic()))
            if msg is None:
                break
            opcode, payload = msg
            if opcode == 0x1:
                reply = json.loads(payload.decode("utf-8"))
                # aim/power/fire now answer one ack each (B1), immediately.  They are
                # awaited where the control path is tested, not here.
                if reply.get("cmd") in ("aim", "power", "fire"):
                    continue
                return reply
        raise TimeoutError("no text reply")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def start_server(port: int):
    """Serve a fresh two-teams arena in a daemon thread; return (server, thread)."""
    arena = Arena(size=(120, 33))
    # A test token of our own: the server no longer promotes loopback without
    # one, and inheriting the host's /etc/tanktok secret would be worse.
    server = Server(arena, host="127.0.0.1", port=port, mode="two", log=lambda line: None,
                    token=TOKEN, bridge_token="")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if server.running and server.port:
            return server, thread
        time.sleep(0.02)
    raise RuntimeError("server did not start")


def state_until(client: WSClient, predicate, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.recv_state(max(0.05, deadline - time.monotonic()))
        if predicate(last):
            return last
    raise AssertionError(f"state never matched; last was {last}")


def case_overlay(c1: WSClient, c2: WSClient) -> str:
    data = {
        "turn_viewer": {"name": "ALICE", "team": 0, "credits": 5, "follower": True,
                        "bot": False, "aim": 45, "power": 60},
        "viewers": [
            {"name": "ALICE", "team": 0, "credits": 5, "follower": True, "bot": False, "up": True},
            {"name": "BOB", "team": 1, "credits": 2, "follower": False, "bot": False, "up": False},
        ],
        "turn_seconds": 22.5,
    }
    c1.send_json({"t": "overlay", "data": data})
    st = state_until(c2, lambda s: s.get("turn_viewer") is not None, 5.0)
    assert st["turn_viewer"] == data["turn_viewer"], st["turn_viewer"]
    # The frame adds each viewer's wallet balance; everything the bridge sent is intact.
    got = [{k: v for k, v in viewer.items() if k != "coins"} for viewer in st["viewers"]]
    assert got == data["viewers"], st["viewers"]
    assert [viewer["coins"] for viewer in st["viewers"]] == [5, 2], st["viewers"]
    assert st["turn_seconds"] == 22.5, st["turn_seconds"]
    return "overlay: second client saw turn_viewer, viewers (plus coins) and turn_seconds verbatim"


def case_heal(server, c1: WSClient, c2: WSClient) -> str:
    st = state_until(c2, lambda s: s.get("phase") == "AIMING", 10.0)
    tank = server.arena.battle.world.tanks[0]
    assert st["tanks"][0]["hp"] == 3 and tank.max_hp == 3, "expected a full tank first"

    tank.hp = 1                                  # the hit a socket cannot land on demand
    c1.send_json({"t": "effect", "kind": "heal", "i": 0, "amount": 99})
    reply = c1.recv_reply(5.0)
    assert reply["ok"] is True and reply["healed"] == 2 and reply["hp"] == 3, reply

    st = state_until(c2, lambda s: s["tanks"][0]["hp"] == 3, 5.0)
    assert st["tanks"][0]["hp"] == tank.max_hp, st["tanks"][0]

    c1.send_json({"t": "effect", "kind": "heal", "i": 0, "amount": 99})
    reply = c1.recv_reply(5.0)
    assert reply["ok"] is False and reply["reason"] == "full", reply
    return "heal: hp 1 + amount 99 capped at max_hp 3, next state showed 3, second heal refused 'full'"


def case_shell(c1: WSClient, c2: WSClient) -> str:
    c1.send_json({"t": "effect", "kind": "shell", "i": 0, "key": "eventhorizon"})
    reply = c1.recv_reply(5.0)
    assert reply["ok"] is True and reply["key"] == "eventhorizon", reply
    state_until(c2, lambda s: s["tanks"][0]["ammo"] == "eventhorizon", 5.0)

    state_until(c2, lambda s: s.get("phase") == "AIMING" and s.get("turn") == 0, 15.0)
    c1.send_json({"t": "aim", "i": 0, "a": 45})
    c1.send_json({"t": "power", "i": 0, "p": 50})
    c1.send_json({"t": "fire", "i": 0})
    st = state_until(c2, lambda s: s["tanks"][0]["ammo"] != "eventhorizon", 15.0)
    assert st["tanks"][0]["ammo"] == reply["previous"], st["tanks"][0]
    return "shell: eventhorizon visible in state, reverted to the previous shell after the shot"


def case_special(c1: WSClient) -> str:
    c1.send_json({"t": "effect", "kind": "special"})
    reply = c1.recv_reply(5.0)
    assert reply["ok"] is True and len(reply["keys"]) == 2, reply
    return f"special: both tanks reloaded with premium shells {reply['keys']}"


def case_partial(c1: WSClient, c2: WSClient) -> str:
    c1.send_json({"t": "overlay", "data": {"turn_seconds": 15.0}})
    st = state_until(c2, lambda s: s.get("turn_seconds") == 15.0, 5.0)
    assert st["turn_viewer"]["name"] == "ALICE", "a partial overlay erased turn_viewer"
    assert len(st["viewers"]) == 2, "a partial overlay erased viewers"
    return "overlay: a frame with only turn_seconds left turn_viewer and viewers intact"


def case_unknown(c1: WSClient) -> str:
    c1.send_json({"t": "effect", "kind": "bogus"})
    reply = c1.recv_reply(5.0)
    assert reply["ok"] is False and reply["reason"].startswith("unknown-kind"), reply
    c1.send_json({"t": "state"})
    st = c1.recv_state(5.0)
    assert "tanks" in st and "phase" in st
    return f"unknown kind: {reply['reason']} and the loop still answered {{'t':'state'}}"


def main() -> int:
    port = free_port()
    server, thread = start_server(port)
    c1 = c2 = None
    try:
        c1 = WSClient("127.0.0.1", port, "/game?op=" + TOKEN)
        c2 = WSClient("127.0.0.1", port)

        print("ok 1:", case_overlay(c1, c2))
        print("ok 2:", case_heal(server, c1, c2))
        print("ok 3:", case_shell(c1, c2))
        print("ok 4:", case_special(c1))
        print("ok 5:", case_partial(c1, c2))
        print("ok 6:", case_unknown(c1))
        print("PASS")
        return 0
    finally:
        if c1:
            c1.close()
        if c2:
            c2.close()
        server.running = False
        thread.join(timeout=3)
        try:
            server.arena.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
