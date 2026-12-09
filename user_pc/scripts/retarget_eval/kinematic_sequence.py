"""Kinematic sequence: fake hand poses -> retargeter, FK only. Fast iteration on pulp mode."""
import sys, time, numpy as np
from dataclasses import replace
from leap_teleop.sim.session import TeleopSession
from leap_teleop.sim.human_hand import GESTURES, HandPose, gesture_pose, smoothstep
from leap_teleop.sim.sequence import SEQUENCE, PINCH_FINGER
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter
from leap_teleop.kinematics import load_chain
from leap_teleop.sim.face_replay import V7_URDF
from leap_teleop.types import Reading

def run(face_changes, label, iters=None):
    s = TeleopSession("affine", hand="v7")
    cfg = s.cfg
    if face_changes is not None:
        cfg = replace(cfg, thumb_face=replace(cfg.thumb_face, **{"enabled": True, "target": "pulp", **face_changes}))
    rt = ManusLeapRetargeter(cfg, s.calibration, s.fist_pose, s.chain, "ik")
    v7 = load_chain(V7_URDF); F = s.cfg.thumb_face.sensors
    pose = gesture_pose(s.human, GESTURES["open"]); t = 0.0; rows = []
    for name in SEQUENCE[1:]:
        goal = gesture_pose(s.human, GESTURES[name], 0.0)
        for i in range(90):  # 50 Hz: 1 s move + 0.8 s hold
            p = HandPose.lerp(pose, goal, smoothstep(min(1, (i + 1) / 50)))
            t += 0.02
            h = s._palm_hand(p)
            t0 = time.perf_counter(); c = rt(Reading(timestamp=t, human=h)); dt = time.perf_counter() - t0
            rows.append((t, c.copy(), name, i, dt, dict(rt.last_finger_weights)))
        pose = goal
    T = np.array([r[0] for r in rows]); C = np.array([r[1] for r in rows])
    sp = np.abs(np.diff(C, axis=0)).max(1) / 0.02
    out = {"peak": sp.max(), "p99": np.percentile(sp, 99), "solve_p99_ms": 1000 * np.percentile([r[4] for r in rows], 99)}
    pin = {}
    for k, r in enumerate(rows):
        if r[3] == 89 and r[2] in PINCH_FINGER:
            f = PINCH_FINGER[r[2]]
            q = {str(i): v for i, v in enumerate(np.radians(r[1] + cfg.urdf_offset_deg))}
            Rt, Pt = v7.link_pose(F["thumb"].link, q); Rf, Pf = v7.link_pose(F[f].link, q)
            ct, nt = Pt + Rt @ F["thumb"].center_m, Rt @ F["thumb"].normal
            cf, nf = Pf + Rf @ F[f].center_m, Rf @ F[f].normal
            pin[r[2]] = (round(1000 * (ct - cf) @ nf, 1), round(1000 * np.linalg.norm((ct - cf) - ((ct - cf) @ nf) * nf), 1), round(float(nt @ nf), 2))
    out["pinch(normal gap mm, lateral mm, n.n)"] = pin
    worst = np.argsort(sp)[::-1][:4]
    out["worst"] = [(round(T[i + 1], 2), rows[i + 1][2], rows[i + 1][3], int(np.argmax(np.abs(C[i + 1] - C[i]))), round(sp[i])) for i in worst]
    print(label, out, flush=True)

if __name__ == "__main__":
    import ast
    for a in sys.argv[1:]:
        run(ast.literal_eval(a), a)
