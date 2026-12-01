#!/usr/bin/env python3
"""M1 acceptance test: a full match, no terminal, no tty, two controller modes.

Run: timeout 60 python3 tests/m1_headless.py < /dev/null

For each mode ("two" teams and "single" team) it:
  1. starts a match with seed 1234;
  2. proves the remote turn seam does not block and does not advance without a message,
     with a real SIGALRM watchdog around the idle stepping (a hang fails the test);
  3. drives every one of our shots from outside by sending aim / power / fire;
  4. asserts frames were produced and cells changed between frames;
  5. plays until the match is decided (or 200 shots), prints the winner and shot count;
  6. repeats the whole match with the same seed and asserts the outcome is identical;
  7. asserts sys.stdin was never read, the IO never owned a tty, and the Arena's temp
     directory was removed by its real close() path.

Aim is computed by a fixed ballistic rule (analytic flat-ground angle, then a short
deterministic scan with the vendored physics). No randomness, so for a fixed seed the
whole angle/power list is fixed.
"""
from __future__ import annotations

import contextlib
import hashlib
import math
import signal
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))


class StdinGuard:
    """Stand-in for sys.stdin that fails the test if anything reads it."""

    def __init__(self) -> None:
        self.calls = 0

    def _touch(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError("sys.stdin was touched during a headless match")

    read = readline = readlines = fileno = isatty = _touch

    def close(self) -> None:
        pass


@contextlib.contextmanager
def _watchdog(seconds: float):
    """Fail loudly if the wrapped block does not return in time.

    A genuinely blocking call never returns, so an elapsed-time check afterwards is
    unreachable; SIGALRM interrupts the running frame and raises here instead.
    """

    def _fire(signum, frame):
        raise TimeoutError(f"watchdog: block did not return within {seconds:g}s")

    old = signal.signal(signal.SIGALRM, _fire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def _aim(battle):
    """Deterministic ballistic solve against the real terrain; no randomness."""
    from tanks.battle.ai import ModelProbe
    from tanks.battle.physics import ImpactKind

    world = battle.world
    me = battle.current
    foes = [t for t in world.tanks if t.team != me.team and t.alive]
    foe = min(foes, key=lambda t: abs(t.x - me.x))
    phys = world.physics
    g = phys.cfg.gravity
    dx = abs(foe.x - me.x)
    midy = foe.y + foe.height / 2.0

    candidates = []
    for power in (100, 85, 70, 55, 40):
        v = phys.speed_for(power)
        s = g * dx / (v * v)
        if s >= 1.0:
            continue                                  # this power cannot reach the target
        theta = math.degrees(0.5 * math.asin(s))
        for base in (theta, 90.0 - theta):
            for d in (-4, -2, 0, 2, 4):
                candidates.append((base + d, power))

    best = None
    for deg, power in candidates:
        deg = max(2.0, min(88.0, deg))
        angle = deg if me.facing > 0 else 180.0 - deg
        launch = phys.make_launch(me.launch_origin(angle), angle, power, g, world.wind)
        impact = phys.trace(launch, ModelProbe(world.terrain, foe, True), dt=0.04, max_time=10.0).impact
        if impact.kind is ImpactKind.TANK:
            return angle, power
        miss = math.hypot(impact.x - foe.x, impact.y - midy)
        if best is None or miss < best[0]:
            best = (miss, angle, power)

    if best is not None:
        return best[1], best[2]
    return (45.0 if me.facing > 0 else 135.0), 100.0


def _play(mode: str, seed: int = 1234):
    from tanktok.arena import Arena

    arena = Arena()
    tmp = arena.tmp_path
    try:
        arena.start(mode, seed)

        # 1. Step through the intro until the game asks for a shot.
        steps = 0
        while not arena.waiting_for_input() and not arena.finished() and steps < 5000:
            arena.step()
            steps += 1
        assert arena.waiting_for_input(), f"{mode}: game never reached a remote AIMING turn"

        # 2. Blocking seam: with nothing queued, frames pass but the turn must not advance.
        before = arena.state()
        with _watchdog(10):
            arena.step(90)
        after = arena.state()
        assert after["turn"] == before["turn"], f"{mode}: turn advanced with no message ({before['turn']} -> {after['turn']})"
        assert after["phase"] == "AIMING", f"{mode}: phase left AIMING with no message ({after['phase']})"

        # 3-5. Drive every one of our shots until the match is decided.
        shots = 0
        while not arena.finished() and shots < 200 and steps < 300000:
            if arena.waiting_for_input():
                angle, power = _aim(arena.battle)
                team = arena.current_team()
                arena.send_aim(team, angle)
                arena.send_power(team, power)
                arena.send_fire(team)
                shots += 1
            arena.step()
            steps += 1

        state = arena.state()
        assert arena.finished(), f"{mode}: match not decided after {shots} shots / {steps} frames"
        assert shots < 200, f"{mode}: hit the shot cap"

        # Frames were produced, and the cells changed.
        frames = arena.io.drain()
        assert frames, f"{mode}: no frames were presented"
        payloads = [f[3] for f in frames]
        assert any(payloads), f"{mode}: every frame payload was empty"
        distinct = len({hashlib.sha256(p).digest() for p in payloads})
        assert distinct > 1, f"{mode}: cells never changed across frames"
        assert all(f[0] == 110 and f[1] == 31 for f in frames), f"{mode}: unexpected grid size"

        digest = hashlib.sha256(b"".join(payloads)).hexdigest()
        result = {
            "mode": mode,
            "winner": arena.winner(),
            "winner_name": arena.session.team_name(arena.winner()),
            "wins": list(arena.session.wins),
            "shots": shots,
            "rounds": state["round"],
            "frames": len(frames),
            "distinct_payloads": distinct,
            "digest": digest,
            "io": arena.io,
        }
    finally:
        arena.close()

    # Real-path cleanup: close() must have removed the directory, not just dropped it.
    assert not tmp.exists(), f"{mode}: temp dir leaked after close(): {tmp}"
    return result


def main() -> int:
    guard = StdinGuard()
    real_stdin = sys.stdin
    sys.stdin = guard
    try:
        import tanktok  # noqa: F401  (puts the vendored tree on sys.path)

        results = {}
        for mode in ("two", "single"):
            first = _play(mode, 1234)
            second = _play(mode, 1234)

            same = (
                first["winner"], first["shots"], tuple(first["wins"]), first["frames"], first["digest"]
            ) == (
                second["winner"], second["shots"], tuple(second["wins"]), second["frames"], second["digest"]
            )
            assert same, f"{mode}: same seed produced a different match\n{first}\n{second}"

            io = first["io"]
            assert guard.calls == 0, f"{mode}: stdin was touched {guard.calls} times"
            assert getattr(io, "_fd", -1) == -1, f"{mode}: IO opened a terminal fd"
            assert io.read_calls > 0, f"{mode}: the game never polled input"

            print(
                f"[{mode}] seed=1234 winner={first['winner_name']} "
                f"wins={first['wins'][0]}-{first['wins'][1]} shots={first['shots']} "
                f"rounds={first['rounds']} frames={first['frames']} "
                f"distinct_frames={first['distinct_payloads']} "
                f"stdin_touches=0 tty_fd=-1 temp_cleaned=1"
            )
            results[mode] = first

        print("deterministic: OK (each mode replayed identically)")
        print("blocking: OK (90 frames idle under a 10s SIGALRM watchdog, turn unchanged)")
        print("frames: OK (both modes produced changing cell diffs)")
        print("stdin: OK (0 reads)")
        print("tempdir: OK (close() removed every Arena directory)")
        for mode, r in results.items():
            print(f"[{mode}] digest={r['digest'][:16]}")
        return 0
    finally:
        sys.stdin = real_stdin


if __name__ == "__main__":
    sys.exit(main())
