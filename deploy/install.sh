#!/usr/bin/env bash
# =============================================================================
# tanktok — CT installer. Idempotent: a second run with no source change prints
# "already up to date" and touches nothing.
#
# WHAT IT DOES
#   1. creates the unprivileged `tanktok` user
#   2. creates /opt/tanktok{,/data,/deploy} and /etc/tanktok
#   3. copies game/, bridge/, vendor/ and tests/ into /opt/tanktok
#   4. creates bridge.env (never overwrites) and operator.token (never overwrites)
#   5. installs the two units, daemon-reloads, enables and restarts both
#   6. prints the resulting status
#
# WHAT IT DOES NOT DO
#   No nginx, no certbot, nothing on web01. nginx-tanktok.conf is copied to
#   web01 by hand — see the last section of deploy/README.md.
#
# Usage: sudo ./deploy/install.sh [--source <repo dir>]
# =============================================================================
set -euo pipefail

SERVICE_USER=tanktok
PREFIX=/opt/tanktok
CONF_DIR=/etc/tanktok
GAME_PORT=8090

SRC="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
while [ $# -gt 0 ]; do
    case "$1" in
        --source) SRC="$(cd -- "$2" && pwd)"; shift 2 ;;
        -h|--help) sed -n '2,20p' "${BASH_SOURCE[0]}"; exit 0 ;;
        *) echo "install.sh: unknown argument: $1" >&2; exit 2 ;;
    esac
done

die() { echo "install.sh: $*" >&2; exit 1; }
say() { echo "==> $*"; }

[ "$(id -u)" -eq 0 ] || die "must run as root (sudo ./deploy/install.sh)"
[ -f "$SRC/game/tanktok/__main__.py" ] || die "$SRC is not the tanktok repo (no game/tanktok/__main__.py)"
[ -f "$SRC/bridge/index.mjs" ] || die "$SRC is not the tanktok repo (no bridge/index.mjs)"
command -v systemctl >/dev/null || die "systemd is required"

# --- preflight: node must be able to open node:sqlite (bridge/store.mjs:5) ----
if ! command -v node >/dev/null; then
    die "node is not installed. tanktok-bridge needs Node >= 22.5 (node:sqlite). Nothing is installed automatically: provision it on the CT, then re-run."
fi
node_major="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
if [ "$node_major" -lt 22 ]; then
    die "node $(node -v) is too old. tanktok-bridge needs Node >= 22.5 (node:sqlite)."
fi
if ! command -v python3 >/dev/null; then
    die "python3 is not installed"
fi

# The units exec /usr/bin/node. An nvm or /usr/local install leaves that missing,
# which fails the unit with "Command /usr/bin/node is not executable".
if [ ! -e /usr/bin/node ]; then
    node_bin="$(command -v node)"
    say "linking $node_bin -> /usr/bin/node"
    ln -sfn "$node_bin" /usr/bin/node
fi

# --- idempotency stamp -------------------------------------------------------
stamp_file="$PREFIX/.deploy-stamp"
stamp="$(
    {
        find "$SRC/game" "$SRC/bridge" "$SRC/vendor" "$SRC/tests" -type f \
            -not -path '*/__pycache__/*' -not -path '*/node_modules/*' \
            -not -path '*/.git/*' -not -name '*.pyc' -print0 |
            sort -z | xargs -0 sha256sum
        sha256sum "$SRC/deploy/tanktok-game.service" \
                  "$SRC/deploy/tanktok-bridge.service" \
                  "$SRC/deploy/install.sh"
    } | sha256sum | cut -d' ' -f1
)"

if [ -f "$stamp_file" ] && [ "$(cat "$stamp_file")" = "$stamp" ] \
   && systemctl is-active --quiet tanktok-game tanktok-bridge; then
    say "source unchanged and both units active — nothing to do"
    systemctl --no-pager --lines=0 status tanktok-game tanktok-bridge | grep -E '^(●| +Loaded| +Active)' || true
    exit 0
fi

# --- 1. user -----------------------------------------------------------------
if id -u "$SERVICE_USER" >/dev/null 2>&1; then
    say "user $SERVICE_USER exists"
