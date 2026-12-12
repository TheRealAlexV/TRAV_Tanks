# tanktok operator manual

For the person running the stream; no code reading assumed. Facts are for
commit `d42b913`. Where the code disagrees with an earlier description, the
code wins and the difference is reported, not hidden here.

## 1. Getting in

Open `https://tanktok.vaninollc.com/control`.

The page is behind Google login through `auth.vaninollc.com`, the shared
oauth2-proxy. Only the emails in `/opt/oauth2-proxy/allowed.txt` are admitted
(three today); any other account sees `403`, which is the expected answer, not
a bug.

The legacy host `tanktok.therealalexv.com` still serves every public path, but
its `/control` is a single `301` to `tanktok.vaninollc.com/control`. That is
deliberate: the proxy session cookie is `Domain=vaninollc.com`, so the browser
never sends it to the other domain, and a login gate there could only bounce
between Google and the redirect forever. Bookmark the canonical URL.

After sign-in the page lists the available session. There is one, because one
game process serves one match. Click it to connect. Every panel below, the
activity tail, its history search and the TikTok account panel included, is on
that one page; there is no second console to open.

`?op=<token>` still works for scripts. The token is `TANKTOK_OPERATOR_TOKEN` in
`/etc/tanktok/game.env` (mode `0640`, `root:tanktok`). `tanktok-game.service`
loads that file with `EnvironmentFile=`, so the running process reads the env
var; the older `/etc/tanktok/operator.token` (also `0640`, `root:tanktok`) is
only a fallback when the variable is absent. On CT 147 both files exist today
with the same value. Read the token on the CT as root with:

```sh
sudo sed -n 's/^TANKTOK_OPERATOR_TOKEN=//p' /etc/tanktok/game.env
```

It is never displayed by the service, never stays in the URL after load, and
never reaches storage or logs.

Direct access to `10.100.0.44:8090` from the INFRA VLAN is not anonymous: the
session listing needs `X-Auth-Request-Email`, and driving needs the token.

## 2. The console, section by section

| Section | What it shows and does |
|---|---|
| Match state strip | phase, round, score and first-to, turn owner with team and clock, team HP, wind, bots playing |
| Bots | one switch plus delay, aim error, power jitter and skill bounds |
| Match settings | HP, rounds to win, wind mode; staged until the next round |
| Demo | fills hud, players, notice and rules with fixture data |
| Panes | links to hud, players, notice, shells, rules, plus force and portrait |
| Players | roster with seat, team, coins, credits, turn marker; add, set, kick; seat-by-name |
| Flow | pause, resume, mode, takeover, release, inject, heal, grant, special, reset, FFA |
| Simulator | fabricates gift, chat, like, follow, join, share and subscribe events against a fake roster; `SIM` rows in Activity |
| Activity | the live tail of what TikBox sent and what the game did with it |
| History search | the same events from the bridge's database, filtered and paged |
| TikTok account | the stream row id the game reads, and the ids it has heard from |

**Bots.** One switch. Delay is 0–60 s (min and max). Aim error is 0–30
degrees. Power jitter is 0–30. Skill is 0–3, with min less than or equal to
max. A bad field refuses the whole command by name, so the other values are
not half-applied. Switching bots off releases the bot seats; a new match will
not silently turn them back on.

**Match settings.** HP per tank is 1–5. Rounds to win is 1–5. Wind is off,
roll, or fixed from −9 to 9. A change is applied at the next round and is
refused with `round-in-progress` while a round is live. Staged values are shown
in gold until the server accepts them.

**Demo.** Fills hud, players, notice and rules with fixture data. The shells
picker shares the roster's slot in the layout, so it is previewed through the
"Preview shell picker →" link rather than the demo switch.

**Panes.** Links to the five OBS panes (hud, players, notice, shells, rules)
and the two layout toggles: force and portrait.

**Players.** The roster shows seat, team, coins, credits and the turn marker.
Each row can add, set or kick; kick needs a second click. The form below seats
a viewer by name or id.

**Flow.** Pause and resume the match. Switch mode between two teams and single.
Takeover a tank and drive it with aim and fire; release it when done. Inject a
chat line. Heal a tank, grant a shell, or start a special round. Reset the
ledger, likes or all; FFA toggles the free-for-all economy. Every control
disables itself when the socket drops.

