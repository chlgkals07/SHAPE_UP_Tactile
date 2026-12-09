"""Approach naturalness: open -> gesture (1 s) -> hold (0.8 s), pulp vs off, kinematic, 50 Hz."""
import sys, ast, numpy as np
from dataclasses import replace
from leap_teleop.sim.session import TeleopSession
from leap_teleop.sim.human_hand import GESTURES, HandPose, gesture_pose, smoothstep
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter, human_tip
from leap_teleop.kinematics import load_chain
from leap_teleop.sim.face_replay import V7_URDF
from leap_teleop.types import Reading
s = TeleopSession("affine", hand="v7"); v7 = load_chain(V7_URDF); F = s.cfg.thumb_face.sensors
SL = {"index": slice(0, 4), "middle": slice(4, 8), "ring": slice(8, 12)}
def nn(c, f):
    q = {str(i): v for i, v in enumerate(np.radians(c + s.cfg.urdf_offset_deg))}
    Rt, _ = v7.link_pose(F["thumb"].link, q); Rf, _ = v7.link_pose(F[f].link, q)
    return float((Rt @ F["thumb"].normal) @ (Rf @ F[f].normal))
def run(kw):
    pulp = replace(s.cfg, thumb_face=replace(s.cfg.thumb_face, **{"enabled": True, "target": "pulp", **kw}))
    out = []
    for g, f in (("pinch_index", "index"), ("pinch_middle", "middle"), ("tripod", "index"), ("pinch_ring", "ring"), ("power", "middle"), ("fist", "index")):
        rts = [ManusLeapRetargeter(c, s.calibration, s.fist_pose, s.chain, "ik") for c in (s.cfg, pulp)]
        a, b = gesture_pose(s.human, GESTURES["open"]), gesture_pose(s.human, GESTURES[g], 0.0)
        D, C, dh = [], [], []
        for i in range(90):
            h = s._palm_hand(HandPose.lerp(a, b, smoothstep(min(1, (i + 1) / 50))))
            c0, c1 = (r(Reading(timestamp=0.02 * (i + 1), human=h)) for r in rts)
            D.append(c1 - c0); C.append(c1); dh.append(1000 * np.linalg.norm(h.point("thumb_tip") - human_tip(h, f)))
        D, C = np.array(D), np.array(C); idx = np.r_[12:16, SL[f]]
        corr = D[:, idx]; mx = np.abs(corr).max(0)
        tv = np.abs(np.diff(corr[:50], axis=0)).sum(0)
        rev = float(np.max(np.where(mx > 3, tv / np.maximum(np.abs(corr[49]), 1), 1)))
        on = [d for d, row in zip(dh, corr) if np.abs(row).max() > 2]
        drift = float(np.abs(C[89] - C[50]).max())
        sp = float((np.abs(np.diff(C, axis=0)).max(1) / 0.02).max())
        out.append(f"{g[:12]:12s} nn {nn(C[-1], f):+.2f} (off {nn(C[-1]-D[-1], f):+.2f}) corr max {np.abs(corr[-1]).max():4.0f} rev {rev:3.1f} onset {on[0] if on else 0:3.0f}mm drift {drift:4.1f} peak {sp:4.0f}")
    print(kw); print("\n".join("   " + o for o in out), flush=True)
for a in sys.argv[1:]:
    run(ast.literal_eval(a))
