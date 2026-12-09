"""Pre-contact keyframes + operator-driven press (experimental, sim only).

Why: a keyframe / GP label that already presses the thumb into the finger fixes the contact
force by the label, not by the operator (gp_affine pinch_ring: 18.8 N, whatever the operator
does). For tactile data the force has to come from the operator, so the two stages are split:

  1. geometry (pre-contact): the per-finger GP (residual_gp, affine base, no midpoints), with
     pinch labels solved to *touch*, not press (pads meet, 0 mm squeeze). It brings the thumb
     sensor face-to-face with the finger sensor, smoothly.
  2. press: how far the operator closes the pinch past where they touched at calibration,
       squeeze_k = s_k + MARGIN_MM - s(h),   s = (human thumb tip - anchor_k) . n_anchor   (mm)
     signed separation along the anchor's pad normal (a firm pinch shows in a glove as the
     tips overlapping, so a plain distance would grow again past contact). Per pinch keyframe
     k: anchor_k = the human fingertip (or midpoint of two, tripod) the thumb tip was nearest
     to at calibration, s_k the separation there (glove error included). Pad normal from the
     glove skeleton: n = across-palm axis x distal bone. Zero when the thumb tip is more than
     HUMAN_TANGENT_MM off the anchor sideways.
     Both found from the recording itself, no hand-set contact table.
  3. contact latch (only while stage 1 agrees: its thumb + finger within POSE_GATE_DEG of
     the keyframe's label, so a power grasp whose glove thumb tip passes a fingertip does not
     latch onto a pinch; several active keyframes are blended, not switched). Hysteresis:
     a keyframe that passed the gate stays engaged until the squeeze returns to 0, since
     the squeeze itself moves stage 1 away from the label: squeezing changes the glove's thumb angles (curl), and stage 1 maps that
     curl into a sliding robot thumb (38-54 mm off the pad, sim 12/09). So while the operator
     is in contact the thumb + that finger are pulled to the keyframe's touching label,
     weight squeeze / MARGIN_MM (0 just before touch, 1 at the calibrated touch): the contact
     configuration is held and only the depth varies.
  4. press: the robot thumb pad is pushed GAIN * squeeze into the keyframe's robot finger pad
     (along that pad's normal) by a small IK on the thumb + that finger, warm-started at the
     latched pose.

On a position-controlled hand the contact force is ~ stiffness x penetration, so the press
depth is the force command and it is a continuous function of the operator's squeeze.
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np

from leap_teleop.kinematics import Chain, least_squares
from leap_teleop.retarget import contact_ik as C
from leap_teleop.retarget.dexpilot import human_tips
from leap_teleop.retarget.keyframe import FINGER, THUMB, pad_points
from leap_teleop.retarget.residual_gp import ResidualGPRetargeter
from leap_teleop.types import HumanHand, Reading

TIP_INDEX = {"index": 2, "middle": 3, "ring": 4}  # rows of human_tips()
ANCHORS = (("index",), ("middle",), ("ring",), ("index", "middle"), ("middle", "ring"))
MARGIN_MM = 3.0   # robot pads start to load 3 mm before the operator's calibrated touch
GAIN = 2.5        # robot press (mm) per mm of operator squeeze (sim: ~0.3 N per mm of press)
MAX_PRESS_MM = 15.0
HUMAN_TANGENT_MM = (15.0, 25.0)
POSE_GATE_DEG = (25.0, 45.0)  # stage-1 thumb + finger vs the keyframe label (joint-space norm)  # human thumb tip off the anchor sideways: full below, none above
DISTAL = {"index": "Index", "middle": "Middle", "ring": "Ring"}  # stage-1 robot pad distance: full press below, none above


def _ramp(x: float, lo: float, hi: float) -> float:
    """1 below lo, 0 above hi, linear between."""
    return float(np.clip((hi - x) / (hi - lo), 0.0, 1.0))


class PreContactRetargeter:
    def __init__(self, cfg, calibration, fist_pose, chain: Chain,
                 keyframes: Mapping[str, tuple[HumanHand, str | None]]) -> None:
        self.cfg = cfg
        self.chain = chain
        self.pads = pad_points()
        self.geometry = ResidualGPRetargeter(cfg, calibration, fist_pose, chain, keyframes,
                                             base="affine", press_mm=0.0)
        self.refs: dict[str, tuple[tuple[str, ...], str, float]] = {}  # name -> anchor, finger, d
        for name, (human, target) in keyframes.items():
            if target in FINGER and human_tips(human) is not None:
                dist = {a: self._human_dist_mm(human, a) for a in ANCHORS}
                anchor = min(dist, key=dist.get)
                self.refs[name] = (anchor, target, self.separation_mm(human, anchor)[0])
        self.last_squeeze: dict[str, float] = {}
        self.last_press: dict[str, float] = {}
        self.engaged: set[str] = set()

    # same interface as the other retargeters
    def affine(self, human) -> np.ndarray:
        return self.geometry.affine(human)

    def thumb_targets(self, human, command=None):
        return None

    @staticmethod
    def _human_dist_mm(human: HumanHand, anchor: tuple[str, ...]) -> float:
        tips = human_tips(human)
        point = np.mean([tips[TIP_INDEX[f]] for f in anchor], axis=0)
        return 1000.0 * float(np.linalg.norm(tips[1] - point))

    @staticmethod
    def separation_mm(human: HumanHand, anchor: tuple[str, ...]) -> tuple[float, float]:
        """(along the anchor's pad normal, sideways) of the human thumb tip, mm."""
        nodes = {n: np.asarray(p[:3], float) for n, p in human.nodes}
        across = human.point("index_mcp") - human.point("pinky_mcp")
        normals, tips = [], []
        for f in anchor:
            tip = nodes[f"{DISTAL[f]}/TIP"]
            bone = tip - nodes[f"{DISTAL[f]}/DIP"]
            n = np.cross(across, bone)
            normals.append(n / np.linalg.norm(n))
            tips.append(tip)
        n = np.mean(normals, axis=0)
        n /= np.linalg.norm(n)
        rel = human.point("thumb_tip") - np.mean(tips, axis=0)
        along = float(rel @ n)
        return 1000.0 * along, 1000.0 * float(np.linalg.norm(rel - along * n))

    def squeeze_mm(self, human: HumanHand, name: str) -> float:
        anchor, _, s_ref = self.refs[name]
        along, side = self.separation_mm(human, anchor)
        return max(0.0, s_ref + MARGIN_MM - along) * _ramp(side, *HUMAN_TANGENT_MM)

    def _pads(self, q: Mapping[str, float], link: str):
        rot_t, pos_t = self.chain.link_pose("thumb_fingertip", q)
        rot_f, pos_f = self.chain.link_pose(link, q)
        return (pos_t + rot_t @ self.pads["thumb_fingertip"], pos_f + rot_f @ self.pads[link],
                rot_f @ C.PAD_NORMAL)

    def press(self, command_deg: np.ndarray, finger: str, depth_mm: float) -> np.ndarray:
        """``command_deg`` with the thumb pad pushed ``depth_mm`` further into ``finger``'s pad.

        One linear step: the minimum-norm joint change (thumb + that finger's flexion) that
        moves the two pads ``depth_mm`` toward each other along the finger pad's normal,
        dq = J_n^T / (J_n J_n^T) * depth. Linear in the depth, so the command is as smooth as
        the operator's squeeze; once the pads touch, the joints can't follow it and the
        position controller turns the residual into force. (A full Cartesian IK with goals
        for both pads only achieved about half the depth and barely changed the force, sim 12/09.)"""
        _, flex, link, _ = FINGER[finger]
        offset = self.cfg.urdf_offset_deg
        q_cmd = np.radians(command_deg + offset)
        names = THUMB + flex
        idx = [int(n) for n in names]
        q = {str(i): q_cmd[i] for i in range(16)}
        p_t, p_f, n_f = self._pads(q, link)
        sep0 = float((p_t - p_f) @ n_f)
        jac = np.empty(len(names))
        eps = 1e-4
        for k, name in enumerate(names):
            pt, pf, _ = self._pads(dict(q, **{name: q[name] + eps}), link)
            jac[k] = (float((pt - pf) @ n_f) - sep0) / eps
        dq = -jac / (jac @ jac) * depth_mm / 1000.0  # separation decreases by depth
        out = np.asarray(command_deg, float).copy()
        out[idx] += np.degrees(dq)
        return out

    def __call__(self, reading: Reading) -> np.ndarray:
        geo = self.geometry(reading)  # filtered stage-1 command
        human = reading.human
        self.last_press = {}
        if human.nodes is None or human_tips(human) is None:
            return geo
        weights, depths = {}, {}
        for name, (_, finger, _) in self.refs.items():
            squeeze = self.squeeze_mm(human, name)
            self.last_squeeze[name] = squeeze
            if squeeze <= 0.0:
                self.engaged.discard(name)
                continue
            idx = [int(n) for n in THUMB + FINGER[finger][1]]
            label = self.geometry.robot_keyframes[name]
            gate = _ramp(float(np.linalg.norm(geo[idx] - label[idx])), *POSE_GATE_DEG)
            if gate >= 1.0:
                self.engaged.add(name)
            if name in self.engaged:  # hold the contact while the operator squeezes
                gate = 1.0
            w = min(squeeze / MARGIN_MM, 1.0) * gate
            if w > 0.0:
                weights[name], depths[name] = w, min(GAIN * squeeze, MAX_PRESS_MM)
        if not weights:
            return geo
        total = sum(weights.values())
        latch = sum(w * self.geometry.robot_keyframes[n] for n, w in weights.items()) / total
        out = geo.copy()
        for name in weights:
            idx = [int(n) for n in THUMB + FINGER[self.refs[name][1]][1]]
            w = max(weights.values())
            out[idx] = (1.0 - w) * geo[idx] + w * latch[idx]
        for name, w in weights.items():
            share = w / total
            self.last_press[name] = depths[name] * share * min(w, 1.0)
            out = self.press(out, self.refs[name][1], self.last_press[name])
        return out
