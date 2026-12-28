"""Manus glove (HumanHand) -> LEAP Hand command: affine fingers, affine or IK thumb.

Affine: range joints (*_flex and thumb_cmc_side) = clip((h - h_open) / (h_closed - h_open), 0, 1)
        * fist target (thumb IP may bend back to -thumb_ip_extend_max_deg);
        finger *_side = side_gain * (h - h_open), then flex-side coupling.
Thumb IK, BiDex style (leap-hand/Bidex_Manus_Teleop matches the last two points of each finger).
Radians, URDF frame, positions in cm:
    min |tip(q) - tip*|^2 + w_ip |ip(q) - ip*|^2 + w_p |q - q_aff|^2 + w_s |q - q_prev|^2
Four joints for one 3D tip leave a family of solutions; the IP joint point picks the one that
follows the operator's own thumb. Near a pinch (thumb_ik.pinch_blend_mm) the targets move toward
"LEAP index tip + the operator's thumb-from-index-tip vector", so a pinch lands on the LEAP index
tip (the index follows by angles, the thumb by positions; alone they miss by ~8 cm, 12/01).
Optional face term (thumb_face in config/manus_leap.yaml, off by default):
    + lambda_face * w(d_h) * (1 + n_thumb(q) . n_partner)^2
n_*: outward normals of the thumb / partner tip Paxini faces in the URDF root frame (the
partner's from its affine command), w: smoothstep in the operator's thumb-partner tip distance.
It is dimensionless (0 when the faces are opposed, 1 - cos(misalignment)), next to tip residuals
in cm: lambda_face * (1 - cos theta)^2 costs as much as a tip error of sqrt(that) cm.
Design rationale:
docs/superpowers/specs/2026-10-28-manus-leap-thumb-ik-rationale.md
"""

from __future__ import annotations

import numpy as np

from leap_teleop.config import ManusCalibration, ManusLeapConfig
from leap_teleop.filters import OneEuroFilter
from leap_teleop.hand.joints import ANGLE_NAMES
from leap_teleop.kinematics import Chain, least_squares
from leap_teleop.types import HAND_DOF, HumanHand, Reading

THUMB_MODES = ("ik", "affine")
THUMB = slice(12, 16)
THUMB_JOINTS = ("12", "13", "14", "15")
INDEX = slice(0, 4)
INDEX_JOINTS = ("0", "1", "2", "3")
IP = 15  # thumb_ip_flex
RANGE_GROUPS = ((1, 2, 3), (5, 6, 7), (9, 10, 11), (12, 13, 14, 15))
SIDE_FLEX_PAIRS = ((0, 1), (4, 5), (8, 9))  # index, middle, ring
MIN_SPAN_DEG = 10.0
IS_RANGE = np.array([n.endswith("_flex") or n == "thumb_cmc_side" for n in ANGLE_NAMES])
CM = 100.0
RESET_GAP_S = 0.5  # input gap after which IK warm start and filter history are stale
# Face-term partner: LEAP joints and the operator's tip (a keypoint, or a raw Manus node).
PARTNER_JOINTS = {"index": ("0", "1", "2", "3"), "middle": ("4", "5", "6", "7"),
                  "ring": ("8", "9", "10", "11")}
PARTNER_SLICE = {"index": slice(0, 4), "middle": slice(4, 8), "ring": slice(8, 12)}
PARTNER_NODE = {"index": "Index/TIP", "middle": "Middle/TIP", "ring": "Ring/TIP"}
DIP_NODE = {"index": "Index/DIP", "middle": "Middle/DIP", "ring": "Ring/DIP"}


def smoothstep_weight(distance_mm: float, near: float, far: float) -> float:
    """1 at distance <= near, 0 at >= far, C1-smooth in between; no memory (same both ways)."""
    s = float(np.clip((far - distance_mm) / (far - near), 0.0, 1.0))
    return s * s * (3.0 - 2.0 * s)


