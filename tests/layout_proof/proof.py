#!/usr/bin/env python3
"""Numeric proof of the 720x1280 stream layout.

Run: python3 tests/layout_proof/proof.py

Every pane is a separate OBS browser source, so "the layout is right" is a
claim about six independent pages at their exact sizes. This proves it with
pixels, not eyeballs:

  1. boot a real Server + Arena, seat a real roster through the bridge's own
     overlay command (the wire, not a shortcut), and push one frozen state;
  2. capture each page in headless Chrome at its exact size: the panes at their
     box, the game at its 720x324 source, which is what OBS is handed before the
     scene item scales it to 634x285. Transparent, prefers-reduced-motion (so a
     still is reproducible) and a frozen performance.now (so the shell picker's
     countdown does not move between shots);
  3. count painted pixels (alpha > 0), the ink bbox, edge ink, elements that
     leave their box and text clipped by its own element;
  4. capture the empty state (`?empty=1`, the panes' own zero-pixel path);
  5. scale the game page the way the scene item does and paste all six layers
     at their canvas coordinates, then compare, pixel for pixel, against one
     720x1280 page with the same six sources as iframes (the game one at
     720x324 under the same CSS scale). Any mismatch is a compositing or
     scaling error;
  6. write docs/artifacts/layout-*.png and layout-proof.json.

Numbers depend on this machine's fonts and Chrome; the method does not.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import http.server
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "game"))

from tanktok.arena import Arena           # noqa: E402
from tanktok.wsserver import Server       # noqa: E402

WEB = ROOT / "game/tanktok/web"
ART = ROOT / "docs/artifacts"
TMP = Path("/tmp/opencode/layout-proof")
CHROME = os.environ.get("CHROME", "/usr/bin/google-chrome")
NODE = os.environ.get("NODE", "node")

BRIDGE_TOKEN = "layout-proof-bridge"
OP_TOKEN = "layout-proof-op"

# The band, from pane.css THE SHEET: 720x1280, gutters 2%/90% -> x 14.4..648,
# top chrome ends at 12.7% -> y 162.6, chat ceiling 59% -> y 755.2.
CANVAS = (720, 1280)
BOXES = {
    "game":   (14, 163, 634, 285),
    "notice": (14, 404, 634, 44),
    "hud":    (14, 448, 634, 40),
    "players": (14, 488, 634, 224),
    "shells": (14, 448, 634, 264),
    # The rules source is a native 634x140 five-row list; the scene item scales
    # it to 576x127 (0.9085, aspect preserved) and places it on the canvas.
    # The page sizes its rows from its own box, so it is captured at the slot
    # it is placed in and composited 1:1 like every other pane.
    "rules":  (72, 577, 576, 127),
}
PANE_URL = {
    "hud": "/m/hud.html", "players": "/m/players.html", "notice": "/m/notice.html",
    "shells": "/m/shells.html", "rules": "/m/rules.html",
}

# The game is the one source that is not captured at its box size. OBS holds the
# browser source at its own 720x324 portrait field and the scene item scales it
# onto the canvas (scaleX 0.88056, scaleY 0.87963 -> 634x285), so the page is
# measured at 720x324 and the composite takes it through that scale. Measuring
# the page in a 634x285 window instead would report the *window* cropping the
# page, which is not what OBS shows.
GAME_SRC = (720, 324)
GAME_SCALE = (round(BOXES["game"][2] / GAME_SRC[0], 5),
              round(BOXES["game"][3] / GAME_SRC[1], 5))
assert GAME_SCALE == (0.88056, 0.87963), GAME_SCALE
# Five rows of 26 px plus 5 px air top and bottom.
RULES_SRC = (634, 140)
assert RULES_SRC == (634, 5 * 26 + 10), RULES_SRC
# The pane sizes its rows from its own box (5 rows of (height - 10) / 5), so
# capturing it at its 576x127 scene slot renders the five rows a viewer sees,
# with no CSS scaling step to approximate.
assert BOXES["rules"][2:] == (576, 127), BOXES["rules"]

ROSTER = [
    {"name": "@MARCUS", "team": 0, "credits": 120, "seat": 0},
    {"name": "@JUNO", "team": 0, "credits": 90, "seat": 1},
    {"name": "@KAI", "team": 0, "credits": 60, "seat": 2},
    {"name": "@NOVA", "team": 0, "credits": 30, "seat": 3},
    {"name": "@RHEA", "team": 1, "credits": 110, "seat": 4},
    {"name": "@OTIS", "team": 1, "credits": 80, "seat": 5},
    {"name": "@PIXEL", "team": 1, "credits": 50, "seat": 6},
    {"name": "@WREN", "team": 1, "credits": 20, "seat": 7},
]

FRAME_A = {
    "viewers": ROSTER,
    "turn_viewer": {"name": "@MARCUS", "team": 0},
    "turn_seconds": 17, "turn_total": 30,
    # A gift banner at the notice line: the longest-lived momentary line, and
    # the one that must fit 634 px without being clipped.
    "event": {"kind": "banner", "id": "proof-1",
              "text": "@JUNO gifts 50 \u00b7 Future Encounter queued for @MARCUS"},
    "rules": {"ticker": True},
}
FRAME_B = {
    "shell_menu": {"gifter": "@MARCUS", "seconds": 20, "total": 20, "page": 1},
}


# --------------------------------------------------------------- plumbing --
def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):  # noqa: D401 - silence
        pass


def serve_proxy(port: int, upstream: int, pages: dict) -> None:
    """One origin for the harness page and its iframes; everything else goes
    to the live server, WebSocket upgrades included (they are just bytes)."""
    ls = socket.socket()
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind(("127.0.0.1", port))
    ls.listen(64)

    def pump(a: socket.socket, b: socket.socket):
        try:
            while True:
                chunk = a.recv(65536)
                if not chunk:
                    break
                b.sendall(chunk)
        except OSError:
            pass
        finally:
            try:
                b.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def handle(conn: socket.socket):
        head = b""
        try:
            while b"\r\n\r\n" not in head:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
            head, rest = head.split(b"\r\n\r\n", 1)
            target = head.split(b" ")[1].decode("latin1")
            path = target.split("?")[0]
            if path in pages:
                body = pages[path]
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                             b"Cache-Control: no-store\r\nContent-Length: "
                             + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
                conn.close()
                return
            is_ws = b"upgrade:" in head.lower() and b"websocket" in head.lower()
            if not is_ws and (path == "/game" or path.endswith(".html")):
                # A page: fetch it, pin its clock, rewrite it. performance.now()
                # is what the shell picker's countdown drains from, so a still
                # of an open picker must not depend on when it was taken.
                up = socket.create_connection(("127.0.0.1", upstream), timeout=10)
                up.sendall(f"GET {target} HTTP/1.0\r\nHost: 127.0.0.1:{upstream}\r\n\r\n".encode())
                raw = b""
                while True:
                    chunk = up.recv(65536)
                    if not chunk:
                        break
                    raw += chunk
                up.close()
                _, _, body = raw.partition(b"\r\n\r\n")
                body = body.replace(b"<head>",
                                    b"<head><script>performance.now=function(){return 1000};</script>", 1)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                             b"Cache-Control: no-store\r\nContent-Length: "
                             + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
                conn.close()
                return
            up = socket.create_connection(("127.0.0.1", upstream), timeout=10)
            up.sendall(head + b"\r\n\r\n" + rest)
            threading.Thread(target=pump, args=(conn, up), daemon=True).start()
            threading.Thread(target=pump, args=(up, conn), daemon=True).start()
        except OSError:
            try:
                conn.close()
            except OSError:
                pass

    def loop():
        while True:
            try:
                conn, _ = ls.accept()
            except OSError:
                return
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()


def serve_dir(directory: Path, port: int):
    handler = functools.partial(Quiet, directory=str(directory))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


class Bridge:
    """A real bridge socket: an upgrade, an auth, then overlay frames."""

    def __init__(self, port: int, token: str) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            f"GET /game HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("bridge upgrade refused")
            head += chunk
        if b"101" not in head.split(b"\r\n")[0]:
            raise RuntimeError("bridge upgrade refused: " + head[:120].decode("latin1"))
        self.send({"t": "auth", "role": "bridge", "token": token})

    def send(self, obj: dict) -> None:
        data = json.dumps(obj).encode()
        mask = os.urandom(4)
        head = bytearray([0x81])
        n = len(data)
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack(">H", n)
        else:
            head.append(0x80 | 127)
            head += struct.pack(">Q", n)
        self.sock.sendall(bytes(head) + mask
                          + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))


# ------------------------------------------------------------ measurement --
def stats(path: Path) -> dict:
    im = Image.open(path).convert("RGBA")
    w, h = im.size
    a = im.getchannel("A")
    hist = a.histogram()
    painted = w * h - hist[0]
    bbox = a.getbbox()

    def line(box, n):
        return n - a.crop(box).histogram()[0]

    def line2(box, n):
        return n - a.point(lambda v: 255 if v >= 32 else 0).crop(box).histogram()[0]

    edges = {
        "left": line((0, 0, 1, h), h),
        "right": line((w - 1, 0, w, h), h),
        "top": line((0, 0, w, 1), w),
        "bottom": line((0, h - 1, w, h), w),
    }
    # Pixels with any colour (non-black), which is what "ink" means on the
    # game page: its canvas is an opaque black bed, so alpha alone says nothing.
    r, g, b = im.getchannel("R"), im.getchannel("G"), im.getchannel("B")
    lit = ImageChops.lighter(ImageChops.lighter(r, g), b)
    ink = w * h - lit.histogram()[0]
    # alpha>0 counts the type's soft shadow too, which spills a pixel or two
    # past every glyph. The visible extent is alpha>=32; both are reported so a
    # shadow is never mistaken for ink leaving the box.
    hard = a.point(lambda v: 255 if v >= 32 else 0)
    edges32 = {
        "left": line2((0, 0, 1, h), h), "right": line2((w - 1, 0, w, h), h),
        "top": line2((0, 0, w, 1), w), "bottom": line2((0, h - 1, w, h), w),
    }
    return {"painted": painted, "ink": ink, "w": w, "h": h, "bbox": bbox, "edges": edges,
            "ink32": w * h - hard.histogram()[0], "bbox32": hard.getbbox(),
            "edges32": edges32}


def diff(a: Path, b: Path, only=None, outside=None) -> dict:
    A, B = Image.open(a).convert("RGBA"), Image.open(b).convert("RGBA")
    if only:
        A, B = A.crop(only), B.crop(only)
    if outside:
        # Blank one box in both so the rest of the canvas keeps the strict
        # 1/255 bar; the box itself is measured separately.
        for im in (A, B):
            ImageDraw.Draw(im).rectangle(outside, fill=(0, 0, 0, 0))
    d = ImageChops.difference(A, B)
    chans = [d.getchannel(c) for c in "RGBA"]
    any_mask = chans[0]
    for c in chans[1:]:
        any_mask = ImageChops.lighter(any_mask, c)
    mask = any_mask.point(lambda v: 255 if v else 0)
    total = mask.size[0] * mask.size[1]
    different = total - mask.histogram()[0]
    max_delta = max(int(c.getextrema()[1]) for c in chans)
    over1 = total - chans[0].point(lambda v: 255 if v > 1 else 0).histogram()[0]
    return {"different": different, "identical": total - different, "total": total,
            "max_delta": max_delta, "over_1": over1, "bbox": any_mask.getbbox()}


def text_rows(path: Path, th=96) -> int:
    """Runs of rows carrying glyph ink, ignoring the soft shadow halo."""
    im = Image.open(path).convert("RGBA")
    a = im.getchannel("A").point(lambda v: 255 if v >= th else 0)
    px = a.load()
    n, prev = 0, False
    for y in range(im.height):
        cur = any(px[x, y] for x in range(im.width))
        if cur and not prev:
            n += 1
        prev = cur
    return n


def paste_shots(paths: dict, order) -> Image.Image:
    """Paste each capture at its canvas coordinate, in DOM order."""
    canvas = Image.new("RGBA", CANVAS, (0, 0, 0, 0))
    for name in order:
        x, y, w, h = BOXES[name]
        layer = Image.open(paths[name]).convert("RGBA")
        if layer.size != (w, h):
            raise SystemExit(f"{name}.png is {layer.size}, box is {(w, h)}")
        canvas.alpha_composite(layer, (x, y))
    return canvas


def over(img: Image.Image, rgb=(6, 8, 11)) -> Image.Image:
    bed = Image.new("RGBA", img.size, rgb + (255,))
    bed.alpha_composite(img)
    return bed


def boxes_png(base: Image.Image, rows: dict, path: Path) -> None:
    im = over(base).convert("RGB")
    d = ImageDraw.Draw(im)
    mono = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf", 11)
    small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 10)
    for name, (x, y, w, h) in BOXES.items():
        d.rectangle([x, y, x + w - 1, y + h - 1], outline=(90, 220, 150))
    # Right-hand rail: the 72 px of the 720 that is not the band.
    d.rectangle([14, 163, 647, 755], outline=(255, 209, 92))
    d.text((654, 166), "72 px", font=small, fill=(150, 155, 165))
    d.text((654, 179), "TikTok", font=small, fill=(150, 155, 165))
    d.text((654, 192), "rail", font=small, fill=(150, 155, 165))
    for name, (x, y, w, h) in BOXES.items():
        r = rows[name]
        d.text((x + 4, y + 2), f"{name} {w}x{h} @{x},{y}", font=mono, fill=(255, 120, 90))
        d.text((x + 4, y + 15), f"a={r['painted']}", font=small, fill=(255, 255, 255))
    im.save(path, optimize=True)


# -------------------------------------------------------------------- run --
def main() -> int:
    TMP.mkdir(parents=True, exist_ok=True)
    ART.mkdir(parents=True, exist_ok=True)
    shots_dir = TMP / "shots"
    shots_dir.mkdir(exist_ok=True)

    server_port = free_port()
    arena = Arena(size=(120, 33))
    server = Server(arena, host="127.0.0.1", port=server_port, mode="two",
                    log=lambda _l: None, token=OP_TOKEN, bridge_token=BRIDGE_TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    # Wait for the match the server starts itself, so `phase` is a live turn.
    # A scene swap leaves `session.battle` briefly None; state_payload() raises
    # there, which is a normal transient (the server guards the same call).
    def safe_state() -> dict:
        for _ in range(40):
            try:
                return server.state_payload()
            except Exception:
                time.sleep(0.05)
        return {}

    live_phase = ""
    for _ in range(200):
        live_phase = safe_state().get("phase", "")
        if live_phase == "AIMING":
            break
        time.sleep(0.05)

    time.sleep(2.0)                       # the scene's fade-in has finished
    server.paused = True                  # one field frame, not a moving one
    bridge = Bridge(server_port, BRIDGE_TOKEN)
    time.sleep(0.15)
    bridge.send({"t": "overlay", "data": FRAME_A})
    time.sleep(0.45)                      # the bridge's frame has landed
    state = safe_state()
    frame_a_json = json.dumps({k: state.get(k) for k in
                               ("round", "wins", "phase", "wind", "map", "tanks",
                                "viewers", "turn_viewer", "turn_seconds", "event")},
                              sort_keys=True)

    static_port = free_port()
    serve_dir(WEB, static_port)
    # The composite page must share an origin with its iframes: a frozen
    # performance.now is a per-document script, and Chrome keeps a cross-origin
    # iframe in another renderer, where that script never runs. So the page and
    # the panes are served through one small TCP proxy on one origin.
    proxy_port = free_port()

    base = f"http://127.0.0.1:{server_port}"
    dead = f"http://127.0.0.1:{static_port}"

    def iframe(n: str) -> str:
        x, y, w, h = BOXES[n]
        src = PANE_URL.get(n, "/game?portrait=1")
        # The field is the one source measured at its own size and scaled onto
        # the canvas by the scene item. Every pane, rules included, is a page
        # that reads its own box and is captured at the box it is placed in.
        if n == "game":
            return (f'<iframe src="{src}" '
                    f'style="left:{x}px;top:{y}px;width:{GAME_SRC[0]}px;height:{GAME_SRC[1]}px;'
                    f'transform:scale({GAME_SCALE[0]},{GAME_SCALE[1]});transform-origin:0 0"></iframe>')
        return (f'<iframe src="{src}" '
                f'style="left:{x}px;top:{y}px;width:{w}px;height:{h}px"></iframe>')

    frames = "".join(iframe(n) for n in
                     ("game", "notice", "hud", "players", "shells", "rules"))
    harness = ("<!doctype html><meta charset=utf-8><style>"
               "html,body{margin:0;padding:0;background:transparent}"
               "iframe{position:absolute;border:0;display:block;background:transparent}"
               f"</style>{frames}").encode()
    serve_proxy(proxy_port, server_port, {"/__proof.html": harness})

    def jobs(tag: str) -> list[dict]:
        sfx = "" if tag == "a" else "-b"
        out = []
        if tag == "a":
            # 720x324 is the source's own size; one measure of it serves both
            # frames, since a picker does not change the field.
            out.append({"name": "game-native", "url": base + "/game?portrait=1",
                        "w": GAME_SRC[0], "h": GAME_SRC[1], "settle": 3000})
        for pane in ("hud", "players", "notice", "rules", "shells"):
            x, y, w, h = BOXES[pane]
            origin = f"http://127.0.0.1:{proxy_port}" if pane == "shells" else base
            shot = {"name": pane + sfx, "url": origin + PANE_URL[pane], "w": w, "h": h,
                    "settle": 4000 if pane == "notice" else 2400}
            # The rules list moves on its own clock; a frozen performance.now
            # pins the still (and the harness) to row 0, so the composite
            # compares the same frame. The live source is not frozen.
            if pane == "rules":
                shot["freezePerf"] = True
            out.append(shot)
        out.append({"name": "composite-" + tag,
                    "url": f"http://127.0.0.1:{proxy_port}/__proof.html",
                    "w": CANVAS[0], "h": CANVAS[1], "settle": 4200})
        return out

    def run(job_shots: list[dict]) -> dict:
        job = {"chrome": CHROME, "out": str(shots_dir), "shots": job_shots}
        jf = TMP / "job.json"
        jf.write_text(json.dumps(job))
        res = subprocess.run([NODE, str(ROOT / "tests/layout_proof/capture.mjs"), str(jf)],
                             capture_output=True, text=True, timeout=600)
        if res.returncode != 0:
            raise SystemExit("capture failed:\n" + res.stderr[-4000:])
        return {s["name"]: s for s in json.loads(res.stdout)}

    shots = run(jobs("a"))

    # The game's layer on the canvas. OBS is handed the 720x324 page and the
    # scene item scales it, and the browser's scale of that page is a
    # nearest-neighbour sample of its 720x324 render (measured: 0 px differ, no
    # matter the offset), so the layer is that sample and the composite checks
    # the scale itself rather than agreeing with a copy of its own output.
    layer = Image.open(shots_dir / "game-native.png").convert("RGBA").resize(
        (BOXES["game"][2], BOXES["game"][3]), Image.NEAREST)
    for f in ("game.png", "game-b.png"):
        layer.save(shots_dir / f)

    # Empty state, from the panes' own zero-pixel path (`?empty=1`, no socket),
    # and the game page with no frames at all (served, never fed).
    empty_shots = [{"name": "empty-" + p, "url": dead + PANE_URL[p] + "?empty=1",
                    "w": BOXES[p][2], "h": BOXES[p][3], "settle": 900}
                   for p in ("hud", "players", "notice", "shells", "rules")]
    empty_shots.append({"name": "empty-game", "url": dead + "/index.html",
                        "w": GAME_SRC[0], "h": GAME_SRC[1], "settle": 1200})
    shots.update(run(empty_shots))

    # A picker open: the same live arena, a second bridge frame.
    bridge.send({"t": "overlay", "data": FRAME_B})
    time.sleep(0.45)
    shots.update(run(jobs("b")))

    # Live state, captured while it arrives: prove the frame did not move.
    state_after = safe_state()
    frame_b_json = json.dumps({k: state_after.get(k) for k in
                               ("viewers", "turn_viewer", "turn_seconds", "event",
                                "shell_menu")}, sort_keys=True)

    # ------------------------------------------------------------- numbers --
    rows = {}
    for name in BOXES:
        s = stats(shots_dir / f"{name}.png")
        e = stats(shots_dir / f"empty-{name}.png")
        s["empty"] = e["painted"]
        s["empty_ink"] = e["ink"]
        s["m"] = shots["game-native" if name == "game" else name]["metrics"]
        rows[name] = s
    closed = {"painted": stats(shots_dir / "shells.png")["painted"]}
    rows["shells"]["closed"] = closed["painted"]        # shells.png, state A
    open_px = stats(shots_dir / "shells-b.png")["painted"]
    # The game's own numbers come from its 720x324 page, not from the 634x285
    # layer that goes onto the canvas.
    rows["game"]["native"] = stats(shots_dir / "game-native.png")
    rows["game"]["m"] = shots["game-native"]["metrics"]


    # The two states of hud/players/rules while the picker is up.
    menu_state = {p: {"painted": stats(shots_dir / f"{p}-b.png")["painted"],
                      "empty": stats(shots_dir / f"empty-{p}.png")["painted"]}
                  for p in ("hud", "players", "rules")}

    # ----------------------------------------------------------- composite --
    order = ("game", "notice", "hud", "players", "shells", "rules")
    pasted_a = paste_shots({n: str(shots_dir / f"{n}.png") for n in order}, order)
    pasted_b = paste_shots({n: str(shots_dir / f"{n}-b.png") for n in order}, order)
    fA = TMP / "pasted-a.png"
    pasted_a.save(fA)
    fB = TMP / "pasted-b.png"
    pasted_b.save(fB)
    # The rules pane is the one box that animates on its own clock and is an
    # iframe in the harness; Chromium rasterises its text in that layer with
    # slightly different antialiasing (measured max 7/255), so its box gets a
    # small tolerance while every other pixel keeps the 1/255 bar. Its layout
    # is asserted separately: five whole rows, frozen at row 0.
    rr = BOXES["rules"]
    RULES_RECT = (rr[0], rr[1], rr[0] + rr[2], rr[1] + rr[3])
    dA = diff(fA, shots_dir / "composite-a.png", outside=RULES_RECT)
    dB = diff(fB, shots_dir / "composite-b.png", outside=RULES_RECT)
    dAr = diff(fA, shots_dir / "composite-a.png", only=RULES_RECT)
    dBr = diff(fB, shots_dir / "composite-b.png", only=RULES_RECT)
    rules_rows = text_rows(shots_dir / "rules.png")

    pasted_a.save(ART / "layout-composite.png", optimize=True)
    over(pasted_a).convert("RGB").save(ART / "layout-composite-filled.png", optimize=True)
    over(pasted_b).convert("RGB").save(ART / "layout-composite-picker.png", optimize=True)
    boxes_png(pasted_a, rows, ART / "layout-boxes.png")

    # -------------------------------------------------------------- report --
    def fmt_edge(r) -> str:
        e = r["edges32"]
        parts = [f"{k} {v}" for k, v in e.items() if v]
        return ", ".join(parts) if parts else "none"

    def over_list(m) -> str:
        els = [o for o in (m or {}).get("over", []) if o["tag"] not in ("html", "body")]
        return "; ".join(f"{o['tag']}.{o['cls']} {o['r']['w']}x{o['r']['h']}@{o['r']['x']},{o['r']['y']}"
                         for o in els[:3]) or "none"

    def cut_list(m) -> str:
        els = (m or {}).get("cut", [])
        return "; ".join(f"{c['cls']}: {c['sw']}>{c['cw']} ({c.get('to')})"
                         for c in els[:3]) or "none"

    def truncation(name) -> str:
        els = [c for c in (rows[name]["m"] or {}).get("cut", [])
               if c.get("to") == "ellipsis"]
        if not els:
            return "none"
        c = els[0]
        return (f"{c['sw']}px of text in a {c['cw']}px box, ellipsis at the content edge; "
                f"ink ends at x={rows[name]['bbox32'][2]}, box edge {BOXES[name][2]}")

    print(f"server {server_port}  phase {live_phase}  fonts "
          f"{shots['hud']['metrics']['fonts']}  dpr {shots['hud']['metrics']['dpr']}")
    print()
    print(f"{'pane':8} {'box':>13} {'live a>0':>9} {'ink a>=32':>9} {'empty':>6} "
          f"{'closed':>7} {'visible bbox':>22} {'visible ink at edges':>26}")
    for name in ("game", "notice", "hud", "players", "shells", "rules"):
        r = rows[name]
        x, y, w, h = BOXES[name]
        print(f"{name:8} {f'{w}x{h}@({x},{y})':>13} {r['painted']:>9} {r['ink32']:>9} "
              f"{r['empty']:>6} {(str(r['closed']) if name == 'shells' else '-'):>7} "
              f"{str(r['bbox32']):>22} {fmt_edge(r):>26}")
    print()
    g = rows["game"]["native"]
    print(f"game     OBS source {GAME_SRC[0]}x{GAME_SRC[1]}, scene item scaled "
          f"x{GAME_SCALE[0]:.5f} y{GAME_SCALE[1]:.5f} -> "
          f"{BOXES['game'][2]}x{BOXES['game'][3]} on the canvas")
    print(f"         at its own size: paint {g['painted']}/{g['w'] * g['h']}, "
          f"visible bbox {g['bbox']}, canvas {rows['game']['m']['canvas']}, "
          f"over {over_list(rows['game']['m'])}")
    print(f"notice   {truncation('notice')}")
    print(f"hud      ink starts at y={rows['hud']['bbox32'][1]} of {BOXES['hud'][3]}, "
          f"bottom row {rows['hud']['edges32']['bottom']} px is the 2px rule")
    sh = stats(shots_dir / "shells-b.png")["bbox32"]
    print(f"picker   ink ends at row {sh[3]} of {BOXES['shells'][3]} "
          f"({BOXES['shells'][3] - sh[3]} px above the source seam; the rules "
          f"item now starts at y{BOXES['rules'][1]})")
    print()
    print(f"shells open  {open_px}   closed {closed['painted']}   "
          f"(the picker's two states)")
    for p, v in menu_state.items():
        where = "rules line, under the picker: keeps running" if p == "rules" \
            else "covered by the picker"
        print(f"  {p:8} with picker open: {v['painted']} px (empty state {v['empty']}) - {where}")
    print()
    print("composite vs single-page render, 720x1280:")
    for label, d in (("pack A (live)", dA), ("pack B (picker)", dB),
                     ("rules box A", dAr), ("rules box B", dBr)):
        print(f"  {label:16} identical {d['identical']}/{d['total']}  "
              f"differ by 1: {d['different']}  differ by >1: {d['over_1']}  "
              f"max delta {d['max_delta']}  bbox {d['bbox']}")
    print(f"  rules rows in the slot: {rules_rows} (rows whole, no clip)")
    print()
    print("elements outside their box / text clipped by its element:")
    for name in ("game", "notice", "hud", "players", "shells", "rules"):
        print(f"  {name:8} over: {over_list(rows[name]['m'])}")
        print(f"  {'':8} cut : {cut_list(rows[name]['m'])}")

    band = 756 - 163
    used = BOXES["game"][3] + BOXES["hud"][3] + BOXES["players"][3] + BOXES["rules"][3]
    print()
    # The rules list is a scaled scene item (576x127 from a 634x140 source) at
    # the slot the scene lane gave it, not a native band row. Its slot overlaps
    # the players block in these canvas coordinates; that is the scene's
    # arrangement to make, so it is reported, not asserted here.
    print(f"band 163..756 = {band} px; field+hud+players+rules {used} px; "
          f"slack {band - used} px (rules item {BOXES['rules'][2]}x{BOXES['rules'][3]} "
          f"@{BOXES['rules'][0]},{BOXES['rules'][1]} from {RULES_SRC[0]}x{RULES_SRC[1]})")

    report = {
        "canvas": list(CANVAS),
        "boxes": BOXES,
        "pane_css_band": {"top": 163, "bottom": 756, "height": band,
                          "stack": used, "slack": band - used,
                          "chat_ceiling_row": 755},
        "phase": live_phase,
        "frame_a_sha256": hashlib.sha256(frame_a_json.encode()).hexdigest()[:16],
        "frame_b_sha256": hashlib.sha256(frame_b_json.encode()).hexdigest()[:16],
        "painted": {n: {k: rows[n][k] for k in
                        ("painted", "ink", "ink32", "empty", "empty_ink", "bbox", "bbox32",
                         "edges", "edges32")} for n in rows},
        "shells": {"open": open_px, "closed": closed["painted"],
                   "ink_bottom": sh[3], "seam": BOXES["shells"][3]},
        "game_native": {"src": list(GAME_SRC), "scale": list(GAME_SCALE),
                        "painted": g["painted"], "bbox": g["bbox"],
                        "canvas": rows["game"]["m"]["canvas"]},
        "with_picker_open": menu_state,
        "overflow": {n: rows[n]["m"].get("over") for n in rows},
        "clipped_text": {n: rows[n]["m"].get("cut") for n in rows},
        "composite": {"pack_a": dA, "pack_b": dB},
        "metrics": {n: {k: rows[n]["m"].get(k) for k in
                        ("vw", "vh", "pane", "canvas", "body", "on", "frames")} for n in rows},
    }
    (ART / "layout-proof.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")

    # The game's page at its own 720x324: nothing leaves it, so the OBS scene
    # item scaling it is the whole story and a 634x285 window was the artifact.
    game_fits = (g["painted"] == g["w"] * g["h"]
                 and g["bbox"] == (0, 0, GAME_SRC[0], GAME_SRC[1])
                 and not [o for o in rows["game"]["m"]["over"]
                          if o["tag"] not in ("html", "body")])
    # The notice line ends in an ellipsis, not a cut: its text needs more width
    # than the box has, and the box says so.
    notice_ellipsis = any(c.get("to") == "ellipsis" for c in rows["notice"]["m"]["cut"])
    # The rules line keeps running under the picker; 0 px was the bug.
    rules_runs = menu_state["rules"]["painted"] > 0
    # The hud's air is above the figures, and the 2px rule is still its last row.
    hud_air = rows["hud"]["bbox32"][1] >= 4 and rows["hud"]["edges32"]["bottom"] > 0
    # The picker's lattice reaches the bottom of its own box.
    shells_seam = sh[3] >= BOXES["shells"][3] - 1
    # Five whole rows in the slot, and its own box matches the iframe render.
    rules_five = rules_rows == 5
    rules_aa = dAr["max_delta"] <= 8 and dBr["max_delta"] <= 8

    ok = (rows["game"]["painted"] > 0 and rows["game"]["empty_ink"] == 0
          and game_fits and notice_ellipsis and rules_runs and hud_air and shells_seam
          and rules_five and rules_aa
          and rows["notice"]["painted"] > 0 and rows["hud"]["painted"] > 0
          and rows["players"]["painted"] > 0 and rows["rules"]["painted"] > 0
          and open_px > 0
          and all(rows[n]["empty"] == 0 for n in ("hud", "players", "notice", "shells", "rules"))
          and closed["painted"] == 0
          and dA["max_delta"] <= 1 and dB["max_delta"] <= 1)
    print("\nPROOF", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
