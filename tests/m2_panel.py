#!/usr/bin/env python3
"""M2 acceptance test: the panel's wire stream, with a stdlib-only WS client.

Run: python3 tests/m2_panel.py

Starts ``python3 -m tanktok --mode two`` on a free port in a subprocess, then:

  1. connects and asserts the first message is a 0x01 full frame 120x33;
  2. counts at least 30 messages in 3 seconds and that deltas carry whole
     14-byte cell records (and are never empty);
  3. sends {"t":"state"} and asserts the reply has PLAN 5.10's exact keys;
  4. connects a second client mid-match and asserts it also gets 0x01 first;
  5. verifies every delta payload length seen is a multiple of 14.

No third-party packages. Exit 0 on success.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import select
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GAME = ROOT / "game"

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CELL_SIZE = 14
COLS, ROWS = 120, 33

PLAN_STATE_KEYS = {
    "mode", "phase", "turn", "round", "wins", "wind",
    "finished", "likesToNextSpecial", "tanks",
    # Added by the pre-air review: the bridge clock must see the pause (B5) and the
    # overlay must see which seats a bot holds (B2).
    "paused", "bots",
    # Added with the simulator: arming state the console reads off the frame it
    # already parses, {enabled, fake_viewers}, unconditional in wsserver.py
    # (state["sim"], the two-field block before the server-owned pause flag).
    "sim",
    # Added by the portrait overlay set: the pane toggles travel on the frame the
    # panes already parse, so the key is always present, never optional.
    "layout",
    # Portrait panes: the map in play and the active turn's loaded shell. Both
    # come from the live battle, never from a banner string.
    "map", "selected_shell",
    # Added with the control page: the live aim/power of the tank whose turn it is
    # (omitted between rounds, like wind) and the three server-owned operator
    # settings the frame documents in protocol.py.
    "aim", "power", "bots_on", "bot_cfg", "match_cfg",
    # Added with the rules feature: the operator-owned rules ticker in display
    # order, server truth so every pane reads the same list (never a banner).
    "rules",
    # Added with the test-economy switch: the live pricing mode as {mode}
    # (normal|flat1), reported to every client so a flat1 charge can never look
    # like a real one. Documented in docs/CONTROL-API.md and protocol.py.
    "pricing",
}
PLAN_TANK_KEYS = {"index", "team", "hp", "max_hp", "alive", "ammo", "charge"}


NGINX_CONF = ROOT / "deploy" / "nginx-tanktok.conf"
# Pages the panel actually serves; every src=/href= in them must resolve.
PAGES = ("/", "/game", "/turn", "/roster", "/shells", "/rules", "/control")


def http_get(port: int, path: str) -> tuple[int, dict, bytes]:
    """Plain HTTP/1.1 GET; the server answers and closes, so read to EOF."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode())
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        sock.close()
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return status, headers, body


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class WSClient:
    """Minimal RFC6455 client: handshake, masked text send, unmasked read."""

    def __init__(self, host: str, port: int, path: str = "/game") -> None:
        self.sock = socket.create_connection((host, port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode("ascii"))
        self.buf = bytearray()
        head = self._read_until(b"\r\n\r\n").decode("latin-1")
        status = head.split("\r\n", 1)[0]
        if "101" not in status:
            raise AssertionError(f"websocket handshake failed: {status!r}\n{head}")
        expected = base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode()
        if f"sec-websocket-accept: {expected}".lower() not in head.lower():
            raise AssertionError("websocket handshake returned a wrong accept key")

    # -- raw reads
    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError("connection closed during handshake")
            self.buf += chunk
        end = self.buf.index(marker) + len(marker)
        out = bytes(self.buf[:end])
        del self.buf[:end]
        return out

    def _read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("connection closed")
            self.buf += chunk
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    # -- frames
    def send_json(self, obj: dict) -> None:
        payload = json.dumps(obj).encode("utf-8")
        mask = os.urandom(4)
        head = bytearray([0x81])
        n = len(payload)
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack(">H", n)
        else:
            head.append(0x80 | 127)
            head += struct.pack(">Q", n)
        head += mask
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(head) + masked)

    def recv_message(self, timeout: float):
        """Return (opcode, payload), or None when the timeout expires cleanly."""
        if not self.buf:
            ready, _, _ = select.select([self.sock], [], [], timeout)
            if not ready:
                return None
        self.sock.settimeout(5)
        b1, b2 = self._read_exact(2)
        opcode = b1 & 0x0F
        fin = b1 & 0x80
        length = b2 & 0x7F
        masked = b2 & 0x80
        if length == 126:
            length = struct.unpack(">H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._read_exact(8))[0]
        mask = self._read_exact(4) if masked else None
        payload = self._read_exact(length)
        if mask:
            payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        if not fin:
            raise AssertionError("server sent a fragmented frame")
        if opcode == 0x8:
            raise EOFError("server closed the websocket")
        return opcode, payload

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def wait_ready(proc: subprocess.Popen) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("server exited early:\n" + (proc.stdout.read() or ""))
        ready, _, _ = select.select([proc.stdout], [], [], 0.2)
        if not ready:
            continue
        line = proc.stdout.readline()
        if not line:
            continue
        print("[server]", line.rstrip())
        if "http://" in line:
            return
    raise RuntimeError("server did not print its URL")


def binary_message(client: WSClient, timeout: float = 5.0) -> bytes:
    """Read messages until a binary one arrives; return it."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError("no binary message arrived in time")
        msg = client.recv_message(remaining)
        if msg is None:
            raise AssertionError("no binary message arrived in time")
        opcode, payload = msg
        if opcode == 0x2:
            return payload


def main() -> int:
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "tanktok",
         "--host", "127.0.0.1", "--port", str(port), "--mode", "two"],
        cwd=str(GAME),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    first = second = None
    try:
        wait_ready(proc)
        first = WSClient("127.0.0.1", port)

        # 1. first message is a full frame 120x33
        payload = binary_message(first)
        assert payload[0] == 0x01, f"first message type is 0x{payload[0]:02x}, not 0x01"
        cols, rows = payload[1], payload[2]
        assert (cols, rows) == (COLS, ROWS), f"full frame is {cols}x{rows}, expected {COLS}x{ROWS}"
        records = payload[3:]
        assert len(records) % CELL_SIZE == 0, "full-frame payload is not 14-byte records"
        assert len(records) == COLS * ROWS * CELL_SIZE, (
            f"full frame has {len(records) // CELL_SIZE} cells, expected {COLS * ROWS}")
        print(f"ok 1: first message 0x01 full frame {cols}x{rows}, {len(records) // CELL_SIZE} cells")

        # 2. >= 30 messages in 3s; deltas are whole, non-empty records
        deadline = time.monotonic() + 3.0
        frames = deltas = 0
        delta_lengths = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            msg = first.recv_message(remaining)
            if msg is None:
                break
            opcode, data = msg
            frames += 1
            if opcode == 0x2 and data and data[0] == 0x02:
                deltas += 1
                body = data[1:]
                assert len(body) >= CELL_SIZE, "a delta carried no cell record"
                assert len(body) % CELL_SIZE == 0, "a delta was not 14-byte records"
                delta_lengths.append(len(body))
        assert frames >= 30, f"only {frames} messages in 3s, expected at least 30"
        assert deltas >= 2, f"only {deltas} deltas in 3s, expected at least 2"
        print(f"ok 2: {frames} messages in 3s ({deltas} deltas, every one a whole "
              f"multiple of {CELL_SIZE})")

        # 3. state request answers PLAN 5.10's dict
        first.send_json({"t": "state"})
        deadline = time.monotonic() + 5.0
        state = None
        while time.monotonic() < deadline:
            msg = first.recv_message(deadline - time.monotonic())
            if msg is None:
                break
            opcode, data = msg
            if opcode == 0x2 and data and data[0] == 0x03:
                state = json.loads(data[1:].decode("utf-8"))
                break
        assert state is not None, "no 0x03 state reply"
        assert set(state) == PLAN_STATE_KEYS, (
            f"state keys {sorted(state)} != PLAN 5.10 {sorted(PLAN_STATE_KEYS)}")
        assert isinstance(state["wind"], int), state["wind"]
        assert state["sim"]["enabled"] is True, state["sim"]
        assert isinstance(state["sim"]["fake_viewers"], int), state["sim"]
        assert isinstance(state["map"], str) and state["map"], state["map"]
        assert set(state["selected_shell"]) == {"n", "name"}, state["selected_shell"]
        assert state["selected_shell"]["n"] >= 1, state["selected_shell"]
        tanks = state["tanks"]
        assert isinstance(tanks, list) and tanks, "state has no tanks"
        for tank in tanks:
            assert set(tank) == PLAN_TANK_KEYS, (
                f"tank keys {sorted(tank)} != {sorted(PLAN_TANK_KEYS)}")
        print(f"ok 3: state keys match PLAN 5.10, phase={state['phase']!r}, "
              f"{len(tanks)} tanks")

        # 4. a second client mid-match also gets a full frame first
        second = WSClient("127.0.0.1", port)
        payload2 = binary_message(second)
        assert payload2[0] == 0x01, f"second client's first message is 0x{payload2[0]:02x}"
        assert (payload2[1], payload2[2]) == (COLS, ROWS), (
            f"second client got {payload2[1]}x{payload2[2]}")
        print(f"ok 4: second client's first message 0x01 full frame "
              f"{payload2[1]}x{payload2[2]}")

        # 5. every delta seen is 14-byte aligned
        for length in delta_lengths:
            assert length % CELL_SIZE == 0, f"delta length {length} is not a multiple of 14"
        print(f"ok 5: {len(delta_lengths)} deltas checked, every payload a multiple of 14")

        # 6. every asset the served pages reference resolves 200, and every one
        # of them is proxied by the deployed nginx vhost. The vhost used to list
        # static assets by hand and /renderer.js was left out, so the browser got
        # nginx's blanket 404 while the game server was serving the file fine.
        nginx = NGINX_CONF.read_text()
        # An nginx location matches the URI path, never its query string, and a
        # reference may carry one (the /m/shells.html?demo=1 preview). A bare
        # path is routed by an exact ``location =`` or by a prefix ``location /x/``.
        proxied = set(re.findall(r"location\s*=\s*(/\S+)\s*\{", nginx))
        proxied_prefix = set(re.findall(r"location\s+(/\S+/)\s*\{", nginx))
        assets: dict[str, set[str]] = {}
        for page in PAGES:
            status, _headers, body = http_get(port, page)
            assert status == 200, f"page {page} returned {status}, expected 200"
            for ref in re.findall(r'(?:src|href)="(/[^"]*)"', body.decode()):
                assets.setdefault(ref, set()).add(page)
        assert "/renderer.js" in assets, "no page references /renderer.js; parse broke"
        for asset, pages in sorted(assets.items()):
            status, headers, body = http_get(port, asset)
            assert status == 200, f"{asset} (used by {sorted(pages)}) returned {status}"
            assert body, f"{asset} returned an empty body"
            if asset.endswith(".js"):
                assert "javascript" in headers.get("content-type", ""), (
                    f"{asset} served as {headers.get('content-type')!r}, not JavaScript")
            path = asset.split("?", 1)[0]
            routed = path in proxied or any(path.startswith(p) for p in proxied_prefix)
            assert routed, (
                f"{asset} is served by the game but missing from {NGINX_CONF.name}; "
                f"nginx would 404 it on the live site")
        print(f"ok 6: {len(assets)} assets referenced by {len(PAGES)} pages all 200 "
              f"and all proxied in nginx")

        print("PASS")
        return 0
    finally:
        for client in (first, second):
            if client is not None:
                client.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


if __name__ == "__main__":
    sys.exit(main())
