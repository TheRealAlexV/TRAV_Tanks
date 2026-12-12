# tanktok

A TikTok LIVE tank battle. Viewers buy turns with gifts (or with likes in free-for-all), are split into two balanced teams, and take turns aiming and firing their team's tank through chat, while likes and larger gifts bend the odds. It runs as a 16:9 panel occupying the middle third of a 720x1280 vertical stream.

Everything is named **tanktok**: the domain `tanktok.vaninollc.com` (with the legacy name `tanktok.therealalexv.com` still serving every public path), the CT, the systemd units, the repo, the database.

Status: **built and deployed.** The headless game, WebSocket panel, Node
bridge, vendored portrait patches, systemd units and the Python/Node test
suites are all in the tree. See [`README.md`](README.md) for the architecture
and how to run it, and [`docs/CONTROL-API.md`](docs/CONTROL-API.md) for the
WebSocket control surface. The v5 sections below remain as the design record.

---

## 0. What changed from v3

| v3 | v4 |
|---|---|
| Two modes | **Three: Two Teams, Single Team, and a toggleable Free For All where a turn costs 1 like** |
| Tiered like gates | **Every 1,000 likes fires a Special Round, no tiers** |
| 100 coins gives a random shell | **The gifter chooses from a numbered Shell Menu overlay** |
| Timeout is free | **A timeout spends the turn credit** |
| Credits reset | **Credits carry across rounds and matches, and are persisted** |
| No autoplay | **Bots fill unoccupied seats: bot vs bot when nobody is seated, bot vs human when one is** |

---

## 1. The base game (verified)

Upstream is MIT; licensing is not a constraint for personal use.

| Fact | Evidence |
|---|---|
| Pure Python 3, stdlib only, no build, no dependencies | repo tree |
| 30fps loop, already tty-free: `Application.frames()` does no I/O | `tanks/app.py:341,343-350` |
| `WebTerminalIO` is a 34-line headless, push-driven terminal: copy this shape | `tanks/terminal.py:233-266` |
| Frames are a **binary cell diff**, 14-byte records `<HHI6B` (x, y, codepoint, fg, bg), changed cells only | `terminal.py:252`, `screen.py:13,168` |
| `CanvasTerm` in the site repo renders those records, rAF + dirty cells | `play.html:1264-1617` |
| **Health is an integer drawn as hearts.** `hp`, `max_hp`, `MAX_HP = 3`; presets 1/3/5/7/10 | `battle/tank.py:28-29`, `config.py:21`, `match/rules.py:13` |
| **No healing exists.** Nothing does `hp +=`; the only defence is `shield`/`guard` | verified absent |
| **94 ammo types**, pure data, `tank.ammo` is a plain assignment | `content/ammo.py:24-193`, `battle/tank.py:37` |
| **Special attack**: 2 banked forfeits unlock a 3-damage shot, then `charge` resets | `tank.py:47`, `sc_battle.py:293-297` |
| **No map pickups, no crates** | verified absent |
| A `remote` tank blocks the match forever until a message arrives | `sc_battle.py:636-655` |
| The turn advances **only when a shot is fired**. No timer of any kind | `sc_battle.py:263-271` |
| `_make_order()` interleaves teams; win check is per team | `sc_battle.py:161-169,540` |
| Grid limits 96x28 to 180x40 | `config.py:15-18` |

Two consequences:

1. **The controller owns the clock.** The game waits indefinitely, so the timer, the extension, the pass-forward and the steal live in our layer. A forfeit is a deliberately weak shot (`a:2 p:10 fire!`). **No upstream change at all.**
2. **The controller owns identity.** The game knows tank index and team only.

### 1.1 Everything the controller can read

All plain attributes on the live `BattleScene`, pollable every frame, no hooks.

| What | Where |
|---|---|
| hearts, max, alive | `scene.world.tanks[i].hp / max_hp / alive` |
| position, aim, power | `tanks[i].x / y / angle / power` |
| loaded shell, banked special | `tanks[i].ammo` (AmmoType), `tanks[i].charge` |
| team, index | `tanks[i].team / index` |
| phase | `scene.phase` (INTRO, AIMING, AI_THINKING, FLIGHT, IMPACT, SETTLE, DESTRUCTION, BLESSING) |
| whose turn | `scene.turn` |
| round, score, wind | `session.round_no`, `session.wins`, `world.wind` |
| tank destroyed | `t.destroyed`, `t.alive` |
| round over | `scene.wiped`, `scene.finished` |
| match over | `session.over`, `session.champion` |
| on-screen banner | `scene.banner` |

