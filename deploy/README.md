# tanktok deployment

## What runs where

| Where | What | Port |
|---|---|---|
| LXC `tanktok` (Ubuntu 24.04) | `tanktok-game` — Python 3, stdlib only. Static pages **and** the `/game` WebSocket from one port. | `8090/tcp` (the only inbound port on the CT) |
| LXC `tanktok` | `tanktok-bridge` — Node ≥ 22.5. Talks to TikBox and to the game. Listens on **nothing**. | none (outbound only) |
| `web01` | nginx `tanktok.therealalexv.com` → `<CT>:8090`, TLS terminated there | `443/tcp` |
| `CT 146` | TikBox ingest (unchanged) | `443` |

The two ports that matter: **8090** on the CT (game, proxied) and **443** on web01 (public). The bridge publishes none.

Bridge dials out to `TIKBOX_WS_URL` (`wss://tikbox.vaninollc.com/ws`) and `GAME_WS_URL` (`ws://127.0.0.1:8090/game`).

## Files installed

```
/opt/tanktok/game/                      Python panel (tanktok:tanktok; ProtectSystem=strict keeps it read-only)
/opt/tanktok/bridge/                    Node bridge (same)
/opt/tanktok/vendor/terminaltanks/      the vendored game the panel imports
/opt/tanktok/tests/                     the Python suites, for a post-deploy run on the CT
/opt/tanktok/data/tanktok.db            SQLite ledger (tanktok:tanktok, the only writable path)
/opt/tanktok/deploy/                    this README + the nginx conf, for reference on the CT
/etc/tanktok/bridge.env                 0640 root:tanktok
/etc/tanktok/operator.token             0600 root:root
/etc/systemd/system/tanktok-{game,bridge}.service
```

`bridge.env` holds the bridge's settings and both socket secrets. It is read by
both services (`tanktok-game` loads it too, so the bridge token reaches the
server without a second file). `0640 root:tanktok`, so the bridge can read it:

```ini
# /etc/tanktok/bridge.env  — 0640 root:tanktok
TIKBOX_WS_URL=wss://tikbox.vaninollc.com/ws
TIKTOK_STREAM_ID=default
GAME_WS_URL=ws://127.0.0.1:8090/game
TANKTOK_DB=/opt/tanktok/data/tanktok.db

# Socket secrets. Generate once: openssl rand -hex 32
# Operator console token (the /control page). Also accepted from
# /etc/tanktok/operator.token, which wins when the env var is absent.
TANKTOK_OPERATOR_TOKEN=
# Bridge socket token. The bridge sends it as its first frame and the game
# accepts aim/power/fire from that socket only. Unset = the game logs
# "bridge: token auth disabled (dangerous)" and keeps the old open behaviour.
TANKTOK_BRIDGE_TOKEN=
```

| Var | Code default | Deployed value |
|---|---|---|
| `TIKBOX_WS_URL` | `wss://tikbox.vaninollc.com/ws` | same |
| `TIKTOK_STREAM_ID` | `*` (every stream) | `default` (the TikBox stream row id; `@therealalexv` emits `default`, so the handle would match nothing) |
| `GAME_WS_URL` | `ws://127.0.0.1:8090/game` | same |
| `TANKTOK_DB` | `<repo>/data/tanktok.db` (`config.mjs:25`) | `/opt/tanktok/data/tanktok.db` |
| `TANKTOK_OPERATOR_TOKEN` | none (`/etc/tanktok/operator.token` fallback) | generated secret |
| `TANKTOK_BRIDGE_TOKEN` | none → bridge auth **disabled** (dangerous) | generated secret |

There is no default for either token on purpose: a missing token must never mean
a guessable one. With `TANKTOK_BRIDGE_TOKEN` unset the game accepts `aim`,
`power` and `fire` from any socket, exactly as before the role split; that is
why it logs `bridge: token auth disabled (dangerous)` once at startup.

**Where the operator token lives:** `/etc/tanktok/operator.token`, 0600
root:root, generated once by `install.sh`, never overwritten.
`cat /etc/tanktok/operator.token` as root. `--operator-token` on the command
line still works but shows up in `ps`, so the env var or the file is preferred.
The bridge token has the same precedence: `--bridge-token`, then
`TANKTOK_BRIDGE_TOKEN`, then `/etc/tanktok/bridge.token`.