def human_tip(human: HumanHand, finger: str) -> np.ndarray | None:
    """The operator's fingertip in the keypoint frame: index from the keypoints, others from
    the raw Manus nodes (same message, same frame). None when the glove did not send it."""
    if finger == "index" and human.keypoints is not None:
        return human.point("index_tip")
    for name, pose in human.nodes or ():
        if name == PARTNER_NODE[finger]:
            point = np.asarray(pose[:3], dtype=np.float64)
            return point if np.all(np.isfinite(point)) else None
    return None


def human_node(human: HumanHand, name: str) -> np.ndarray | None:
    for node, pose in human.nodes or ():
        if node == name:
            point = np.asarray(pose[:3], dtype=np.float64)
            return point if np.all(np.isfinite(point)) else None
    return None


def tip_gate(human: HumanHand, finger: str, tip: np.ndarray, gate_mm) -> float:
    """1 when the operator's thumb tip is at ``finger``'s tip (pinch), 0 when it lies along the
    finger (fist, key pinch, power): |thumb - DIP| - |thumb - tip| through gate_mm."""
    low, high = gate_mm
    dip = human_node(human, DIP_NODE[finger])
    if high <= low or dip is None:
        return 1.0
    thumb = human.point("thumb_tip")
    margin = 1000.0 * float(np.linalg.norm(thumb - dip) - np.linalg.norm(thumb - tip))
    return 1.0 - smoothstep_weight(margin, low, high)


def _unit(vector: np.ndarray) -> np.ndarray:
    return vector / max(float(np.linalg.norm(vector)), 1e-9)


def _palm_basis(across: np.ndarray, along: np.ndarray, flip_normal: bool = False) -> np.ndarray:
    """Columns: across (toward the index side), along (toward the fingers), palm normal."""
    across = _unit(across)
    along = _unit(along - (along @ across) * across)
    normal = np.cross(across, along)
    return np.column_stack((across, along, -normal if flip_normal else normal))


def human_palm_basis(human: HumanHand, flip_normal: bool = False) -> np.ndarray:
    return _palm_basis(
        human.point("index_mcp") - human.point("pinky_mcp"),
        human.point("middle_mcp") - human.point("wrist"),
        flip_normal,
    )


