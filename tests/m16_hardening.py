#!/usr/bin/env python3
"""M16: the security-review fixes, pinned.

Run: python3 tests/m16_hardening.py

  1. With **no** tokens configured at all, a roleless socket cannot aim, power,
     fire or unseat. Before the fix `_may_control` returned True whenever the
     bridge token was unset, so every viewer was a controller.
  2. A 200 KB frame drops only the client that sent it; another client keeps its
     socket and still gets state.
  3. The console page never puts its token in the WebSocket URL; the first-frame
     auth is what promotes the socket, and the token never reaches the server log.
  4. The upgrade refuses a cross-origin Origin and accepts the page's own.
  5. The deployed nginx vhost logs `$uri`, not `$request`, and caps per-IP
     sockets; the app caps the total.

No third-party packages. Exit 0 on success.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))
sys.path.insert(0, str(ROOT / "tests"))

from m2_panel import GUID, WSClient
from m9_operator import Harness, recv_json, recv_state

TOKEN = "m16-operator-token-9f2c"
CHECKS: list[str] = []


def check(name: str, condition, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed{(': ' + detail) if detail else ''}")
    CHECKS.append(name)
    print(f"  PASS  {name}")


def raw_handshake(port: int, origin: str | None, host: str = "127.0.0.1") -> str:
    """Open a socket and return the HTTP status line of the upgrade."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    lines = [
        "GET /game HTTP/1.1",
        f"Host: {host}:{port}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {key}",
        "Sec-WebSocket-Version: 13",
    ]
    if origin is not None:
        lines.append(f"Origin: {origin}")
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
    head = b""
    while b"\r\n" not in head:
        chunk = sock.recv(4096)
        if not chunk:
            break
        head += chunk
    sock.close()
    return head.split(b"\r\n", 1)[0].decode("latin-1")


