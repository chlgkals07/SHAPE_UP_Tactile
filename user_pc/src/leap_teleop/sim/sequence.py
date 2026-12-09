"""Continuous gesture sequence + path dependence: how a retargeter behaves *between* poses.

1. sequence: open -> pinch_index -> open -> pinch_middle -> pinch_index -> tripod -> fist ->
   power -> pinch_ring -> open, one continuous operator motion (1 s moves, 0.8 s holds).
   - thumb speed: peak and 99th percentile of the LEAP thumb command (deg/s), and the
     operator's own peak;
   - pinches: thumb + finger tip sensors both loaded (> 0.5 N) at the end of each pinch hold,
     and n_thumb . n_finger of their pulp faces (-1 = opposed);
   - aperture fidelity: Spearman rank correlation between the operator's thumb-finger tip
     distance and the commanded LEAP thumb-finger sensor distance (FK on the command), over
     the frames where the operator is within 60 mm; and the lag (ms) that maximises it.
2. path dependence: reach pinch_index along two paths (open -> pinch_index, and
   open -> fist -> power -> pinch_index), hold, compare the two final commands
   (max |deg| over the 16 joints). A function of the hand gives 0.

    MUJOCO_GL=egl python3 -m leap_teleop.sim.sequence --methods cik_warm cik_cold ...
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path

import numpy as np

from leap_teleop.retarget.dexpilot import human_tips
from leap_teleop.retarget.keyframe import FINGER, pad_points
from leap_teleop.sim.human_hand import GESTURES, gesture_pose
from leap_teleop.sim.session import METHODS, TeleopSession

SEQUENCE = ("open", "pinch_index", "open", "pinch_middle", "pinch_index", "tripod", "fist",
            "power", "pinch_ring", "open")
PINCH_FINGER = {"pinch_index": "index", "pinch_middle": "middle", "pinch_ring": "ring",
                "tripod": "index"}
ROW = {"index": 2, "middle": 3, "ring": 4}
MOVE_S, HOLD_S, FPS = 1.0, 0.8, 50.0


def _rank(x: np.ndarray) -> np.ndarray:
    r = np.empty(len(x))
    r[np.argsort(x)] = np.arange(len(x))
    return r


def spearman(a, b) -> float:
    a, b = np.asarray(a, float), np.asarray(b, float)
    if len(a) < 3 or np.std(a) == 0 or np.std(b) == 0:
        return float("nan")
    return float(np.corrcoef(_rank(a), _rank(b))[0, 1])


class Probe:
    """Per-frame record: command, operator thumb-finger distances, commanded robot ones."""

    def __init__(self, s: TeleopSession) -> None:
        self.s = s
        self.pads = pad_points()
        self.rows = []

    def robot_dist_mm(self, cmd: np.ndarray) -> dict[str, float]:
        chain = self.s.hand_chain
        q = {str(i): v for i, v in enumerate(np.radians(cmd + self.s.cfg.urdf_offset_deg))}
        rot, pos = chain.link_pose("thumb_fingertip", q)
        p_t = pos + rot @ self.pads["thumb_fingertip"]
        out = {}
        for f, spec in FINGER.items():
            rot, pos = chain.link_pose(spec[2], q)
            out[f] = 1000.0 * float(np.linalg.norm(p_t - (pos + rot @ self.pads[spec[2]])))
        return out

    def __call__(self, s: TeleopSession) -> None:
        tips = human_tips(s.human_reading())
        human = {f: 1000.0 * float(np.linalg.norm(tips[1] - tips[r])) for f, r in ROW.items()}
        self.rows.append((s.data.time, s.command.copy(), s.current_pose().thumb.copy(), human,
                          self.robot_dist_mm(s.command)))


def pulp_dot(s: TeleopSession, finger: str) -> float:
    """n_thumb . n_finger of the tip sensors' pulp faces now (-1 = opposed), physics pose."""
    faces = s.cfg.thumb_face.sensors
    n = [s.data.body(faces[d].link).xmat.reshape(3, 3) @ faces[d].normal for d in ("thumb", finger)]
    return float(n[0] @ n[1])


def run_sequence(method: str) -> dict:
    s = TeleopSession(method, hand="v7")
    probe = Probe(s)
    pinches = {}
    s.run_for(0.3, probe, fps=FPS)
    for name in SEQUENCE[1:]:
        s.play(gesture_pose(s.human, GESTURES[name], 0.0), MOVE_S)
        s.run_for(MOVE_S + HOLD_S, probe, fps=FPS)
        if name in PINCH_FINGER:
            loaded = s.tactile.loaded()
            f = PINCH_FINGER[name]
            pinches[name] = (round(loaded.get("thumb_tip", 0.0), 1), round(loaded.get(f"{f}_tip", 0.0), 1),
                             round(pulp_dot(s, f), 2))
    t = np.array([r[0] for r in probe.rows])
    cmd = np.array([r[1][12:16] for r in probe.rows])
    hum = np.array([r[2] for r in probe.rows])
    dt = np.diff(t)
    speed = np.abs(np.diff(cmd, axis=0)).max(1) / dt
    hspeed = np.abs(np.diff(hum, axis=0)).max(1) / dt
    fid, lag = {}, {}
    for f in ROW:
        dh = np.array([r[3][f] for r in probe.rows])
        dr = np.array([r[4][f] for r in probe.rows])
        near = dh < 60.0
        fid[f] = round(spearman(dh[near], dr[near]), 3)
        best = max(range(0, 16), key=lambda k: np.nan_to_num(
            spearman(dh[:len(dh) - k][near[:len(dh) - k]], dr[k:][near[:len(dh) - k]]), nan=-2))
        lag[f] = int(best * 1000 / FPS)
    both = sum(1 for th, fi, _ in pinches.values() if th > 0.5 and fi > 0.5)
    return {"method": method, "thumb_peak_dps": round(float(speed.max()), 0),
            "thumb_p99_dps": round(float(np.percentile(speed, 99)), 0),
            "human_peak_dps": round(float(hspeed.max()), 0),
            "pinches_both_loaded": f"{both}/{len(pinches)}", "pinches": pinches,
            "aperture_spearman": fid, "aperture_lag_ms": lag}


def path_dependence(method: str) -> float:
    finals = []
    for path in (("pinch_index",), ("fist", "power", "pinch_index")):
        s = TeleopSession(method, hand="v7")
        s.run_for(0.3)
        for name in path:
            s.play(gesture_pose(s.human, GESTURES[name], 0.0), MOVE_S)
            s.run_for(MOVE_S + HOLD_S)
        s.run_for(1.0)
        finals.append(s.command.copy())
    return round(float(np.abs(finals[0] - finals[1]).max()), 1)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--methods", nargs="+", default=["cik_warm", "cik_cold"], choices=METHODS)
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args(argv)
    results = []
    for m in args.methods:
        r = run_sequence(m)
        r["path_dependence_deg"] = path_dependence(m)
        results.append(r)
        print(f"[seq] {m:16s} thumb peak {r['thumb_peak_dps']:5.0f} p99 {r['thumb_p99_dps']:5.0f} "
              f"(human {r['human_peak_dps']:3.0f}) deg/s | pinch {r['pinches_both_loaded']} "
              f"{r['pinches']} | aperture rho {r['aperture_spearman']} lag {r['aperture_lag_ms']} ms "
              f"| path dep {r['path_dependence_deg']} deg", flush=True)
    if args.out:
        args.out.write_text(json.dumps(results, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