## Install (on the CT, as root)

```bash
# from a checkout of the repo on the CT, or after rsync-ing it over
sudo ./deploy/install.sh
```

It is idempotent: a second run with unchanged sources prints `nothing to do`. It never installs nginx, never issues a cert, and never touches web01.

**Ownership is part of the install.** `install.sh` finishes by setting every
copied tree (`game/`, `bridge/`, `vendor/`, `tests/`) to `tanktok:tanktok`, so a
re-run no longer leaves root-owned files behind. The units' `ProtectSystem=strict`
(plus `ReadWritePaths` on `data/` only) is what keeps the tree read-only to the
service, not the owner bits. No manual `chown` after a re-run.

## Logs

```bash
journalctl -u tanktok-game -f
journalctl -u tanktok-bridge -f
journalctl -u tanktok-game -u tanktok-bridge -n 100 --no-pager
```

## Restart one service

```bash
sudo systemctl restart tanktok-game      # bridge stays up; it reconnects on its own
sudo systemctl restart tanktok-bridge
```

`tanktok-bridge` is `Wants=tanktok-game`, not `Requires=`, on purpose: restarting the game must not stop the bridge.

## Verify from the CT

```bash
for p in /game /turn /roster /shells /rules /control; do
  printf '%-8s %s\n' "$p" "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8090$p)"
done
test "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8090/control)" = 200 && echo "/control 200"
```

Six 200s, and the last line prints `/control 200`. Then from any machine, after the vhost is live:

```bash
for p in /game /turn /roster /shells /rules /control /healthz; do
  printf '%-9s %s\n' "$p" "$(curl -s -o /dev/null -w '%{http_code}' https://tanktok.therealalexv.com$p)"
done
test "$(curl -s -o /dev/null -w '%{http_code}' https://tanktok.therealalexv.com/control)" = 200 && echo "external /control 200"
```

`/healthz` proxies the game's `/`, which is a real route (`wsserver.py:46`), so a probe cannot hit a missing path. A 502 means the game is down or bound to loopback only; check `systemctl status tanktok-game`.

## The one manual step on web01

`deploy/nginx-tanktok.conf` is never installed by `install.sh`. It already carries the live upstream (`10.100.0.44:8090`, CT 147) and the web01 TLS include, so copy it across unchanged, then:

```bash
scp deploy/nginx-tanktok.conf web01:/tmp/nginx-tanktok.conf
ssh web01 'sudo install -m 0644 /tmp/nginx-tanktok.conf /etc/nginx/sites-available/tanktok.therealalexv.com.conf &&
           sudo ln -sfn /etc/nginx/sites-available/tanktok.therealalexv.com.conf /etc/nginx/sites-enabled/tanktok.therealalexv.com.conf &&
           sudo nginx -t && sudo systemctl reload nginx'
```

The upstream is in one place: `upstream tanktok_game { server <CT-IP>:8090; }`. The cert (`/etc/letsencrypt/live/tanktok.therealalexv.com/`) must exist before `nginx -t` passes.

## Known gaps (not deployment bugs; fix in code)

1. **Operator and bridge auth are tokens, not addresses.** The game accepts `?op=<token>` or a first-frame `{"t":"auth","token":...}` for the operator, and `{"t":"auth","role":"bridge","token":...}` for the bridge, compared in constant time. Through nginx every peer is the CT gateway, so the token is the only identity that works. With no operator token set, loopback is still an operator (local dev); with no bridge token set, aim/power/fire stay open to every socket, as before.
2. **The game binds `0.0.0.0:8090` because the flag says so.** The CLI default is `127.0.0.1` (`game/tanktok/__main__.py:18`); the unit passes `--host 0.0.0.0` explicitly. Remove that flag and every proxied route becomes a 502.
3. **Node must be ≥ 22.5.** `bridge/store.mjs:5` imports `node:sqlite`. Ubuntu 24.04's apt `nodejs` is 18 — install a Node 22+ build first (`install.sh` refuses to run on an older node and does not install one). On node 22.x below 23.4 the flag `--experimental-sqlite` is also required; on 23.4+ it is not.
