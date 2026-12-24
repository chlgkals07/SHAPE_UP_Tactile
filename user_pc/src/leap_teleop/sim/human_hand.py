"""A scripted human hand that produces the same HumanHand the Manus source does.

Geometry: the Manus skeleton of the 11/17 18:52 recording, open hand (median of the 30 frames
with the straightest index), in the human palm frame used by the retargeter
(x across toward the thumb side, y along toward the fingertips, z palm normal, + = palm side),
millimetres from the wrist node. Manus keypoints come from Manus' own template hand
(bone lengths are identical across sessions), so this is the same hand the glove reports.

Joints: every finger is spread (about -z: + is toward the index side) + three flexions about one lateral axis;
the thumb is CMC opposition + CMC abduction + MCP + IP flexion. The 20 output angles are these
joint angles in HUMAN_ANGLE_NAMES order (0 = the template open hand). The retargeter only uses
angles relative to the recorded open/fist calibration, so absolute Manus offsets do not matter.

Contact gestures (pinches) solve the thumb so that its tip lands exactly on the target:
the ideal input a perfect glove would give. ``pinch_gap_mm`` backs the thumb off along its
own distal bone, to imitate the 10-35 mm gap Manus reports for a real touching pinch.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from leap_teleop.kinematics import least_squares
from leap_teleop.types import HUMAN_ANGLE_NAMES, KEYPOINT_NAMES, HumanHand

MM = 1e-3
FINGERS = ("index", "middle", "ring", "pinky")
# Manus nodes, mm, open hand. Finger rows: MCP joint, PIP, DIP, TIP (Manus "PIP", "IP", "DIP", "TIP").
TEMPLATE = {
    "wrist": [(0.0, 0.0, 0.0)],
    "thumb": [(26.7, 17.1, 19.0), (65.4, 36.1, 37.1), (82.6, 61.1, 53.5), (97.2, 83.6, 62.4)],
    "index": [(55.3, 84.8, 2.4), (65.6, 127.3, -0.6), (71.4, 151.1, -2.2), (76.4, 172.1, -1.8)],
    "middle": [(31.0, 87.9, 0.0), (37.9, 138.7, -0.3), (41.8, 168.0, -0.4), (44.5, 191.3, 5.1)],
    "ring": [(10.7, 87.3, 0.3), (16.6, 133.3, 3.8), (20.3, 162.1, 6.1), (23.0, 184.8, 11.1)],
    "pinky": [(-7.5, 84.8, 2.4), (-13.8, 123.4, 9.0), (-17.0, 143.6, 12.4), (-20.5, 165.7, 14.6)],
}
PALM_CENTER = np.array([30.0, 50.0, 0.0])
Z = np.array([0.0, 0.0, 1.0])
Y = np.array([0.0, 1.0, 0.0])
# Thumb joint bounds (deg): cmc opposition, cmc abduction, mcp, ip.
THUMB_LO = np.radians([-15.0, -30.0, -10.0, -20.0])
THUMB_HI = np.radians([75.0, 40.0, 75.0, 85.0])


def _unit(v: np.ndarray) -> np.ndarray:
    return v / np.linalg.norm(v)


def rot(axis: np.ndarray, angle: float) -> np.ndarray:
    """Rotation matrix about a unit axis (Rodrigues)."""
    k = np.array([[0.0, -axis[2], axis[1]], [axis[2], 0.0, -axis[0]], [-axis[1], axis[0], 0.0]])
    return np.eye(3) + np.sin(angle) * k + (1.0 - np.cos(angle)) * (k @ k)


@dataclass
class HandPose:
    """Joint angles in degrees. Fingers: [spread, mcp, pip, dip]; thumb: [cmc_opp, cmc_abd, mcp, ip]."""

    fingers: dict[str, np.ndarray] = field(
        default_factory=lambda: {f: np.zeros(4) for f in FINGERS})
    thumb: np.ndarray = field(default_factory=lambda: np.zeros(4))

    def copy(self) -> "HandPose":
        return HandPose({f: v.copy() for f, v in self.fingers.items()}, self.thumb.copy())

    def angles(self) -> np.ndarray:
        """The 20 values in HUMAN_ANGLE_NAMES order."""
        t = self.thumb  # ThumbSpread, ThumbCMCStretch, ThumbMCPStretch, ThumbIPStretch
        out = [t[1], t[0], t[2], t[3]]
        for f in FINGERS:
            out.extend(self.fingers[f])
        assert len(out) == len(HUMAN_ANGLE_NAMES)
        return np.array(out, dtype=np.float64)

    @staticmethod
    def lerp(a: "HandPose", b: "HandPose", w: float) -> "HandPose":
        return HandPose({f: (1 - w) * a.fingers[f] + w * b.fingers[f] for f in FINGERS},
                        (1 - w) * a.thumb + w * b.thumb)


class HumanHandModel:
    """Forward kinematics of the template hand. Positions in mm, human palm frame."""

    def __init__(self) -> None:
        self._t = {k: np.array(v, dtype=np.float64) for k, v in TEMPLATE.items()}
        self._bones = {f: np.diff(self._t[f], axis=0) for f in FINGERS}
        self._lateral = {f: _unit(np.cross(_unit(self._t[f][3] - self._t[f][0]), Z)) for f in FINGERS}
        th = self._t["thumb"]
        self._tbones = np.diff(th, axis=0)
        # Opposition swings the thumb about the palm's long axis toward the fingers' front;
        # abduction lifts it out of the palm plane; MCP/IP curl it toward the palm centre.
        self._opp_axis = -Y
        self._abd_axis = _unit(np.cross(_unit(self._tbones[0]), Z))
        self._flex_axis = _unit(np.cross(_unit(self._tbones[1]), PALM_CENTER - th[1]))

    def finger_points(self, finger: str, a: np.ndarray) -> np.ndarray:
        """(4, 3) mm: MCP joint, PIP, DIP, TIP for [spread, mcp, pip, dip] degrees."""
        s, m, p, d = np.radians(a)
        lat = self._lateral[finger]
        base = self._t[finger][0]
        r0 = rot(Z, -s)  # + spread goes toward the index side, as the real glove reports it
        rs = [r0 @ rot(lat, m)]
        rs.append(rs[0] @ rot(lat, p))
        rs.append(rs[1] @ rot(lat, d))
        pts = [base]
        for r, bone in zip(rs, self._bones[finger]):
            pts.append(pts[-1] + r @ bone)
        return np.array(pts)

    def thumb_points(self, a: np.ndarray) -> np.ndarray:
        """(4, 3) mm: CMC, MCP, IP, TIP for [cmc_opp, cmc_abd, mcp, ip] degrees."""
        o, b, m, i = np.radians(a)
        cmc = self._t["thumb"][0]
        r1 = rot(self._opp_axis, o) @ rot(self._abd_axis, b)
        r2 = r1 @ rot(self._flex_axis, m)
        r3 = r2 @ rot(self._flex_axis, i)
        pts = [cmc]
        for r, bone in zip((r1, r2, r3), self._tbones):
            pts.append(pts[-1] + r @ bone)
        return np.array(pts)

    def points(self, pose: HandPose) -> dict[str, np.ndarray]:
        out = {"wrist": self._t["wrist"][0].copy(), "thumb": self.thumb_points(pose.thumb)}
        for f in FINGERS:
            out[f] = self.finger_points(f, pose.fingers[f])
        return out

    def human_hand(self, pose: HandPose, frame: np.ndarray | None = None,
                   origin: np.ndarray | None = None) -> HumanHand:
        """HumanHand (angles deg, keypoints m). ``frame``/``origin`` place the palm in the world."""
        p = self.points(pose)
        named = {
            "wrist": p["wrist"], "thumb_cmc": p["thumb"][0], "thumb_ip": p["thumb"][2],
            "thumb_tip": p["thumb"][3], "index_mcp": p["index"][0], "index_tip": p["index"][3],
            "middle_mcp": p["middle"][0], "pinky_mcp": p["pinky"][0],
        }
        kp = np.array([named[n] for n in KEYPOINT_NAMES]) * MM
        if frame is not None:
            kp = kp @ np.asarray(frame).T
        if origin is not None:
            kp = kp + origin
        return HumanHand(pose.angles(), kp)

    # ---- contact targets -------------------------------------------------------------
    def contact_point(self, pose: HandPose, target: tuple) -> np.ndarray:
        kind = target[0]
        if kind == "tip":
            return self.finger_points(target[1], pose.fingers[target[1]])[3]
        if kind == "mid":  # tripod: between two fingertips
            pts = [self.finger_points(f, pose.fingers[f])[3] for f in target[1]]
            return np.mean(pts, axis=0)
        if kind == "side":  # key pinch: radial side of the middle phalanx
            pts = self.finger_points(target[1], pose.fingers[target[1]])
            return 0.5 * (pts[1] + pts[2]) + 9.0 * self._lateral[target[1]]
        raise ValueError(f"unknown contact target {target!r}")

    def pad_normal(self, finger: str, a: np.ndarray) -> np.ndarray:
        """Unit normal out of the finger's distal pad (palm side), human palm frame."""
        s, m, p, d = np.radians(a)
        lat = self._lateral[finger]
        return rot(Z, -s) @ rot(lat, m + p + d) @ Z

    def solve_thumb(self, pose: HandPose, target: tuple, prefer: np.ndarray,
                    gap_mm: float = 0.0) -> np.ndarray:
        """Thumb angles (deg) putting the thumb tip on ``target`` (then ``gap_mm`` back off).

        Negative ``gap_mm``: the operator squeezes harder; the glove's rigid skeleton then puts
        the thumb tip that far *into* the finger pulp (along the pad normal), as a real glove
        reports a firm pinch as overlapping tips."""
        goal = self.contact_point(pose, target)
        q = self._solve(goal, prefer)
        if gap_mm < 0.0 and target[0] in ("tip", "mid"):
            fingers = (target[1],) if target[0] == "tip" else target[1]
            n = _unit(sum(self.pad_normal(f, pose.fingers[f]) for f in fingers))
            if n @ (self.thumb_points(np.degrees(q))[2] - goal) < 0:  # face the thumb side
                n = -n
            # a squeeze is a curl: mostly thumb MCP/IP, the CMC (opposition, abduction) stays
            return np.degrees(self._solve(goal + gap_mm * n, np.degrees(q), cmc_weight=1.0))
        if gap_mm != 0.0:
            pts = self.thumb_points(np.degrees(q))
            back = _unit(pts[2] - pts[3])  # along the distal bone, away from the contact
            q = self._solve(goal + gap_mm * back, np.degrees(q))
        return np.degrees(q)

    def _solve(self, goal: np.ndarray, prefer: np.ndarray, cmc_weight: float = 0.02) -> np.ndarray:
        pref = np.radians(prefer)
        weight = np.array([cmc_weight, cmc_weight, 0.02, 0.02])

        def residual(q):
            return np.concatenate(((self.thumb_points(np.degrees(q))[3] - goal) / 10.0,
                                   weight * (q - pref)))

        best, best_err = None, np.inf
        for start in (pref, np.radians([40, 10, 30, 30]), np.radians([20, 0, 50, 50])):
            q = least_squares(residual, np.clip(start, THUMB_LO, THUMB_HI), THUMB_LO, THUMB_HI,
                              iterations=200)
            err = np.linalg.norm(self.thumb_points(np.degrees(q))[3] - goal)
            if err < best_err:
                best, best_err = q, err
        return best