else
    say "creating user $SERVICE_USER"
    useradd --system --home "$PREFIX" --no-create-home \
            --shell /usr/sbin/nologin "$SERVICE_USER"
fi

# --- 2. directories ----------------------------------------------------------
say "ensuring $PREFIX and $CONF_DIR"
install -d -o root -g root -m 0755 "$PREFIX" "$PREFIX/deploy"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 "$PREFIX/data"
install -d -o root -g "$SERVICE_USER" -m 0755 "$CONF_DIR"

# --- 3. code -----------------------------------------------------------------
say "copying game/, bridge/, vendor/ and tests/ to $PREFIX"
COPY_EXCLUDES=(--exclude '.git' --exclude '__pycache__' --exclude 'node_modules' --exclude '*.pyc')
if command -v rsync >/dev/null; then
    for tree in game bridge vendor tests; do
        rsync -a --delete "${COPY_EXCLUDES[@]}" "$SRC/$tree/" "$PREFIX/$tree/"
    done
else
    rm -rf "$PREFIX/game" "$PREFIX/bridge" "$PREFIX/vendor" "$PREFIX/tests"
    for tree in game bridge vendor tests; do
        cp -a "$SRC/$tree" "$PREFIX/$tree"
    done
    find "$PREFIX/game" "$PREFIX/vendor" "$PREFIX/tests" -type d -name __pycache__ -prune -exec rm -rf {} +
    find "$PREFIX/game" "$PREFIX/vendor" "$PREFIX/tests" -name '*.pyc' -delete
    find "$PREFIX/bridge" -type d -name node_modules -prune -exec rm -rf {} +
fi
install -m 0644 -o root -g root "$SRC/deploy/README.md" "$PREFIX/deploy/README.md"
install -m 0644 -o root -g root "$SRC/deploy/nginx-tanktok.conf" "$PREFIX/deploy/nginx-tanktok.conf"
install -m 0755 -o root -g root "$SRC/deploy/install.sh" "$PREFIX/deploy/install.sh"

# One consistent owner for every copied tree, re-applied on every run: a re-run
# must never leave a half-root-owned deployment behind. ProtectSystem=strict in
# both units is what keeps the code read-only to the service; only data/ is
# writable, and it stays 0750 tanktok:tanktok.
chown -R "$SERVICE_USER:$SERVICE_USER" "$PREFIX/game" "$PREFIX/bridge" "$PREFIX/vendor" "$PREFIX/tests"
chown "$SERVICE_USER:$SERVICE_USER" "$PREFIX/data"
chmod -R u=rwX,go=rX "$PREFIX/game" "$PREFIX/bridge" "$PREFIX/vendor" "$PREFIX/tests"