So the controller knows exactly when a tank dies and when a round ends: it polls `finished`/`wiped` and republishes them as events.

### 1.2 How the controller loads a shell

Directly asked in review, so here is the mechanism, not a claim.

`Tank` is a plain non-frozen dataclass and `ammo` is an `AmmoType` field, so loading a shell is one attribute write on the live scene:

```python
scene.world.tanks[i].ammo = AMMO_BY_KEY["nova"]
```

`AMMO_BY_KEY` is the game's own lookup over all 94 types (`tanks/content/ammo.py`), so every shell the game ships is loadable by key: `nova`, `glyph`, `blessing`, the premium set, the quirk set, the boss rewards. Three consequences worth stating:

- The shell applies to the tank's next shot only. After it fires, the controller restores the tank's default shell, which it records before overwriting.
- The HUD already renders the loaded shell, and we add a `scene.banner` line naming it, so the audience sees the change.
- No file on disk is edited and no game code is patched. This is the same seam the game's own cheat and unlock system uses for persistent shells.

---

## 2. Ingestion (TikBox, running)

| Fact | Value |
|---|---|
| Feed | `wss://tikbox.therealalexv.com/ws`, nginx-proxied; no sign-in needed (the `/control` web UI is the part behind oauth2-proxy SSO) |
| Delivery | fire-and-forget fanout. A slow consumer stalls the loop for every other overlay |
| Event | `{id, event_type, timestamp, user_id, username, display_name, profile_picture_url, data, is_simulated}` |
| gift data | `{gift_id, gift_name, diamond_count, repeat_count, combo_count, repeat_end, gift_type, icon_url}` |
| chat data | `{comment, is_command, command, command_args}` |
| like data | `{like_count, total_likes}` |
| Missing | `share`, `join` |
| Test harness | `POST /api/simulator/{gift,chat,like,follow,subscribe}` |

`diamond_count` is the per-gift price; total = `diamond_count * repeat_count`. Combos are debounced into one merged event.

The bridge's socket handler enqueues and returns. Never blocks.

---

## 3. Two small patches outside tanktok

### 3.1 TikBox forwards the follow signal

`tiktok-live-connector@^2.5.0` already emits it. `ingest/src/connector.js` copies only a flat subset and drops it; the library's `simplifyObject` sets `data.followRole` and `data.followInfo.followStatus` on every chat, gift and like.

Patch: add `follow_role: data.followRole ?? 0` to the `data:` block of the chat, gift and like handlers. Three lines. `TikTokEvent.data` is `Dict[str, Any]`, so nothing else changes.

Semantics: **0 = none, 1 = follower, 2 = mutual friend**. Treat `>= 1` as a follower, and a missing or 0 value as **unknown**, not as "not following".

### 3.2 AuthBotLive gives us identity

`authbotlive.therealalexv.com` is the DiscTok codebase rebranded, CT 115. Three gaps:

| Gap | Fix |
|---|---|
| Requests only `user.info.basic`, never the username | Add `user.info.profile` so `username` is returned |
| No API for other apps; TikBox POSTs `/api/auth/verify`, which has never existed | Add it, plus `GET /api/auth/link/start?app=tanktok&return=...` |
| `links` has no username column | Add and store it |

tanktok gets `/link` and `/api/link/callback`, stores `{tiktok_username, display_name, avatar_url}`.

Stated plainly: linking proves **who** someone is, not that they follow you. Gift-to-play works without it. It is optional polish, and fixing TikBox's broken client call is a free adjacent repair.

---

## 4. Follow gate

Layer 1 is the only true enforcement, and it is TikTok's, not ours.

1. **TikTok's own setting.** Turn on followers-only commenting. Non-followers cannot type a command. Zero code.
2. **`followRole >= 1` on every event** (once 3.1 lands). Reliable when present, absent on some payloads. Populates a `✓ follower` badge on the roster and the turn card.
3. **Unknown is not a refusal.** No signal means `unverified`, not blocked.

Nobody is blocked by code alone. If you want the hard rule, enable the TikTok setting.

---

## 5. Game model

### 5.1 Controller modes