# ---- gestures ------------------------------------------------------------------------
@dataclass(frozen=True)
class Gesture:
    name: str
    title: str
    fingers: dict  # finger -> [spread, mcp, pip, dip]
    thumb: tuple | np.ndarray  # fixed angles, or ("contact", target, prefer)
    check: tuple | None = None  # (LEAP thumb vs target) for the metric, same form as target


RELAXED = [0.0, 15.0, 20.0, 10.0]
GESTURES = {
    "open": Gesture("open", "편 손", {}, np.zeros(4)),
    "fist": Gesture("fist", "주먹", {f: [0, 85, 95, 60] for f in FINGERS}, np.array([45, -5, 45, 35])),
    "pinch_index": Gesture(
        "pinch_index", "검지 핀치 (끝–끝)",
        {"index": [0, 50, 60, 25], "middle": RELAXED, "ring": RELAXED, "pinky": RELAXED},
        ("contact", ("tip", "index"), [35, 10, 25, 25]), ("tip", "index")),
    "pinch_middle": Gesture(
        "pinch_middle", "중지 핀치",
        {"index": RELAXED, "middle": [0, 50, 60, 20], "ring": RELAXED, "pinky": RELAXED},
        ("contact", ("tip", "middle"), [45, 10, 30, 25]), ("tip", "middle")),
    "pinch_ring": Gesture(
        "pinch_ring", "약지 핀치",
        {"index": RELAXED, "middle": RELAXED, "ring": [0, 55, 65, 20], "pinky": [0, 30, 35, 15]},
        ("contact", ("tip", "ring"), [55, 10, 35, 30]), ("tip", "ring")),
    "tripod": Gesture(
        "tripod", "세 손가락 집기 (tripod)",
        {"index": [0, 50, 60, 25], "middle": [0, 50, 65, 25], "ring": RELAXED, "pinky": RELAXED},
        ("contact", ("mid", ("index", "middle")), [40, 10, 25, 25]), ("mid", ("index", "middle"))),
    "key_pinch": Gesture(
        "key_pinch", "옆 집기 (key pinch)",
        {f: [0, 70, 90, 50] for f in FINGERS},
        ("contact", ("side", "index"), [20, 0, 20, 15]), ("side", "index")),
    "power": Gesture(
        "power", "원통 쥐기 (power grasp)",
        {f: [0, 55, 65, 40] for f in FINGERS}, np.array([50, 15, 25, 15])),
}


