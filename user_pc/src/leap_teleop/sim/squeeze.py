"""Squeeze protocol: does the LEAP contact force follow the operator?

Approach to a touching pinch (as calibrated), hold, squeeze ``--max-mm`` harder in three steps
(the glove's thumb tip goes that far into the finger pulp), relax back to touch. Prints the
Fz (N) on the thumb and finger tip sensors at the end of each phase.

    MUJOCO_GL=egl python3 -m leap_teleop.sim.squeeze --gestures pinch_index tripod \\
        --methods precontact gp_affine_nomid
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path

import numpy as np

from leap_teleop.sim.human_hand import GESTURES, gesture_pose
from leap_teleop.sim.run import Motion
from leap_teleop.sim.session import METHODS, TeleopSession

FINGER = {"pinch_index": "index", "pinch_middle": "middle", "pinch_ring": "ring", "tripod": "index"}


def run(gesture: str, method: str, max_mm: float) -> dict:
    s = TeleopSession(method, hand="v7")
    finger = FINGER[gesture]
    rows, motion = [], Motion(fps=50.0)

    def rec(phase):
        def f(ss):
            motion.add(ss)
            fz = ss.tactile.resultant_n
            rows.append((round(ss.data.time, 2), phase, round(float(fz("thumb_tip")[2]), 2),
                         round(float(fz(f"{finger}_tip")[2]), 2)))
        return f

    touch = gesture_pose(s.human, GESTURES[gesture], 0.0)
    s.run_for(0.3, rec("rest"))
    s.play(touch, 1.0)
    s.run_for(1.5, rec("touch"))
    for sq in np.linspace(0.0, max_mm, 4)[1:]:
        s.play(gesture_pose(s.human, GESTURES[gesture], -sq), 0.5)
        s.run_for(1.0, rec(f"squeeze {sq:g}"))
    s.play(touch, 1.0)
    s.run_for(1.5, rec("relax"))
    ends = {phase: (thumb, digit) for _, phase, thumb, digit in rows}
    return {"gesture": gesture, "method": method, "thumb_peak_dps": round(motion.stats["peak"], 1),
            "phases": ends, "series": rows}


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--gestures", nargs="+", default=list(FINGER), choices=list(FINGER))
    p.add_argument("--methods", nargs="+", default=["precontact"], choices=METHODS)
    p.add_argument("--max-mm", type=float, default=6.0)
    p.add_argument("--out", type=Path, default=None, help="write the time series as JSON")
    args = p.parse_args(argv)
    results = []
    for g in args.gestures:
        for m in args.methods:
            r = run(g, m, args.max_mm)
            results.append(r)
            print(f"[squeeze] {g:13s} {m:16s} peak {r['thumb_peak_dps']:4.0f} deg/s | " + "  ".join(
                f"{ph}: {t:.1f}/{d:.1f}" for ph, (t, d) in r["phases"].items()), flush=True)
    if args.out:
        args.out.write_text(json.dumps(results, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
