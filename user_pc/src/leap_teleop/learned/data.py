"""Training data for the learned map: fake-hand poses -> (features, base command, pinch info).

Three sets (docs/simulation/learned_retarget_design.md 4.4):
  play  - random joint poses over the fake hand's range
  pinch - thumb tip solved onto (or gap_mm from) a fingertip, the index-middle midpoint (tripod)
          or the index middle phalanx (key pinch), fingers jittered around the gesture
  traj  - 25-step smoothstep approaches from a random/open pose to a pinch or gesture pose
          (the approach paths the direction / no-back-and-forth losses act on)

    PYTHONPATH=src python3 -m leap_teleop.learned.data --out learned_out/data.npz
"""

from __future__ import annotations

import argparse
import multiprocessing as mp
from pathlib import Path

import numpy as np

from leap_teleop.learned.features import (FEATURE_DIM, FINGERS, PINCH_FAR_MM, PINCH_NEAR_MM,
                                          FeatureCalibration, features)
from leap_teleop.sim.human_hand import FINGERS as HUMAN_FINGERS
from leap_teleop.sim.human_hand import GESTURES, HandPose, gesture_pose, smoothstep
from leap_teleop.sim.scene import FINGER_RANGE_DEG, THUMB_RANGE_DEG

BASE_METHOD = "gp_affine_nomid"
TRAJ_STEPS = 25
PINCH_TARGETS = (  # (contact target, gesture whose finger pose / thumb preference we jitter, prob)
    (("tip", "index"), "pinch_index", 0.22),
    (("tip", "middle"), "pinch_middle", 0.22),
    (("tip", "ring"), "pinch_ring", 0.18),
    (("mid", ("index", "middle")), "tripod", 0.2),
    (("side", "index"), "key_pinch", 0.18),
)
_W: dict = {}


def _init() -> None:
    from leap_teleop.sim.session import TeleopSession

    s = TeleopSession(BASE_METHOD, hand="v7")
    _W["s"] = s
    _W["cal"] = feature_calibration(s)


def feature_calibration(s) -> FeatureCalibration:
    """The fake operator's calibration: open/fist angles and, per finger, the glove's
    thumb-to-tip distance in that finger's pinch gesture (the anchor)."""
    contact = []
    for f in FINGERS:
        h = s._palm_hand(gesture_pose(s.human, GESTURES[f"pinch_{f}"], s.gap_mm))
        contact.append(1000.0 * float(np.linalg.norm(h.point("thumb_tip") - _tip(h, f))))
    return FeatureCalibration(s.calibration.open_angles, s.calibration.closed_angles, np.array(contact))


def _tip(h, f):
    from leap_teleop.retarget.manus_leap import human_tip

    return human_tip(h, f)


def base_command(s, h) -> np.ndarray:
    rt = s.retarget
    return rt.affine(h) + rt.residual(h)


def _random_pose(rng) -> HandPose:
    pose = HandPose()
    level = rng.uniform(0, 1)  # a common flex level, so hands are not all independent fingers
    for f in HUMAN_FINGERS:
        lo = np.array([FINGER_RANGE_DEG[k][0] for k in ("spread", "mcp", "pip", "dip")])
        hi = np.array([FINGER_RANGE_DEG[k][1] for k in ("spread", "mcp", "pip", "dip")])
        own = rng.uniform(lo, hi)
        mixed = lo + (hi - lo) * np.clip(level + rng.normal(0, 0.15, 4), 0, 1)
        a = own if rng.random() < 0.4 else mixed
        a[0] = rng.uniform(-15, 15)
        pose.fingers[f] = a
    lo = np.array([THUMB_RANGE_DEG[k][0] for k in ("opp", "abd", "mcp", "ip")])
    hi = np.array([THUMB_RANGE_DEG[k][1] for k in ("opp", "abd", "mcp", "ip")])
    pose.thumb = rng.uniform(lo, hi)
    return pose


INVOLVED = {"tip": lambda t: (t[1],), "mid": lambda t: tuple(t[1]), "side": lambda t: ()}


def _pinch_pose(rng, s, with_intent: bool = False):
    """A pinch-like pose; with_intent: also (fingers the thumb touches, intended gap mm)."""
    k = rng.choice(len(PINCH_TARGETS), p=[p for *_, p in PINCH_TARGETS])
    target, gesture, _ = PINCH_TARGETS[k]
    g = GESTURES[gesture]
    pose = HandPose()
    for f in HUMAN_FINGERS:
        a = np.array(g.fingers.get(f, [0, 15, 20, 10]), dtype=np.float64)
        pose.fingers[f] = a + rng.normal(0, [4, 8, 8, 8])
    prefer = np.array(g.thumb[2], dtype=np.float64) + rng.normal(0, 5, 4)
    gap = rng.uniform(-6.0, 45.0) if rng.random() < 0.85 else rng.uniform(45.0, 80.0)
    pose.thumb = s.human.solve_thumb(pose, target, prefer, gap)
    return (pose, (INVOLVED[target[0]](target), max(gap, 0.0))) if with_intent else pose


