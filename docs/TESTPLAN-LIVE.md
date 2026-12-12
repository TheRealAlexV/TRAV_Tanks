# tanktok — live test plan (TikTok, owner + 2 backups)

Manual plan for the first paid air test. Targets HEAD `d42b913`, CT 147.
Simulator-only coverage and its exclusions live in `docs/TESTPLAN-SIMULATOR.md`;
this plan starts where that one stops and does not repeat its steps.
Budget: 30 min pre-flight, 20–30 min per run, 10 min rollback.

## 0. Fixed facts

| Item | Value |
|---|---|
| Console | `https://tanktok.vaninollc.com/control` — Google SSO, allow-listed emails only |
| Local sanity | `/play` takes over a tank for an in-browser check |
| Live stream | one row, id `default` → handle `therealalexv` |
| Stream source | `/opt/tanktok/data/stream.json` (wins), seed `TIKTOK_STREAM_ID` in `/etc/tanktok/bridge.env` |
| TikBox UI | `https://tikbox.therealalexv.com/settings` — handle list: `default`/therealalexv, `tian19980907`, `judyliu0648`, `gbfileyds091949` |
| TikBox simulator | `/api/simulator/*`, token `TIKBOX_SIMULATOR_TOKEN`, every request carries `stream_id` |
| flat1 | `{"t":"pricing","mode":"flat1"}`; flattens only coins→turns; Money Gun, Future Encounter and the 90–199 menu band still read the real price; every ledger/charge/diag line is marked `pricing=flat1` |
| FFA | `{"t":"ffa","on":true}`; 1 like seats and 1 like buys a turn; likes ledger is its own; the 10-turn cap still applies to coins |
| Economy | a seated viewer's 1-coin gift banks 0 turns; first gift ≥1 coin, a follow, or Heart Me seats +1 turn; Heart Me adds 2 more |
| Turn clock | 30 s base, 60 s cap, Rose +2 s each |
| Fire grammar | `FIRE!!!`, `Fire !` fire; `fire?`, `fire.`, `fire,` and bare `f` do not |
| Diagnostics | Activity tail + history + CSV, `pricing` and `sim` on every row; account panel shows active stream + counts |
| Known risk | TikBox ingest for `therealalexv` connected on 2026-12-12 and logged nothing after; check CT 146 `journalctl -u tikbox-ingest \| grep therealalexv` before blaming the game |

Main account is the stream host. TikTok normally does not let a host gift its own
room, so main never gifts: it verifies the host-side gift list and operates the
console. All viewer actions come from backup A and backup B.

## 1. Pre-flight (T-30 min)

Run on CT 147 unless a row says otherwise. Do not skip P13/P14: they define the
baseline the rest of the plan is judged against.

| # | Check | Pass looks like |
|---|---|---|
| P1 | `systemctl is-active tanktok-game tanktok-bridge` | `active` twice |
| P2 | `journalctl -u tanktok-bridge --since -15min \| grep tikbox_connected` | at least one connect row, no later disconnect |
| P3 | Console → account panel | `diag_stream.id = default`, handle `therealalexv`, counts ticking |
| P4 | On CT 146: `journalctl -u tikbox-ingest --since -15min \| grep therealalexv` | connected, and event rows after the connect (not just the connect) |
| P5 | `cat /opt/tanktok/data/stream.json` | exactly one row, id `default`, handle `therealalexv` |
| P6 | `grep TIKTOK_STREAM_ID /etc/tanktok/bridge.env` | `default` (informational: the file in P5 wins) |
| P7 | OBS scene | both vcams live; `/game`, `/turn`, `/roster`, `/shells`, `/rules` all painting, none black or frozen |
| P8 | Audio | TikTok audio routed; meter moves when backup A sends a test sound/gift |
| P9 | Console placement | open on the second screen, not the OBS screen |
| P10 | Pricing | mode chosen and written down: `normal` for run A, `flat1` for run B |
| P11 | FFA | state chosen and written down: off for run A, on for run B |
| P12 | Bots | deliberately off, or count recorded; never "whatever was left on" |
| P13 | Roster | no `sim-` ids: Simulator panel → clear; then kick any real leftovers (Players panel) |
| P14 | Baseline | UTC time + Activity row count + `likes:total` + first charge line noted |

If any of P1–P9 was fixed by a restart, repeat P2 and P13 afterwards and re-note P14.

## 2. Two runs, one difference table

Run A first (normal economy), then Run B (flat1 + FFA on). Both runs execute every
block L1–L15 in order. Between runs: flip both toggles, `reset scope=all`, kick the
remaining seats, re-note P14. Only this table differs; the blocks are written once.

| | A — normal economy | B — flat1 + FFA |
|---|---|---|
| Pricing | `normal` | `flat1` |
| FFA | off | on |
| Turn currency | coins, 3 coins per turn | likes, 1 like per turn |
| Cold-open trigger | first gift ≥1 coin seats | 1 like seats |
| Gift banking | real coins ÷ 3 | every gift banks 1 coin → 0 extra turns |
| Likes | Special Round counter only | money, and still the Special Round counter |
| Expensive gifts | real price; only buy on a funded account | real gate, flattened banking: use freely to exercise effects |

