# tanktok operator manual

For the person running the stream; no code reading assumed. Facts are for
commit `ef6a5a1`. Where the code disagrees with an earlier description, the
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
game process serves one match. Click it to connect.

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

## 7. Gates and troubleshooting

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

## 8. Known gaps

- No turn timer.
- First-mover edge is about 66% in bot-vs-bot play.
- The shells picker can only be previewed through its own link.
- Session listing is one entry because the deployment runs one match.
