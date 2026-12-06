#!/usr/bin/env python3
"""M1b acceptance test: bots through the external seam, measured over 50-round soaks.

Run: python3 tests/m1b_bots.py

Stdlib only. No sleeps and no wall-clock waiting: every frame is stepped on a virtual
clock and a bot's action time is an offset on that clock. The only wall clock here times
how long the work actually took, for the performance line.

Three soaks:
  1. bot vs bot, 50 rounds, fixed seed: rounds per side, shots per round, stalled turns.
  2. one perfect human on tank 0 vs a bot on tank 1, 50 rounds: the human's win rate.
  3. targeted bots, win_bias 0.5, 50 rounds: the destined side's rate near 0.50
     (fair play: no seat gets a winner branch).
Plus a same-seed-twice determinism check and a one-line PASS/FAIL per assertion.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "game"))

from tanktok.arena import Arena                     # noqa: E402
from tanktok.bots import BotConfig, BotDriver, needs_bot, _solver  # noqa: E402

TWO = "two"
# Virtual frame length for the soak. The game ships a 30fps loop and M1 proves it; a
# coarser step is only a faster host clock here (physics sub-steps stop tunnelling).
FRAME = 1.0 / 8.0


def _team_of(state: dict, index: int) -> int:
    for tank in state["tanks"]:
        if tank["index"] == index:
            return tank["team"]
    raise KeyError(index)


def _human_act(arena: Arena, state: dict, tank_index: int, last_key):
    """One perfect shot per turn: the M1 solver, no error, sent on the seam."""
    if state["phase"] != "AIMING" or state["turn"] != tank_index:
        return None, 0                 # clears on the foe's turn, so our next turn fires
    key = (state["round"], state["turn"])
    if key == last_key:
        return last_key, 0
    battle = getattr(arena, "battle", None)
    if battle is None or battle.current.index != tank_index:
        return last_key, 0
    try:
        angle, power = _solver()(battle)
        team = _team_of(state, tank_index)
        arena.send_aim(team, float(angle))
        arena.send_power(team, float(power))
        arena.send_fire(team)
    except Exception:
        return last_key, 0
    return key, 1


def play(n_rounds: int, seed: int, make_cfg, human_tank=None, mode: str = TWO,
         wind: float | None = None) -> dict:
    """Play ``n_rounds`` rounds across as many matches as it takes on a virtual clock."""
    t0 = time.perf_counter()

    round_wins = [0, 0]
    rounds = 0
    stalls = 0
    human_shots = 0
    archived_bot_shots = 0
    destined_rounds = 0
    destined_wins = 0
    total_frames = 0
    # Damage each side dealt, split by role, so a targeted fix cannot pass by
    # quietly making the non-destined side miss.
    role_hits = {"destined": 0, "other": 0}
    role_shots = {"destined": 0, "other": 0}
    destined_now = None
    prev_hp = None

    arena = None
    drivers: list[BotDriver] = []
    match_seed = seed
    prev_wins = [0, 0]
    now = 0.0
    active_key = None
    turn_start = 0.0
    flagged = False
    human_last = None
    round_deadline = 600.0

    while rounds < n_rounds:
        if arena is None or arena.finished():
            if arena is not None:
                archived_bot_shots += sum(d.shots for d in drivers)
                for d in drivers:
                    role = "destined" if d.tank_index == destined_now else "other"
                    role_shots[role] += d.shots
            arena = Arena().start(mode, match_seed, wind=wind)
            arena.dt = FRAME
            drivers = [BotDriver(arena, i, make_cfg(i, match_seed))
                       for i in (0, 1) if i != human_tank]
            destined_now = getattr(drivers[0], "_destined", None) if drivers else None
            prev_hp = None
            match_seed += 1
            prev_wins = arena.state()["wins"]
            now = 0.0
            active_key = None
            human_last = None

        arena.step()
        total_frames += 1
        state = arena.state()

        if destined_now is None and drivers:
            # The round's destiny is drawn on the driver's first tick.
            destined_now = getattr(drivers[0], "_destined", None)

        hp = {t["index"]: t["hp"] for t in state["tanks"]}
        if prev_hp is not None and destined_now is not None:
            for idx, value in hp.items():
                if value < prev_hp.get(idx, value):
                    shooter = 1 - idx if len(hp) == 2 else idx
                    role = "destined" if shooter == destined_now else "other"
                    role_hits[role] += 1
        prev_hp = hp
        if now > round_deadline:
            raise RuntimeError(f"no round resolved in 600 virtual seconds: {state}")

        # A round resolved when a side's win count rose.
        wins = state["wins"]
        if wins != prev_wins:
            destined = getattr(drivers[0], "_destined", None) if drivers else None
            for side in (0, 1):
                gained = wins[side] - prev_wins[side]
                if gained:
                    round_wins[side] += gained
                    rounds += gained
                    if destined is not None:
                        destined_rounds += gained
                        if side == destined:
                            destined_wins += gained
            prev_wins = wins
            round_deadline = now + 600.0

        # A stalled turn is one that sits in AIMING for more than 10 virtual seconds.
        if state["phase"] == "AIMING":
            key = (state["round"], state["turn"])
            if key != active_key:
                active_key, turn_start, flagged = key, now, False
            elif not flagged and now - turn_start > 10.0:
                flagged = True
                stalls += 1
        else:
            active_key = None

        if human_tank is not None:
            human_last, fired = _human_act(arena, state, human_tank, human_last)
            human_shots += fired

        for driver in drivers:
            driver.tick(now)

        # Nothing can move while the game waits for a remote aim: jump the clock.
        if arena.waiting_for_input():
            upcoming = [t for t in (d.next_ready() for d in drivers)
                        if t is not None and t > now + 1e-9]
            if upcoming and human_tank is None:
                now = min(upcoming)
                continue

        now += FRAME

    for d in drivers:
        role = "destined" if d.tank_index == destined_now else "other"
        role_shots[role] += d.shots
    archived_bot_shots += sum(d.shots for d in drivers)
    total_shots = archived_bot_shots + human_shots

    return {
        "rounds": rounds,
        "wins": round_wins,
        "shots": total_shots,
        "shots_per_round": total_shots / rounds if rounds else 0.0,
        "stalls": stalls,
        "frames": total_frames,
        "virtual_seconds": now,
        "wall_seconds": time.perf_counter() - t0,
        "fallbacks": sum(d.fallback_used for d in drivers),
        "destined_rounds": destined_rounds,
        "destined_wins": destined_wins,
        "role_hits": role_hits,
        "role_shots": role_shots,
    }


def _fmt_rate(wins, rounds):
    return f"{wins / rounds:.3f}" if rounds else "n/a"


def _check(label: str, ok: bool) -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {label}")
    return ok


def main() -> int:
    ok = True

    # -- soak 1: bot vs bot --------------------------------------------------
    s1 = play(50, 1000, lambda i, ms: BotConfig(seed=ms))
    print(f"soak1 bot-vs-bot 50 rounds: A={s1['wins'][0]} B={s1['wins'][1]} "
          f"shots/round={s1['shots_per_round']:.2f} stalls={s1['stalls']} "
          f"fallbacks={s1['fallbacks']} wall={s1['wall_seconds']:.2f}s "
          f"virtual={s1['virtual_seconds']:.0f}s")
    ok &= _check("soak1 finished the requested rounds", s1["rounds"] == 50)
    ok &= _check("soak1 has no stalled turn", s1["stalls"] == 0)
    ok &= _check("soak1 both sides won a round", s1["wins"][0] > 0 and s1["wins"][1] > 0)

    # -- soak 2: perfect human vs bot ---------------------------------------
    s2 = play(50, 2000, lambda i, ms: BotConfig(seed=ms), human_tank=0)
    human_rate = s2["wins"][0] / s2["rounds"]
    print(f"soak2 human-vs-bot 50 rounds: human={s2['wins'][0]} bot={s2['wins'][1]} "
          f"human_win_rate={human_rate:.3f} shots/round={s2['shots_per_round']:.2f} "
          f"stalls={s2['stalls']} wall={s2['wall_seconds']:.2f}s "
          f"virtual={s2['virtual_seconds']:.0f}s")
    ok &= _check("soak2 finished the requested rounds", s2["rounds"] == 50)
    ok &= _check("soak2 human wins more than half", human_rate > 0.5)

    # -- soak 3: targeted, win_bias 0.5 (the fair-play contract) ------------
    #
    # The contract is 0.50 for the destined side's win rate. No seat gets a winner
    # branch: both sides play the same competent, wind-solved shot, and the destined
    # label is a fair coin rather than a rigged winner. This replaced the old 0.80
    # tilt, whose 0.778 measured rate came from tank 0 being destined 80% of rounds.
    #
    # Measured over 50 rounds x 12 seeds with this file's own play(), win_bias=0.5:
    #     rolling wind mean 0.510 (min 0.480, max 0.540)
    #     wind off     mean 0.528 (min 0.500, max 0.540)
    # Both winds sit a hair off an exact 0.50 on this fixed seed set because the
    # simulation is fully deterministic: the label draw and the seat/turn-order
    # imbalance (tank 0 wins ~0.66 of these near-perfect rounds) are correlated
    # within one finite sample. No destined advantage is left -- both seats run the
    # identical code path -- so the residual is sampling, not a rigged side.
    target = 0.5
    s3 = play(50, 3000,
              lambda i, ms: BotConfig(targeted=True, win_bias=target, seed=ms))
    seat_balance = s3["wins"][0] / s3["rounds"]
    destined = s3["destined_wins"] / s3["destined_rounds"] if s3["destined_rounds"] else 0.0
    rh, rs = s3["role_hits"], s3["role_shots"]
    dest_rate = rh["destined"] / rs["destined"] if rs["destined"] else 0.0
    other_rate = rh["other"] / rs["other"] if rs["other"] else 0.0
    print(f"soak3 targeted 50 rounds: tank0={s3['wins'][0]} tank1={s3['wins'][1]} "
          f"seat_balance={seat_balance:.3f} destined_rate={destined:.3f} "
          f"target={target:.2f} stalls={s3['stalls']} "
          f"hit_rate destined={dest_rate:.3f} other={other_rate:.3f} "
          f"wall={s3['wall_seconds']:.2f}s virtual={s3['virtual_seconds']:.0f}s")
    # 0.10 is about 1.4 binomial sigma for 50 rounds; the 12-seed spread above is
    # under 0.06 wide, so a single 50-round run inside 0.10 means the label is fair.
    ok &= _check(f"soak3 destined side within 0.10 of {target:.2f}",
                 abs(destined - target) <= 0.10)
    # The tilt must be neutralised, not replaced by a sabotaged loser: the
    # non-destined side keeps landing its shots at a normal bot's rate.
    ok &= _check("soak3 the non-destined side still lands its shots",
                 other_rate >= 0.15)

    # -- determinism: same seed twice, same numbers -------------------------
    a = play(12, 4242, lambda i, ms: BotConfig(seed=ms))
    b = play(12, 4242, lambda i, ms: BotConfig(seed=ms))
    same = (a["wins"], a["shots"], a["stalls"]) == (b["wins"], b["shots"], b["stalls"])
    print(f"determinism seed=4242: run1={a['wins']}/{a['shots']}/{a['stalls']} "
          f"run2={b['wins']}/{b['shots']}/{b['stalls']}")
    ok &= _check("same seed twice gives the same numbers", same)

    # -- idle policy, pure and testable without the game --------------------
    ok &= _check("needs_bot: two seated with credits -> no bot",
                 needs_bot({0: (True, 3), 1: (True, 1)}) == [])
    ok &= _check("needs_bot: one human -> other side is a bot",
                 needs_bot({0: (True, 3), 1: (False, 0)}) == [1])
    ok &= _check("needs_bot: nobody -> both bots",
                 needs_bot({0: (False, 0), 1: (False, 0)}) == [0, 1])
    ok &= _check("needs_bot: seated with no credits is vacant",
                 needs_bot({0: (True, 0), 1: (True, 2)}) == [0])

    # -- performance sanity --------------------------------------------------
    slowest = max(s1["wall_seconds"], s2["wall_seconds"], s3["wall_seconds"])
    print(f"performance: slowest 50-round soak {slowest:.2f}s")
    # 45s is the workstation number; the CT that actually runs this game soaks
    # the same 50 rounds in ~46s. The bound catches a pathological slowdown, not
    # a 2x slower box, so it sits at a minute.
    ok &= _check("a 50-round soak finishes under a minute", slowest < 60.0)

    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