| Mode | Tanks | Turns | Seating and turn cost | Used for |
|---|---|---|---|---|
| **Two Teams** | 2, one per team | pass to the other team after each shot | 1 coin seats, 3 coins per turn | the live stream game |
| **Single Team** | 1, roster of viewers | pass to the next viewer on the roster | same as Two Teams | single player, missions, tournament |
| **Free For All** | 2, one per team | same as Two Teams | **1 like seats, 1 like per turn** | casual play, toggled by the operator |

Free For All is the same engine with the currency swapped. One toggle in the operator console; it can be flipped mid-stream and the credit ledger keeps both balances separately.

Every mode fills unoccupied seats with bots (5.11), so no mode ever blocks waiting for a viewer.

### 5.2 Teams and seating

- **First gift seats you** for 1 coin and credits your first turn. Seating always picks the team with **fewer players**; ties alternate.
- No roster limit, no queue. Teams stay balanced by construction.
- You stay on your team for the stream. The operator can move, kick or re-seat anyone.

### 5.3 Turn economy

**A viewer buys every turn they take.**

| Action | Cost |
|---|---|
| first gift (seats you) | 1 coin, +1 turn |
| any later gift | +1 turn per **3 coins** |
| Heart Me (1 coin) | +2 turns, overrides the 3-coin rate |
| Free For All: seat | 1 like |
| Free For All: turn | 1 like |
| cap | **10 banked at any time** |

- Firing spends one credit.
- **A timeout also spends the credit.** Missing your turn is not free.
- A viewer with no credits is skipped to the next viewer who has one.
- **Credits are persisted per TikTok user and carry across rounds, matches and restarts.** The 10 cap is applied to the banked balance, so a viewer who banks 10 and plays stays at 10 while they keep gifting.
- Turn counts are shown on the **roster overlay** and the **current turn overlay**.

### 5.4 Turn engine

1. Active player = next viewer on the acting team's roster with at least one credit. 30 seconds.
2. **5 Roses add 10s** (+2s each), capped at 60s per turn.
3. On `fire!` the shot resolves, one credit is spent, and the turn goes to the other team.
4. On timeout the credit is spent and control passes to the next viewer on the same team with a fresh 30s. The game's turn does not advance because the controller sends it nothing: only a fired shot ends a turn.
5. **Three consecutive passes** and the controller fires the forfeit shot itself, `a:2 p:10 fire!`, moving the turn to the other team.
6. Elimination ends the round. 20s intermission, then a new round.

### 5.5 Chat grammar

Only the acting player's messages are read; everyone else is ignored silently, with a private note in the operator console and never public chat spam.

| Input | Effect |
|---|---|
| `a:78` | aim 78 |
| `p:80` | power 80 |
| `a:78 p:80` | both |
| `fire!` | fire at current aim and power |
| `a:78 p:80 fire!` | both, then fire |
| `3` | choose shell 3, only while the Shell Menu is open for you |

Case-insensitive, any spacing, order independent. **Angle clamped 2..178, power 10..100.**

### 5.6 Reward map

Keyed on `gift_id` and `diamond_count`, never on the name.

| Gift | id | Coins | Effect |
|---|---|---|---|
| Rose | 5655 | 1 | +2s to your clock, 5 Roses = 10s, cap 60s. Also pays the standard 3-coin turn rate. |
| Heart Me | 7934 | 1 | +2 turn credits (cap 10) |
| Heart Me Flex | 10802 | 99 | not Heart Me. Pays the standard rate: 33 turns, capped to 10. |
| Money Gun | resolve at build | 500 | **+1 heart** to your team's tank, capped at max. New code: no heal exists. |
| Future Encounter | resolve at build | 1000 | **steal the turn** (5.8) |
| any 90..199 coin gift | - | ~100 | opens the **Shell Menu** for the gifter (5.7) |
| any other gift | - | >=1 | seats you if new, otherwise pays the 3-coin turn rate |

Magnitudes are first-pass and will tune after one real stream.

### 5.7 Shell Menu

A 100-coin gift earns a shell of the gifter's choosing, not a random one.

1. The gifter's menu opens immediately and the Shell Menu overlay appears on stream for 20 seconds.
2. Shells are listed in a grid of 9, each with a number, drawn from the game's premium set.
3. The gifter types that number in chat. `0` pages to the next 9.
4. No choice inside 20s and the shell is picked at random, so the gift is never wasted.
5. The chosen shell loads into their team's tank for its next shot, then the default is restored (1.2).

