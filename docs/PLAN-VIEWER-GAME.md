# Plan: TikTok viewer-driven tank game

Status: draft for review · 2026-12-05

## 1. What was asked

Recreate GamePigeon's Tanks as a live-stream game where viewers control the tanks through chat, likes, hearts and gifts. The field is 16:9 and occupies one third of a 9:16 stream. Start from the open-source TerminalTanks game, run it with its web UI, and extend it so an API can drive it. Build a second bot that reads chat, gifts and the rest, and turns them into game commands. Plan the integration in detail, for iterative review.

Reference material for the two earlier, retired TikTok game attempts:
`openchamber://session/ses_e414ff311ffe21YgJP4e3ntcWY` and `openchamber://session/ses_e5555d636ffeXoHw0DDqA4h6fo`.

## 2. What already exists

This is not a greenfield build. The project at `~/GameDev/tanktok` is 37 commits deep, tested by 17 acceptance scripts, and deployed to a container behind `tanktok.therealalexv.com`.

| Piece | Where | State |
|---|---|---|
| The game | `vendor/terminaltanks/` | Upstream TerminalTanks, vendored whole, patched in 3 files for portrait render mode |
| Headless stepper | `game/tanktok/arena.py` | Drives the vendored `Application` at 30 Hz with no tty and no wall clock |
| Web server | `game/tanktok/wsserver.py` | One port: static HTTP plus a WebSocket at `/game`, three roles, token auth |
| Wire protocol | `game/tanktok/protocol.py` | Binary cell frames `0x01`/`0x02`, JSON state `0x03`, JSON commands client→server |
| Semantic control API | `wsserver.py` command dispatch | `aim`, `power`, `fire`, `effect`, `unseat`, plus operator `pause/resume/takeover/release/inject/mode/layout` |
| Browser renderer | `game/tanktok/web/renderer.js` | Canvas cell renderer, sizes itself from the frame header |
| Stream panes | `game/tanktok/web/m/*` | Five transparent panes on a 720×1280 sheet: hud, players, notice, shells, rules |
| TikTok bridge | `bridge/*.mjs` (Node) | Consumes TikBox events, owns the viewer ledger, drives the game over its WS API |
| Deployment | `deploy/` | Two systemd units on a container, nginx TLS in front |

The 16:9-in-9:16 requirement is met: the landscape client gets 120×33 cells at 6×12 px = 720×396; the portrait client gets the field band with the chrome rows removed, 120×27 cells = 720×324, which is what is composited at 634×285 into the 720×1280 canvas, with the five panes stacked beneath it.

## 3. Gap analysis

| Requirement | Status | Evidence |
|---|---|---|
| Use the TerminalTanks game itself | Met | `vendor/terminaltanks/`, 3 patched files, recorded in git history |
| Set it up locally with the web UI | Met | `wsserver.py` serves the renderer and panes; deployed and live |
| Extend the source so an API can control it | Met, undocumented | Real semantic commands exist; no written contract for a third-party client |
| A second bot reads chat, gifts, hearts and sends commands | Met | `bridge/index.mjs`, 976 lines, TikBox ingest |
| 16:9 field inside one third of 9:16 | Met | 634×285 field, panes beneath, verified on pixels |
| Written integration plan for iterative review | **Missing** | This document |

So the remaining work is narrow: make the control seam a documented, tested contract, prove the end-to-end path from a live event to a rendered change, and close the operational gaps listed in `README.md`.

## 4. Decisions taken, with reasons

**Semantic commands over keystrokes.** Upstream's only programmatic seam is `web_feed()` keystroke injection: there is no `aim(angle, power)` call, and the LAN protocol is a two-player turn transport, not a control channel. Driving a stream by injecting `d` repeated *n* times would make aim a function of key-repeat timing. This project instead exposes `aim`, `power` and `fire` as explicit commands, which is what a viewer economy needs: an angle is a number, not a keypress count.

**Vendor the game, patch minimally, wrap outside.** Only 3 files under `vendor/terminaltanks/` differ from upstream. Everything else is added outside it. This keeps an upstream rebase cheap and keeps the diffs explainable.

**The bridge owns the economy, the game owns the match.** Seating, credits, gift values and streaks are the bridge's ledger; the game only accepts a seat, an angle and a trigger pull. Money logic never lives in the game loop.

**Per-client render mode.** Portrait and landscape clients get different frames from the same live match: text-stripped and cropped for portrait, untouched for landscape. Rendering twice was rejected at 25–50 µs/frame measured, versus re-rendering the world.

## 5. Remaining work

### M1 — Documentation (in progress)
Root `README.md`, `docs/CONTROL-API.md`, and `PLAN.md`'s stale "nothing is built" line corrected.
Acceptance: a reader can start the game and the bridge from the README alone; every claim in the API doc carries a file:line.

### M2 — Control API as a contract
A conformance test, `tests/m20_control_api.py`, that talks to a real server over the WS and proves: auth refusal without a token; `seat` denied for a viewer; `aim`+`power`+`fire` accepted for the seated player; the resulting state shows the shot resolved; `effect kind=shell` loads the named shell; `layout` toggles panes and the frame reflects it.
Acceptance: the test fails if any command's semantics drift, and passes on `main`.

### M3 — End-to-end: event to pixel
A scripted TikBox-shaped event in, a rendered change out, with no human in the loop: a gift seats a viewer, a chat line sets 45°/70, a fire command resolves a shot, and the notice pane paints the hit.
Acceptance: one command produces a captured screenshot plus the state frame that explains it, and both are asserted automatically.

### M4 — 16:9-in-9:16 proof
Re-measure the five panes and the field at their final boxes on the vertical canvas: painted pixels per pane, zero when empty, no overlap outside the intended shells overlay, and the whole stack inside the safe band.
Acceptance: numbers recorded in the repo against the live build.

### M5 — Operations
No git remote exists: decide whether this goes to a private remote (it carries no secrets, only internal topology in `deploy/DEPLOYMENT.md`). Record the nginx 1.22/http2 note. Confirm secrets live only in `/etc/tanktok/`.

### M6 — Retire the old attempts
Nothing is deleted. The two earlier sessions get referenced from the README as prior art, so their findings are not lost.

## 6. Risks

- **Upstream drift.** TerminalTanks is a 7-star project from October 2026 with no issue tracker activity. A rebase is cheap now (3 patched files) and gets expensive if the patch surface grows. Keep the patch budget explicit.
- **TikTok ingest fragility.** The live event feed depends on a signature service and on TikTok's anti-bot behaviour. Disconnects are the caller's problem, not the library's, so the bridge needs its own reconnect and a visible "ingest is down" state rather than a silently frozen game.
- **Economy bugs are user-visible money bugs.** A double-applied gift or a lost turn credit is a paid-for loss. The ledger's dedupe is the control here and needs its own test.
- **Overlay geometry regressions.** There is no automated check that the panes still land where the layout says; M4 is the guard.

## 7. Out of scope

Rewriting the game's physics or art. A second game mode. Any change to TikBox's own service beyond the forwarding it already does. Mobile-native capture of the TikTok chat overlay.

## 8. Questions for the reviewer

1. Should the 16:9 field be full-bleed to the widest safe band, or is 634 px the right width given the chat chrome?
2. Is the ledger's current gift-to-turn mapping the economy you want, or should this plan include a balance pass before it is hardened?
3. Do you want a git remote for this repo, and if so, private on which host?