**Activity.** One row per inbound event: time, kind, user, detail, and the
game's answer to it. The kinds are gift, chat, like and follow; `other` covers
join, share and subscribe. The tail keeps the newest 600 events in memory and
draws 300 rows. The kind chips turn a kind on and off, `only problems` keeps
just the `ignored` and `refused` rows, and `find` matches the user name or the
detail text. Pause stops the drawing, never the reading: the header counts what
arrived while paused (`paused · buffering · N events`) and resume shows all of
it, so a burst cannot slip past. Above about twenty likes a second the like
rows fold into one `+N likes` row and the panel says `coalescing likes — ~N/s`;
when the rate drops, each like is its own row again. The copy button on a row
puts that event, raw, on the clipboard as JSON. `export csv` writes either the
live tail or the history results; the columns are exactly
`ts_iso,kind,stream,user_id,user_name,detail,outcome,reason`.

The answer column carries the bridge's reason for what it did, and these are
its words:

| You see | What it means |
|---|---|
| `seated, +1 turn` | a new viewer took a seat and was given one turn |
| `N turns banked` | the viewer already had a seat; N turns were added to their balance |
| `menu opened` | a gift priced 90–199 coins opened the shell menu for that viewer |
| `team healed` | a Money Gun landed on a team and healed it |
| `clock +2s` | a rose from the turn's controller added two seconds to that turn (capped at 60 s) |
| `turn stolen` | a Future Encounter gift took the turn for its buyer, or queued it for the next one |
| `fired` | a chat command fired the viewer's tank |
| `aim 45°` | a chat command set the aim, with the angle it set |
| `ignored — not their turn` | chat from someone who does not hold the tank; nothing was sent |
| `ignored — not a command` | chat that parsed to no aim, power, fire or shell |
| `duplicate gift` | the same gift event id arrived twice; the second changed nothing |
| `—` | no answer was recorded (an empty or `none` outcome) |

The panel prints whatever `reason` the bridge sends, verbatim; the outcome
itself colours the row. Today's bridge sends the short token rather than the
sentence, so the same rows read `seed-turn`, `banked`, `shell-menu`, `heal`,
`clock`, `steal`, `fire`, `aim`, `not-controller`, `unparsed` and
`duplicate-event`; they mean the rows above, and an `ignored` row still reads
`ignored — <reason>`. A server that does not send diagnostics yet is named on
the panel instead of being left looking empty.

**History search.** Open `history search` under the tail. It reads the bridge's
own database, not the browser, so it holds events that arrived before the page
was opened. The form is the kind chips (gift, chat, like, follow, other), a
`user` field, a `find` field for text, and from/to times; `search` replaces the
list and `load older` appends the next page, 200 events a page, oldest last.
The from/to fields narrow the pages already loaded rather than asking for a new
query, and the panel says so. When the bridge has no `events` table, or the
file cannot be read, the answer is `no history yet` — that is the missing table,
not an empty match. History survives a bridge restart and a reboot because it is
rows in `/opt/tanktok/data/tanktok.db`, table `events`. The bridge keeps at most
**50,000 events or 7 days, whichever comes first**; older rows are trimmed
automatically as new ones arrive. Clearing it means deleting rows, not
restarting anything. The CT has **no `sqlite3` binary** (`command -v sqlite3`
prints nothing there), so use its `python3`, which ships `sqlite3` in the
standard library:

```sh
sudo -u tanktok python3 -c "import sqlite3;c=sqlite3.connect('/opt/tanktok/data/tanktok.db');c.execute('DELETE FROM events');c.commit();print(c.execute('SELECT count(*) FROM events').fetchone()[0])"
```

It prints `0`, the row count after the delete. The bridge keeps running: it
holds the file open in WAL mode, so the delete lands beside it and needs no
restart. The next inbound event repopulates the table, and the panel's next
query returns only what arrived after the clear. This deletes history only —
the `balances` table, so seats, banked turns and coins, is untouched.

On a host that does have the `sqlite3` CLI, the equivalent is
`sudo -u tanktok sqlite3 /opt/tanktok/data/tanktok.db 'DELETE FROM events;'`.
The CT is not one of those hosts; the `python3` form above is the one that runs
there. `ANALYZE` and `VACUUM` are optional housekeeping, not part of the clear.