Only one menu can be open at a time. A second 100-coin gift queues behind it.

### 5.8 Like economy: the Special Round

No tiers. **Every 1,000 new likes fires one Special Round.**

- Both tanks are reloaded simultaneously with a random premium shell, and a banner announces it.
- It is symmetric by construction, so it cannot favour a side, and it is neutral for the mostly teamless people generating likes.
- The counter resets at 1,000 and counts up again. In a busy room this fires often, which is intentional: likes should visibly change the game all stream.
- A Special Round never interrupts a shot in flight. It applies at the next turn boundary.

### 5.9 Steal the turn (Future Encounter, 1000 coins)

- **Enemy's turn:** you take control of the enemy tank. **You cannot set power: it always fires at 100%.** You choose the angle.
- **Your teammate's turn:** you take their turn and fire the team tank yourself, full aim and power control.
- **The stolen player does not lose their turn.** Their credit is intact and they act on their next rotation.
- **Limit: 3 per player per match.**
- No game change: the controller already speaks as the acting tank.

### 5.10 Lifecycle and the controller's event feed

Polled every frame and published as:

- `state`, 4Hz plus on change: `{mode, phase, turn, round, wins, wind, map, selected_shell:{n,name}, finished, likesToNextSpecial, tanks:[{index, team, hp, max_hp, alive, ammo, charge}], viewers:[{..., credits, coins}], event:{kind, text, team, id, ms}, layout:{force, portrait, panes:{hud, players, notice, shells, rules}}, rules:[str], pricing:{mode}, sim:{enabled, fake_viewers}}`. `wind` is a signed int, omitted between rounds; `sim` is the simulator's arming state (`{enabled, fake_viewers}`, always present); `pricing` is `{mode}` with mode `normal` or `flat1` (the test economy) and is reported to every client so a flat1 charge can never look like a real one; `event` is one happening at a time, id increasing per occurrence. `rules` is the operator-owned ticker in display order (default 10 entries; empty array means none).
- events: `shot_fired{index, angle, power, ammo}`, `tank_down{index}`, `round_over{winner}`, `match_over{winner}`, `special_round{}`, `shell_menu{viewer, page}`

Round over from `scene.finished`/`scene.wiped`; match over from `session.over`.

### 5.11 Bots

Bots fill any seat a viewer is not using, so the game is never idle and never waits.

| Situation | What plays |
|---|---|
| Nobody seated | bot vs bot: a continuous demo that doubles as the stream's idle loop |
| One viewer seated | that viewer's team is human, the other team is a bot |
| Both teams hold a viewer with credits | no bots |

- Bots live in our own arena code (`game/tanktok/bots.py`), not in the game, because the aim solver needs the real projectile physics that only the Python process has. They send the same `aim`/`power`/`fire` messages a viewer sends, so there is one path into the game and nothing upstream changes.
- A bot acts 3 to 7 seconds after its turn starts, never instantly.
- Bots are free: they spend no credits and cannot be seated, kicked or gifted.
- **Win chances are random by construction, not rigged.** Each shot draws an error from `bot.error_deg` (default 4 degrees) plus a power jitter, and each round draws a skill multiplier from 0.5 to 1.5. A human beats a bot more often because the human can read the last impact and correct; the numbers are measured, not asserted, and reported from a 50-round soak.
- An optional `bot.targeted` mode draws the round's destined winner up front and tightens that winner's error as the round closes. That is what a fixed human-win ratio would need. Off by default.
- Safety net: if the bridge dies, the operator hands the tank to the game's own AI (`_control()` already returns `ai`), so the panel keeps moving without the bridge.

---

## 6. Surfaces

All served by the game process. Every surface opens in a browser and in OBS at once; the server keeps a client registry and pushes the same frames to all view-role clients.

| Surface | Path | Size | Purpose |
|---|---|---|---|
| Game panel | `/game` | 720x405 | The render, 120x33 cells |
| Current Turn | `/turn` | 640x200 | Player, avatar, countdown ring, aim, power, hearts, **turn credits**, follower badge, and a **BOT** badge when the seat is automated |
| Roster | `/roster` | 420x720 | Auto-scrolling list per team, next-up markers, **turn credits**, badges |
| Shell Menu | `/shells` | 720x260 | Nine numbered shells while a gifter is choosing |
| Rules | `/rules` | 720x600 | How to play: buying turns, commands, gifts, Special Rounds, steal |
| Operator console | `/game?op=1` | any | Panel plus controls |