# --- 4. config ---------------------------------------------------------------
# Two env files, one per unit, each 0640 root:tanktok. The socket secrets live in
# the file the unit that needs them actually reads: tanktok-game verifies both
# from game.env, tanktok-bridge presents the bridge token from bridge.env.
# Values already on disk are reused, so a re-run never invalidates a console
# bookmark or the bridge's session.
gen_token() { head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
env_value() { # FILE KEY
    [ -f "$1" ] || return 0
    sed -n "s/^$2=//p" "$1" | head -n1
}
set_env() { # FILE KEY VALUE
    if grep -q "^$2=" "$1" 2>/dev/null; then
        sed -i "s|^$2=.*|$2=$3|" "$1"
    else
        printf '%s=%s\n' "$2" "$3" >> "$1"
    fi
}

OPERATOR_TOKEN="$(env_value "$CONF_DIR/game.env" TANKTOK_OPERATOR_TOKEN)"
if [ -z "$OPERATOR_TOKEN" ] && [ -f "$CONF_DIR/operator.token" ]; then
    OPERATOR_TOKEN="$(head -n1 "$CONF_DIR/operator.token")"
fi
[ -n "$OPERATOR_TOKEN" ] || OPERATOR_TOKEN="$(gen_token)"

BRIDGE_TOKEN="$(env_value "$CONF_DIR/game.env" TANKTOK_BRIDGE_TOKEN)"
[ -n "$BRIDGE_TOKEN" ] || BRIDGE_TOKEN="$(env_value "$CONF_DIR/bridge.env" TANKTOK_BRIDGE_TOKEN)"
if [ -z "$BRIDGE_TOKEN" ] && [ -f "$CONF_DIR/bridge.token" ]; then
    BRIDGE_TOKEN="$(head -n1 "$CONF_DIR/bridge.token")"
fi
[ -n "$BRIDGE_TOKEN" ] || BRIDGE_TOKEN="$(gen_token)"

if [ -f "$CONF_DIR/bridge.env" ]; then
    say "$CONF_DIR/bridge.env exists — keeping its values"
else
    say "writing $CONF_DIR/bridge.env"
    install -o root -g "$SERVICE_USER" -m 0640 /dev/null "$CONF_DIR/bridge.env"
    cat > "$CONF_DIR/bridge.env" <<'ENV'
# tanktok-bridge environment. Read by tanktok-bridge.service (EnvironmentFile=).
# Every var here is read by bridge/index.mjs:56-59. Defaults are the code's own.
TIKBOX_WS_URL=wss://tikbox.therealalexv.com/ws
# TikBox stamps every frame with the id of its stream row, not the TikTok
# handle: the @therealalexv connector emits "default" (ingest/src/connector.js
# falls back to it). A handle here would filter out every event.
TIKTOK_STREAM_ID=default
GAME_WS_URL=ws://127.0.0.1:8090/game
TANKTOK_DB=/opt/tanktok/data/tanktok.db
ENV
fi
set_env "$CONF_DIR/bridge.env" TANKTOK_BRIDGE_TOKEN "$BRIDGE_TOKEN"
chown root:"$SERVICE_USER" "$CONF_DIR/bridge.env"
chmod 0640 "$CONF_DIR/bridge.env"

if [ -f "$CONF_DIR/game.env" ]; then
    say "$CONF_DIR/game.env exists — keeping its values"
else
    say "writing $CONF_DIR/game.env"
    install -o root -g "$SERVICE_USER" -m 0640 /dev/null "$CONF_DIR/game.env"
fi
set_env "$CONF_DIR/game.env" TANKTOK_OPERATOR_TOKEN "$OPERATOR_TOKEN"
set_env "$CONF_DIR/game.env" TANKTOK_BRIDGE_TOKEN "$BRIDGE_TOKEN"
chown root:"$SERVICE_USER" "$CONF_DIR/game.env"
chmod 0640 "$CONF_DIR/game.env"

# Legacy fallback file: the service reads game.env first. If an old install left
# operator.token root-only, make it readable by the service user; it is no
# longer created here.
if [ -f "$CONF_DIR/operator.token" ]; then
    chown root:"$SERVICE_USER" "$CONF_DIR/operator.token"
    chmod 0640 "$CONF_DIR/operator.token"
fi

# --- 5. units ----------------------------------------------------------------
say "installing systemd units"
install -m 0644 -o root -g root \
    "$SRC/deploy/tanktok-game.service" \
    "$SRC/deploy/tanktok-bridge.service" \
    /etc/systemd/system/
systemctl daemon-reload

say "enabling and restarting tanktok-game"
systemctl enable tanktok-game.service >/dev/null
systemctl restart tanktok-game.service

say "enabling and restarting tanktok-bridge"
systemctl enable tanktok-bridge.service >/dev/null
systemctl restart tanktok-bridge.service

# --- 6. status ---------------------------------------------------------------
printf '%s\n' "$stamp" > "$stamp_file"
say "done"
systemctl --no-pager --lines=3 status tanktok-game.service tanktok-bridge.service || true

if command -v curl >/dev/null; then
    printf '==> game responds on 127.0.0.1:%s: ' "$GAME_PORT"
    # The unit is restarted a line ago; give it its first frame before judging.
    ok=""
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if curl -fsS -o /dev/null --max-time 2 "http://127.0.0.1:$GAME_PORT/" 2>/dev/null; then
            ok="yes"
            break
        fi
        sleep 1
    done
    if [ -n "$ok" ]; then
        echo "yes"
    else
        echo "NO (see: journalctl -u tanktok-game -n 50)"
    fi
fi