def gesture_pose(model: HumanHandModel, gesture: Gesture, gap_mm: float = 0.0) -> HandPose:
    pose = HandPose()
    for f, a in gesture.fingers.items():
        pose.fingers[f] = np.array(a, dtype=np.float64)
    if isinstance(gesture.thumb, tuple) and gesture.thumb[0] == "contact":
        _, target, prefer = gesture.thumb
        pose.thumb = model.solve_thumb(pose, target, np.array(prefer, dtype=np.float64), gap_mm)
    else:
        pose.thumb = np.array(gesture.thumb, dtype=np.float64)
    return pose


def smoothstep(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return x * x * (3.0 - 2.0 * x)


def trajectory(start: HandPose, goal: HandPose, rate_hz: float = 50.0, move_s: float = 1.0,
               hold_s: float = 0.8) -> list[tuple[str, HandPose]]:
    """start -> goal -> hold -> start, as (phase, pose) per tick."""
    n_move, n_hold = int(move_s * rate_hz), int(hold_s * rate_hz)
    out = [("go", HandPose.lerp(start, goal, smoothstep((i + 1) / n_move))) for i in range(n_move)]
    out += [("hold", goal.copy()) for _ in range(n_hold)]
    out += [("back", HandPose.lerp(goal, start, smoothstep((i + 1) / n_move))) for i in range(n_move)]
    return out