## 3. Blocks (run each in A, then in B)

### L1 — cold open: first viewer gift seats them
- A: roster 0/0. Backup A sends one Rose (1 coin).
- Pass: A seated on the smaller team, exactly +1 turn, coins 1, log `gift ... (new)`; no second turn.
- B: A sends one like instead of a gift; a later gift must not re-seat or grant the seat bonus.
- Evidence: `roster` before/after screenshot, Activity gift row id, turn deadline.

### L2 — turn loop by chat
- A aims `45 70`, then sends `FIRE!!!`; also try `fire?`, `fire.`, `fire,`, bare `f` on separate turns.
- Pass: exactly one shot per firing line; negatives produce no shot and no charge; Activity shows the chat rows and one `charge user=A turn=… amount=1 currency=coins reason=fire`.
- B: charge is `currency=likes amount=1`, and the same grammar negatives hold.

### L3 — timeout and three-pass forfeit
- Let the clock expire three turns in a row without firing.
- Pass: passes 1→2 each end the turn with no charge; pass 3 logs `turn_ended reason=forfeit`, backup A is unseated after repeated forfeits and the bot takes that tank.
- Evidence: three deadline timestamps, `turn_ended` rows, roster bot flag.

### L4 — roses
- Backup A holds a live turn. Backup B sends one Rose, then several at once.
- Pass: clock grows 2 s per Rose, never past 60 s; `roses: +…ms`, `turn_extended`; a Rose outside a live turn does nothing.
- B: same; Rose also banks a flattened 1 coin but must not change the like currency.

### L5 — shell menu
- Backup A sends a gift whose real price is in 90–199 (record the gift name and price). In the 20 s window A sends `3`, then `0`, then an out-of-range number.
- Pass: `/shells` opens 9 numbered slots; `3` loads that shell and closes the menu; `0` pages; bad number is ignored; expiry closes with no charge. Only A's numbers work.
- B: identical — the band reads the real price under flat1, so the same gift must still open the menu.

### L6 — Money Gun
- Damage the acting team first; backup B (other team or observer) sends Money Gun while A holds a turn.
- Pass: acting team's tank +1 heart (cap respected), `money gun: team … +1 heart`; at full HP the log says `no-op` and nothing changes; unseated sender is refused, not guessed.
- B: heals exactly the same; banking is flattened but the effect is not.

### L7 — Future Encounter
- Backup A holds a turn. Backup B sends Future Encounter.
- Pass: B's steal fires on B's next turn within 3 min, A's turn ends without a charge to A, `steal_queued` → `steal_delivered`; if it cannot fire, `steal_refunded … turns=` and B is told the refund.
- Evidence: both Activity rows, charge line for A absent, B's purchase.
- B: same real gate (under 1000 coins never steals); flattened banking does not make it free.

### L8 — likes crossing 1,000
- A and B like in one storm until `likes:total` passes 1,000 (watch the account panel).
- Pass: exactly one Special Round per 1,000 cumulative likes, `special_round at … likes`; counter does not double-fire on the flush.
- B: likes also seat and buy turns at 1 per like; spending likes must not rewind the Special Round counter.

### L9 — follow-seat
- Backup B follows the host account (if B already follows, unfollow/refollow, or use the other backup).
- Pass: B seated without a gift, exactly +1 turn, `follow: … seated team …`; repeat follow events do not grant again.
- B: a follow still grants a coin turn credit; like seating is separate.

### L10 — refunds and refusals
- Seat both backups on the same team (`seat` with `team`), send Future Encounter → expect `steal refused` and a refund/notice, no charge.
- Kick a seated viewer, then have them send a 1-coin gift → no seat, no turn.
- Pass: each refusal is one Activity row with a reason and a matching log line; no silent failure, no double refund.
- Evidence: refund log with `turns=`, refusal rows, before/after balances.

### L11 — roster and panes truth
- Compare the Players roster, `/roster`, `/turn`, `/shells` and the console state.
- Pass: same names, ids, teams, coins/credits on every surface; panes repaint within one tick; no `sim-` viewer anywhere.

### L12 — Activity cross-check
- After L1–L11, compare TikTok's host-side gift/like list with Activity and its CSV.
- Pass: every gift appears exactly once with the right outcome (`applied`/`ignored`/`refused` + reason), every row carries the correct `pricing` marker, `duplicate` appears nowhere.
- Evidence: CSV export, row count, one matched pair per gift type.

### L13 — operator pause and takeover
- Pause, resume after ~10 s; then `takeover` the tank A holds and steer from the console.
- Pass: clock freezes and is compensated on resume (no phantom timeout); takeover locks the tank; A's steering is logged `takeover`, not applied; `release` returns control.
- Evidence: `paused` flag frames, deadline before/after, takeover log rows.

