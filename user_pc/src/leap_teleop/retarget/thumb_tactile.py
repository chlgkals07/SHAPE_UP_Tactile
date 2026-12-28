"""Affine fingers + thumb-only IK on the thumb's tactile sensor (``leap_manus --thumb tactile``;
checked in simulation only so far).

The structure is the production ``ik`` and WHIRL (arXiv:2609.06009, Manus -> LEAP): index, middle
and ring follow the glove angles joint by joint, only the 4-DoF thumb is solved. What changes is
the thumb target. Replaying the 12/22 recordings showed why the production thumb over-moves:

  - its target is "thumb CMC -> tip x index-length scale (1.57)", 173 mm from the LEAP thumb base
    in the median, but the LEAP thumb reaches 140 mm. The IK chases a point it cannot reach.
  - joint 15 maps the operator's open..fist IP range onto 0..70 deg. In a fist that range is only
    ~12 deg, so a small IP motion is multiplied by ~6.

Objective (positions in cm, angles in rad), over joints 12-15:

    |c(q) - c*|^2                    thumb SENSOR centre on the target (tactile, not the tip point)
  + direction |u(q) - u_h|^2         distal link along the operator's distal phalanx (IP -> tip);
                                     the DIP->tip term of 2506.09384, and BiDex's second point
  + opposition |n(q) - n_h|^2        thumb -> index direction (WHIRL's term)
  + face w (1 + n_thumb . n_f)^2     near a pinch, turn the thumb sensor to the finger's sensor
  + posture |q13,14 - mid-range|^2   one of the two twists of joint 13 (joint term of 2506.09384)
  + prior |q - q_prior|^2 + smooth |q - q_prev|^2

  c*, far from a pinch:  LEAP index MCP + s (operator's thumb tip - index MCP), palm frames
  c*, near finger f:     f's SENSOR centre + s l(d) (operator's thumb-from-f direction),
                         l(d) the rescaling of 2506.09384: 0 below EPS_MM, d again at ``far``
  s = LEAP thumb length / operator's thumb length, measured from the glove skeleton.

No object, grasp class or pose table is involved.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from leap_teleop.kinematics import least_squares
from leap_teleop.retarget.manus_leap import (CM, PARTNER_JOINTS, PARTNER_SLICE, THUMB, THUMB_JOINTS,
                                             MIN_SPAN_DEG, ManusLeapRetargeter, _unit, human_palm_basis,
                                             human_tip, smoothstep_weight, tip_gate)
from leap_teleop.types import HumanHand

FINGERS = ("index", "middle", "ring")
CURL = (1, 2, 5, 6, 9, 10)  # MCP and PIP flexion of index, middle, ring
PINCH_NEAR_MM = (20.0, 35.0)  # operator's thumb to the nearest fingertip: a pinch .. none
PINCH_ALONE_MM = (15.0, 21.0)  # ... and how much farther the second nearest is: a grasp .. a pinch
GRASP_CLOSING = (0.15, 0.4)  # closing of the least closed finger: no whole-hand grasp .. full
SEGMENTS = ("thumb_temp_base", "thumb_pip", "thumb_dip", "thumb_fingertip", "thumb_tip_head")

KP_NM_PER_DEG = 26.4e-3 * 0.93 / 1.8  # motor stiffness at kp 600: 26.4 mA/deg (sim/scene.py)


@dataclass(frozen=True)
class ThumbTactileConfig:
    direction: float = 4.0   # 30 deg off costs as much as a 1 cm position error
    opposition: float = 0.0
    face: float = 2.0
    posture: float = 3.0     # joints 13, 14 toward mid-range (joint regulariser of 2506.09384)
    prior: float = 0.01
    natural: bool = True     # joints 14, 15 do not bend backwards past a human thumb's range
    smooth: float = 0.05
    eps_mm: float = 10.0     # l(d) = 0 below this (2506.09384: 10 mm)
    scale: float = 0.0       # 0 = thumb length ratio
    blend_mm: tuple[float, float] = (10.0, 80.0)  # operator thumb-finger distance: full .. no blend
    gate_mm: tuple[float, float] = (-10.0, 15.0)  # manus_leap.tip_gate, wider so it does not switch
    unbend: bool = False     # near a pinch, thumb_face.dip/pip_offset_deg less finger flexion
    power: float = 0.0       # closed hand, no pinch: thumb target relative to the virtual finger (0..1)
    power_face: float = 2.0  # ... and its sensor turned toward it
    power_closing: tuple[float, float] = (0.1, 0.4)  # mean finger closing (0 open, 1 fist): off .. full
    power_fingers: tuple[str, ...] = ("index", "middle")  # the virtual finger is their mean tip
    press_n: float = 0.0     # a pinch presses on with this force once the operator is as near as press_mm (0: off)
    press_mm: tuple[float, float] = (12.0, 30.0)  # operator thumb-finger distance: full press .. none
    press_max_deg: float = 12.0  # per joint; the 350 mA current limit is reached at 13 deg
    whirl: bool = False      # WHIRL's objective alone: tip point, opposition, no pinch blend


class ThumbTactileRetargeter(ManusLeapRetargeter):
    def __init__(self, cfg, calibration, fist_pose, chain,
                 options: ThumbTactileConfig | None = None) -> None:
        super().__init__(cfg, calibration, fist_pose, chain, "ik")
        self._opt = options or ThumbTactileConfig()
        self._blend, self._gate = self._opt.blend_mm, self._opt.gate_mm
        self._presses = self._opt.press_n > 0.0
        self.last_press_weight = 0.0
        self._press = cfg.thumb_face.press_mm / 1000.0  # position control: target behind the surface
        rotation, ip = chain.link_pose("thumb_fingertip", {})
        self._tip = rotation.T @ (chain.link_position("thumb_tip_head", {}) - ip)
        sensor = cfg.thumb_face.sensors["thumb"]
        self._centre, self._normal = sensor.center_m, sensor.normal
        self._point = self._tip if self._opt.whirl else self._centre
        points = [chain.link_position(name, {}) for name in SEGMENTS]
        self._length = sum(float(np.linalg.norm(b - a)) for a, b in zip(points, points[1:]))
        self._index_mcp = chain.link_position("mcp_joint", {})
        self._upper = self._upper.copy()  # beyond this joint 12 presses the thumb into the palm
        if self._opt.natural:
            self._lower = self._lower.copy()
            back = np.radians(cfg.thumb_ip_extend_max_deg)
            self._lower[2:] = np.maximum(self._lower[2:], [0.0, -back])
        # Two thumb poses reach the same point with joint 13 twisted either way; this picks one.
        self._rest = np.radians(self._fist[13:15] / 2.0 + cfg.urdf_offset_deg[13:15])
        self._upper[0] = min(self._upper[0], np.radians(cfg.thumb_face.thumb_palm_max_deg))

    def human_scale(self, human: HumanHand) -> float:
        """LEAP / operator thumb length. Bone lengths do not change with the pose."""
        if self._opt.scale > 0.0:
            return self._opt.scale
        nodes = dict(human.nodes or ())
        names = ("Thumb/MCP", "Thumb/PIP", "Thumb/DIP", "Thumb/TIP")
        if any(n not in nodes for n in names):
            return self._scale
        points = [np.asarray(nodes[n][:3], dtype=np.float64) for n in names]
        length = sum(float(np.linalg.norm(b - a)) for a, b in zip(points, points[1:]))
        return self._length / length if length > 0.0 else self._scale

    def finger_weights(self, human: HumanHand) -> tuple[dict, dict]:
        """Pinch weight per finger (0..1, summing to at most 1) and the thumb-from-tip vectors.
        The nearest finger dominates: pulled to several at once, the thumb reaches none."""
        near, far = self._blend
        thumb, weights, vectors, gaps = human.point("thumb_tip"), {}, {}, {}
        for f in FINGERS:
            tip = human_tip(human, f)
            if tip is None:
                continue
            vectors[f] = thumb - tip
            gaps[f] = 1000.0 * float(np.linalg.norm(vectors[f]))
            ramp = float(np.clip((far - gaps[f]) / (far - near), 0.0, 1.0))
            if ramp > 0.0:
                ramp *= tip_gate(human, f, tip, self._gate)
            if ramp > 0.0:
                weights[f] = ramp
        if weights:
            closest = min(gaps[f] for f in weights)
            share = {f: w * np.exp(-(gaps[f] - closest) / 5.0) for f, w in weights.items()}
            total, peak = sum(share.values()), max(weights.values())
            weights = {f: peak * v / total for f, v in share.items()}
        return weights, vectors

    def closing(self, human: HumanHand) -> float:
        """How closed the operator's fingers are: 0 = calibrated open hand, 1 = fist."""
        delta = human.angles[list(self._cfg.sources)] - self._h_open
        usable = [j for j in CURL if abs(self._span[j]) >= MIN_SPAN_DEG]
        return float(np.mean([delta[j] / self._span[j] for j in usable])) if usable else 0.0

    def pinch_alone(self, human: HumanHand) -> float:
        """1 when the thumb is at ONE fingertip and away from the others, 0 when it faces several.

        Power-grasp modes step back by this. The thumb-fingertip distance alone cannot tell: it is 8-45 mm
        in the grasps of 2026-12-24 and 6-10 mm in the pinches of 12-22. The second nearest fingertip is
        3-18 mm farther in the grasps, 22-82 mm in the pinches (a tripod counts as a grasp: 12 mm)."""
        thumb, tips = human.point("thumb_tip"), [human_tip(human, f) for f in FINGERS]
        gaps = sorted(1000.0 * float(np.linalg.norm(thumb - t)) for t in tips if t is not None)
        if len(gaps) < 2:
            return 0.0
        return (smoothstep_weight(gaps[0], *PINCH_NEAR_MM)
                * (1.0 - smoothstep_weight(gaps[1] - gaps[0], *PINCH_ALONE_MM)))

    def grasp_weight(self, human: HumanHand) -> float:
        """1 when index, middle and ring all close, 0 when any of them stays open (most pinches).
        The thumb distance cannot tell: opposed in a power grasp it is 20-80 mm from the tips."""
        delta, closing = human.angles[list(self._cfg.sources)] - self._h_open, []
        for f in FINGERS:
            joints = [j for j in range(PARTNER_SLICE[f].start + 1, PARTNER_SLICE[f].start + 3)
                      if abs(self._span[j]) >= MIN_SPAN_DEG]
            if joints:
                closing.append(float(np.mean([delta[j] / self._span[j] for j in joints])))
        return 1.0 - smoothstep_weight(min(closing), *GRASP_CLOSING) if closing else 0.0

    def virtual_finger(self, human: HumanHand, command: np.ndarray):
        """(operator's, robot's) mean fingertip the thumb works against in a whole-hand grasp:
        keypoint frame and URDF frame (sensor centres), or None without the finger nodes."""
        tips = [human_tip(human, f) for f in self._opt.power_fingers]
        if any(t is None for t in tips):
            return None
        q = np.radians(command + self._cfg.urdf_offset_deg)
        centres = [self.sensor_face(f, dict(zip(PARTNER_JOINTS[f], q[PARTNER_SLICE[f]])))[0]
                   for f in self._opt.power_fingers]
        return np.mean(tips, axis=0), np.mean(centres, axis=0)

    def thumb_ik(self, human: HumanHand, command: np.ndarray) -> np.ndarray:
        opt, offset = self._opt, self._cfg.urdf_offset_deg
        rotation = self._leap_basis @ human_palm_basis(human, self._cfg.flip_normal).T
        scale = self.human_scale(human)
        tip_h, ip_h = human.point("thumb_tip"), human.point("thumb_ip")
        target = self._index_mcp + scale * rotation @ (tip_h - human.point("index_mcp"))
        distal_h = rotation @ _unit(tip_h - ip_h)

        weights, vectors = ({}, {}) if opt.whirl else self.finger_weights(human)
        self.last_finger_weights = weights
        shift, normal, blend = np.zeros(3), np.zeros(3), min(1.0, sum(weights.values()))
        far = self._blend[1]
        for f, w in weights.items():
            if opt.unbend:  # affine fingertips curl their sensors away from the thumb
                face, first = self._cfg.thumb_face, PARTNER_SLICE[f].start
                for joint, amount in ((first + 2, face.pip_offset_deg), (first + 3, face.dip_offset_deg)):
                    command[joint] = max(command[joint] - w * amount, min(command[joint], 0.0))
            q = np.radians(command[PARTNER_SLICE[f]] + offset[PARTNER_SLICE[f]])
            centre, n = self.sensor_face(f, dict(zip(PARTNER_JOINTS[f], q)))
            d = 1000.0 * float(np.linalg.norm(vectors[f]))
            length = max(0.0, d - opt.eps_mm) * far / (far - opt.eps_mm) / 1000.0
            shift += w * (centre + scale * length * rotation @ _unit(vectors[f])
                          - self._press * n - target)
            normal += w * n
        self.last_power_weight = power = 0.0
        self.last_grasp_weight = self.grasp_weight(human)
        if opt.power > 0.0 and not opt.whirl:
            low, high = opt.power_closing
            power = opt.power * (1.0 - smoothstep_weight(self.closing(human), low, high)) * (1.0 - blend)
        virtual = self.virtual_finger(human, command) if power > 0.0 else None
        if virtual is not None:
            self.last_power_weight = power
            shift = shift + power * (virtual[1] + scale * rotation @ (tip_h - virtual[0]) - target)
        target = target + shift
        index_q = np.radians(command[PARTNER_SLICE["index"]] + offset[PARTNER_SLICE["index"]])
        index_tip = self._chain.link_position("index_tip_head",
                                              dict(zip(PARTNER_JOINTS["index"], index_q)))
        oppose_h = rotation @ _unit(human.point("index_tip") - tip_h)

        prior = np.radians(command[THUMB] + offset[THUMB])
        # Joint 15's prior is the operator's own IP bend, degree for degree.
        prior[3] = np.radians(human.angles[self._cfg.sources[15]] - self._h_open[15])
        prior = np.clip(prior, self._lower, self._upper)
        previous = prior if self._q_prev is None else self._q_prev
        # Near a pinch the sensor face, not the operator's phalanx, decides the orientation.
        w_dir, w_opp, w_p, w_s = np.sqrt((0.0 if opt.whirl else opt.direction * (1.0 - blend) * (1.0 - power),
                                          opt.opposition,
                                          opt.prior, opt.smooth))
        w_post = np.sqrt(opt.posture)
        # A face normal is only defined near a pinch; its weight fades with the blend.
        w_face = np.sqrt(opt.face * blend) if blend > 0.0 else 0.0
        normal = _unit(normal) if blend > 0.0 else normal
        distal_axis = _unit(self._tip)
        w_power = np.sqrt(opt.power_face * power) if virtual is not None else 0.0
        toward = _unit(virtual[1] - target) if virtual is not None else np.zeros(3)

        def residual(q: np.ndarray) -> np.ndarray:
            rot, ip = self._chain.link_pose("thumb_fingertip", dict(zip(THUMB_JOINTS, q)))
            point = ip + rot @ self._point
            return np.concatenate((
                (point - target) * CM,
                w_dir * (rot @ distal_axis - distal_h),
                w_opp * (_unit(index_tip - point) - oppose_h),
                [w_face * (1.0 + (rot @ self._normal) @ normal)],
                [w_power * (1.0 - (rot @ self._normal) @ toward)],
                w_post * (q[1:3] - self._rest),
                w_p * (q - prior),
                w_s * (q - previous),
            ))

        solved = least_squares(residual, previous, self._lower, self._upper, iterations=10)
        self._q_prev = solved
        self.last_target = target
        self.last_error_mm = 1000.0 * float(np.linalg.norm(self.thumb_point(solved) - target))
        y = command.copy()
        y[THUMB] = np.degrees(solved) - offset[THUMB]
        if self._presses:
            y = self.pressed(human, y)
            command[:12] = y[:12]
        return y[THUMB]

    def pressed(self, human: HumanHand, command: np.ndarray, share: float = 1.0) -> np.ndarray:
        """``command`` (deg) pressing thumb and pinching fingers against each other with up to ``press_n``.

        The motors are springs of KP_NM_PER_DEG around the command: a command J^T f / kp behind the posture
        presses with f. Thumb and fingers get opposite forces along the line their faces share, so the object
        is squeezed and not pushed away. Goes by the operator's thumb-finger distance alone."""
        opt, offset = self._opt, self._cfg.urdf_offset_deg
        near, far = opt.press_mm
        gaps, on = {}, {}
        for f in FINGERS:
            tip = human_tip(human, f)
            if tip is not None:
                gaps[f] = 1000.0 * float(np.linalg.norm(human.point("thumb_tip") - tip))
                on[f] = smoothstep_weight(gaps[f], near, far) * tip_gate(human, f, tip, self._gate)
        peak = max(on.values(), default=0.0)
        self.last_press_weight = peak * share
        if peak * share <= 0.0:
            return command
        closest = min(gaps[f] for f in on if on[f] > 0.0)
        weight = {f: w * np.exp(-max(gaps[f] - closest, 0.0) / 10.0) for f, w in on.items()}
        total = sum(weight.values())
        q = np.radians(command + offset)
        thumb = dict(zip(THUMB_JOINTS, q[THUMB]))
        n_thumb = self._chain.link_pose("thumb_fingertip", thumb)[0] @ self._normal
        out, push = command.copy(), np.zeros(3)
        for f, w in weight.items():
            joints = dict(zip(PARTNER_JOINTS[f], q[PARTNER_SLICE[f]]))
            face = self._cfg.thumb_face.sensors[f]
            force = opt.press_n * share * peak * w / total * _unit(self.sensor_face(f, joints)[1] - n_thumb)
            jac = self._chain.position_jacobian(face.link, joints, PARTNER_JOINTS[f], face.center_m)[1]
            out[PARTNER_SLICE[f]] += np.clip(jac.T @ force / KP_NM_PER_DEG, -opt.press_max_deg, opt.press_max_deg)
            push -= force
        jac = self._chain.position_jacobian("thumb_fingertip", thumb, THUMB_JOINTS, self._centre)[1]
        out[THUMB] += np.clip(jac.T @ push / KP_NM_PER_DEG, -opt.press_max_deg, opt.press_max_deg)
        out[THUMB] = np.clip(out[THUMB], np.degrees(self._lower) - offset[THUMB], np.degrees(self._upper) - offset[THUMB])
        return out

    def thumb_point(self, q: np.ndarray) -> np.ndarray:
        rot, ip = self._chain.link_pose("thumb_fingertip", dict(zip(THUMB_JOINTS, q)))
        return ip + rot @ self._point
