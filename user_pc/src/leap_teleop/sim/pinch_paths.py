"""Pinch paths of retarget/hand_primitives.py: joint angles over the opening between the tactile faces
(offline, once per hand; kinematics only).

    PYTHONPATH=src python3 -m leap_teleop.sim.pinch_paths --out paths.npz

For every pinch and every opening a the thumb's sensor centre lies a in front of the finger's sensor centre
and the two faces look at each other; a tripod uses the mean centre and mean normal of index and middle.
What this leaves free is taken from REST, one relaxed pinch posture for all fingers, and from the solution
at the next smaller opening, so the path is smooth. a = -press_mm at the touch: position control needs a
target behind the surface. Fingers outside the pinch are 0 here, the retargeter fills them in.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from leap_teleop.config import load_manus_leap
from leap_teleop.kinematics import LEAP_URDF, least_squares, load_chain
from leap_teleop.retarget.hand_primitives import MODES, PINCHES
from leap_teleop.retarget.manus_leap import PARTNER_JOINTS, PARTNER_SLICE, THUMB, THUMB_JOINTS
from leap_teleop.sim.session import USER_PC

FINGERS = ("index", "middle", "ring")
OPENING_MM = np.arange(0.0, 101.0, 5.0)
REST = {"finger": (0.0, 45.0, 40.0, 15.0), "thumb": (75.0, 10.0, 15.0, 20.0)}  # deg
LOW = {"finger": (-15.0, 0.0, 5.0, 0.0), "thumb": (20.0, -20.0, 0.0, -10.0)}
HIGH = {"finger": (15.0, 95.0, 95.0, 70.0), "thumb": (100.0, 80.0, 60.0, 80.0)}


def faces(cfg, chain, q_deg, digits):
    """{digit: (sensor centre m, outward normal)} of a 16-joint command."""
    q = np.radians(np.asarray(q_deg) + cfg.urdf_offset_deg)
    out = {}
    for d in digits:
        joints, part = (THUMB_JOINTS, THUMB) if d == "thumb" else (PARTNER_JOINTS[d], PARTNER_SLICE[d])
        face = cfg.thumb_face.sensors[d]
        rot, pos = chain.link_pose(face.link, dict(zip(joints, q[part])))
        out[d] = pos + rot @ face.center_m, rot @ face.normal
    return out


def solve(cfg, chain, fingers, press_mm: float, facing: float = 1.0, prior: float = 0.15, smooth: float = 0.5):
    """(openings, 16) deg, and the worst position (mm) and facing (deg) error along the path."""
    index = np.concatenate([np.arange(PARTNER_SLICE[f].start, PARTNER_SLICE[f].stop) for f in fingers]
                           + [np.arange(THUMB.start, THUMB.stop)])
    stack = lambda table: np.radians(np.concatenate([table["finger"]] * len(fingers) + [table["thumb"]]))  # noqa: E731
    rest, low, high = stack(REST), stack(LOW), stack(HIGH)
    path, errors, last = [], [], None

    def pose(x):
        q = np.zeros(16)
        q[index] = np.degrees(x)
        f = faces(cfg, chain, q, (*fingers, "thumb"))
        centre = np.mean([f[k][0] for k in fingers], axis=0)
        normal = np.sum([f[k][1] for k in fingers], axis=0)
        return q, centre, normal / np.linalg.norm(normal), *f["thumb"]

    for a in np.where(OPENING_MM > 0.0, OPENING_MM, -press_mm) / 1000.0:
        def residual(x):
            _, centre, normal, thumb, n_thumb = pose(x)
            terms = [100.0 * (centre + a * normal - thumb), facing * (n_thumb + normal), prior * (x - rest)]
            if last is not None:
                terms.append(smooth * (x - last))
            if len(fingers) == 2:  # the two fingers bend together
                terms.append(1.0 * (x[1:4] - x[5:8]))
            return np.concatenate(terms)

        starts = [rest] if last is None else [last]
        if last is None:
            starts += list(np.clip(rest + np.random.default_rng(0).normal(0, 0.4, (30, len(rest))), low, high))
        x = min((least_squares(residual, s, low, high, iterations=200) for s in starts),
                key=lambda v: float(residual(v) @ residual(v)))
        q, centre, normal, thumb, n_thumb = pose(x)
        path.append(q)
        errors.append((1000 * np.linalg.norm(centre + a * normal - thumb),
                       np.degrees(np.arccos(np.clip(-n_thumb @ normal, -1, 1)))))
        last = x
    return np.array(path), np.array(errors)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--press-mm", type=float, default=None, help="default: thumb_face.press_mm")
    p.add_argument("--facing", type=float, default=1.0, help="weight of facing against the relaxed posture")
    a = p.parse_args()
    cfg, chain = load_manus_leap(USER_PC / "config/manus_leap.yaml"), load_chain(LEAP_URDF)
    press = cfg.thumb_face.press_mm if a.press_mm is None else a.press_mm
    out = {}
    with ProcessPoolExecutor(len(PINCHES)) as pool:
        jobs = {name: pool.submit(solve, cfg, chain, [f for f, v in zip(FINGERS, on) if v], press, a.facing)
                for name, on in ((k, MODES[m]) for k, m in PINCHES.items())}
    for name, job in jobs.items():
        out[name], errors = job.result()
        print(name, "touch", out[name][0].round().astype(int).tolist())
        print("  opening mm / position error mm / facing error deg:", " ".join(
            f"{o:.0f}/{e:.1f}/{t:.0f}" for o, (e, t) in zip(OPENING_MM[::3], errors[::3])))
    a.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez(a.out, opening_mm=OPENING_MM, press_mm=press, **out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
