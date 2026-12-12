# Manual test plan: simulator

Exercises every game feature through the simulator, with no TikTok in the path.
One block at a time, at the console, with a stopwatch and a second window. Numbers
are what the code enforces at repo `d42b913` (`bridge/config.mjs`,
`bridge/turn.mjs`, `bridge/sim.mjs`); Activity prints `outcome — reason` (see the
manual's answer table).

**Time:** about two hours, mostly waiting on clocks and the 20 s menu.
**Evidence:** one screenshot per block in `docs/artifacts/testplan-<date>/` plus
the values you read; §4 is the record.

## 1. Prerequisites
- [ ] Console at `https://tanktok.vaninollc.com/control`, signed in with Google or
      as `?op=<TANKTOK_OPERATOR_TOKEN>`; pick the one session, and check the pills:
      `online`, `operator`, a bridge name — not `bridge none`.
- [ ] **Simulator panel**: `user`, `action` (`gift`, `chat`, `like`), then the
      matching `gift` and `count`, `chat` or `likes`, and `send`; one-click
      `follow`, `join`, `share`, `subscribe`; `fill` (count, `team`) then
      `fill roster`; `clear simulated`. Rows badged `SIM`.
- [ ] **Activity panel** beside it, live, newest first, `problems` off; OBS preview
      of `TankTok` with field, `hud`, `players`, `notice`, `rules`, and `shells`
      only while a menu is open.
- [ ] Console left, preview right; stopwatch.

**Gift ids the game keys on** (the panel's `gift` list pins these ids; a name
derived from the gift text would miss all of them):

| Gift | id | coins | effect |
|---|---|---|---|
| Rose | 5655 | 1 | +2 s to the controller's clock |
| Heart Me | 7934 | 1 | +2 turns |
| Money Gun | 7168 | 500 | +1 heart to the gifter's team |
| Future Encounter | 10668 | 1500 | one stolen turn, max 3 a match |
| any gift | — | 90–199 | opens the 9-shell menu |

## 2. Setup ritual (before every block)
1. Simulator: `clear simulated`; note the Activity tail. Bots **off**
   (`○ bots off`); Flow: **reset** scope `all` — credits and likes zero.
2. Match settings: **hp 3**, **rounds to win 2**, **wind off**, **stage for next
   round**. Then Flow: `mode` `single` → **switch mode**, `two` → **switch mode**
   = a new match. If it refuses `round-in-progress`, end the round first, or
   `sudo systemctl restart tanktok-game` (block 15's command).
3. Record on the sign-off row (round 1, score 0 : 0, both tanks at 3 hearts):
   round, score, `fake_viewers`, players, `likes:total`.

## 3. Blocks
### 3.1 Roster fill — 4 min
1. `fill` 8, `team` `any`, `fill roster`; read `fake_viewers`; compare the `players`
   panel with `players`, `players-a`, `players-b`.
2. `sudo systemctl restart tanktok-bridge`; wait for the pill; re-read the roster;
   `clear simulated`, then `fill` 40 → `fill roster`.
**Expect:** 8 seats split 4 A / 4 B (smaller side first, ties to A), each filled
viewer banks **10** turn credits, every name in `players` and one of the team
panes, `fake_viewers` 8 then 40, seats and balances surviving the restart; after
the clear it reads 0 and the panes empty. Fills use ids `sim-sim-1` onward and
cycle the 20-name list (Ava … Tess), so a 40 fill repeats names on distinct ids.
**Pass** [ ] · **Fail** [ ] — record: screenshot, `fake_viewers`, panel count.
### 3.2 Seating economy — 5 min
1. `user` a name nobody holds (e.g. `econ`), `gift` `Rose`, `count` 1, `send`; note
   the balance; then `Heart Me` ×1, then `1000-coin gift` ×1.
2. Read `journalctl -u tanktok-bridge` around the last gift.
**Expect:** `seat` → **1**; `Heart Me` +2 → 3; `1000-coin gift` stops at **10**
(the cap) and logs `gift_capped … turns_lost=326 extra_coins_lost=978`, which the
panel never shows. There is no free-form coin field, so the 3-coin rate shows in
that arithmetic: 1000 coins buy 333 turns, 10 are kept and 326 lost at 3 coins
each. A seated viewer's 1-coin gift adds no turn (`banked` when they already
hold credits, `no-credit` at zero); 1-coin accumulation would be a spec change.
**Pass** [ ] · **Fail** [ ] — record: balances, log line.
### 3.3 Turn loop — 3 min
1. `fill` 2 → `fill roster`; wait until the HUD names one of them; note the
   balance.
2. Chat as that viewer: `a:45`, `p:70`, `fire!` about 2 s apart; re-read the balance.
**Expect:** applied `aim`, `power`, `fire` rows; barrel 45°, power 70; the shot
resolves; balance drops **once**; the turn moves to the next Team A viewer with a
credit, and `hud` names them.
**Pass** [ ] · **Fail** [ ] — record: three rows, balance, next holder.
### 3.4 Chat grammar — 4 min
1. Turn with the filled viewer the HUD names (`Ava` or `Ben`): `FIRE!!!`; new turn:
   `fire?`, then `fireball`, then `f`.
2. The other filled viewer: `fire!`.
**Expect:** `FIRE!!!` fires; the other three are `ignored — unparsed` and spend
nothing; the out-of-turn `fire!` is `ignored — not-controller` (manual: `ignored —
not their turn`) and never reaches the game.
**Pass** [ ] · **Fail** [ ] — record: rows, balances.
### 3.5 Timeout — 4 min
1. Take a turn, note the balance, wait 30 s (the clock); let three same-team turns run out.
**Expect:** each timeout ends the turn (`timeout`), moves to the next same-team
viewer and charges **one** credit; the third forfeits for the team — weak shot
fires and the turn crosses, charging once not twice. Stopwatch: 30 s ±1 s.
**Pass** [ ] · **Fail** [ ] — record: timings, balances, team after.
### 3.6 Roses — 2 min
1. The viewer holding the turn (e.g. `Ava`): `Rose` ×5; again ×5; then ×5 more.
2. One rose from the other filled viewer.
**Expect:** +10 s per five (`clock`), with the `hud` countdown and bar both moving
10 s; the third five adds only what fits under **60 s**, and a rose at 60 s adds
0; the non-controller's rose is `not-controller` and moves no clock.
**Pass** [ ] · **Fail** [ ] — record: clock before/after each gift.
### 3.7 Shell menu — 4 min
1. The turn holder (e.g. `Ava`) sends `100-coin gift` ×1; watch `shells`; within 20 s chat `3`; fire; read the HUD.
2. Another `100-coin gift`; let the 20 s pass with no digit.
**Expect:** `shell-menu`; nine numbered shells and a 20 s countdown; the gift also
banks a capped 10 turns; `3` loads shell 3 on the gifter's tank and the HUD names it
(`shell`); the original shell is back after the shot and `shells` is gone; expiry
loads one random shell — never nothing.
**Pass** [ ] · **Fail** [ ] — record: pane screenshot, shell before/after.
### 3.8 Money Gun — 3 min
1. Damage the A tank to 2 hearts (one enemy shot).
2. A seated Team A viewer sends `Money Gun` ×1; send it again at 3 hearts.
**Expect:** 2 → 3 (`heal`); the second is `heal-refused`, hearts stay 3, nothing
else changes, one heal per gift.
**Pass** [ ] · **Fail** [ ] — record: hearts, rows.
### 3.9 Future Encounter — 5 min
1. Seated A and B, B on turn; A sends `Future Encounter` ×1; pay three times, then a fourth.
2. Between turns (shot in flight), A sends `Future Encounter`.
**Expect:** `steal` — the turn moves to A's tank at **power 100**, B's balance
unchanged; the fourth is `steal-refused` and refunded (notice: all three used); the
between-turns gift is `steal-pending`, delivered on A's next turn or refunded.
**Pass** [ ] · **Fail** [ ] — record: victim balance, power, notice text.
### 3.10 Likes — 4 min
1. Send 1,000 likes from one viewer (one batch or ten of 100); then 500, then 500.
**Expect:** one Special Round — **both** tanks reload a random premium shell,
announced in `notice`/HUD, like rows summing to 1,000; 1,500 gives none, 2,000 the second;
FFA off, so no seat or turn is created; each batch shows its own row.
**Pass** [ ] · **Fail** [ ] — record: counter, shells, rounds.
### 3.11 FFA — 4 min
1. FFA off: 1 like from an unseated viewer; on: two 1-like events from one viewer.
2. Turn FFA off and re-read.
**Expect:** no seat with FFA off (like banked only); on, the first like is `seat`
and pays a turn, the second buys one more; `players` shows likes as the currency;
off, coins are the currency again and every viewer's coin **and** like balances
are intact — nothing zeroed.
**Pass** [ ] · **Fail** [ ] — record: both balances at each step.
### 3.12 Refusals — 4 min
1. Fire, then `fire!` again while the shot is in flight.
2. **pause**, chat `a:90`; **resume**, repeat.
3. `takeover` tank 0 while a bot holds it; wait one delay; `release`.
**Expect:** the second fire is refused with a reason, one row, no credit, no
second shot; steering is `paused` while paused, applying after resume; the bot does
not fire while the operator holds it, resuming next turn after release.
**Pass** [ ] · **Fail** [ ] — record: rows, balances, bot shot times.
### 3.13 Bots — 5 min
1. Bots off, empty seat: give that side a turn; bots on, delay 2–8 s, time the next turn.
2. Watch five bot turns for a forfeit.
**Expect:** the turn waits, no shot, pass/forfeit moving it with nobody charged;
the bot fires inside its window; a new delay applies to the **next** turn, not one
already aiming; a bot tank is never forfeited — it fires, or the turn passes.
**Pass** [ ] · **Fail** [ ] — record: stopwatch, tuning values.
### 3.14 Overlays — after every block
1. Compare `hud`, `players`, `notice`, `rules`, `shells` with the console; refresh one OBS source.
**Expect:** every pane shows the console's truth, none a previous block's value;
`notice` is one line; `rules` in order; `shells` only while open; a refreshed pane
shows the same values — one that changes was stale: fail.
**Pass** [ ] · **Fail** [ ] — record: pane screenshot, console value.
### 3.15 Restart resilience — 8 min
1. Mid-match, two seats at two credits, rules and a stream: restart `tanktok-bridge`, then `tanktok-game`.
**Expect:** the pill reconnects; roster, credits, rules and stream selection are
unchanged, and the live turn resumes or restarts (record which). A game restart
begins a **new match** at round 1 while everything else survives, first turn
opening without a kick; a gift sent during either restart is credited once.
**Pass** [ ] · **Fail** [ ] — record: balances, round, rules, stream, turn.

## 4. Sign-off

Each row: screenshot `b<#>-<hhmm>-<what>.png`, the wall-clock time, and the value
you read.

| # | Block | Record on this row | Result |
|---|---|---|---|
| 1 | Roster fill | `fake_viewers` 8/40, split, post-restart roster | |
| 2 | Seating economy | balance after each gift, `gift_capped` line | |
| 3 | Turn loop | three rows, balance, next holder | |
| 4 | Chat grammar | five rows, balances unchanged on non-fires | |
| 5 | Timeout | three timings, balances, team after | |
| 6 | Roses | clock before/after each gift, cap hit | |
| 7 | Shell menu | `shells` screenshot, shell loaded/after shot | |
| 8 | Money Gun | hearts 2→3, second gift refused | |
| 9 | Future Encounter | victim balance, power 100, fourth refused, queued | |
| 10 | Likes | counter per batch, Special Round count | |
| 11 | FFA | coin/like balances on and off, currency shown | |
| 12 | Refusals | reason rows, credit unchanged, bot gap | |
| 13 | Bots | bot-shot stopwatch, delay change, nobody charged | |
| 14 | Overlays | pane screenshot per block, refreshed pane | |
| 15 | Restarts | state before/after each restart, resumption | |

## 5. What this cannot prove

The live plan is **not written yet**; every `LIVE §n` is a placeholder to fill in then.

| Not covered here | Why the simulator cannot prove it | Live plan |
|---|---|---|
| TikTok delivery | a simulated event enters below the ingest socket; combo-end frames and fanout are not in the path | `LIVE §n` |
| Real gift ids arriving | the panel sends a fixed priced preset; production ids come from TikTok's catalogue, and the guard only *logs* a disagreement | `LIVE §n` |
| Real likes batching | simulated likes are discrete and ordered; TikTok batches and reorders | `LIVE §n` |
| SSO identity mapping | both console routes are already authenticated here; a wrong allowlist entry looks like a password problem | `LIVE §n` |
| TikBox socket resilience | the simulator never opens that socket: reconnect, slow-consumer stall and filtering under load are untested | `LIVE §n` |
| Revenue accuracy | a re-priced gift only logs a mismatch; whether charged coins match TikTok's price is an ingest question | `LIVE §n` |

Everything here is simulator-only by design: it proves the game and the bridge,
not the pipe from TikTok.