def _gesture_jitter(rng, s) -> HandPose:
    name = rng.choice(["open", "fist", "power", "key_pinch", "pinch_index", "tripod"])
    pose = gesture_pose(s.human, GESTURES[name], 0.0)
    for f in HUMAN_FINGERS:
        pose.fingers[f] = pose.fingers[f] + rng.normal(0, 6, 4)
    pose.thumb = pose.thumb + rng.normal(0, 5, 4)
    return pose


def _record(s, pose, intent=None, shift=None) -> tuple | None:
    """intent: (fingers the operator's thumb is meant to touch, intended gap mm). Their target
    gap is the intended one (the fake skeleton has no thickness: a tripod thumb sits at the
    midpoint, ~14 mm from both tip points while touching both); shift: per-finger mm to take
    off the measured distance instead (approach frames toward an intended pinch)."""
    h = s._palm_hand(pose)
    out = features(h, _W["cal"])
    if out is None:
        return None
    phi, info = out
    tgap, tw = info.gap_mm.copy(), info.weight.copy()
    if shift is not None:
        tgap = info.gap_mm - shift
    if intent is not None:
        for k, f in enumerate(FINGERS):
            if f in intent[0]:
                if shift is None:
                    tgap[k] = intent[1]
                tw[k] = float(np.clip((PINCH_FAR_MM - max(tgap[k], 0.0)) / (PINCH_FAR_MM - PINCH_NEAR_MM), 0, 1))
    return phi, base_command(s, h), info.vec_mm, info.gap_mm, info.gate, info.weight, tgap, tw


def _job(args) -> list:
    kind, seed, n = args
    rng = np.random.default_rng(seed)
    s = _W["s"]
    rows = []
    for i in range(n):
        if kind == "play":
            r = _record(s, _random_pose(rng))
            if r:
                rows.append(r + (-1, 0))
        elif kind == "pinch":
            pose, intent = _pinch_pose(rng, s, with_intent=True)
            r = _record(s, pose, intent)
            if r:
                rows.append(r + (-1, 0))
        else:  # traj: id = seed * 10000 + i
            start = gesture_pose(s.human, GESTURES["open"]) if rng.random() < 0.4 else _random_pose(rng)
            intent, shift = None, None
            if rng.random() < 0.7:
                goal, intent = _pinch_pose(rng, s, with_intent=True)
                end = features(s._palm_hand(goal), _W["cal"])
                if end is not None:  # measured - intended at the goal, kept along the approach
                    shift = np.where([f in intent[0] for f in FINGERS], end[1].gap_mm - intent[1], 0.0)
            else:
                goal = _gesture_jitter(rng, s)
            traj = []
            for t in range(TRAJ_STEPS):
                r = _record(s, HandPose.lerp(start, goal, smoothstep((t + 1) / TRAJ_STEPS)), intent, shift)
                if r is None:
                    traj = None
                    break
                traj.append(r + (seed * 10000 + i, t))
            if traj:
                rows.extend(traj)
    return rows


def generate(n_play: int, n_pinch: int, n_traj: int, workers: int = 32, seed: int = 0) -> dict:
    jobs = []
    chunk = 500
    for kind, n in (("play", n_play), ("pinch", n_pinch)):
        jobs += [(kind, seed * 1_000_003 + len(jobs) + k, min(chunk, n - k * chunk))
                 for k in range((n + chunk - 1) // chunk)]
    tchunk = 100
    jobs += [("traj", seed * 1_000_003 + len(jobs) + k, min(tchunk, n_traj - k * tchunk))
             for k in range((n_traj + tchunk - 1) // tchunk)]
    with mp.get_context("fork").Pool(workers, initializer=_init) as pool:
        parts = pool.map(_job, jobs)
    rows = [r for p in parts for r in p]
    cols = list(zip(*rows))
    _init() if "cal" not in _W else None
    return {
        "phi": np.array(cols[0], np.float32), "base": np.array(cols[1], np.float32),
        "vec_mm": np.array(cols[2], np.float32), "gap_mm": np.array(cols[3], np.float32),
        "gate": np.array(cols[4], np.float32), "weight": np.array(cols[5], np.float32),
        "target_gap_mm": np.array(cols[6], np.float32), "target_weight": np.array(cols[7], np.float32),
        "traj": np.array(cols[8], np.int64), "step": np.array(cols[9], np.int64),
        "calibration": np.array(str(_W["cal"].to_dict())),
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", type=Path, default=Path("learned_out/data.npz"))
    p.add_argument("--play", type=int, default=100_000)
    p.add_argument("--pinch", type=int, default=60_000)
    p.add_argument("--traj", type=int, default=6_000)
    p.add_argument("--workers", type=int, default=32)
    p.add_argument("--seed", type=int, default=0)
    a = p.parse_args(argv)
    d = generate(a.play, a.pinch, a.traj, a.workers, a.seed)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(a.out, **d)
    w = d["target_weight"]
    print(f"[data] {len(d['phi'])} samples (phi {FEATURE_DIM}), traj frames {(d['traj'] >= 0).sum()}, "
          f"pinch weight>0.5: index {np.mean(w[:, 0] > .5):.2f} middle {np.mean(w[:, 1] > .5):.2f} "
          f"ring {np.mean(w[:, 2] > .5):.2f} -> {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