class ManusLeapRetargeter:
    def __init__(
        self,
        cfg: ManusLeapConfig,
        calibration: ManusCalibration,
        fist_pose: np.ndarray,
        chain: Chain,
        thumb_mode: str = "ik",
    ) -> None:
        if thumb_mode not in THUMB_MODES:
            raise ValueError(f"thumb_mode must be one of {THUMB_MODES}")
        self._cfg = cfg
        self._chain = chain
        self._thumb_mode = thumb_mode
        sources = list(cfg.sources)
        self._h_open = calibration.open_angles[sources]
        self._span = calibration.closed_angles[sources] - self._h_open
        self._scale = calibration.scale
        self._fist = np.array(fist_pose, dtype=np.float64)
        if self._fist.shape != (HAND_DOF,):
            raise ValueError(f"fist_pose must have shape ({HAND_DOF},)")
        for name, value in cfg.fist_override_deg.items():
            self._fist[ANGLE_NAMES.index(name)] = value
        self._lower, self._upper = chain.limits(THUMB_JOINTS)
        # LEAP reference frame at q = 0: thumb base and palm axes (ring stands in for pinky).
        self._thumb_base = chain.link_position("thumb_temp_base", {})
        self._leap_basis = _palm_basis(
            chain.link_position("mcp_joint", {}) - chain.link_position("mcp_joint_3", {}),
            np.array([0.0, 0.0, 1.0]),
        )
        # Subtracted from the IK targets (metres, URDF frame). The bias moves the tip only.
        to_urdf = self._leap_basis / 1000.0
        self._tip_shift = to_urdf @ (calibration.thumb_tip_offset_mm - cfg.thumb_tip_bias_mm)
        self._ip_shift = to_urdf @ calibration.thumb_ip_offset_mm
        self._face = cfg.thumb_face if cfg.thumb_face.enabled else None
        self.last_face_weight = 0.0  # w(d_h) of the latest tick (for logs and replays)
        if self._face is not None:  # thumb tip head and face normal in the thumb distal link
            rotation, ip = chain.link_pose("thumb_fingertip", {})
            self._tip_in_distal = rotation.T @ (chain.link_position("thumb_tip_head", {}) - ip)
            if cfg.thumb_face.sensors["thumb"].link != "thumb_fingertip":
                raise ValueError("thumb_face.sensors.thumb.link must be thumb_fingertip")
            self._thumb_face_normal = cfg.thumb_face.sensors["thumb"].normal
        self._sensor_target = self._face is not None and self._face.target == "sensor"
        self._pulp = self._face is not None and self._face.target == "pulp"
        self._offset = self._face is not None and self._face.target == "offset"
        self.last_finger_weights: dict[str, float] = {}  # pulp: w_f of the latest tick
        self._finger_dev: dict[str, np.ndarray] = {}  # pulp: last finger offsets (warm start)
        self._beta = 0.0  # this tick's pinch blend weight (sensor target)
        if self._sensor_target or self._offset:  # tip head -> thumb face centre, distal frame
            self._centre_from_tip = cfg.thumb_face.sensors["thumb"].center_m - self._tip_in_distal
        self._q_prev: np.ndarray | None = None
        self._thumb_corr: np.ndarray | None = None  # pulp: last thumb correction (rad)
        self._filter = OneEuroFilter(cfg.one_euro_min_cutoff, cfg.one_euro_beta)
        self._last: tuple[float, np.ndarray] | None = None

    def __call__(self, reading: Reading) -> np.ndarray:
        if reading.human is None:
            raise ValueError("ManusLeapRetargeter needs a human-hand reading")
        # Sources repeat the latest reading every tick; the filter needs increasing time.
        if self._last is not None and reading.timestamp <= self._last[0]:
            return self._last[1].copy()
        if self._last is not None and reading.timestamp - self._last[0] > RESET_GAP_S:
            self._q_prev, self._thumb_corr, self._finger_dev = None, None, {}
            self._filter.reset()
        command = self.affine(reading.human)
        if self._offset and reading.human.keypoints is not None:
            self.apply_dip_offsets(reading.human, command)
        if self._thumb_mode == "ik" and reading.human.keypoints is not None:
            command[THUMB] = self.thumb_ik(reading.human, command)  # the existing command
            if self._pulp:  # + a bounded correction toward opposed tip sensor faces
                dt = 0.0 if self._last is None else reading.timestamp - self._last[0]
                self.pulp_ik(reading.human, command, dt)
        else:
            self._q_prev = None  # when keypoints return, restart IK from the affine thumb
        output = self._filter.filter(command, reading.timestamp)
        self._last = (reading.timestamp, output)
        return output.copy()

    def affine(self, human: HumanHand) -> np.ndarray:
        """All 16 joints from the glove angles (degrees), coupling applied."""
        delta = human.angles[list(self._cfg.sources)] - self._h_open
        command = np.where(IS_RANGE, 0.0, self._cfg.side_gain * delta)
        for group in RANGE_GROUPS:
            group = np.array(group)
            usable = np.abs(self._span[group]) >= MIN_SPAN_DEG
            ratios = np.zeros(group.size)
            ratios[usable] = np.clip(delta[group[usable]] / self._span[group[usable]], 0.0, 1.0)
            # A joint the glove barely moved borrows its finger's median ratio.
            if usable.any():
                ratios[~usable] = float(np.median(ratios[usable]))
            command[group] = ratios * self._fist[group]
        # Thumb IP (15) may bend back past the open pose, like a human thumb does.
        extend = self._cfg.thumb_ip_extend_max_deg
        if extend > 0.0 and abs(self._span[IP]) >= MIN_SPAN_DEG and self._fist[IP] > 0.0:
            ratio = delta[IP] / self._span[IP]
            if ratio < 0.0:
                command[IP] = max(ratio * self._fist[IP], -extend)
        for side, flex in SIDE_FLEX_PAIRS:
            bend = np.clip(command[flex] / self._cfg.flex_max_deg, 0.0, 1.0)
            limit = self._cfg.side_max_deg * (1.0 - bend) + self._cfg.side_floor_deg
            command[side] = np.clip(command[side], -limit, limit)
        return command

    def thumb_ik(self, human: HumanHand, command: np.ndarray) -> np.ndarray:
        """Thumb joints (degrees) matching the operator's thumb tip and IP joint."""
        offset = self._cfg.urdf_offset_deg[THUMB]
        tip_target, ip_target = self.thumb_targets(human, command)
        prior = np.radians(command[THUMB] + offset)
        previous = prior if self._q_prev is None else self._q_prev
        w_ip, w_p, w_s = (np.sqrt(w) for w in (
            self._cfg.ip_weight, self._cfg.prior_weight, self._cfg.smooth_weight))
        face = self.face_target(human, command)

        def residual(q: np.ndarray) -> np.ndarray:
            tip, ip = self.thumb_points(q)
            return np.concatenate((
                (tip - tip_target) * CM,
                w_ip * (ip - ip_target) * CM,
                w_p * (q - prior),
                w_s * (q - previous),
            ))

        if self._sensor_target or self._offset:  # thumb point: tip head + beta (centre - head)
            beta, slide = self._beta, self._beta * self._centre_from_tip

            def residual(q: np.ndarray) -> np.ndarray:  # noqa: F811
                rotation, ip = self._chain.link_pose("thumb_fingertip", dict(zip(THUMB_JOINTS, q)))
                tip = ip + rotation @ (self._tip_in_distal + slide)
                terms = [
                    (tip - tip_target) * CM,
                    w_ip * (ip - ip_target) * CM,
                    w_p * (q - prior),
                    w_s * (q - previous),
                ]
                if face is not None:
                    root, n_partner = face
                    terms.append([root * (1.0 + (rotation @ self._thumb_face_normal) @ n_partner)])
                return np.concatenate(terms)
        elif face is not None:  # + sqrt(lambda_face w) * (1 + n_thumb . n_partner); one FK pass
            root, n_partner = face

            def residual(q: np.ndarray) -> np.ndarray:  # noqa: F811
                rotation, ip = self._chain.link_pose("thumb_fingertip", dict(zip(THUMB_JOINTS, q)))
                tip = ip + rotation @ self._tip_in_distal
                return np.concatenate((
                    (tip - tip_target) * CM,
                    w_ip * (ip - ip_target) * CM,
                    w_p * (q - prior),
                    w_s * (q - previous),
                    [root * (1.0 + (rotation @ self._thumb_face_normal) @ n_partner)],
                ))

        # ponytail: 10 iterations per tick (~3 ms worst case); warm start keeps converging
        # next tick. Unreachable targets would otherwise burn all iterations every tick.
        lower, upper = self._lower, self._upper
        if self._cfg.ip_joint == "affine":
            # Joint 15 (thumb IP) follows the glove's ThumbIPStretch directly; IK uses 12-14.
            # Tip-only solutions otherwise leave 15 nearly straight (11/03 on hardware).
            fixed = float(np.clip(prior[3], lower[3], upper[3]))
            lower, upper = lower.copy(), upper.copy()
            lower[3] = upper[3] = fixed
            previous = previous.copy()
            previous[3] = fixed
        solved = least_squares(residual, previous, lower, upper, iterations=10)
        self._q_prev = solved
        return np.degrees(solved) - offset

    def face_target(
        self, human: HumanHand, command: np.ndarray,
    ) -> tuple[float, np.ndarray] | None:
        """(sqrt(lambda_face * w(d_h)), partner face normal) for this tick, or None when off."""
        self.last_face_weight = 0.0
        if self._face is None or self._pulp or self._offset:
            return None
        partner = self._face.partner
        tip = human_tip(human, partner)
        if tip is None:
            return None
        d_h = float(np.linalg.norm(human.point("thumb_tip") - tip)) * 1000.0
        weight = smoothstep_weight(d_h, *self._face.blend_mm)
        self.last_face_weight = weight
        if weight == 0.0 or self._face.weight == 0.0:
            return None
        q = np.radians(command[PARTNER_SLICE[partner]]
                       + self._cfg.urdf_offset_deg[PARTNER_SLICE[partner]])
        _, normal = self.sensor_face(partner, dict(zip(PARTNER_JOINTS[partner], q)))
        return float(np.sqrt(self._face.weight * weight)), normal

    def pulp_ik(self, human: HumanHand, command: np.ndarray, dt: float = 0.0) -> bool:
        """thumb_face.target pulp (retarget/pulp_pinch.py). False when no finger is near."""
        from leap_teleop.retarget import pulp_pinch

        face = self._face
        thumb_h = human.point("thumb_tip")
        weights, vectors = {}, {}
        rotation = self._leap_basis @ human_palm_basis(human, self._cfg.flip_normal).T
        for f in face.fingers:
            tip = human_tip(human, f)
            if tip is None:
                continue
            weight = smoothstep_weight(float(np.linalg.norm(thumb_h - tip)) * 1000.0,
                                       *face.blend_mm)
            if weight > 0.0:
                weight *= tip_gate(human, f, tip, face.tip_gate_mm)
            if weight > 0.0:
                weights[f] = weight
                vectors[f] = self._scale * rotation @ (thumb_h - tip)
        self.last_finger_weights = weights
        if not weights:
            self._finger_dev, self._thumb_corr = {}, None
            return False
        offset = self._cfg.urdf_offset_deg[THUMB]
        tip_target, ip_target = self.thumb_targets(human)
        base = np.radians(command[THUMB] + offset)  # the existing thumb command
        corr = np.zeros(4) if self._thumb_corr is None else self._thumb_corr
        start = base + corr
        # Move the IP target with the pinch, by the thumb's own tip-to-face-centre offset.
        rotation_t, _ = self._chain.link_pose("thumb_fingertip", dict(zip(THUMB_JOINTS, start)))
        tip_from_centre = rotation_t @ (self._tip_in_distal - face.sensors["thumb"].center_m)
        total = sum(weights.values())
        shift = np.zeros(3)
        for f, w in weights.items():
            q = np.radians(command[PARTNER_SLICE[f]] + self._cfg.urdf_offset_deg[PARTNER_SLICE[f]])
            centre, _ = self.sensor_face(f, dict(zip(PARTNER_JOINTS[f], q)))
            shift += w / max(1.0, total) * (centre + vectors[f] + tip_from_centre - tip_target)
        thumb, fingers = pulp_pinch.solve(
            self, human, command, start, base, tip_target, ip_target + shift,
            weights, vectors, self._finger_dev)
        # The objective is not convex: when the weights move, the optimum can jump branch.
        # The correction (not the command) moves at most max_rate_dps; off at dt 0.
        beta = min(1.0, total)
        step = np.radians(face.max_rate_dps) * min(max(dt, 0.0), 0.1)
        bound_t = np.radians([face.thumb_dev_deg] * 3 + [face.ip_dev_deg]) * beta
        new = thumb - base
        if step > 0.0:
            new = corr + np.clip(new - corr, -step, step)
        new = np.clip(new, -bound_t, bound_t)
        self._thumb_corr = new
        command[THUMB] = np.degrees(base + new) - offset
        devs = {}
        for f, q in fingers.items():
            s = PARTNER_SLICE[f]
            aff = np.radians(command[s] + self._cfg.urdf_offset_deg[s])
            last = self._finger_dev.get(f, np.zeros(4))
            dev = q - aff
            if step > 0.0:
                dev = last + np.clip(dev - last, -step, step)
            bound = np.radians(face.finger_dev_deg) * weights[f]
            devs[f] = np.clip(dev, -bound, bound)
            command[s] = np.degrees(aff + devs[f]) - self._cfg.urdf_offset_deg[s]
        self._finger_dev = devs
        return True

    def sensor_face(self, digit: str, joints: dict) -> tuple[np.ndarray, np.ndarray]:
        """Centre and outward normal of a configured sensor face, URDF root frame (m)."""
        face = self._cfg.thumb_face.sensors[digit]
        rotation, position = self._chain.link_pose(face.link, joints)
        return position + rotation @ face.center_m, rotation @ face.normal

    def thumb_face_normal(self, q: np.ndarray) -> np.ndarray:
        return self.sensor_face("thumb", dict(zip(THUMB_JOINTS, q)))[1]

    @property
    def thumb_base(self) -> np.ndarray:
        return self._thumb_base.copy()

    @property
    def palm_normal(self) -> np.ndarray:
        return self._leap_basis[:, 2].copy()

    def thumb_targets(
        self, human: HumanHand, command: np.ndarray | None = None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Operator thumb tip and IP joint moved into the LEAP palm frame (metres, URDF root).

        With ``command`` (the affine LEAP command) and pinch blending on, the targets slide
        toward the LEAP index tip as the operator's thumb approaches their index tip.
        """
        tip, ip = self.raw_thumb_targets(human)
        tip, ip = tip - self._tip_shift, ip - self._ip_shift
        self._beta = 0.0
        if self._sensor_target and human_tip(human, self._face.partner) is not None:
            return self._sensor_pinch_targets(human, command, tip, ip)
        if (self._pulp or self._offset) and command is not None:
            return self._multi_pinch_targets(human, command, tip, ip, sensor=self._offset)
        weight = self.pinch_weight(human)
        if command is None or weight == 0.0:
            return tip, ip
        index_q = np.radians(command[INDEX] + self._cfg.urdf_offset_deg[INDEX])
        index_tip = self._chain.link_position("index_tip_head", dict(zip(INDEX_JOINTS, index_q)))
        rotation = self._leap_basis @ human_palm_basis(human, self._cfg.flip_normal).T
        pinch_tip = index_tip + self._scale * rotation @ (
            human.point("thumb_tip") - human.point("index_tip"))
        shift = weight * (pinch_tip - tip)  # whole thumb moves, so it keeps its shape
        return tip + shift, ip + shift

    def pinch_weights(self, human: HumanHand) -> dict[str, float]:
        """Per finger: pinch_blend_mm ramp on the operator's thumb-to-f tip distance x tip_gate
        (the index ramp alone is the existing blend). No memory."""
        near, far = self._cfg.pinch_blend_mm
        weights = {}
        if far <= 0.0:
            return weights
        thumb = human.point("thumb_tip")
        for f in self._face.fingers:
            f_tip = human_tip(human, f)
            if f_tip is None:
                continue
            weight = float(np.clip((far - np.linalg.norm(thumb - f_tip) * 1000.0) / (far - near), 0.0, 1.0))
            if weight > 0.0 and (f != "index" or self._offset):
                weight *= tip_gate(human, f, f_tip, self._face.tip_gate_mm)
            if weight > 0.0:
                weights[f] = weight
        return weights

    def apply_dip_offsets(self, human: HumanHand, command: np.ndarray) -> None:
        """target offset: finger f's DIP (last joint, carries the tip sensor) dip_offset_deg x w_f
        and PIP pip_offset_deg x w_f less flexed, clipped to the joint limits."""
        weights = self.pinch_weights(human)
        self.last_finger_weights = weights
        for f, w in weights.items():
            for k, amount in ((3, self._face.dip_offset_deg), (2, self._face.pip_offset_deg)):
                joint = PARTNER_SLICE[f].start + k
                lo, _ = self._chain.limits((str(joint),))
                command[joint] = max(command[joint] - amount * w,
                                     float(np.degrees(lo[0])) - self._cfg.urdf_offset_deg[joint])

    def _multi_pinch_targets(self, human, command, tip, ip, sensor: bool = False):
        """pulp mode: the existing index pinch blend, for every finger in thumb_face.fingers.
        Finger f pulls the thumb toward its LEAP tip + the operator's thumb-from-f-tip vector
        with weight (pinch_blend_mm ramp) x tip_gate; weights summing past 1 are normalised.
        With only the index near, this is the existing blend."""
        thumb = human.point("thumb_tip")
        rotation = self._leap_basis @ human_palm_basis(human, self._cfg.flip_normal).T
        pulls = []
        for f, weight in self.pinch_weights(human).items():
            q = np.radians(command[PARTNER_SLICE[f]] + self._cfg.urdf_offset_deg[PARTNER_SLICE[f]])
            joints = dict(zip(PARTNER_JOINTS[f], q))
            head = (self.sensor_face(f, joints)[0] if sensor
                    else self._chain.link_position(f"{f}_tip_head", joints))
            pulls.append((weight, head + self._scale * rotation @ (thumb - human_tip(human, f))))
        if not pulls:
            return tip, ip
        total = sum(w for w, _ in pulls)
        shift = sum(w / max(1.0, total) * (target - tip) for w, target in pulls)
        if sensor:
            self._beta = min(1.0, total)  # thumb point: tip head -> thumb face centre
        return tip + shift, ip + shift

    def _sensor_pinch_targets(self, human, command, tip, ip):
        """thumb_face.target sensor: blend toward the partner's sensor face centre plus the
        operator's thumb-from-partner tip vector; the weight also slides the IK's thumb point
        from the tip head to the thumb face centre (thumb_ik)."""
        self._beta = 0.0
        partner = self._face.partner
        partner_tip = human_tip(human, partner)
        near, far = self._cfg.pinch_blend_mm
        if command is None or partner_tip is None or far <= 0.0:
            return tip, ip
        vector = human.point("thumb_tip") - partner_tip
        weight = float(np.clip((far - np.linalg.norm(vector) * 1000.0) / (far - near), 0.0, 1.0))
        if weight == 0.0:
            return tip, ip
        q = np.radians(command[PARTNER_SLICE[partner]]
                       + self._cfg.urdf_offset_deg[PARTNER_SLICE[partner]])
        centre, _ = self.sensor_face(partner, dict(zip(PARTNER_JOINTS[partner], q)))
        rotation = self._leap_basis @ human_palm_basis(human, self._cfg.flip_normal).T
        shift = weight * (centre + self._scale * rotation @ vector - tip)
        self._beta = weight
        return tip + shift, ip + shift

    def pinch_weight(self, human: HumanHand) -> float:
        """0 far from a pinch .. 1 at a pinch, from the operator's thumb-index tip distance."""
        near, far = self._cfg.pinch_blend_mm
        if far <= 0.0:
            return 0.0
        gap = float(np.linalg.norm(human.point("thumb_tip") - human.point("index_tip"))) * 1000.0
        return float(np.clip((far - gap) / (far - near), 0.0, 1.0))

    def raw_thumb_targets(self, human: HumanHand) -> tuple[np.ndarray, np.ndarray]:
        """thumb_targets without the open-hand offsets and the tip bias (for calibration)."""
        rotation = self._leap_basis @ human_palm_basis(human, self._cfg.flip_normal).T
        base = human.point("thumb_cmc")
        return tuple(
            self._thumb_base + self._scale * rotation @ (human.point(name) - base)
            for name in ("thumb_tip", "thumb_ip")
        )

    def palm_mm(self, vector: np.ndarray) -> np.ndarray:
        """URDF-frame metres -> mm along the LEAP palm axes (across, along, normal)."""
        return self._leap_basis.T @ vector * 1000.0

    def thumb_points(self, q: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """LEAP thumb tip and IP joint (joint 15) positions for thumb joints q (radians, URDF)."""
        joints = dict(zip(THUMB_JOINTS, q))
        return (
            self._chain.link_position("thumb_tip_head", joints),
            self._chain.link_position("thumb_fingertip", joints),
        )