Operator controls: pause and resume, **take over the controller**, inject a raw command string (`a:2 p:90 fire!`), force fire for either tank, seat / kick / move a player, grant a turn or a shell, switch mode, reset the match.

Countdown, names and numbers are **DOM above the canvas**, never drawn into the terminal grid: the renderer only receives changed cells, so a per-second countdown would fight the diff.

Renderer: `CanvasTerm` from `play.html:1264-1617`, fed over WS. Grid pinned at `cw=6`, `120x33`, canvas 720x396 with an invisible 9px letterbox. System `monospace` only, no network `@font-face`, `imageSmoothingEnabled = false`, full repaint on every connect because OBS reloads a browser source on scene activation.

Portrait render mode is **per client**, carried by the browser source URL: `/game` is landscape, `/game?portrait=1` asks for text-free frames. The arena always renders the one landscape world, so both canvases show the same shots and state; the server derives the portrait variant from the same cell records by blanking text glyphs (`protocol.strip_text`), never by rendering a second time. `layout.portrait` on the state frame is the operator default for clients that did not ask, and an explicit `?portrait=0` pins landscape for that client. In portrait the canvas carries **no text at all**: header/HUD, nameplates, turn banner, damage numbers, off-screen distance, wind chip and the now-playing card are absent, so only field art is drawn. Where that state lives instead: round, score, turn and clock in `/m/hud`; names, turn marker and credits in `/m/players`; rules in `/m/rules`; shells in `/m/shells`; notices in `/m/notice` when the bridge sends one. Items with **no pane today**: angle/power/aim, HP hearts and phase text. The frame now carries `wind`, `map`, `selected_shell`, viewer `coins` and one `event` at a time (intro, banner, shell, hit, notice), so a pane renders those without reading the canvas.

---

## 7. Architecture

```
TikTok LIVE
    |
    v
TikBox ingest (Node, CT 146)      + 3-line follow_role patch
    |  wss /ws  fire-and-forget
    v
tanktok-bridge (Node 22, zero deps)
    identity, seating, credits, clock, gift and like effects, menus, dedupe
    |
    |  wss /game   commands in, frames and state out
    v
tanktok-game (Python 3, stdlib)     authoritative: hearts, physics, ammo
    |  wss
    v
browser and OBS clients   /game  /turn  /roster  /shells  /rules  /game?op=1
```

- **Game process:** hearts, physics, ammo, whether a shot is legal. Knows nothing about viewers.
- **Bridge:** viewers, teams, credits, clock, gifts, likes, shell menus, steal. Never simulates.
- **Clients:** display only, plus operator input when authenticated.

Transport: one hand-rolled RFC6455 server in the game process (`hashlib.sha1` handshake, ~80 lines), binary frames and JSON commands on one socket. Not SSE: `BaseHTTPRequestHandler` is HTTP/1.0, so a stream means hand-writing chunked framing and base64 anyway with no inbound channel.

Idempotency: `aim`/`power` absolute; `fire` carries a nonce remembered 60s; gifts keyed on TikBox event `id` in a bounded LRU (2000). Reconnect re-reads `GET /state` from the game, never from TikBox.

---

## 8. Repo layout

```
/home/alex/GameDev/tanktok/
  PLAN.md
  vendor/terminaltanks/                upstream snapshot, MIT
  game/tanktok/  control_io.py arena.py modes.py credits.py turn.py wsserver.py protocol.py effects.py shells.py bots.py
  game/tanktok/web/  index.html renderer.js turn.html roster.html shells.html rules.html control.js
  bridge/  index.mjs tikbox.mjs seats.mjs credits.mjs gifts.mjs likes.mjs menu.mjs clock.mjs config.mjs
  deploy/  tanktok-game.service tanktok-bridge.service nginx-tanktok.conf
  data/    tanktok.db
  tests/
```

---

## 9. Milestones

