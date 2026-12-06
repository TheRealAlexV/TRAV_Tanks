"""Operator auth and the chat grammar, with no sockets and no game state.

Auth is a **token**, not a peer address: the panel is reached through the nginx
proxy, where every peer looks like the CT gateway, so address checks can never
identify the operator.  The token is read once at startup and compared in
constant time.  With no token configured the server has no operator: a missing
secret closes control instead of opening it.

Source order, first hit wins:

    1. ``--operator-token <token>`` (or ``--operator-token=<token>``) in argv
    2. ``TANKTOK_OPERATOR_TOKEN``
    3. the first line of ``/etc/tanktok/operator.token``
       (``TANKTOK_OPERATOR_TOKEN_FILE`` overrides the path, for tests)

The grammar is a Python mirror of ``bridge/grammar.mjs``: one chat line becomes
aim / power / fire / shell.  Values are clamped, unknown tokens ignored.
"""
from __future__ import annotations

import hmac
import os
import re
import sys
from pathlib import Path

ENV = "TANKTOK_OPERATOR_TOKEN"
ENV_FILE = "TANKTOK_OPERATOR_TOKEN_FILE"
DEFAULT_FILE = Path("/etc/tanktok/operator.token")
FLAG = "--operator-token"

# The bridge has its own secret so a viewer who finds the panel URL still cannot
# drive the tank, and the bridge's identity is not the operator's.
ENV_BRIDGE = "TANKTOK_BRIDGE_TOKEN"
ENV_BRIDGE_FILE = "TANKTOK_BRIDGE_TOKEN_FILE"
DEFAULT_BRIDGE_FILE = Path("/etc/tanktok/bridge.token")
FLAG_BRIDGE = "--bridge-token"

AIM_MIN, AIM_MAX = 2.0, 178.0
POWER_MIN, POWER_MAX = 10.0, 100.0

_SET = re.compile(r"^([ap]):(-?\d+(?:\.\d+)?)$")
_NUM = re.compile(r"^-?\d+(?:\.\d+)?$")
_INT = re.compile(r"^-?\d+$")


def _clean(value) -> str | None:
    """An empty or whitespace-only token means "no token", never an empty secret."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def load_token(argv=None, environ=None, path=None) -> str | None:
    """Return the configured operator token, or ``None`` when auth is disabled."""
    return _load(argv, environ, path, FLAG, ENV, ENV_FILE, DEFAULT_FILE)


def load_bridge_token(argv=None, environ=None, path=None) -> str | None:
    """Return the configured bridge token, or ``None`` when bridge auth is off."""
    return _load(argv, environ, path, FLAG_BRIDGE, ENV_BRIDGE, ENV_BRIDGE_FILE,
                 DEFAULT_BRIDGE_FILE)


def _load(argv, environ, path, flag, env, env_file, default) -> str | None:
    argv = sys.argv[1:] if argv is None else list(argv)
    environ = os.environ if environ is None else environ

    for i, arg in enumerate(argv):
        if arg == flag:
            if i + 1 < len(argv):
                return _clean(argv[i + 1])
        elif arg.startswith(flag + "="):
            return _clean(arg.split("=", 1)[1])

    if env in environ:
        return _clean(environ[env])

    target = Path(path or environ.get(env_file) or default)
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    for line in text.splitlines():
        token = _clean(line)
        if token:
            return token
    return None


def matches(expected: str | None, presented) -> bool:
    """Constant-time comparison; a missing or non-string candidate never matches."""
    if not expected or not isinstance(presented, str):
        return False
    try:
        return hmac.compare_digest(expected.encode("utf-8"), presented.encode("utf-8"))
    except (UnicodeEncodeError, TypeError):
        return False


def scrub(text: str, token: str | None) -> str:
    """Remove the token from anything about to be logged."""
    if not token:
        return text
    return str(text).replace(token, "<redacted>")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def parse_grammar(text) -> dict:
    """Parse one chat line: ``a:78 p:90 fire!`` -> ``{"aim":78,"power":90,"fire":True}``."""
    if not isinstance(text, str):
        return {}
    parts = re.sub(r"\s*:\s*", ":", text.lower()).strip().split()
    # A run of bangs separated from its word by spaces belongs to that word:
    # ``Fire !`` is ``Fire!``. Nothing else is glued on.
    tokens: list = []
    for part in parts:
        if re.fullmatch(r"!+", part) and tokens:
            tokens[-1] += part
        else:
            tokens.append(part)
    out: dict = {}
    for raw in tokens:
        # Fire in any capitalisation (the line is lowercased above), with an
        # optional run of trailing bangs only. Only trailing bangs are
        # stripped, so ``fireball``, ``ceasefire`` and ``misfire`` never fire,
        # and ``fire?``, ``fire.``, ``fire,``, ``fire;`` are ordinary words.
        # Mirrors ``bridge/grammar.mjs`` exactly; a bare ``f`` is a word.
        token = raw.rstrip("!")
        if token == "fire":
            out["fire"] = True
            continue
        found = _SET.match(token)
        if found:
            if not _NUM.match(found.group(2)):
                continue
            value = float(found.group(2))
            if found.group(1) == "a":
                out["aim"] = _clamp(value, AIM_MIN, AIM_MAX)
            else:
                out["power"] = _clamp(value, POWER_MIN, POWER_MAX)
            continue
        if _INT.match(token):
            out["shell"] = int(token)
    return out
