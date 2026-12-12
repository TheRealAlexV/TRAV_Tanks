# Control API

The WebSocket seam an external bot uses to drive tanktok. Everything here is
implemented in `game/tanktok/wsserver.py` and `game/tanktok/protocol.py`; the
bridge's side of the ledger relay is in `bridge/index.mjs`. Line references are
to this revision.

If a behaviour is not in the code, it is not specified here. Ambiguities are
called out in [§8](#8-ambiguities-and-stale-comments).

## 1. Transport and auth

One TCP port (`8090` by default) serves both the static pages and the
WebSocket upgrade (`wsserver.py:8-15`):

| Path | Purpose |
|---|---|
| `GET /`, `/index.html`, `/game` | the field; `/game` is the WebSocket upgrade (`?portrait=1` or `?portrait=0` pins this client's render mode) |
| `GET /control` | operator console |
| `GET /control?format=json` (or `Accept: application/json`) | console session listing: names and opaque ids, each with a single-use ticket; **requires the proxy auth header**; never a token |
| `GET /renderer.js` | canvas renderer |
| `GET /m/hud.html`, `/m/players.html`, `/m/players-a.html`, `/m/players-b.html`, `/m/notice.html`, `/m/shells.html`, `/m/rules.html` | portrait panes; `players-a/b` are the one-team players pane (`players.html?team=a|b` is the same page) |

Static routes: `wsserver.py:83-96`. The upgrade is same-origin checked when the
client sends `Origin` (`wsserver.py:31-33`); a browser on another site cannot
open the socket through a viewer.

Every socket starts as `viewer` (`wsserver.py:105-113`). Roles are promoted by
an `auth` text frame:

```json
{"t":"auth","role":"bridge","token":"<bridge token>"}
{"t":"auth","token":"<operator token>"}
{"t":"auth","session":"<opaque session id>","ticket":"<single-use session ticket>"}
```

- Operator auth may also travel as `?op=<token>` on the upgrade URL
  (`wsserver.py:17-21,153-159`).
- The console picker claims a session with a ticket instead of a token. The
  listing is served only on `/control`, and a ticket is minted only when the
  request proves a signed-in session through the proxy auth header (see
  below). Each ticket is single use, expires after 90 s, and is bound to the
  process's one opaque session id. The operator token never reaches the page.
- Operator reply: `{"ok":true,"operator":true}` or `{"ok":false,"operator":false}`;
  the ticket path adds `"session":{"id","name"}`. Only names and ids are ever
  returned, never a secret.
- Bridge reply: `{"ok":true,"role":"bridge"}` or `{"ok":false,"role":"viewer"}`
  (`wsserver.py:1291-1301`).
- The bridge token is only checked for `role:"bridge"`; presenting it without
  that role does nothing.

### Session listing gate

`GET /control?format=json` mints a ticket only when the request carries a
non-empty `X-Auth-Request-Email` header, the header `oauth2-proxy` sets after a
successful login. With no header the server returns
`403 {"ok":false,"reason":"auth-required"}` and stores no ticket. It never
falls back to the peer address, to `Origin` being present or absent, to any
`X-Forwarded-*` header, or to a query parameter for this decision.

The vhost **must strip any inbound `X-Auth-Request-*` header before adding its
own**, otherwise a client can forge it. With oauth2-proxy this is the normal
`proxy_set_header` replacement:

```nginx
proxy_set_header X-Auth-Request-Email "";
proxy_set_header X-Auth-Request-User  "";
auth_request /oauth2/auth;
auth_request_set $auth_email $upstream_http_x_auth_request_email;
auth_request_set $auth_user  $upstream_http_x_auth_request_user;
proxy_set_header X-Auth-Request-Email $auth_email;
proxy_set_header X-Auth-Request-User  $auth_user;
```

`proxy_set_header` replaces a client-supplied header instead of appending to
it. The application cannot tell a proxy-set header from a forged one, so this
stripping is the vhost's job, not a check the app can perform.

On web01 that gate lives in the `tanktok.vaninollc.com` server block (vhost
file `/etc/nginx/sites-available/tanktok-vhosts`, no `.conf` suffix).
`tanktok.therealalexv.com` serves the same origin and the same public paths,
but its `location = /control` is a single `301` to the canonical host and has
no `auth_request` at all. That asymmetry is required, not an omission: the
shared oauth2-proxy session cookie is `Domain=vaninollc.com`, so a browser on
the legacy name never sends it and a login gate there can only loop between
Google and the redirect.

The token paths are independent of this gate and keep working with no header
and no browser session: `?op=<token>` on the upgrade and
`{"t":"auth","token":"<operator token>"}` both authenticate automation.

Token sources, first hit wins (`game/tanktok/operator.py:9-14,32-37`):

| Token | Sources |
|---|---|
| operator | `--operator-token`, `TANKTOK_OPERATOR_TOKEN`, first line of `/etc/tanktok/operator.token` (`TANKTOK_OPERATOR_TOKEN_FILE` overrides) |
| bridge | `--bridge-token`, `TANKTOK_BRIDGE_TOKEN`, first line of `/etc/tanktok/bridge.token` (`TANKTOK_BRIDGE_TOKEN_FILE` overrides) |

No token configured means **no role exists**. There is no address fallback and
no fail-open branch: an unconfigured bridge token does not make viewers
controllers (`wsserver.py:23-29,1309-1315`).

Only one bridge socket is remembered at a time (`self.bridge`, set at
`wsserver.py:1296`). A second bridge auth replaces the pointer; nothing kicks
the old socket.

## 2. Roles and permissions

| Role | Can read frames | Can steer (`aim`/`power`/`fire`) | Can `unseat` | `overlay`/`effect` | Operator verbs | Ledger relay |
|---|---|---|---|---|---|---|
| `viewer` | yes | no | no | no | no | no |
| `bridge` | yes | yes | yes | yes | no | receives them |
| `operator` | yes | yes | yes | yes | yes | yes |

- Steering is gated by `_may_control`: `operator` or `bridge` only
  (`wsserver.py:1309-1315,1245-1252`).
- A **viewer socket is read-only.** It may receive frames and request `state`,
  but it cannot send `aim`/`power`/`fire`/`unseat`, publish `overlay`/`effect`,
  or issue operator or ledger verbs. Steering therefore always comes from an
  `operator` or `bridge` socket; chat-driven steering reaches the game through
  the bridge, which sends these commands on the seated player's behalf.
- `overlay` and `effect` are the only two operator commands a bridge may send;
  every other operator verb is operator-only (`wsserver.py:1227-1233`).
- Ledger commands are accepted from an operator and relayed to the bridge; a
  viewer sending one gets the same refusal path as any operator command.
- `takeover <i>` locks one tank to the operator socket that set it
  (`wsserver.py:1377-1384`). While set:
  - a non-operator socket is **logged** as `"takeover"` (`wsserver.py:1626-1627`);
    the client never receives that word: its ack is one of the wire reasons in
    §7;
  - an operator steering a different tank is **logged** as `"takeover-other"`
    (`wsserver.py:1628-1630`); again the ack is a wire reason, not this string;
  - `takeover` is cleared by `release`, by a mode switch
    (`wsserver.py:1510-1511`), and by the start of any new match
    (`wsserver.py:469-475`).
- `control_result` is accepted only from the bridge (`wsserver.py:1219-1224`).

## 3. Server → client frames

All server frames are binary. Byte 0 is the message type
(`protocol.py:3-25`).

### `0x01` FULL

```
[0x01][cols: u8][rows: u8][cell records...]
```

The whole grid, one 14-byte record per cell (`protocol.py:104-109`). Sent first
on every connection and after a grid resize (`wsserver.py:35-38,444-464`). A
portrait client gets the same records cropped to the battlefield band with
text glyphs blanked to spaces (`wsserver.py:413-420`, `protocol.py:141-172`);
its header carries the cropped height, not the full grid height.

### `0x02` DELTA

```
[0x02][cell records...]
```

Only changed cells, never empty (`protocol.py:174-180`). Chrome-only deltas that
vanish under the portrait crop are not sent to that client
(`wsserver.py:432-442`).

### `0x03` STATE

```
[0x03][UTF-8 JSON]
```

Sent at 4 Hz and whenever the JSON changes (`wsserver.py:69,836-856`). One
`event` is attached at most once (`wsserver.py:847-852`).

### Cell record

Little endian `<HHI6B`, 14 bytes (`protocol.py:27-33,60-61`):

| Offset | Type | Field |
|---|---|---|
| 0 | u16 | `x` column |
| 2 | u16 | `y` row |
| 4 | u32 | `cp` Unicode codepoint |
| 8 | 3×u8 | `fg` R,G,B |
| 11 | 3×u8 | `bg` R,G,B |

## 4. State JSON

The base shape comes from `Arena.state()` (`arena.py:219-253`); the server adds
its own keys (`wsserver.py:778-816`); the bridge's `overlay` payload is merged
on top (`wsserver.py:781-782`, built at `bridge/index.mjs:575-668`).

| Key | Type | Meaning |
|---|---|---|
| `mode` | `"two"` \| `"single"` | match mode (`arena.py:228`) |
| `phase` | string | the battle's `Phase` name: `INTRO`, `AIMING`, `AI_THINKING`, `FLIGHT`, `IMPACT`, `SETTLE`, `DESTRUCTION`, `BLESSING` (`vendor/terminaltanks/tanks/ui/hud.py:11-19`), or the synthesized `RESULT`/`INTERLUDE` outside a battle (`arena.py:222-226`) |
| `turn` | int | tank index the game is acting on (`arena.py:229`) |
| `round` | int | round number (`arena.py:230`) |
| `wins` | `[int,int]` | per-team round wins (`arena.py:231`) |
| `finished` | bool | match over (`arena.py:232`) |
| `sim` | `{enabled, fake_viewers}` | simulator arming state: `enabled` is always `true`, `fake_viewers` is the count of `sim-*` ids on the roster (unconditional in `wsserver.py`, the two-field block before the pause flag) |
| `paused` | bool | server pause flag; server-owned, overlay cannot forge it (`wsserver.py:799`) |
| `likesToNextSpecial` | int | present but always `0`: the base game has no such counter (`arena.py:233`). The bridge keeps its own like counter but does not publish this key. |
| `tanks` | array | `{index, team, hp, max_hp, alive, ammo, charge}` (`arena.py:234-245`) |
| `wind` | int | signed whole units; **omitted between rounds** (`arena.py:245-247`) |
| `map` | string | map name (`arena.py:248`) |
| `selected_shell` | object | `{n, name}`; only while a battle scene is on top (`arena.py:249-252`) |
| `bots` | array of bool | per tank, whether the server's bot holds it (`wsserver.py:800`) |
| `layout` | object | always present (`wsserver.py:772-776,801-804`) |
| `rules` | array of strings | operator-owned rules ticker in display order; `[]` means no rules; persisted in `rules.json` and loaded at startup (`wsserver.py:_rules_command`) |
| `pricing` | `{mode}` | which economy is live: `"normal"` bills the real gift price, `"flat1"` is the operator's **test economy** (every gift banks one coin). Always present; the bridge owns the mode and its persisted file (`pricing.json`), so a restart keeps it. |
| `event` | object | `{kind,text,team,id,ms}`, at most one, omitted when none (`arena.py:128-138`, `wsserver.py:847-852`) |
| `viewers` | array | from the bridge: `{name,id,team,credits,coins,follower,bot,up}` (`bridge/index.mjs:589-606`). If a frame lacks `coins`, the server fills it from `credits` (`wsserver.py:786-796`). |
| `now` | int | bridge epoch ms, for clock offset (`bridge/index.mjs:579`) |
| `ffa` | bool | Free For All mode (`bridge/index.mjs:583`) |
| `currency` | `"coins"` \| `"likes"` | what `credits` counts (`bridge/index.mjs:584`) |
| `notice` | object \| null | `{for,text}` transient public line (`bridge/index.mjs:585-587`) |
| `turn_viewer` | object \| null | `{name,id,team,credits,follower,bot}` plus optional `aim`, `power` (`bridge/index.mjs:608-626`) |
| `turn_ends_at` | int \| null | absolute epoch ms deadline (`bridge/index.mjs:628-643`) |
| `turn_seconds` | number \| null | snapshot seconds left, older readers only (`bridge/index.mjs:633-642`) |
| `turn_total` | number \| null | turn length in seconds, 30 + Roses, capped 60 (`bridge/index.mjs:636-642`) |
| `shell_menu` | object \| null | `{viewer,gifter,team,seconds,total,page,shells:[{n,key,name}]}` (`bridge/index.mjs:645-665`) |

`event.kind` is the arena event bus's name and is an open string, not an enum.
Known producers include `intro`, `banner`, `shell`, `hit` and `notice`
(`arena.py:128-138`). `event.id` increments per occurrence and is intended for
client-side dedupe (`wsserver.py:849-851`).

`layout` (`wsserver.py:128-131,772-776`):

```json
{"force": false, "portrait": false,
 "panes": {"hud": true, "players": true, "notice": true, "shells": true, "rules": true}}
```

`panes` controls which portrait panes an OBS source shows. It is panel state;
the server never arranges OBS scenes itself.

`diag` is the newest 50 diag events the server has accepted from the bridge
(`wsserver.py` `state_payload`, ring buffer of 2000). It is a safety net for a
console that missed a live push, not the primary path: every accepted event is
also pushed immediately as its own text frame (see §5). The same frame carries
`diag_stream`:

```json
{"id": "default",
 "observed": [{"stream": "account-a", "lastTs": 1700000000123, "count": 17}]}
```

`id` is the stream the operator last selected. `observed` is derived from the
ring buffer — per stream, the newest `ts` seen and how many events — so the
console can show which account is actually producing events regardless of what
was selected.

## 5. Client → server commands

Every command is one UTF-8 JSON text frame. Parsing is bounded: >64 KiB or
nesting deeper than 32 is not a command (`protocol.py:65-95`). A malformed frame
drops that client only (`wsserver.py:1205-1211`).

### Common and steering

| Command | Fields | Who | Reply |
|---|---|---|---|
| `auth` | `role?`, `token` | any | `{ok, operator}` or `{ok, role}` |
| `state` | — | any | one immediate `0x03` binary frame (`wsserver.py:1235-1236`) |
| `aim` | `i` (tank index), `a` (angle) | operator, bridge | `{ok, cmd:"aim", i}` or refusal (`wsserver.py:1245-1263`) |
| `power` | `i`, `p` (power) | operator, bridge | `{ok, cmd:"power", i}` or refusal |
| `fire` | `i`, `nonce?` | operator, bridge | `{ok, cmd:"fire", i}` or refusal |
| `unseat` | `i` | operator, bridge | `{ok, cmd:"unseat", i}` (`wsserver.py:1264-1271`) |

- `i` is the **tank index from `tanks[]`**, not the team (`protocol.py:47`).
- `aim` stores the angle and keeps the stored power; `power` keeps the angle
  (`protocol.py:37-39`). The server keeps the last accepted pair per tank
  (`wsserver.py:1644-1650`).
- Angle is **clamped**, not refused: the server pins `a` to `2..178` and `p` to
  `1..100` (`_clamp`, `wsserver.py:1646-1647,1662-1668`). An out-of-range value
  is accepted, clamped, and reported in the following state frames; the reply
  is `{ok:true}`. A client should expect a clamped accept, never an error. The
  chat grammar uses `10..100` power (`operator.py:39-40`); the raw command is
  wider.
- `nonce` is **optional and advisory, reserved for client use**. `protocol.py:39`
  marks it optional and `_control` never reads it, so the server accepts a
  missing or non-string nonce. It is not a replay guard, idempotency key or
  duplicate-shot defence; do not build protection on it. It exists for
  client-side correlation only (`protocol.py:39`, `bridge/turn.mjs:452-454`).
- A steering command is **not queued**. It succeeds only while the named tank is
  the current tank and the phase is `AIMING` (`wsserver.py:1634-1642`).
- Accepted steering benches that tank's bot for the rest of the turn
  (`wsserver.py:551-563,1262`).

### Operator verbs

| Command | Fields | Reply (on success) | Notes |
|---|---|---|---|
| `pause` | — | `{ok:true, paused:true}` | stops stepping (`wsserver.py:1371-1373`) |
| `resume` | — | `{ok:true, paused:false}` | (`wsserver.py:1374-1376`) |
| `takeover` | `i` | `{ok:true, takeover:i}` | locks the tank; bad/missing index → `bad-args` (`wsserver.py:1377-1384`) |
| `release` | — | `{ok:true, takeover:null}` | (`wsserver.py:1385-1388`) |
| `inject` | `text`, and `i` or `team` | `{ok:true, index, applied:[...], parsed:{...}}` | parses the chat grammar and applies aim/power/fire (`wsserver.py:1474-1493`) |
| `mode` | `value:"single"\|"two"` | `{ok:true, mode, restarted:true}` | refused mid-round (`wsserver.py:1500-1512`) |
| `layout` | `force?`, `portrait?`, `panes?` | `{ok:true, cmd:"layout", layout:{...}}` | merges; unknown pane ids ignored; a non-boolean refuses the whole command (`wsserver.py:1398-1434`) |
| `rules` | `list?` | `{t:"rules", ok:true, count:N}` after a replace; `{t:"rules", ok:true, list:[...]}` for a read | operator-only; replaces the whole list, never partially; validation `bad-field:list` refuses everything (see below) |
| `diag` | `id?`, `limit?`, `before?`, `since?`, `kinds?`, `q?`, `user?` | `{t:"diag", id, ok:true, events:[...], nextBefore, count}` or `{t:"diag", id, ok:false, reason:"no-history"}` | operator-only history query (see §5 Diagnostics) |
| `stream` | `id` | relayed to the bridge, whose `{t:"stream", ok, id, reason?}` answer comes back to every operator | operator-only; selects which bridge account feeds diag |
| `pricing` | `mode:"normal"\|"flat1"` | relayed to the bridge; its `{t:"pricing", ok, mode}` answer reaches every operator | operator-only; invalid mode refuses with `bad-field:mode` and changes nothing |

`inject` selects its tank by `i`, else `team` (0/1), else the operator's
takeover, else the current turn (`wsserver.py:1437-1472`).

`rules` is the operator-owned ticker. `{"t":"rules"}` with no `list` is a read
and answers the current list. `{"t":"rules","list":[...]}` replaces the whole
list: every entry must be a string, trimmed, 1–120 characters after trim, at
most 50 entries; an empty list is legal and clears the ticker. Any bad entry
(even one among good ones) refuses the entire command with
`{"t":"rules","ok":false,"reason":"bad-field:list"}` and changes nothing; the
server log names the offending index but never echoes the contents. A replace
logs one line, `rules updated count=N`, and is written atomically to
`/opt/tanktok/data/rules.json` (`TANKTOK_RULES_FILE` overrides the path). The
file is read at startup; when it is missing the default list is the wording
`web/m/rules-data.js` already shows. Only an operator may send `rules`; a
viewer or bridge socket gets the standard `refused-auth`.

`layout.portrait` is the **default** render mode for clients that did not put
`?portrait` on the URL; a client flag outranks it (`wsserver.py:380-384`). The
arena itself stays in one landscape world.

### Overlay and effects

| Command | Fields | Who | Reply |
|---|---|---|---|
| `overlay` | `data` (object) | operator, bridge | none; merged into every `0x03` (`wsserver.py:1237-1241`) |
| `effect` | `kind` + args | operator, bridge | text JSON from the effect (`wsserver.py:1242-1244,1514-1542`) |

`overlay.data` is sticky: silence never clears it. A match end/restart or an
operator reset clears it (`wsserver.py:246-249,765-770`). Sending
`{"t":"overlay","data":{"shell_menu":null}}` removes just that overlay key.

`effect` kinds (`wsserver.py:1514-1542`):

| `kind` | Fields | Success reply |
|---|---|---|
| `heal` | `i`, `amount?` (default 1) | `{ok:true, healed, hp, max_hp, reason:""}` (`effects.py:104-128`) |
| `shell` | `i`, `key` | `{ok:true, key, previous, name, reason:""}` (`effects.py:131-155`) |
| `special` | — | Special Round result (`effects.py` `special_round`) |

Effect refusals carry a `reason` such as `no-scene`, `finished`, `no-tank`,
`destroyed`, `full`, `bad-amount`, `unknown-key` (`effects.py:104-155`).

For `shell`, the numbered slot `n` is read from the **currently open**
`shell_menu` overlay entry; without one it defaults to `1`
(`wsserver.py:1529-1537`).

### Relayed ledger commands

These are accepted from an operator, forwarded to the bridge, executed there,
and answered to the operator when the bridge replies (`wsserver.py:1272-1273,
1317-1355`). The game does not own the ledger.

| Command | Fields | Bridge behaviour |
|---|---|---|
| `seat` | `user` (or `user_id`), `team?` (`"A"`/`"B"`/`0`/`1`) | joins the smaller team, then moves to `team` if given (`bridge/index.mjs:370-377`) |
| `kick` | `user` | unseats; coins stay banked (`bridge/index.mjs:379-385`) |
| `credits` | `user`, `amount` (or `add`/`coins`), `mode:"add"\|"set"` | sets or adds coin balance (`bridge/index.mjs:387-402`) |
| `reset` | `scope:"ledger"\|"likes"\|"all"` (default `ledger`) | wipes balances and clears the live turn (`bridge/index.mjs:404-435`) |
| `ffa` | `on?` (omitted flips) | toggles Free For All and the turn currency (`bridge/index.mjs:437-446`) |

Game-side envelope to the bridge: `{"t":"control","id":n,"cmd":...,...}`.
Bridge answer: `{"t":"control_result","id":n,"ok":bool,"detail":{...}}`
(`bridge/index.mjs:451-456`; `wsserver.py:1337-1352`). The operator never sees
the internal `id`; its reply is `{ok, cmd, detail?}`. With no bridge connected
the relay fails immediately with `{"ok":false,"reason":"no-bridge","cmd":...}`.

### Diagnostics (`diag`)

Two directions share the `diag` verb; they are distinguishable by `ev`.

**Bridge → server, live event.** The bridge sends one frame per user action:

```json
{"t":"diag","ev":{"id":"a1","ts":1700000000123,"kind":"gift","stream":"account-a",
                  "user":{"id":"12345","name":"Marcus"},"detail":{"gift":"rose"},
                  "outcome":"applied","reason":""}}
```

`kind` is one of `gift chat like follow join share subscribe unknown`;
`outcome` one of `applied ignored refused none`. Validation is deliberately
loose: unknown `kind`/`outcome` coerce to `unknown`/`none`, missing fields
default, and a frame whose `ev` is not an object is counted and dropped. A
malformed frame never closes the bridge socket and is never logged beyond that
count. The server keeps the newest 2000 events in memory and forwards every
accepted one immediately:

```json
{"t":"diag","ev":{...},"live":true}
```

That push goes to operator sockets only — never a viewer, never the bridge.

**Operator → server, history query.** The bridge also persists events in its
sqlite database (`TANKTOK_DB`, default `/opt/tanktok/data/tanktok.db`), table
`events`. The server reads it **read-only** (`file:…?mode=ro`), so it can never
write the bridge's ledger:

```json
{"t":"diag","id":"q1","limit":200,"before":1700000000000,
 "kinds":["gift","chat"],"q":"marcus","user":"12345","since":0}
```

```json
{"t":"diag","id":"q1","ok":true,"events":[...],"nextBefore":1699999990000,"count":200}
```

- `limit` is clamped to 1–500 (default 100). `events` are ordered
  `ts DESC, id DESC`.
- `kinds` filters `kind`; `since`/`before` are ms bounds on `ts`
  (`ts >= since`, `ts < before`); `user` matches `user_id` exactly; `q` matches
  `user_name` or the `detail` JSON text, case-insensitively.
- `nextBefore` is the `ts` to pass as `before` for the next, older page, or
  `null` when this page reached the end.
- A missing, locked or unreadable database is not an error:
  `{"t":"diag","id":"q1","ok":false,"reason":"no-history"}`.
- The table is capped by the bridge at the newest 50,000 rows and 7 days
  (`EVENT_MAX`/`EVENT_TTL_MS` in `bridge/store.mjs`), whichever is hit first, so
  an old event can be absent because it was trimmed, not because it never came.

Both forms are operator-only; a viewer or bridge socket gets the usual
`{"ok":false,"reason":"refused-auth","cmd":"diag"}`.

### Stream selection (`stream`)

```json
{"t":"stream","id":"account-a"}
```

The server relays it to the bridge unchanged and remembers the id. The bridge
answers `{"t":"stream","ok":true|false,"id":"…","reason":"…"}`, and that answer
is forwarded to every operator socket. The remembered id appears in the state
frame as `diag_stream.id`, next to the ring-buffer's `observed` per-stream tail
(§4). The bridge persists the selection too, so a restart resumes the same
account. Viewer and bridge sockets are refused (`refused-auth`).

### Pricing mode (`pricing`)

```json
{"t":"pricing","mode":"flat1"}
```

`normal` (the default) bills the real gift price. `flat1` is a **test
economy**: every gift banks as a 1-coin gift, so an owner can exercise Money Gun
(500), Future Encounter (1500) and every cheap gift on a live stream without
minting a 500-coin balance. Only the coins→turns rate is flattened:

| Gift | In `flat1` |
|---|---|
| Rose (1), Heart Me (1) | unchanged (already one coin) |
| Money Gun (500) | still heals the gifter's team; banks the turn credit of a 1-coin gift, not 166 |
| Future Encounter (1500) | still steals a turn; its purchase gate still reads the **real** 1000-coin price |
| 90–199 coin gift | still opens the shell menu: the band reads the **real** price |
| 1000-likes Special Round | unchanged (likes, not coins) |

The server validates `mode` and relays to the bridge, which owns the ledger,
writes the mode to `/opt/tanktok/data/pricing.json` (`TANKTOK_PRICING_FILE`
overrides the path) and answers `{"t":"pricing","ok":true,"mode":"flat1"}`.
That answer is forwarded to every operator socket, the change is logged once
(`pricing mode=flat1`), and every `0x03` thereafter carries
`pricing:{"mode":"flat1"}`. The bridge re-announces the persisted mode on every
game connect, so a bridge restart keeps it without an operator touching it.

**Safety rail.** While `flat1` is active the bridge marks every charge log line
(`charge ... pricing=flat1`, and the ledger's own gift/purchase/refund lines) and
every diag row (`detail.pricing:"flat1"`), so the Activity feed and the ledger
log can never show a flat1 charge as a real one.

A viewer or bridge socket is refused (`refused-auth`); an unknown mode is
refused with `{"t":"pricing","ok":false,"reason":"bad-field:mode"}` and changes
nothing.

## 6. Worked examples

### 6.1 Seat a player, then fire at 45° / 70 power

Connect to `ws://<host>:8090/game` and authenticate as operator. Every frame
below is text; the replies are text JSON unless noted. The socket doing the
steering is the **operator**, acting for the seated viewer whose tank is on
turn. That player's own socket is a read-only viewer (§2) and cannot send the
steering frames below; in chat-driven play the **bridge** is the socket that
translates a viewer's chat into these `aim`/`power`/`fire` commands.

```json
→ {"t":"auth","token":"dev"}
← {"ok":true,"operator":true}

→ {"t":"seat","user":"123","team":"A"}
← {"ok":true,"cmd":"seat","detail":{"user":"123","team":"A"}}
```

Seating is a ledger action, not a game action. Now wait for the game to be
`AIMING` on team A's tank. Read `tanks[]` from any `0x03` frame (or send
`{"t":"state"}` for one immediately) and use that tank's `index`; the usual
values are `0` for team A and `1` for team B.

```json
→ {"t":"aim","i":0,"a":45}
← {"ok":true,"cmd":"aim","i":0}

→ {"t":"power","i":0,"p":70}
← {"ok":true,"cmd":"power","i":0}

→ {"t":"fire","i":0,"nonce":"shot-1"}
← {"ok":true,"cmd":"fire","i":0}
```

If any of the three returns `ok:false`, `reason` is one of the wire values in
§7: `paused` (the match is not stepping), `finished` (the match is over),
`not-aiming` (the phase is not `AIMING`) or `not-your-turn` (the phase is
`AIMING` on a different tank). `takeover` is **not** a wire reason; the internal
takeover check only writes the server log, and the client still gets one of
those four (§7).

### 6.2 Open a shell picker and load a shell

The picker is an overlay object; loading is an `effect`. Both are operator or
bridge commands, so a viewer cannot do this directly (the bridge does it for
them when a gift opens the menu).

Open the picker by publishing a `shell_menu`:

```json
→ {"t":"overlay","data":{"shell_menu":{
    "viewer":"123","gifter":"alex","team":0,
    "seconds":20,"total":20,"page":1,
    "shells":[
      {"n":1,"key":"foxfire","name":"FOXFIRE"},
      {"n":2,"key":"paradox","name":"PARADOX"}
    ]}}}
```

The panes now render it, and the next `0x03` carries the same `shell_menu`.
Load one shell for tank `0`:

```json
→ {"t":"effect","kind":"shell","i":0,"key":"foxfire"}
← {"ok":true,"key":"foxfire","previous":"standard","name":"FOXFIRE","reason":""}
```

The game records the menu slot (`n`) for that tank and `selected_shell` in the
next state becomes `{"n":1,"name":"FOXFIRE"}` (`wsserver.py:1529-1538`,
`arena.py:249-252`). Close the picker with:

```json
→ {"t":"overlay","data":{"shell_menu":null}}
```

## 7. Refusals and errors

A refusal is a text JSON object. Steering refusals also carry the game's own
`phase` and `turn` so the caller can compare them with its last state frame
(`wsserver.py:1544-1567`).

### 7.1 Reasons that reach a client

These are the only values a socket can receive as `reason`:

| `reason` | Where | Meaning |
|---|---|---|
| `refused-role` | `aim`/`power`/`fire`/`unseat` from a viewer; `control_result` from a non-bridge (`wsserver.py:1221-1222,1248-1251,1265-1267`) | the socket has no role that may do this |
| `refused-auth` | operator verb from a non-operator (`wsserver.py:1231-1232`) | not the operator |
| `no-bridge` | relayed ledger command (`wsserver.py:1323-1324`) | no bridge socket is connected |
| `bad-field:mode` | `pricing` with an unknown mode | not `normal` or `flat1`; nothing changed |
| `paused` | steering refusal summary (`wsserver.py:1558-1559`) | the match is not stepping |
| `finished` | steering refusal summary (`wsserver.py:1560-1561`) | match is over |
| `not-aiming` | steering refusal summary (`wsserver.py:1562-1563`) | phase is not `AIMING` |
| `not-your-turn` | steering refusal summary (`wsserver.py:1564-1565`) | phase is `AIMING` on another tank |
| `bad-args` | `takeover`, `inject`, `layout`, `effect` (`wsserver.py:1379-1380,1477-1480,1408-1426,1516-1528`) | missing or wrong-typed field |
| `bad-text` | `inject` (`wsserver.py:1476-1477`) | the chat text parsed to nothing |
| `bad-mode` | `mode` (`wsserver.py:1502-1503`) | value is not `single` or `two` |
| `bad-field:list` | `rules` replace (`wsserver.py:_rules_command`) | `list` is not an array of 1–120-char strings, or has more than 50 entries; nothing is applied |
| `persist-failed` | `rules` replace (`wsserver.py:_rules_command`) | the atomic write of `rules.json` failed; nothing is applied |
| `round-in-progress` | `mode` (`wsserver.py:1504-1505`) | cannot switch while a round is live |
| `start-failed: <msg>` | `mode` (`wsserver.py:1508-1509`) | the new match failed to start |
| `unknown-command` | any operator verb routed through `_operate` (`wsserver.py:1396`) | verb is not implemented |
| `unknown-kind: <k>` | `effect` (`wsserver.py:1541-1542`) | effect kind is not `heal`, `shell` or `special` |
| `no-scene` / `finished` / `no-tank` / `destroyed` / `full` / `bad-amount` / `unknown-key` | effect replies (`effects.py:104-155`) | the game refused the effect; see §4 |
| `missing user` / `unknown user` / `unknown scope <s>` | bridge `detail.reason` (`bridge/index.mjs:371-407`) | ledger command had no user or a bad reset scope |

For a failed `aim`/`power`/`fire`, the ack is built by `_control_refusal` from
the game state (`wsserver.py:1544-1567,1257-1263`) and is always one of
`paused`, `finished`, `not-aiming` or `not-your-turn` (or `refused-role` when
the role gate rejects the socket first). It does not echo the internal reason
that `_control` logged; do not expect a one-to-one mapping.

### 7.2 Server-log-only steering reasons

`_control` reports its own reason through `_refuse_control`, which writes to
the server log (`wsserver.py:1590-1615`). These strings never appear in a
client ack:

| Log `reason` | Where |
|---|---|
| `bad-index` | `i` is missing or not an int (`wsserver.py:1620-1621`) |
| `takeover` | steering by a non-operator while an operator holds that tank (`wsserver.py:1626-1627`) |
| `takeover-other` | operator steering a different tank during takeover (`wsserver.py:1628-1630`) |
| `no-battle` | no battle scene is live (`wsserver.py:1632-1633`) |
| `not-remote` | the game does not treat that tank as externally driven (`wsserver.py:1641-1642`) |
| `error: <msg>` | the game raised while checking control (`wsserver.py:1643`) |

The mapping above is why the wire and the log can disagree: a missing `i`
logs `bad-index` but the ack is whatever `_control_refusal` computes from the
state, and an `i` for the wrong tank logs `not-aiming` while the ack is
`not-your-turn`.

A malformed JSON frame, invalid UTF-8, or a frame over 64 KiB drops the client
(`wsserver.py:1205-1211`, `protocol.py:65-95`); it is not a cited refusal.

## 8. Ambiguities and stale comments

- **Viewer steering.** The comment block at `wsserver.py:119-123` says ordinary
  viewers may aim/power/fire the current tank. The implemented role model does
  not: `_may_control` admits only `operator` and `bridge` (`wsserver.py:1309-1315`),
  and steering refused with `refused-role` otherwise. Treat the code as the
  contract; the comment is stale.
- **`unseat` has no `reason` on refusal.** It returns `{"ok":false,"cmd":"unseat","i":i}`
  when `_unseat` returns false (`wsserver.py:1270-1271`), which happens for a
  bad index or when an operator takeover owns that tank (`wsserver.py:608-611`).
  The two cases are not distinguished.
- **`fire` without a prior aim/power** uses the values already stored for that
  tank (`wsserver.py:1644-1650`); the starting values are the tank's current
  angle/power. No separate "unset" error exists.
- **`likesToNextSpecial` is always 0** from the game (`arena.py:233`); the
  bridge's like counter is internal and not published under this key. Do not
  rely on it.
- **`takeover` is not per-socket except for the owner check on steering.** The
  owner socket is stored (`wsserver.py:1382`) but `release` from any operator
  clears it (`wsserver.py:1385-1388`).

## 9. Contract tests

`tests/m20_control_api.py` pins the semantics above against a real server on a
throwaway port and the real Node bridge. It covers, as separate PASS/FAIL lines:

- auth before `auth` and after a wrong token is refused without touching state;
- a viewer's ledger verbs are refused, a bridge cannot `seat`, an operator
  `seat` reaches the bridge and the roster;
- only `operator`/`bridge` steer; the seated player's turn is driven by the
  operator/bridge on their behalf, never by a viewer socket;
- an out-of-range `aim` is **clamped to 2..178** and accepted, and `fire`
  ignores `nonce`;
- a real steering refusal (`paused`) is reported as `paused` on the wire and
  leaves the match running;
- `effect kind=shell`, `layout` merge/refusal, and the 120x33 / 120x27 frame
  headers;
- `rules`: an operator replace lands in the next `0x03` frame, a viewer is
  refused, every invalid shape (`bad-field:list`) changes nothing, and a fresh
  server process reloads the list from `TANKTOK_RULES_FILE`;
- `diag`/`stream`: a bridge diag frame reaches an operator socket and not a
  viewer, a malformed one is dropped without closing the bridge, the history
  query honours `kinds`/`q`/`user`/`since`/`before`/`limit`/`nextBefore` against
  a seeded sqlite, a missing database answers `no-history`, a viewer is
  refused, and a `stream` selection round-trips and shows in `diag_stream`.

Run it before changing any of these semantics; a change to a refusal verb,
role gating, the clamp or nonce handling fails loudly:

```
timeout 120 python3 tests/m20_control_api.py < /dev/null
```