**TikTok account.** The header shows the active filter, in the form
`filter: <row id>`; `*` means every account, which is the shipped default. The
list below it is the ring buffer's per-account tail: each stream id seen since
the game started, with its event count and the time of its newest event, and the
active one tagged. To switch, pick an id in the dropdown or type one in `row id`
and press `apply`; the bridge changes its filter in place, so the next frame
obeys it and nothing restarts. The choice is written to
`/opt/tanktok/data/stream.json` as `{"id":"…"}` and read back on start-up before
the environment, so it survives a restart. The id is TikBox's **row id**, not a
handle: `default` is the seeded row that TikBox uses for `@therealalexv`, and
any account added later gets its own. The handle itself is edited in TikBox at
`https://tikbox.therealalexv.com/settings`, so after adding an account there,
select its row id here or the game keeps reading the old one. An empty id is
refused with `bad-id`; if writing `stream.json` fails, the bridge logs it and
the switch still applies for the life of the process.

## 3. How viewers play

Seating happens on a gift, a follow, or a Heart Me:

| Trigger | What it pays |
|---|---|
| Any gift worth 1 coin or more | seats a new viewer and grants exactly 1 turn |
| Follow | seats a new viewer; an already-seated viewer gets no extra turn |
| Heart Me | seats and pays its own 2 turns, so a first-gift Heart Me banks 3 |
| Heart Me while seated | 2 turns |

Chat is the turn command line:

| Message | Effect |
|---|---|
| `a:<deg>` | sets aim, clamped to 2–178° |
| `p:<power>` | sets power, clamped to 10–100 |
| `fire` | fires in any capitalisation with an optional run of `!` (bangs only) |

`Fire`, `FIRE!!!` and `Fire !` all fire. `fire?`, `fire.`, `fire,` and `fire;`
do not: only trailing bangs are stripped, never other punctuation. A bare `f`
does not fire. Neither does `fireball`, `ceasefire` or `misfire`. Firing
requires that viewer's live turn.

Gifts have fixed jobs:

| Gift | Effect |
|---|---|
| Money Gun | heals the team |
| Rose | adds clock to the live turn |
| Future Encounter | steals a turn |
| 90–199 coin gift | opens the 20 s shell menu |
| Every 1,000 likes | triggers a special round |

## 4. Bots

Bots fill vacant tanks. Both seats aim the same competent, wind-solved shot.
The "destined" seat is bookkeeping that decides whose side is featured; it is
not a hidden advantage. Measured over 12 seeds × 50 rounds:

| Wind | Destined-side win rate | Contract |
|---|---|---|
| Rolling | 0.510 | 0.50 |
| Off | 0.528 | 0.50 |

Whoever fires first wins about 66% of bot-vs-bot rounds: turn order, not bot
strength. With bots off, a turn waits for a human rather than being skipped.

## 5. The screen

The portrait canvas is 720×1280. Each pane is a separate OBS browser source at
its exact size:

| Pane | Size | Position | Notes |
|---|---|---|---|
| `mGame` | 634×285 | (14,163) | portrait art, no text |
| `mNotice` | 634×44 | (14,404) | one transient line |
| `mHud` | 634×40 | (14,448) | round, score, turn, wind, clock |
| `mPlayers` | 634×224 | (14,488) | 2 columns × 4 rows |
| `mShells` | 634×264 | (14,448) | shares the hud + players slot |
| `mRules` | 634×44 | (14,712) | last line of the band |

Every item's right edge is 648. Never scale `mHud`: its underline clears the
rule by 1 px only at 1:1. Portrait mode strips text from the battlefield by
design; the separate text panes exist for that text.

## 6. Running the box

CT 147 runs `tanktok-game` (port 8090) and `tanktok-bridge`. Restart both
together and confirm OBS reattaches on `/game`:

```sh
systemctl restart tanktok-game tanktok-bridge
```

The ledger lives at `/opt/tanktok/data/tanktok.db` and is owned by the bridge.

Deploys go through `deploy/install.sh --source <stage>` with a `git archive`
stage. It restarts only those two units. The repo's installer at this commit
does not create backups or the `/root/tanktok-backups/` tree; UTC-stamped
backups are an operator step, not an installer step.

The public hostname is `tanktok.vaninollc.com`; copy it from the vhost, never
type it from memory. `tanktok.therealalexv.com` remains a public alias for the
same origin, but its `/control` only redirects to the canonical host. nginx on
web01 gates only `/control`, and only on the canonical name; these paths must
stay public on both names or the OBS panes break:

`/`, `/game`, `/turn`, `/roster`, `/shells`, `/rules`, `/renderer.js`,
`/overlay.css`, `/overlay.js`, `/m/`.

## 7. Simulator

