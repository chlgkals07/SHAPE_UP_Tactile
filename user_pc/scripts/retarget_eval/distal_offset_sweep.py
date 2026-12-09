"""User's idea: keep the human pinch, extend the distal joints (finger DIP, thumb IP) by a fixed
offset, re-solve only the thumb position (12-14) so the thumb face centre meets the finger face
centre. Report n.n, how far the thumb CMC moved, and V7 contacts (housing?)."""
import sys, numpy as np
from leap_teleop.sim.session import TeleopSession
from leap_teleop.sim.human_hand import GESTURES, HandPose, gesture_pose, smoothstep
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter
from leap_teleop.kinematics import load_chain, least_squares
from leap_teleop.sim.face_replay import V7_URDF, Collider
from leap_teleop.types import Reading
s = TeleopSession("affine", hand="v7"); off = s.cfg.urdf_offset_deg
v7 = load_chain(V7_URDF); F = s.cfg.thumb_face.sensors
SL = {"index": (0, 1, 2, 3), "middle": (4, 5, 6, 7), "ring": (8, 9, 10, 11)}
def face(d, q):
    R, P = v7.link_pose(F[d].link, {str(i): np.radians(q[i] + off[i]) for i in range(16)})
    return P + R @ F[d].center_m, R @ F[d].normal
for g, f in (("pinch_index", "index"), ("pinch_middle", "middle"), ("pinch_ring", "ring")):
    rt = ManusLeapRetargeter(s.cfg, s.calibration, s.fist_pose, s.chain, "ik")
    a, b = gesture_pose(s.human, GESTURES["open"]), gesture_pose(s.human, GESTURES[g], 0.0)
    for i in range(90):
        base = rt(Reading(timestamp=0.02 * (i + 1), human=s._palm_hand(HandPose.lerp(a, b, smoothstep(min(1, (i + 1) / 50))))))
    col = Collider(f)
    print(f"{g}: base thumb {np.round(base[12:16]).astype(int)}  {f} {np.round(base[list(SL[f])]).astype(int)}")
    for dip in (0, 10, 20):
        for ip in (0, 20, 40):
            q = base.copy(); q[SL[f][3]] -= dip; q[15] -= ip
            q[SL[f][3]] = max(q[SL[f][3]], -21); q[15] = max(q[15], -77)
            cf, nf = face(f, q)
            def res(x):
                qq = q.copy(); qq[12:15] = np.degrees(x) - off[12:15]
                ct, _ = face("thumb", qq)
                return np.concatenate(((ct - cf - 0.0 * nf) * 100, 0.02 * (x - np.radians(q[12:15] + off[12:15]))))
            lo = np.radians(np.array([-20, -27, -69]) + off[12:15]); hi = np.radians(np.array([110, 140, 109]) + off[12:15])
            best = None
            for seed in ([0, 0, 0], [-15, 20, -15], [15, 20, 0], [0, 40, -20], [-10, 10, 20]):
                x0 = np.clip(np.radians(q[12:15] + np.array(seed) + off[12:15]), lo, hi)
                x = least_squares(res, x0, lo, hi, iterations=80)
                e = float(res(x)[:3] @ res(x)[:3])
                if best is None or e < best[0]:
                    best = (e, x)
            x = best[1]
            q[12:15] = np.degrees(x) - off[12:15]
            ct, nt = face("thumb", q)
            con = col.contacts(q, off)
            kinds = sorted({c["kind"] for c in con if c["depth_mm"] > 0.5})
            print(f"   DIP -{dip:2d}  IP -{ip:2d}: n.n {nt @ nf:+.2f}  centre err {1000*np.linalg.norm(ct-cf):4.1f} mm  CMC moved {np.round(q[12:15]-base[12:15]).astype(int)}  contacts>0.5mm {kinds or '-'}")