def send_raw_text(client: WSClient, payload: bytes) -> None:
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
    client.sock.sendall(bytes(head) + mask
                        + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def expect_closed(client: WSClient, timeout: float = 5.0) -> bool:
    """Drain until EOF or timeout; True when the server dropped the socket."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        client.sock.settimeout(max(0.05, deadline - time.monotonic()))
        try:
            if not client.sock.recv(65536):
                return True
        except socket.timeout:
            return False
        except OSError:
            return True
    return False


def find_reply(client: WSClient, kind: str, timeout: float = 6.0) -> dict:
    """Read JSON text replies until one names ``kind``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        obj = recv_json(client, timeout=max(0.1, deadline - time.monotonic()))
        if isinstance(obj, dict) and obj.get("cmd") == kind:
            return obj
    raise AssertionError(f"no reply for {kind!r}")


# -- 1. no role, no control, even with no tokens configured -----------------
def test_roleless_without_tokens() -> None:
    h = Harness(token="", bridge_token="")
    try:
        c = h.client()
        try:
            c.send_json({"t": "aim", "i": 0, "a": 90})
            aim = find_reply(c, "aim")
            c.send_json({"t": "power", "i": 0, "p": 75})
            power = find_reply(c, "power")
            c.send_json({"t": "fire", "i": 0})
            fire = find_reply(c, "fire")
            c.send_json({"t": "unseat", "i": 0})
            unseat = find_reply(c, "unseat")
        finally:
            c.close()
        for name, reply in (("aim", aim), ("power", power),
                            ("fire", fire), ("unseat", unseat)):
            check(f"no-token viewer {name} refused",
                  reply.get("ok") is False and reply.get("reason") == "refused-role",
                  repr(reply))
    finally:
        h.stop()


# -- 2. one oversized frame drops one client, not the server ----------------
def test_oversized_frame_isolated() -> None:
    h = Harness(token=TOKEN)
    try:
        bad = h.client()
        send_raw_text(bad, b"[" * 200000)
        check("200 KB frame drops only its sender", expect_closed(bad), "socket stayed open")
        bad.close()

        good = h.client()
        try:
            good.send_json({"t": "state"})
            state = recv_state(good, timeout=6.0)
        finally:
            good.close()
        check("server still serves other clients",
              isinstance(state, dict) and "phase" in state and "tanks" in state,
              repr(state)[:200])
    finally:
        h.stop()


# -- 3. console auth without a token in the URL ----------------------------
def test_console_auth_without_url_token() -> None:
    page = (ROOT / "game" / "tanktok" / "web" / "control.html").read_text()
    ws_urls = re.findall(r'new WebSocket\(([^)]*)\)', page)
    check("console never builds a ?op= websocket URL",
          ws_urls and all("op=" not in u for u in ws_urls), repr(ws_urls))
    # Two first-frame auth paths: the legacy token and the single-use ticket
    # the session picker claims. Both must exist; neither may travel by URL.
    check("console sends first-frame auth with token",
          re.search(r't:\s*"auth"\s*,\s*token:\s*cred\.token', page) is not None,
          "no { t: 'auth', token: cred.token } frame")
    check("console sends first-frame auth with session+ticket",
          re.search(r't:\s*"auth"\s*,\s*session:\s*cred\.session\s*,\s*'
                    r'ticket:\s*cred\.ticket', page) is not None,
          "no { t: 'auth', session, ticket } frame")
    # The token must never travel in a query string, where it would reach the
    # server, the access log and any Referer. A fragment is allowed: it is not
    # sent anywhere, and the page it opens (/play) wipes it on load with
    # history.replaceState. So the guard forbids query/href navigation carrying
    # the token, not every navigation.
    check("no credential assigned into location.search",
          re.search(r'location\.search\s*=', page) is None,
          "page assigns location.search")
    href_nav = re.findall(r'location\.href\s*=\s*([^;\n]+)', page)
    check("no credential in a location.href query string",
          all('?' not in h for h in href_nav),
          f"location.href query assignment: {href_nav}")
    check("no credential written to web storage",
          re.search(r'(?:local|session)Storage\.setItem', page) is None,
          "page calls localStorage/sessionStorage.setItem")

    h = Harness(token=TOKEN)
    try:
        c = h.client()  # no query string at all
        try:
            c.send_json({"t": "auth", "token": TOKEN})
            reply = recv_json(c, timeout=6.0)
        finally:
            c.close()
        check("first-frame auth promotes the console",
              reply.get("ok") is True and reply.get("operator") is True, repr(reply))
        logs = "\n".join(h.logs)
        check("server log carries no token",
              TOKEN not in logs and 'op=' not in logs, logs[:300])
    finally:
        h.stop()


# -- 4. cross-origin upgrade refused ---------------------------------------
def test_origin_check() -> None:
    h = Harness(token=TOKEN)
    try:
        evil = raw_handshake(h.port, "https://evil.example")
        check("cross-origin upgrade refused", " 403 " in evil, evil)
        own = raw_handshake(h.port, f"http://127.0.0.1:{h.port}")
        check("same-origin upgrade accepted", " 101 " in own, own)
        none = raw_handshake(h.port, None)
        check("origin-less upgrade (bridge/native) accepted", " 101 " in none, none)
    finally:
        h.stop()


# -- 5. nginx vhost mirrors the fixes --------------------------------------
def test_nginx_conf() -> None:
    conf = (ROOT / "deploy" / "nginx-tanktok.conf").read_text()
    check("vhost defines a log_format without $request",
          "log_format tanktok" in conf and "$request_method $uri" in conf
          and '"$request"' not in conf)
    check("vhost uses that format",
          re.search(r"access_log\s+\S*tanktok\.access\.log\s+tanktok;", conf) is not None)
    check("per-IP socket cap in all three socket locations",
          conf.count("limit_conn tanktok_ws 32;") == 3
          and "limit_conn_zone $binary_remote_addr" in conf)
    installer_path = ROOT / "deploy" / "install.sh"
    if installer_path.exists():
        installer = installer_path.read_text()
        check("installer provisions the operator token into game.env",
              "TANKTOK_OPERATOR_TOKEN" in installer and "game.env" in installer)
        check("installer generates secrets with openssl-grade randomness",
              "head -c 32 /dev/urandom" in installer)
    else:
        print("  SKIP  installer checks (not copied into /opt/tanktok/deploy)")


def main() -> int:
    started = time.monotonic()
    for fn in (test_roleless_without_tokens,
               test_oversized_frame_isolated,
               test_console_auth_without_url_token,
               test_origin_check,
               test_nginx_conf):
        print(f"{fn.__name__}:")
        fn()
    print(f"\nOK: {len(CHECKS)} checks in {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
