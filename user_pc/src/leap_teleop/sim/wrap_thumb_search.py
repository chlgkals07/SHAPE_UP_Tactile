"""Search the thumb's way through the wrap of retarget/hand_primitives.py in simulation (offline, once per hand).

    MUJOCO_GL=egl PYTHONPATH=src python3 -m leap_teleop.sim.wrap_thumb_search --minutes 10 --out thumb.npz

The closing synergy moves the thumb and the fingers in one ratio, so a hand that stops half closed on an object
has turned the thumb half way only. The operator does not show the rest: with nothing in the glove a human
thumb hardly opposes the fingers. Here the fingers keep the synergy and the thumb gets its own way: three
postures at KNOTS, straight lines between them, found with random objects as in sim/closing_synergy.py.

    score = held share + 1.5 x mean over the sensors of sqrt(share of objects that load it), phalanges x 3
            + 0.5 x thumb sensor loaded + 0.5 x thumb and finger sensor loaded
            - 0.4 x closing at which the hand stopped (hold early) - 0.02 per N beside the sensors
"""

from __future__ import annotations

import argparse
import time
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

import numpy as np

from leap_teleop.retarget.tactile_synergy import SYNERGY
from leap_teleop.sim.closing_synergy import HIGH, LOW, PAD_WEIGHT, S_MAX, START, TRAIN, Closer

KNOTS = np.array([0.0, 0.35, 0.7, 1.0])  # closing s; the first is the open hand
GRID = np.linspace(0.0, S_MAX, 27)
FORCES_N, OBJECTS = (2.0, 6.0), 48
FIRST = np.array([85, 5, 20, 5, 85, 10, 30, 30, 80, 20, 35, 50], dtype=float)  # turned early, closed late
SPREAD = np.tile([14.0, 12.0, 12.0, 14.0], 3)


def thumb_way(knots: np.ndarray, s: float) -> np.ndarray:
    """Joints 12-15 (deg) at closing ``s``; the last line goes on beyond s = 1."""
    p = np.vstack((START[12:], np.reshape(knots, (3, 4))))
    if s > KNOTS[-1]:
        p_end = p[-1] + (s - KNOTS[-1]) * (p[-1] - p[-2]) / (KNOTS[-1] - KNOTS[-2])
        return np.clip(p_end, LOW[12:], HIGH[12:])
    return np.array([np.interp(s, KNOTS, c) for c in p.T])


class ThumbCloser(Closer):
    def __init__(self, seed: int) -> None:
        super().__init__(seed)
        self.stop_n = float(np.random.default_rng(seed).uniform(*FORCES_N))
        with np.load(SYNERGY) as f:
            self.fingers = np.array(f["full"])

    def goal(self, q: np.ndarray, s: float) -> np.ndarray:
        out = START + s * (self.fingers - START)
        out[12:] = thumb_way(q, s)
        return out


_CLOSERS: dict[int, ThumbCloser] = {}


def _trials(job) -> list:
    seed, candidates = job
    closer = _CLOSERS.setdefault(seed, None) or ThumbCloser(seed)
    _CLOSERS[seed] = closer
    out = []
    for q in candidates:
        held, loaded, _, _, _, beside = closer.trial(q)
        out.append(np.concatenate(([held, beside, closer.stopped_at], loaded)))
    return out


def score(result: np.ndarray) -> np.ndarray:
    """(objects, candidates, [held, N beside, stopped at, 8 x loaded]) -> one score per candidate."""
    mean, on = result.mean(0), result[:, :, 3:].reshape(*result.shape[:2], 2, 4).any(2)  # digits, thumb first
    return (mean[:, 0] + 1.5 * (np.sqrt(mean[:, 3:]) * PAD_WEIGHT).mean(1) + 0.5 * on[:, :, 0].mean(0)
            + 0.5 * (on[:, :, 0] & on[:, :, 1:].any(2)).mean(0) - 0.4 * mean[:, 2] - 0.02 * mean[:, 1])


def search(pool, minutes: float, seed: int = 1, population: int = 16, objects: int = 24, log=print) -> np.ndarray:
    r, mean, sd, start, k = np.random.default_rng(seed), FIRST.copy(), SPREAD.copy(), time.monotonic(), 0
    while time.monotonic() - start < 60.0 * minutes:
        q = np.clip(mean + sd * r.standard_normal((population, 12)), np.tile(LOW[12:], 3), np.tile(HIGH[12:], 3))
        q[0] = mean
        jobs = [(int(TRAIN + i), q) for i in r.choice(OBJECTS, objects, replace=False)]
        points = score(np.array(list(pool.map(_trials, jobs))))
        best = np.argsort(-points)[:4]
        mean, sd, k = 0.4 * mean + 0.6 * q[best].mean(0), 0.4 * sd + 0.6 * q[best].std(0) + 0.4, k + 1
        if k % 5 == 0:
            log(f"round {k}: score {points[best[0]]:.2f}")
    return mean


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--minutes", type=float, default=10.0)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    with ProcessPoolExecutor(a.workers, mp_context=get_context("spawn")) as pool:
        knots = search(pool, a.minutes, a.seed, log=lambda x: print(x, flush=True))
    np.savez(a.out, wrap_s=GRID, wrap_thumb=np.array([thumb_way(knots, s) for s in GRID]))
    print(knots.reshape(3, 4).round(1).tolist())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
