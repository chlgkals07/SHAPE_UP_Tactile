"""Retargeter acceptance bench (docs/simulation/learned_retarget_design.md, section 3 / 6).

One table per method, V7 hand:

kinematic (retargeter only, 50 Hz fake-hand readings, no physics)
  - path_dep_deg: the same final hand pose reached along different paths (direct, grazing a
    pinch, from another pinch), held 2 s; max |deg| between the final commands. A function of
    the hand gives 0 (the One Euro filter converges to the same value).
  - rev: open -> gesture approach (1 s, monotone operator motion). Per joint that moves > 3 deg,
    total variation / |net change|; the worst joint. 1 = no back-and-forth.
  - approach_peak_dps: peak command speed over those approaches (all 16 joints).

physics (sequence.SEQUENCE, 1 s moves + 0.8 s holds)
  - thumb_peak / p99 deg/s (thumb command), aperture Spearman rho (operator within 60 mm)
  - per pinch hold: share of ticks with both tip sensors > 0.5 N ("both"), share of the tip
    sensors' contact force that lands within ON_TAXEL_MM of a taxel ("on_taxel"), and the angle
    between the thumb face normal and the reversed finger face normal at the end ("face_deg").

    MUJOCO_GL=egl python3 -m leap_teleop.sim.bench --methods ik gp_affine_nomid ik_offset20
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path

import numpy as np

from leap_teleop.sim.human_hand import GESTURES, HandPose, gesture_pose, smoothstep
from leap_teleop.sim.sequence import FPS, HOLD_S, MOVE_S, PINCH_FINGER, SEQUENCE, Probe, spearman
from leap_teleop.sim.session import METHODS, TeleopSession
from leap_teleop.types import Reading

ON_TAXEL_MM = 3.0  # contact point to the nearest taxel (taxel pitch 2.8 mm, ~1 mm under skin)
BOTH_N = 0.5
DT = 1.0 / FPS
# final pose -> paths (gesture names, "graze" = pinch_index stopped 25 mm short)
PATHS = {
    "fist": (("fist",), ("graze", "fist"), ("pinch_middle", "fist")),
    "key_pinch": (("key_pinch",), ("graze", "key_pinch"), ("pinch_middle", "key_pinch")),
    "pinch_index": (("pinch_index",), ("fist", "power", "pinch_index"), ("pinch_middle", "pinch_index")),
    "tripod": (("tripod",), ("graze", "tripod"), ("fist", "tripod")),
    "power": (("power",), ("graze", "power"), ("pinch_index", "power")),
}
APPROACH = ("pinch_index", "pinch_middle", "pinch_ring", "tripod", "key_pinch", "power", "fist")


def _pose(s: TeleopSession, name: str) -> HandPose:
    if name == "graze":
        return gesture_pose(s.human, GESTURES["pinch_index"], 25.0)
    return gesture_pose(s.human, GESTURES[name], 0.0)


class _Kin:
    """Drives a fresh retargeter with fake-hand readings, no physics."""

    def __init__(self, s: TeleopSession, method: str) -> None:
        s.set_method(method)
        self.s, self.rt, self.t = s, s.retarget, 0.0
        self.pose = _pose(s, "open")
        self.cmd = self.step(self.pose)

    def step(self, pose: HandPose) -> np.ndarray:
        self.t += DT
        return self.rt(Reading(timestamp=self.t, human=self.s._palm_hand(pose)))

    def move(self, goal: HandPose, hold_s: float) -> list[np.ndarray]:
        out, start = [], self.pose
        n_move, n_hold = int(MOVE_S * FPS), int(hold_s * FPS)
        for i in range(n_move + n_hold):
            out.append(self.step(HandPose.lerp(start, goal, smoothstep(min(1.0, (i + 1) / n_move)))))
        self.pose, self.cmd = goal, out[-1]
        return out


def kinematic(s: TeleopSession, method: str) -> dict:
    path_dep = {}
    for final, paths in PATHS.items():
        ends = []
        for path in paths:
            k = _Kin(s, method)
            for i, name in enumerate(path):
                k.move(_pose(s, name), 2.0 if i == len(path) - 1 else HOLD_S)
            ends.append(k.cmd)
        path_dep[final] = round(float(max(np.abs(e - ends[0]).max() for e in ends[1:])), 1)
    rev, peak = {}, 0.0
    for g in APPROACH:
        k = _Kin(s, method)
        c = np.array([k.cmd] + k.move(_pose(s, g), 0.0))
        net = np.abs(c[-1] - c[0])
        tv = np.abs(np.diff(c, axis=0)).sum(0)
        moving = net > 3.0
        rev[g] = round(float((tv[moving] / net[moving]).max()) if moving.any() else 1.0, 2)
        peak = max(peak, float((np.abs(np.diff(c, axis=0)).max(1) / DT).max()))
    return {"path_dep_deg": path_dep, "path_dep_max": max(path_dep.values()),
            "rev": rev, "rev_max": max(rev.values()), "approach_peak_dps": round(peak)}


def _tip_contacts(s: TeleopSession) -> tuple[float, float]:
    """(force on tip sensors within ON_TAXEL_MM of a taxel, total force on tip sensors)."""
    mj, m, d, tac = s.mj, s.model, s.data, s.tactile
    sensors = {sen.geom_id: sen for p, sen in tac.sensors.items() if p.endswith("_tip")}
    on = total = 0.0
    wrench = np.zeros(6)
    for i in range(d.ncon):
        c = d.contact[i]
        for geom in (c.geom1, c.geom2):
            sen = sensors.get(int(geom))
            if sen is None:
                continue
            mj.mj_contactForce(m, d, i, wrench)
            f = abs(float(wrench[0]))
            rot, pos = d.xmat[sen.body_id].reshape(3, 3), d.xpos[sen.body_id]
            dist = np.sqrt(np.sum((sen.taxels - rot.T @ (c.pos - pos)) ** 2, axis=1)).min()
            total += f
            on += f if 1000.0 * dist <= ON_TAXEL_MM else 0.0
    return on, total


def _face_deg(s: TeleopSession, finger: str) -> float:
    faces = s.cfg.thumb_face.sensors
    n = [s.data.body(faces[d].link).xmat.reshape(3, 3) @ faces[d].normal for d in ("thumb", finger)]
    return float(np.degrees(np.arccos(np.clip(-n[0] @ n[1], -1.0, 1.0))))


def physics(method: str) -> dict:
    s = TeleopSession(method, hand="v7")
    probe = Probe(s)
    hold: dict[str, list] = {}
    current = [None]

    def frame(sess: TeleopSession) -> None:
        probe(sess)
        if current[0] is not None:
            loaded = sess.tactile.loaded()
            f = PINCH_FINGER[current[0]]
            both = loaded.get("thumb_tip", 0.0) > BOTH_N and loaded.get(f"{f}_tip", 0.0) > BOTH_N
            hold[current[0]].append((both,) + _tip_contacts(sess))

    s.run_for(0.3, frame, fps=FPS)
    pinches = {}
    for name in SEQUENCE[1:]:
        s.play(gesture_pose(s.human, GESTURES[name], 0.0), MOVE_S)
        current[0] = None
        s.run_for(MOVE_S, frame, fps=FPS)
        if name in PINCH_FINGER:
            hold[name] = []
            current[0] = name
        s.run_for(HOLD_S, frame, fps=FPS)
        if name in PINCH_FINGER:
            rows = np.array(hold[name])
            pinches[name] = {"both": round(float(rows[:, 0].mean()), 2),
                             "on_taxel": round(float(rows[:, 1].sum() / max(rows[:, 2].sum(), 1e-9)), 2),
                             "face_deg": round(_face_deg(s, PINCH_FINGER[name]))}
        current[0] = None
    t = np.array([r[0] for r in probe.rows])
    cmd = np.array([r[1][12:16] for r in probe.rows])
    speed = np.abs(np.diff(cmd, axis=0)).max(1) / np.diff(t)
    rho = {}
    for f in ("index", "middle", "ring"):
        dh = np.array([r[3][f] for r in probe.rows])
        dr = np.array([r[4][f] for r in probe.rows])
        rho[f] = round(spearman(dh[dh < 60.0], dr[dh < 60.0]), 2)
    return {"thumb_peak_dps": round(float(speed.max())), "thumb_p99_dps": round(float(np.percentile(speed, 99))),
            "rho": rho, "pinch": pinches}


def jittered(method: str, n: int, seed: int = 0) -> dict:
    """Physics, generalisation: n random variants per pinch (fingers +-8 deg, thumb preference
    +-5 deg, the operator touching: gap 0), each from the open hand (1 s) + 0.8 s hold. Share of
    variants with both tip sensors > 0.5 N at the end, mean on-taxel share, mean face angle."""
    from leap_teleop.learned.data import _pinch_pose  # noqa: PLC0415  (fake-hand pinch sampler)
    from leap_teleop.learned.data import PINCH_TARGETS

    rng = np.random.default_rng(seed)
    s = TeleopSession(method, hand="v7")
    out = {}
    for target, gesture, _ in PINCH_TARGETS:
        if target[0] == "side":
            continue
        f = target[1] if target[0] == "tip" else target[1][0]
        both, on, face = [], [], []
        for _ in range(n):
            g = GESTURES[gesture]
            pose = HandPose()
            for finger in pose.fingers:
                a = np.array(g.fingers.get(finger, [0, 15, 20, 10]), dtype=np.float64)
                pose.fingers[finger] = a + rng.normal(0, [4, 8, 8, 8])
            prefer = np.array(g.thumb[2], dtype=np.float64) + rng.normal(0, 5, 4)
            pose.thumb = s.human.solve_thumb(pose, target, prefer, 0.0)
            s2 = TeleopSession(method, hand="v7")
            s2.run_for(0.3)
            s2.play(pose, MOVE_S)
            s2.run_for(MOVE_S + HOLD_S)
            loaded = s2.tactile.loaded()
            both.append(loaded.get("thumb_tip", 0.0) > BOTH_N and loaded.get(f"{f}_tip", 0.0) > BOTH_N)
            a, b = _tip_contacts(s2)
            on.append(a / b if b > 0 else 0.0)
            face.append(_face_deg(s2, f))
        out[gesture] = {"both": round(float(np.mean(both)), 2), "on_taxel": round(float(np.mean(on)), 2),
                        "face_deg": round(float(np.mean(face)))}
    return out


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--methods", nargs="+", default=["ik", "gp_affine_nomid"], choices=METHODS)
    p.add_argument("--no-physics", action="store_true")
    p.add_argument("--jitter", type=int, default=0, help="also N random variants per pinch (physics)")
    p.add_argument("--only-jitter", action="store_true")
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args(argv)
    s = TeleopSession("affine", hand="v7")
    results = {}
    for m in args.methods:
        r = {} if args.only_jitter else kinematic(s, m)
        if not args.no_physics and not args.only_jitter:
            r.update(physics(m))
        if args.jitter:
            r["jitter"] = jittered(m, args.jitter)
        results[m] = r
        print(f"[bench] {m}: {json.dumps(r)}", flush=True)
    if args.out:
        args.out.write_text(json.dumps(results, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