The simulator fabricates the events TikTok would have sent, so a whole match
can be driven with no live room. It is a panel on the console: seat a fake
roster, then send events from its controls. The pill reads `sim ready` when the
server relays sim frames and `simulator not available` when it does not; a
server without the key stays disabled rather than showing an empty tail that
looks quiet.

The bridge builds a real TikBox envelope per action and pushes it through the
same `normaliseEvent` and handler a socket frame takes. There is no side door:
a simulated gift seats, banks turns and extends the clock exactly like a paid
one, and a simulated chat only fires for the current controller. Activity shows
the handler's own row with a `SIM` chip beside its kind (hover: `fabricated by
the simulator, not sent by TikTok`). The banner `SIMULATED EVENTS — nothing
here comes from TikTok` never comes down, the `hide simulated` toggle above the
tail drops those rows, and `clear simulated` removes the `sim-` viewers only —
real viewers, bots and everything else in the ledger are untouched.

The actions:

| Action | Form | What it sends |
|---|---|---|
| `gift` | `user`, `gift`, `count` | one envelope; `count` is the repeat count |
| `chat` | `user`, `chat` | the stream's own grammar (`a:45 p:70 fire`) |
| `like` | `user`, `likes` | one like batch of that size |
| `follow`, `join`, `share`, `subscribe` | one click each, as the typed `user` | one event of that kind |
| `fill` | `fill` count, `team` (`any`, `A`, `B`), `fill roster` | up to 40 fake viewers, 10 turn credits each in the active currency |
| `clear simulated` | the button in the panel header | removes every `sim-` viewer and nothing else |

The `gift` list is the catalogue the game keys on — Rose, Heart Me, Heart Me
Flex, Money Gun, Future Encounter — plus `100-coin gift` and `1000-coin gift`,
which are prices rather than named effects.

Two things found while testing:

- A typed `user` that matches nobody on the roster creates a new viewer. Ids
  come from the name (`Alice` becomes `sim-alice`, `A B!` becomes `sim-a-b`), so
  the same spelling always lands on the same viewer and a different spelling is
  a different person. Type a name already on the roster (or its id) to act as
  that viewer; the hint under `send` says so.
- The quick scenarios aim at the turn holder, so the chat and fire ones only do
  anything when the panel sees a viewer on turn. With nothing seated, or a bot
  holding the tank, a scenario chat is `ignored — not-controller` and nothing
  happens. Seat someone with `fill roster` first. (`seat 4` is a fill, not an
  event, and needs no holder.)

## 8. Pricing mode

Two modes. `normal` bills the real gift price. `flat1` is the test economy: it
overrides **only the coins→turns rate**, so every gift banks as if it cost one
coin, whatever the sender actually paid. Everything keyed on the real price is
unchanged:

- a 500-coin Money Gun still heals its team;
- a 1500-coin Future Encounter still steals a turn, because its purchase gate
  reads the real price;
- a gift in the 90–199 band still opens the shell menu at real price;
- the catalogue check still logs a re-priced gift as a mismatch.

The mode is a control-socket command, `{"t":"pricing","mode":"flat1"}` — there
is no console button for it. The bridge owns the mode and persists it to
`/opt/tanktok/data/pricing.json` (`TANKTOK_PRICING_FILE` overrides the path), so
a bridge restart keeps it, and it re-announces the stored mode on every game
connect. An unknown mode is refused and changes nothing.

While `flat1` is live every charge and ledger line ends `pricing=flat1`, and
every Activity row carries `pricing=flat1` in its detail, so a test charge can
never read as a real one.

**Switch back to `normal` before real viewers arrive.**

## 9. Gates and troubleshooting

Run these on the CT after a deploy:

| Command | What it proves |
|---|---|
| `python3 tests/m1b_bots.py` | soak: bots play, rounds resolve |
| `python3 tests/m20_control_api.py` | 111 checks: the control contract |
| `python3 tests/m16_hardening.py` | console auth and ticket paths |
| `python3 tests/layout_proof/proof.py` | pixel layout at 720×1280 |

Common symptoms:

| Symptom | Cause and fix |
|---|---|
| 403 after Google login | the account is not in `/opt/oauth2-proxy/allowed.txt`; add it and retry |
| Blank panes | the OBS browser source, not the server: the pages hold their sockets for 35 s when tested directly |
| Match change refused | a round is live; wait for the next round |
| Picker shows one session | correct: one game process serves one match |

## 10. Known gaps

- No turn timer.
- First-mover edge is about 66% in bot-vs-bot play.
- The shells picker can only be previewed through its own link.
- Session listing is one entry because the deployment runs one match.
