# tanktok

A GamePigeon-Tank-style artillery game played by TikTok LIVE viewers. The
vendored TerminalTanks battle is stepped headless in Python, streamed as a
16:9 field (`120x33` cells, `720x396` at 6x12 px) that sits inside a 9:16
`720x1280` stream layout. Viewers are seated on two teams by the bridge, buy
turns with gifts or likes, then aim, set power and fire through chat. The
operator can switch the canvas to a portrait render mode that sends only the
battlefield (`120x27`, `720x324`) with no text, for panes drawn around it.

Everything is named **tanktok**: the domain `tanktok.vaninollc.com` (with
`tanktok.therealalexv.com` kept as a public alias), the CT, the systemd units
and the repo.

## Upstream and the vendored patch

The base game is [TerminalTanks](https://github.com/) (MIT), vendored as a
snapshot under `vendor/terminaltanks/` and never regenerated at build time.
`game/tanktok/__init__.py:23-27` puts `vendor/terminaltanks` on `sys.path`, so
importing `tanktok` makes `tanks` importable.

Three vendored files are patched for the portrait render mode; every other
vendored file is upstream:

| File | Patch |
|---|---|
| `vendor/terminaltanks/tanks/scenes/battle.py` | reads `session.portrait`; drops in-canvas chrome and text, keeps the field band and exposes its `fy`/`frows` (`battle.py:41-42,109-113`) |
| `vendor/terminaltanks/tanks/battle/shots.py` | blessing FX keeps its art and loses its numerals/title in portrait (`shots.py:306-322`) |
| `vendor/terminaltanks/tanks/app.py` | gates the now-playing card on the scene's `show_now_playing` (`app.py:310-313`) |

The one-tank state additions (`wind`, `map`, `selected_shell`, viewer `coins`,
`event`) are applied in the vendored battle scene too, but the frame contract
is owned by `game/tanktok/protocol.py`.

## Architecture

```
vendor/terminaltanks (tanks.*)         upstream game core, MIT
        │  Application.step(dt), no I/O
        ▼
game/tanktok/arena.py                  headless stepper; ControlIO frames,
        │  Arena.state()               Net inbox/outbox, temp save file
        ▼
game/tanktok/wsserver.py               one selectors loop, 30 Hz
        │  HTTP static + WS /game      binary cell frames + JSON state
        ├──────────────► browser renderer (web/index.html, renderer.js)
        │                portrait panes (web/m/*.html)
        ├──────────────► operator console (web/control.html)
        └──────────────► Node bridge (bridge/index.mjs)
                              │  WS client, same protocol
                              ▼
                         TikBox ingest (wss://tikbox.therealalexv.com/ws)
```

The game server is the only inbound surface: it serves the pages and the
`/game` WebSocket on one port (`wsserver.py:8-15`). The bridge dials out to
TikBox and to the game; it listens on nothing. HTTP static routes are listed at
`wsserver.py:83-96`; the control surface is specified in
[`docs/CONTROL-API.md`](docs/CONTROL-API.md). Running the stream is covered by
the [`docs/OPERATOR.md`](docs/OPERATOR.md) operator manual. Manual test plans:
[`docs/TESTPLAN-SIMULATOR.md`](docs/TESTPLAN-SIMULATOR.md) for the no-TikTok
pass, [`docs/TESTPLAN-LIVE.md`](docs/TESTPLAN-LIVE.md) for the TikTok run, and
the automated gates are under [Tests](#tests).

## Run it locally

Python 3 and Node `>=22` (the bridge has zero npm dependencies).

1. Start the game server (from `game/`, so `tanktok` is importable):

   ```sh
   cd game
   python3 -m tanktok --port 8090 --mode two --operator-token dev
   ```

   The CLI default bind is `127.0.0.1` (`__main__.py:18`); deployment passes
   `--host 0.0.0.0`.

2. Open a browser:

   - `http://127.0.0.1:8090/` — the live field.
   - `http://127.0.0.1:8090/m/hud.html`, `/m/players.html`, `/m/notice.html`,
     `/m/shells.html`, `/m/rules.html` — portrait panes.
   - `/m/players-a.html` and `/m/players-b.html` — the same players pane holding
     one team only (identical to `/m/players.html?team=a` / `?team=b`).
   - `http://127.0.0.1:8090/control?op=dev` — operator console. The token is
     also accepted as the first WebSocket frame.

   A plain browser is a **viewer**: it can only read. To drive the tank, use
   the operator console or the bridge.

3. Start the bridge (from `bridge/`):

   ```sh
   cd bridge
   GAME_WS_URL=ws://127.0.0.1:8090/game \
   TANKTOK_BRIDGE_TOKEN=dev \
   node index.mjs
   ```

   `TIKBOX_WS_URL` defaults to `wss://tikbox.therealalexv.com/ws`,
   `TIKTOK_STREAM_ID` to `*` (every stream), `TANKTOK_DB` to the bridge's
   default SQLite path (`index.mjs:77-84`, `config.mjs`). Without a reachable
   TikBox the bridge still connects to the game and serves state/control.

## Tests

The Python suites are standalone scripts. There is **no pytest config, no
`pyproject.toml`/`setup.cfg`, and no CI**; each file is run on its own:

```sh
timeout 60 python3 tests/m1_headless.py < /dev/null
timeout 60 python3 tests/m18_portrait.py < /dev/null
# ...one command per tests/mXX.py
```

They add `game/` to `sys.path` themselves (`tests/m1_headless.py:31`) and
import `tanktok` so the vendored tree is on the path. Bridge tests use Node's
own runner: `cd bridge && npm test` (`node --test tests/run.mjs`).

### Event-to-pixel proof

`tests/m21_e2e_event_to_pixel.py` drives the whole chain with the real bridge,
real game and real pages on throwaway ports. It sends a TikBox gift envelope
(a new viewer is seated and granted a turn), then chat `a:45 p:70`, then chat
`fire`; the bridge grammar turns those into the game's aim/power/fire
commands. Headless Chrome renders the 634×285 field and the 634×44 notice
pane, and the test decodes the captured PNGs to assert real pixels changed.

```sh
timeout 180 python3 tests/m21_e2e_event_to_pixel.py < /dev/null
```

Exit 0 means every assertion passed. It writes
`tests/artifacts/m21_shot_field.png`, `tests/artifacts/m21_shot_notice.png`
and a small `m21_shot_state.json`; the images are gitignored and recreated on
each run. The test never touches port 8090, the live bridge or the production
ledger: it starts its own game, its own bridge process and a temp database.

## Layout proof

The vertical canvas is six OBS browser sources, so "the layout is right" is a
claim about six pages at their exact sizes. `tests/layout_proof/proof.py`
measures it: it boots the real `Server` on a throwaway port, seats a roster by
pushing one overlay frame over the real bridge socket, then captures every page
in headless Chrome at its exact size (the game at its 720x324 source, the rest
at their boxes) with a transparent background, reduced motion and a pinned
clock, and counts pixels.

| pane | box | painted (alpha > 0) | visible ink (alpha >= 32) | empty state | visible ink bbox |
|---|---|---|---|---|---|
| game | 634x285 @14,163 | 180,690 | 180,690 | 233,280 px bed, **0 ink** | full box |
| notice | 634x44 @14,404 | 18,537 | 10,252 | **0** | (12,9)-(605,38) |
| hud | 634x40 @14,448 | 17,421 | 9,685 | **0** | (11,5)-(622,40) |
| players | 634x224 @14,488 | 54,530 | 29,068 | **0** | (12,3)-(623,212) |
| shells, closed | 634x264 @14,448 | **0** | 0 | **0** | none |
| shells, open | 634x264 @14,448 | 100,953 | 47,060 | **0** | (12,7)-(623,264) |
| rules | 634x44 @14,712 | 11,184 | 5,470 | **0** | (11,4)-(622,39) |

The game is the one source not captured at its box size. OBS holds it at
720x324 (its own portrait field) and the scene item scales it onto the canvas
with scaleX 0.88056 and scaleY 0.87963, i.e. 634x285. Measured at 720x324 the
page paints all 233,280 px, its canvas is exactly 720x324 at (0,0), and nothing
leaves the page, so the earlier "field cropped 86x39 px" was the 634x285
measurement window cutting the page, not the page cutting itself. The composite
takes the game through that same scale: the browser's scaled render of the page
is a nearest-neighbour sample of its 720x324 render, pixel for pixel (0 px
differ at any offset; a Lanczos downscale differs on 23,028 px by up to 129), so
the layer on the canvas is that sample and the composite checks the scale
rather than agreeing with a copy of its own output.

The game's page paints an opaque black bed, so every pixel is painted and the
"empty" column there is the bed, not ink: with no frames it paints 233,280 px
and 0 px of ink. Every pane that can be empty (no frame, no content, picker
closed) paints exactly nothing.

Composite check: the six captures pasted at their canvas coordinates against a
single 720x1280 page with the same six sources as iframes at those same
coordinates. Both the live pack and the picker pack: **908,695 of 921,600
pixels bit-identical, 12,905 differ by 1/255, 0 differ by more than 1/255**
(the 12,905 are alpha rounding where the notice line's antialiased glyph edges
sit over the field; all inside the notice box).

The band is 163..756 = 593 px and the stack is 285 + 40 + 224 + 44 = 593, so
the vertical slack is **0 px**, not 15: the rules pane's 2 px dwell rule is the
last thing above the chat ceiling.

![the stack as streamed](docs/artifacts/layout-composite-filled.png)
![the picker open](docs/artifacts/layout-composite-picker.png)

`layout-boxes.png` draws the six boxes and each one's painted count;

```sh
timeout 300 python3 tests/layout_proof/proof.py < /dev/null   # needs chrome + node + Pillow
```

writes `docs/artifacts/layout-{composite,composite-filled,composite-picker,boxes}.png`
and `layout-proof.json` (every number above, plus the DOM metrics per box), and
exits non-zero if any pane that should be empty paints a pixel, if any live
pane paints nothing, if the composite differs by more than 1/255, or if any of
the four line rules below stops holding.

What the numbers settled, each measured after the fix:

- **The notice line ellipsizes; it does not cut.** Its text needs 725 px in a
  596 px box (the pane minus its 12 px padding and the 2 px team mark); the last
  thing painted is the ellipsis, solid to x=605 and antialiased to 613, inside
  the text box's edge at 621. The bridge's wording is untouched: the line ends
  "…queued f…", so the recipient is what goes, not the gifter or the gift.
- **The hud stands on its rule.** Its 40 px figures were 3 px high, with the
  underline floating below them; they now end on the row above it. The air is
  5 px, not the 8 px the pane's comment used to claim: the figures' ink is 33 px
  of the 40 px box, so 8 + 33 + 2 = 43 and the bottom two rows of every figure
  would sit under the rule.
- **The rules line keeps running under a picker** (11,184 px, the same line as
  with the picker closed). The picker is the hud+players block, 448..712; the
  rules line starts at 712 and nothing covers it, so blanking it was the bug.
- **The picker ends on the rules seam** at 712 instead of 3 px above it: its
  bottom padding is gone, so the last row of the lattice meets the line.


## Deployment

`deploy/README.md` is the runbook. Two systemd units on the CT:

| Unit | Process | Listens |
|---|---|---|
| `tanktok-game.service` | `python3 -m tanktok --host 0.0.0.0 --port 8090 --mode two` | `8090/tcp` |
| `tanktok-bridge.service` | `node index.mjs` | nothing (outbound only) |

nginx on `web01` terminates TLS for two names on one origin:
`tanktok.vaninollc.com` (canonical; `/control` is gated) and
`tanktok.therealalexv.com` (public alias; its `/control` is a `301` to the
canonical host). Both proxy to `<CT>:8090`. The bridge dials TikBox and the
game socket. Secrets live in
`/etc/tanktok/game.env` and `/etc/tanktok/bridge.env`; see
`deploy/install.sh`. To read the operator token on the CT:

```sh
sudo sed -n 's/^TANKTOK_OPERATOR_TOKEN=//p' /etc/tanktok/game.env
```

`deploy/install.sh` does not take backups. Back up `/opt/tanktok/data/tanktok.db`
and `/etc/tanktok/` yourself (UTC-stamped, e.g. under `/root/tanktok-backups/`)
before running it; that step is on the operator, not the installer.

## Known gaps

- **No git remote.** `git remote -v` is empty; the repo is local-only.
- **`PLAN.md` status was stale.** The status line said "Nothing is built"
  while the game, bridge, deploy units and tests are all in the tree and
  deployed. It now points at this README and the control API doc.
- **nginx config targets nginx 1.22.** `deploy/nginx-tanktok.conf:70` uses
  `listen 443 ssl http2;`, which 1.22 accepts. nginx 1.25.1+ deprecates it in
  favour of `listen 443 ssl;` plus `http2 on;`. Revisit before upgrading web01.
- **The economy lives in the bridge, not the game.** `seat`, `kick`, `credits`,
  `reset` and `ffa` are only relayed by the game (`wsserver.py:1317-1335`) and
  execute in the Node process (`bridge/index.mjs:366-456`, `credits.mjs`,
  `store.mjs`). The game merely mirrors `viewers[]`/`coins` into state
  (`wsserver.py:778-796`). Restarting the game does not touch the ledger;
  restarting the bridge keeps SQLite balances but drops the live turn clock.
- **Bots win ~0.50 on the destined side, per the fair-play contract.** The
  contract is now `0.50` for the destined side's win rate (`tests/m1b_bots.py`,
  soak 3); the old 0.80 tilt was overruled and the winner branch removed. Both
  seats now play the same competent, wind-solved shot. Measured over 50 rounds ×
  12 seeds the destined side wins **0.510** under rolling wind (min 0.480, max
  0.540) and **0.528** wind off (min 0.500, max 0.540). No destined advantage is
  left — both seats run the identical code path — so the last ~0.02 is sampling
  on a fully deterministic seed set, where the label draw and the ~0.66
  turn-order edge to tank 0 correlate within one finite sample. It is not a
  rigged side, and it is not closed by sabotaging the non-destined side (the
  test asserts its hit rate stays normal).