| # | Deliverable | Proof |
|---|---|---|
| M1 | Vendored game, headless arena in all three modes, external aim/fire | A scripted run plays a full match in each mode with no terminal attached |
| M1b | Bots: bot vs bot demo, bot vs human, measured win rates | A 50-round soak reports each side's win rate and leaves no stalled turn |
| M2 | Game panel 720x405 over WS, full repaint on connect | Screenshot: terrain, two tanks, hearts, crisp glyphs |
| M3 | Turn engine, 30s clock, 5-Rose extension, timeout spends credit, 3-pass forfeit, `a:`/`p:`/`fire!` | Scripted client plays three turns including a timeout and a forfeit |
| M4 | Credit ledger, persisted, gift and like currencies, seating | Simulated gift seats a player, credits turns, blocks a shot at zero |
| M5 | Bridge against TikBox, dedupe, rate limits, follow badge | Simulator chat seats and fires; a duplicated id does not double-credit |
| M6 | Turn, roster, shells and rules overlays | Five surfaces live at once in a browser |
| M7 | Reward map: Money Gun hearts, Heart Me, Special Round, steal | Each effect simulated and observed in-game |
| M8 | Shell Menu end to end | A simulated 100-coin gift opens the menu, `3` in chat loads that shell |
| M9 | Operator console, multi-client, raw command injection, mode toggle | Console and OBS live together; an injected command lands |
| M10 | Deployed to the CT, in OBS | Scene geometry confirmed by capture |
| M11 | TikBox follow_role patch and AuthBotLive identity link | A real login returns a username; a badge appears |
| M12 | First live stream | One viewer gifts, is seated, fires, and a kill is scored |

---

## 10. Deployment

- New CT via `vaninollc-deploy`: `pvesh get /cluster/nextid`, free IP from NetBox, Ubuntu 24.04, 2 vCPU / 2 GB / 10 GB, hostname `tanktok`.
- `tanktok-game.service`: `python3 -m tanktok --port 8090`, binds `0.0.0.0:8090`.
- `tanktok-bridge.service`: Node 22, no listening port.
- nginx vhosts on web01 for two names, one origin: `tanktok.vaninollc.com` (the operator name; public paths open, `/control` behind the shared oauth2-proxy) and the legacy `tanktok.therealalexv.com` (same public paths, `/control` a single 301 to the canonical host, never gated). Both proxy to the CT with `Upgrade`/`Connection` and `proxy_read_timeout 3600s`, matching the TikBox vhost.
- Operator token in `/etc/tanktok/operator.token`, mode `0600`, checked on every operator command.

---

## 11. OBS

New scene `TankTok`, six browser sources at native sizes, panel at `(0, 437)` in a 720x1280 canvas. Added to production scenes only on your explicit word, never while live, verified by geometry and a still capture.

---

## 12. Testing

- Unit: grammar and clamps, clock arithmetic, timeout credit spend, 3-pass forfeit, credit cap and persistence, steal ownership, gift idempotency, Special Round firing exactly once per 1,000 likes, menu expiry.
- Integration: each of the three modes, full match, scripted client.
- Bridge: replayed simulator burst including a duplicate id, a mid-match reconnect, and a debounced gift combo.
- Visual: pixel capture of each surface at native size against a golden still.
- Live: one stream, one viewer, one kill.

---

## 13. Risks

| Risk | Mitigation |
|---|---|
| Slow bridge stalls TikBox for every overlay | Handler only enqueues; depth watchdog logs and drops |
| `followRole` absent on some payloads | Treat missing as unknown, badge only what is proven |
| Special Round every 1,000 likes fires constantly in a busy room | Rate floor of one per 20s, and it never interrupts a shot |
| No heal exists, so Money Gun is new code | Two lines, capped at `max_hp`, unit tested |
| Bots look rigged or too easy | Errors are drawn per shot and per round, never per match, and the soak run's win rate is published |
| OBS reloads sources on scene activation | Full repaint on connect is the primary path |
| Shell Menu and the turn command share one chat channel | Menu input is namespaced and only accepted from the gifter during its window |

---

## 14. Decisions requested

1. Does a Special Round mean only a reload, or also a fresh map round with reset hearts? The plan implements the reload.
2. Which 9 shells should the first menu page show, and should all 94 be reachable by paging?
3. Free For All at 1 like per turn is effectively free play, since likes arrive in the thousands. Confirm that is the intent.
4. Should the Special Round share the counter with the previous 1,000, or reset to zero on firing?
5. Credit persistence: reset at the start of each stream, or carry across streams forever?
6. Menu window of 20 seconds before a random pick: right length?
7. Bot difficulty: easy by default so viewers win about 70 percent, or evenly matched?
8. Should the bot-vs-bot demo run during a live stream when nobody has gifted yet, or only off-stream?