### L14 — `/play` sanity
- Open `/play` and take an idle tank; aim, set power, fire once; exit.
- Pass: one shot, one charge to that tank's owner, then the normal turn flow resumes; closing the tab must not leave a locked tank.

### L15 — mid-stream bridge restart
- Restart `tanktok-bridge` only while A holds a turn and B is mid-gift.
- Pass: game stays up, bridge reconnects, stream is still `default`, pricing mode and balances survive, roster survives, the held turn is charged at most once, Activity continues without duplicate rows.
- Evidence: `systemctl` times, `tikbox_connected` after restart, charge line count before/after.

## 4. Three-account matrix

| Block | Main (host) | Backup A | Backup B |
|---|---|---|---|
| L1 | watches TikTok gift feed | first gift (A) / first like (B) | idle; confirms no credit |
| L2 | — | aims and fires; grammar negatives | watches panes |
| L3 | timestamps the expiries | times out 3×, gets unseated | joins after forfeit, confirms bot released the tank |
| L4 | — | holds the turn | sends roses mid-turn |
| L5 | — | sends 90–199 gift, picks slots | reads `/shells` |
| L6 | — | holds turn, damaged tank | sends Money Gun |
| L7 | — | victim of the steal | sends Future Encounter |
| L8 | watches counters | likes | likes |
| L9 | — | already seated, does not act | follows (fresh, or the other backup) |
| L10 | — | kicked-gift and same-team refusal | sends the refunded Future Encounter |
| L11 | reads OBS panes | reads roster | reads console state |
| L12 | TikTok gift list = source of truth | identifies own rows | compares CSV |
| L13 | operates pause/takeover/release | steers during takeover (must be refused) | watches the freeze |
| L14 | operates `/play` | mid-turn viewer | confirms normal flow after exit |
| L15 | operates the restart | holds a turn across it | gifts after reconnect |

Identity mapping check (once per run, inside L12): every Activity row shows
`user_name` (handle) and numeric `id`; both backups map to their own ids; a
display-name change during the run keeps one row per id; `sim-` never appears.
Main's own id appears only in host-side/ingest logs, never as a gifter.

## 5. Evidence and sign-off

Per block capture all four: (1) screenshot of the console/panes, (2) the Activity
row id and text, (3) the state value that proves it (balance, deadline, HP,
`likes:total`, `diag_stream.id`), (4) UTC timestamp. CSV from L12 is the run's
primary record; screenshots are the tiebreaker.

| Block | Evidence captured | Pass A | Pass B | Initials |
|---|---|---|---|---|
| L1 cold open | | | | |
| L2 turn loop | | | | |
| L3 timeout/forfeit | | | | |
| L4 roses | | | | |
| L5 shell menu | | | | |
| L6 Money Gun | | | | |
| L7 Future Encounter | | | | |
| L8 likes 1,000 | | | | |
| L9 follow-seat | | | | |
| L10 refunds/refusals | | | | |
| L11 roster/panes | | | | |
| L12 Activity cross-check | | | | |
| L13 pause/takeover | | | | |
| L14 `/play` | | | | |
| L15 bridge restart | | | | |

## 6. Rollback

1. `{"t":"pricing","mode":"normal"}`; expect reply `mode:normal`; `cat /opt/tanktok/data/pricing.json` shows `normal`; new Activity rows stop carrying `pricing=flat1`.
2. `{"t":"ffa","on":false}`; account panel shows `ffa:false`; likes stop seating.
3. `reset scope=all`: zeroes coins and likes, wipes `likes:total`, clears the live turn. It keeps seats (verified: `seated_at`/`team` are preserved), so:
4. Kick every seated viewer in the Players panel (`kick` per user), then confirm roster 0/0 and a `kick` row per user. Simulator panel → clear for any `sim-` leftovers.
5. Leave the stream row alone (`default`); do not edit `stream.json` during a show.
6. If a charge looks wrong: find the one line
   `charge user=<id> turn=<key> amount=<n> currency=<coins|likes> reason=<timeout|fire|…>`
   (plus `pricing=flat1` when it applies), then check `gift ... -> n turn(s)`, `charge_skipped`, `duplicate`, and the dedupe window. Compare it with the TikTok gift list before touching balances; fix with `credits` only after the line is explained.

## 7. Go/no-go

The first real viewer may spend money only when all of these hold:

1. P1–P9 and P13 pass, with P14 baseline noted.
2. Run A passes L1, L2, L3, L10 and L12 — seat, charge, forfeit, refusal, and every gift matched once in Activity.
3. If flat1 is live: run B passes L1, L5, L6, L7 and L12 — the real-price gates still hold under flattened banking.
4. Rollback steps 1–2 have been executed once, live, and reverted.
5. `diag_stream.id` is still `default` and TikBox shows events for `therealalexv` in the last 5 minutes.
6. Exactly one pricing mode is active and is written on the sign-off sheet with initials.
