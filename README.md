# tanktok

A GamePigeon-Tank-style artillery game played by TikTok LIVE viewers. The
vendored TerminalTanks battle is stepped headless in Python, streamed as a
16:9 field (`120x33` cells, `720x396` at 6x12 px) that sits inside a 9:16
`720x1280` stream layout. Viewers are seated on two teams by the bridge, buy
turns with gifts or likes, then aim, set power and fire through chat. The
operator can switch the canvas to a portrait render mode that sends only the
battlefield (`120x27`, `720x324`) with no text, for panes drawn around it.

Everything is named **tanktok**: the domain `tanktok.therealalexv.com`, the
CT, the systemd units and the repo.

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
                         TikBox ingest (wss://tikbox.vaninollc.com/ws)
```

The game server is the only inbound surface: it serves the pages and the
`/game` WebSocket on one port (`wsserver.py:8-15`). The bridge dials out to
TikBox and to the game; it listens on nothing. HTTP static routes are listed at
`wsserver.py:83-96`; the control surface is specified in
[`docs/CONTROL-API.md`](docs/CONTROL-API.md).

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

   `TIKBOX_WS_URL` defaults to `wss://tikbox.vaninollc.com/ws`,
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
claim about six pages at six exact box sizes. `tests/layout_proof/proof.py`
measures it: it boots the real `Server` on a throwaway port, seats a roster by
pushing one overlay frame over the real bridge socket, then captures every page
in headless Chrome at its exact box size with a transparent background, reduced
motion and a pinned clock, and counts pixels.

| pane | box | painted (alpha > 0) | visible ink (alpha >= 32) | empty state | visible ink bbox |
|---|---|---|---|---|---|
| game | 634x285 @14,163 | 180,690 | 180,690 | 180,690 painted, **0 ink** | full box |
| notice | 634x44 @14,404 | 18,537 | 10,252 | **0** | (12,9)-(605,38) |
| hud | 634x40 @14,448 | 18,486 | 10,149 | **0** | (11,2)-(622,40) |
| players | 634x224 @14,488 | 54,530 | 29,068 | **0** | (12,3)-(623,212) |
| shells, closed | 634x264 @14,448 | **0** | 0 | **0** | none |
| shells, open | 634x264 @14,448 | 101,004 | 47,055 | **0** | (12,7)-(623,261) |
| rules | 634x44 @14,712 | 11,184 | 5,470 | **0** | (11,4)-(622,39) |

The game's page paints an opaque black bed, so every pixel is painted and the
"empty" column there is the bed, not ink: with no frames it paints 180,690 px
and 0 px of ink. Every pane that can be empty (no frame, no content, picker
closed) paints exactly nothing.

Composite check: the six captures pasted at their canvas coordinates against a
single 720x1280 page with the same six sources as iframes at those same
coordinates. Both the live pack and the picker pack: **909,099 of 921,600
pixels bit-identical, 12,501 differ by 1/255, 0 differ by more than 1/255**
(the 12,501 are alpha rounding where the notice line's antialiased glyph edges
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
pane paints nothing, or if the composite differs by more than 1/255.

Known gaps this measured, each with the amount:

- **The field is cropped, not scaled.** `#panel` is a fixed 720 px wide, so in a
  634x285 source the 720x324 canvas sits at x=-43: 43 px are cut on each side
  and 39 px at the bottom (86 x 39 px, 12% of the field, outside the box). Put
  the source at 720x324 and let the scene scale it to 634x285, or render the
  portrait field 634 wide.
- **The notice line has no overflow policy.** At 27 px it holds 593 px of ink
  for a 609 px content box, about 43 characters; a 53-character gift notice is
  cut mid-message at x=605 with no ellipsis. Cap the bridge's notice text at
  ~43 characters, or ellipsize it.
- **The hud is tight at the field seam.** Its 40 px figures start at y=2 of a
  40 px box (the pane's own comment budgets 8 px above them), so the first line
  almost touches the field. Move the line down 5-6 px.
- **The rules line drops out while a picker is open** (0 px over 712..756),
  although `shells.html` says the rules line keeps running under the picker.
  Keep the guard or the sentence, not both.

## Deployment

`deploy/README.md` is the runbook. Two systemd units on the CT:

| Unit | Process | Listens |
|---|---|---|
| `tanktok-game.service` | `python3 -m tanktok --host 0.0.0.0 --port 8090 --mode two` | `8090/tcp` |
| `tanktok-bridge.service` | `node index.mjs` | nothing (outbound only) |

nginx on `web01` terminates TLS for `tanktok.therealalexv.com` and proxies to
`<CT>:8090`. The bridge dials TikBox and the game socket. Secrets live in
`/etc/tanktok/game.env` and `/etc/tanktok/bridge.env`; see
`deploy/install.sh`.

## Known gaps

- **No git remote.** `git remote -v` is empty; the repo is local-only.
- **`PLAN.md` status was stale.** The status line said "Nothing is built"
  while the game, bridge, deploy units and tests are all in the tree and
  deployed. It now points at this README and the control API doc.
- **nginx config targets nginx 1.22.** `deploy/nginx-tanktok.conf:46-48` uses
  `listen 443 ssl http2;`, which 1.22 accepts. nginx 1.25.1+ deprecates it in
  favour of `listen 443 ssl;` plus `http2 on;`. Revisit before upgrading web01.
- **The economy lives in the bridge, not the game.** `seat`, `kick`, `credits`,
  `reset` and `ffa` are only relayed by the game (`wsserver.py:1317-1335`) and
  execute in the Node process (`bridge/index.mjs:366-456`, `credits.mjs`,
  `store.mjs`). The game merely mirrors `viewers[]`/`coins` into state
  (`wsserver.py:778-796`). Restarting the game does not touch the ledger;
  restarting the bridge keeps SQLite balances but drops the live turn clock.
