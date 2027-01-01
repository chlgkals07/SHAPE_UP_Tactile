"""The teleop loop inside MuJoCo, shared by the batch runner and the interactive viewer.

Every physics step (2 ms) the human hand is posed kinematically from the "human/*" actuator
controls (the viewer's Control sliders, or a scripted gesture). Every 20 ms (50 Hz, like
leap_manus) the human keypoints are read from the MuJoCo sites, the 20 glove angles from the
human joints, and the real ManusLeapRetargeter turns them into a LEAP command. The LEAP Hand
then moves under its position actuators and collides with itself.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

from leap_teleop.config import ManusCalibration, load_manus_leap, load_postures
from leap_teleop.hand.joints import ANGLE_NAMES
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter
from leap_teleop.sim.human_hand import (
    FINGERS, GESTURES, HandPose, HumanHandModel, gesture_pose, smoothstep,
)
from leap_teleop.sim.scene import (FINGER_JOINTS, HUMAN_SITES, HUMAN_TO_WORLD, HUMAN_WRIST_POS,
                                   THUMB_JOINTS, build_scene)
from leap_teleop.tools.calibrate_manus import hand_scale, offsets_usable, open_thumb_offsets_mm
from leap_teleop.types import KEYPOINT_NAMES, HumanHand, Reading

USER_PC = Path(__file__).resolve().parents[3]
METHODS = ("affine", "ik", "ik_noblend", "contact", "dexpilot", "dexpilot_cal", "keyframe",
           "gp_affine", "gp_dexpilot", "gp_affine_nomid", "precontact",
           "cik_warm", "cik_cold", "cik_warm_lam", "ik_pulp", "ik_pulp_strong", "ik_offset", "ik_offset20", "learned",
           "ik_tactile", "ik_tactile_unbend", "ik_tactile_power", "ik_touch", "power_guide", "power_touch", "synergy", "synergy_touch", "primitives", "vector",
           "whirl", "thumb_aniso", "thumb_decoupled", "thumb_vframe", "thumb_hybrid",
           "thumb_decoupled_fan", "thumb_hybrid_fan", "geort", "geort_base")
# Keyframe calibration poses -> robot target: the finger the thumb pinches (contact IK),
# "dexpilot" (affine fingers + DexPilot's opposed thumb) or None (the affine command).
KEYFRAMES = {"open": None, "fist": "dexpilot", "pinch_index": "index", "pinch_middle": "middle",
             "pinch_ring": "ring", "tripod": "index", "key_pinch": "dexpilot", "power": "dexpilot"}
RETARGET_HZ = 50.0
# LEAP bodies per digit, distal first (for contact checks).
DIGIT_BODIES = {
    "thumb": ("thumb_fingertip", "thumb_dip"),
    "index": ("fingertip", "dip"),
    "middle": ("fingertip_2", "dip_2"),
    "ring": ("fingertip_3", "dip_3"),
}


def pose_to_ctrl(pose: HandPose) -> dict[str, float]:
    out = {f"human/thumb_{j}": np.radians(v) for j, v in zip(THUMB_JOINTS, pose.thumb)}
    for f in FINGERS:
        out.update({f"human/{f}_{j}": np.radians(v) for j, v in zip(FINGER_JOINTS, pose.fingers[f])})
    return out


def with_changes(cfg, changes):
    """``cfg`` with "field=value" changes; lists as 20:90, nested fields as thumb_face.weight."""
    for change in changes:
        path, _, text = change.partition("=")
        outer, _, inner = path.partition(".")
        owner = getattr(cfg, outer, None) if inner else cfg
        name = inner or outer
        if outer == "fist_override_deg" and name in ANGLE_NAMES:  # a mapping, not a dataclass
            cfg = replace(cfg, fist_override_deg={**owner, name: float(text)})
            continue
        if not text or not hasattr(owner, name):
            raise ValueError(f"unknown setting {change!r}")
        old = getattr(owner, name)
        if isinstance(old, bool):
            if text not in ("true", "false"):
                raise ValueError(f"{path} is true or false, not {text!r}")
            value = text == "true"
        elif isinstance(old, (int, float)):
            value = float(text)
        elif isinstance(old, str):
            value = text
        elif isinstance(old, (tuple, np.ndarray)):
            value = tuple(float(v) for v in text.split(":"))
            if len(value) != len(old):
                raise ValueError(f"{path} needs {len(old)} values, like 20:90")
            value = np.array(value) if isinstance(old, np.ndarray) else value
        else:
            raise ValueError(f"{path} cannot be changed from the command line")
        owner = replace(owner, **{name: value})
        cfg = replace(cfg, **{outer: owner}) if inner else owner
    return cfg


def method_spec(text: str) -> str:
    """argparse type: a method, optionally with @field=value changes."""
    if text.split("@")[0] not in METHODS:
        raise argparse.ArgumentTypeError(f"unknown method {text!r}; choose from {', '.join(METHODS)}")
    return text


def make_retargeter(method: str, cfg, calibration, fist_pose, chain, hand_chain=None,
                    keyframes=None):
    """``chain``: leap_teleop's kinematics (dex-urdf, as leap_manus uses). ``hand_chain``: the
    simulated hand's own kinematics, used by the experimental "contact" method.
    ``method`` may carry config changes: "ik@pinch_blend_mm=20:90@thumb_face.enabled=true"."""
    thumb, changes, start = [], [], cfg
    if "@" in method:
        method, *changes = method.split("@")
        thumb = [c.removeprefix("thumb.") for c in changes if c.startswith("thumb.")]  # ThumbTactileConfig
        cfg = with_changes(cfg, [c for c in changes if not c.startswith(("thumb.", "touch.", "guide.", "syn.", "vec.", "prim.", "opp."))])
    if method == "affine":
        return ManusLeapRetargeter(cfg, calibration, fist_pose, chain, "affine")
    if method == "ik":
        return ManusLeapRetargeter(cfg, calibration, fist_pose, chain, "ik")
    if method in ("ik_tactile", "ik_tactile_unbend", "ik_tactile_power", "whirl"):  # affine fingers + thumb-only IK (retarget/thumb_tactile.py)
        from leap_teleop.retarget.thumb_tactile import ThumbTactileConfig, ThumbTactileRetargeter

        options = (ThumbTactileConfig(whirl=True, opposition=2.0) if method == "whirl"
                   else ThumbTactileConfig(unbend=method != "ik_tactile", power=float(method == "ik_tactile_power")))
        return ThumbTactileRetargeter(cfg, calibration, fist_pose, chain, with_changes(options, thumb))
    if method in ("thumb_aniso", "thumb_decoupled", "thumb_vframe", "thumb_hybrid",
                  "thumb_decoupled_fan", "thumb_hybrid_fan"):  # full-16-DoF thumb opposition
        from leap_teleop.retarget.thumb_oppose import ThumbOpposeConfig, ThumbOpposeRetargeter
        from leap_teleop.retarget.thumb_tactile import ThumbTactileConfig

        opp = [c.removeprefix("opp.") for c in changes if c.startswith("opp.")]
        fan = method.endswith("_fan")
        base_mode = method.removeprefix("thumb_").removesuffix("_fan")
        return ThumbOpposeRetargeter(
            cfg, calibration, fist_pose, chain,
            with_changes(ThumbTactileConfig(unbend=True), thumb),
            with_changes(ThumbOpposeConfig(mode=base_mode, spread_fan=fan), opp),
        )
    if method == "power_guide":  # ik_tactile_unbend + the power-grasp guide (leap_manus --grasp power)
        from leap_teleop.retarget.power_guide import PowerGuideConfig, PowerGuideRetargeter
        from leap_teleop.retarget.thumb_tactile import ThumbTactileConfig

        guide = [c.removeprefix("guide.") for c in changes if c.startswith("guide.")]
        return PowerGuideRetargeter(cfg, calibration, fist_pose, chain,
                                    with_changes(ThumbTactileConfig(unbend=True), thumb),
                                    with_changes(PowerGuideConfig(), guide))
    if method in ("synergy", "synergy_touch"):  # leap_manus --grasp synergy (+ contact feedback)
        from leap_teleop.retarget.tactile_synergy import SynergyConfig, TactileSynergyRetargeter
        from leap_teleop.retarget.thumb_tactile import ThumbTactileConfig

        own = [c.removeprefix("syn.") for c in changes if c.startswith("syn.")]
        return TactileSynergyRetargeter(cfg, calibration, fist_pose, chain,
                                        with_changes(ThumbTactileConfig(unbend=True), thumb),
                                        with_changes(SynergyConfig(touch=method == "synergy_touch"), own))
    if method == "primitives":  # leap_manus --grasp primitives
        from leap_teleop.retarget.hand_primitives import HandPrimitivesRetargeter, PrimitivesConfig
        from leap_teleop.retarget.tactile_synergy import SynergyConfig
        from leap_teleop.retarget.thumb_tactile import ThumbTactileConfig

        pick = lambda prefix: [c.removeprefix(prefix) for c in changes if c.startswith(prefix)]  # noqa: E731
        return HandPrimitivesRetargeter(cfg, calibration, fist_pose, chain, with_changes(ThumbTactileConfig(unbend=True), thumb),
                                        with_changes(SynergyConfig(finger_free=0.0), pick("syn.")), with_changes(PrimitivesConfig(), pick("prim.")))
    if method == "vector":  # DexPilot-style vectors between the sensor faces, all 16 joints
        from leap_teleop.retarget.vector_pads import VectorPadsConfig, VectorPadsRetargeter

        return VectorPadsRetargeter(cfg, calibration, fist_pose, chain, with_changes(
            VectorPadsConfig(), [c.removeprefix("vec.") for c in changes if c.startswith("vec.")]))
    if method in ("ik_touch", "power_touch"):  # ik_tactile_power / power_guide + touch-driven recruiting
        from leap_teleop.retarget.touch_recruit import TouchRecruitConfig, TouchRecruitRetargeter

        touch = [c.removeprefix("touch.") for c in changes if c.startswith("touch.")]
        under = "power_guide" if method == "power_touch" else "ik_tactile_power"
        base = make_retargeter("@".join([under, *(c for c in changes if not c.startswith("touch."))]),
                               start, calibration, fist_pose, chain)
        return TouchRecruitRetargeter(base, chain, with_changes(TouchRecruitConfig(), touch))
    if method == "ik_pulp":  # thumb_face on, target pulp (config/manus_leap.yaml values)
        face = replace(cfg.thumb_face, enabled=True, target="pulp")
        return ManusLeapRetargeter(replace(cfg, thumb_face=face), calibration, fist_pose, chain, "ik")
    if method == "ik_offset":  # thumb_face target offset: sensor-centre pinch + DIP offset
        face = replace(cfg.thumb_face, enabled=True, target="offset")
        return ManusLeapRetargeter(replace(cfg, thumb_face=face), calibration, fist_pose, chain, "ik")
    if method == "ik_offset20":  # offset with DIP 20 / PIP 0: the largest that still reaches contact (12/09)
        face = replace(cfg.thumb_face, enabled=True, target="offset", dip_offset_deg=20.0, pip_offset_deg=0.0)
        return ManusLeapRetargeter(replace(cfg, thumb_face=face), calibration, fist_pose, chain, "ik")
    if method == "ik_pulp_strong":  # the first pulp setting (12/09): strong, late, large corrections
        face = replace(cfg.thumb_face, enabled=True, target="pulp", face_tol_deg=0.0, blend_mm=(15.0, 50.0),
                       finger_dev_deg=20.0, ip_dev_deg=30.0, thumb_dev_deg=90.0)
        return ManusLeapRetargeter(replace(cfg, thumb_face=face), calibration, fist_pose, chain, "ik")
    if method == "ik_noblend":
        return ManusLeapRetargeter(replace(cfg, pinch_blend_mm=(0.0, 0.0)), calibration,
                                   fist_pose, chain, "ik")
    if method == "contact":
        from leap_teleop.retarget.contact_ik import ContactRetargeter

        return ContactRetargeter(cfg, calibration, fist_pose, hand_chain or chain)
    if method == "dexpilot":
        from leap_teleop.retarget.dexpilot import DexPilotRetargeter

        return DexPilotRetargeter(cfg, calibration, fist_pose, hand_chain or chain)
    if method == "dexpilot_cal":  # scale + wrist origin fitted on the open hand and fist
        from leap_teleop.retarget.dexpilot import DexPilotRetargeter

        return DexPilotRetargeter(cfg, calibration, fist_pose, hand_chain or chain,
                                  {k: keyframes[0][k][0] for k in ("open", "fist")})
    if method.startswith("gp_"):  # ResPilot-style per-finger GP residual
        from leap_teleop.retarget.residual_gp import ResidualGPRetargeter

        kf, mids = keyframes
        return ResidualGPRetargeter(cfg, calibration, fist_pose, hand_chain or chain, kf,
                                    base=method.split("_")[1],
                                    midpoints=None if method.endswith("nomid") else mids)
    if method.startswith("cik_"):  # per-frame IK, continuous objective (IK vs learned map)
        from leap_teleop.retarget.continuous_ik import ContinuousIKRetargeter

        return ContinuousIKRetargeter(cfg, calibration, fist_pose, hand_chain or chain,
                                      keyframes[0], warm=method != "cik_cold",
                                      lam=0.3 if method.endswith("lam") else 0.0)
    if method == "precontact":  # GP to touching labels + press from the operator's squeeze
        from leap_teleop.retarget.precontact import PreContactRetargeter

        return PreContactRetargeter(cfg, calibration, fist_pose, hand_chain or chain, keyframes[0])
    if method == "learned":  # gp_affine_nomid base + learned residual (LEAP_LEARNED_WEIGHTS)
        import os

        from leap_teleop.retarget.learned_map import LearnedMapRetargeter

        weights = Path(os.environ.get("LEAP_LEARNED_WEIGHTS", USER_PC / "learned_out/residual.npz"))
        return LearnedMapRetargeter(cfg, calibration, fist_pose, hand_chain or chain, keyframes[0], weights)
    if method in ("geort", "geort_base"):  # stateless hybrid base (+ residual trained on real glove data)
        import os

        from leap_teleop.retarget.geort_map import GeoRTMapRetargeter

        weights = Path(os.environ.get("LEAP_GEORT_WEIGHTS", USER_PC / "learned_out/geort.npz"))
        return GeoRTMapRetargeter(cfg, calibration, fist_pose, hand_chain or chain,
                                  weights if method == "geort" else None)
    if method == "keyframe":
        from leap_teleop.retarget.keyframe import KeyframeRetargeter

        return KeyframeRetargeter(cfg, calibration, fist_pose, hand_chain or chain, keyframes[0])
    raise ValueError(f"unknown method {method!r}; choose from {METHODS}")


@dataclass
class Contact:
    """A LEAP thumb-vs-digit contact. pad_angle_deg: 0 = straight into the digit's pad."""

    digit: str
    body: str
    force_n: float
    depth_mm: float
    pad_angle_deg: float


class TeleopSession:
    def __init__(self, method: str = "ik", gap_mm: float = 0.0, gravity: bool = False,
                 hand: str = "dex", squeeze_mm: float = 0.0,
                 config: Path | None = None, postures: Path | None = None, extra=None) -> None:
        import mujoco

        self.mj = mujoco
        # The simulated hand can be our V7 build; the retargeter keeps leap_teleop's own
        # kinematics (dex-urdf), exactly as leap_manus runs it on the real hand.
        self.hand = hand
        self.model, self.info = build_scene(gravity=gravity, hand=hand, extra=extra)
        self.tactile = None
        if hand == "v7":  # simulated Paxini taxels on our hand
            from leap_teleop.sim.tactile import TactileSim

            self.tactile = TactileSim(self.model)
        self.data = mujoco.MjData(self.model)
        self.chain = load_chain(LEAP_URDF)
        from leap_teleop.sim.scene import HANDS

        self.hand_chain = load_chain(HANDS[hand])
        self.cfg = load_manus_leap(config or USER_PC / "config/manus_leap.yaml")
        self.fist_pose = load_postures(postures or USER_PC / "config/postures.yaml")[1]
        self.human = HumanHandModel()
        self.gap_mm = gap_mm
        self.squeeze_mm = squeeze_mm  # how much harder than at calibration the operator pinches
        self.calibration = self._calibrate()
        self.method = method
        self.retarget = make_retargeter(method, self.cfg, self.calibration, self.fist_pose,
                                        self.chain, self.hand_chain, self.keyframes())
        self.command = np.zeros(16)  # degrees, last LEAP command
        self.targets = None  # (tip*, ip*) IK targets, world m
        self._next_retarget = 0.0
        self._anim: tuple[float, float, HandPose, HandPose] | None = None
        self.pose = HandPose()
        self.set_pose(self.pose)
        self._pad_normal_local = self._pad_normals()

    # ---- setup ---------------------------------------------------------------------------
    def _calibrate(self) -> ManusCalibration:
        """Same steps as tools/calibrate_manus.py, from the scripted open hand and fist."""
        open_hand = self.human.human_hand(gesture_pose(self.human, GESTURES["open"]))
        fist_hand = self.human.human_hand(gesture_pose(self.human, GESTURES["fist"]))
        cal = ManusCalibration(open_hand.angles, fist_hand.angles, hand_scale(self.chain, open_hand))
        probe = ManusLeapRetargeter(self.cfg, cal, self.fist_pose, self.chain, "ik")
        tip_mm, ip_mm = open_thumb_offsets_mm(probe, open_hand, self.cfg.urdf_offset_deg[12:16])
        if offsets_usable(tip_mm, ip_mm):
            cal = replace(cal, thumb_tip_offset_mm=tip_mm, thumb_ip_offset_mm=ip_mm)
        return cal

    def keyframes(self) -> tuple[dict, dict]:
        """The operator's calibration poses as the glove reports them (with the session's gap:
        a real glove's pinch error is in the recording too), and the poses halfway between
        the open hand and each of them ("open~name")."""
        poses = {name: gesture_pose(self.human, GESTURES[name], self.gap_mm) for name in KEYFRAMES}
        kf = {name: (self._palm_hand(pose), KEYFRAMES[name]) for name, pose in poses.items()}
        mids = {f"open~{name}": self._palm_hand(HandPose.lerp(poses["open"], pose, 0.5))
                for name, pose in poses.items() if name != "open"}
        return kf, mids

    def _palm_hand(self, pose: HandPose) -> HumanHand:
        hand = self.human.human_hand(pose)  # palm frame; nodes in the same frame
        nodes = tuple((n, tuple((np.asarray(p[:3]) - HUMAN_WRIST_POS) @ HUMAN_TO_WORLD) + p[3:])
                      for n, p in self._nodes(pose))  # world -> palm frame (m)
        return HumanHand(hand.angles, hand.keypoints, nodes)

    def set_method(self, method: str) -> None:
        self.method = method
        self.retarget = make_retargeter(method, self.cfg, self.calibration, self.fist_pose,
                                        self.chain, self.hand_chain, self.keyframes())

    def _pad_normals(self) -> dict[str, np.ndarray]:
        """Each distal body's pad direction (local frame): the LEAP palm side (+x) at q = 0."""
        mj, m, d = self.mj, self.model, self.mj.MjData(self.model)
        mj.mj_kinematics(m, d)
        return {b: d.body(b).xmat.reshape(3, 3).T @ np.array([1.0, 0.0, 0.0])
                for bodies in DIGIT_BODIES.values() for b in bodies}

    # ---- human input ---------------------------------------------------------------------
    def set_pose(self, pose: HandPose) -> None:
        """Put the human sliders (ctrl) at this pose."""
        self.pose = pose
        for name, value in pose_to_ctrl(pose).items():
            self.data.ctrl[self.info.human_act[name]] = value

    def play(self, goal: HandPose, seconds: float = 1.0) -> None:
        """Animate the sliders from where they are to ``goal``."""
        self._anim = (self.data.time, seconds, self.current_pose(), goal)

    def gesture(self, name: str, seconds: float = 1.0) -> None:
        self.play(gesture_pose(self.human, GESTURES[name], self.gap_mm - self.squeeze_mm), seconds)

    def current_pose(self) -> HandPose:
        c = {n: np.degrees(self.data.ctrl[a]) for n, a in self.info.human_act.items()}
        pose = HandPose()
        pose.thumb = np.array([c[f"human/thumb_{j}"] for j in THUMB_JOINTS])
        for f in FINGERS:
            pose.fingers[f] = np.array([c[f"human/{f}_{j}"] for j in FINGER_JOINTS])
        return pose

    def human_reading(self) -> HumanHand:
        """What the glove source would deliver: 20 angles (deg) + 8 keypoints (m, world), plus
        every skeleton node as the Manus node publishes them ("Chain/Joint", (x, y, z, q))."""
        sites = {n: self.data.site_xpos[self.info.site[n]].copy() for n in HUMAN_SITES}
        keypoints = np.array([sites[n] for n in KEYPOINT_NAMES])
        pose = self.current_pose()
        return HumanHand(pose.angles(), keypoints, self._nodes(pose))

    def _nodes(self, pose: HandPose) -> tuple:
        pts = self.human.points(pose)
        world = lambda p: tuple(HUMAN_WRIST_POS + HUMAN_TO_WORLD @ p / 1000.0)  # noqa: E731
        out = [("Hand/Invalid", world(pts["wrist"]) + (0.0, 0.0, 0.0, 1.0))]
        for chain, joints in (("Thumb", ("MCP", "PIP", "DIP", "TIP")),) + tuple(
                (f.capitalize(), ("PIP", "IP", "DIP", "TIP")) for f in FINGERS):
            for joint, p in zip(joints, pts[chain.lower()]):
                out.append((f"{chain}/{joint}", world(p) + (0.0, 0.0, 0.0, 1.0)))
        return tuple(out)

    # ---- stepping ------------------------------------------------------------------------
    def step(self) -> None:
        mj, m, d = self.mj, self.model, self.data
        if self._anim is not None:
            t0, dur, a, b = self._anim
            w = smoothstep((d.time - t0) / dur)
            self.set_pose(HandPose.lerp(a, b, w))
            if w >= 1.0:
                self._anim = None
        for name, adr in self.info.human_qadr.items():  # kinematic human hand
            d.qpos[adr] = d.ctrl[self.info.human_act[name]]
            d.qvel[m.joint(name).dofadr[0]] = 0.0
        if d.time >= self._next_retarget:
            mj.mj_kinematics(m, d)
            hand = self.human_reading()
            self.command = self.retarget(Reading(timestamp=d.time + 1.0, human=hand))
            self.targets = (self.retarget.thumb_targets(hand, self.retarget.affine(hand))
                            if self.method != "affine" else None)
            d.ctrl[self.info.leap_act] = np.radians(self.command + self.cfg.urdf_offset_deg)
            self._next_retarget = d.time + 1.0 / RETARGET_HZ
        mj.mj_step(m, d)
        if self.tactile is not None:
            self.tactile.update(d)

    def run_for(self, seconds: float, on_frame=None, fps: float = 50.0) -> None:
        next_frame = self.data.time
        end = self.data.time + seconds
        while self.data.time < end:
            self.step()
            if on_frame is not None and self.data.time >= next_frame:
                on_frame(self)
                next_frame += 1.0 / fps

    # ---- measurements --------------------------------------------------------------------
    def leap_q_deg(self) -> np.ndarray:
        return np.degrees(self.data.qpos[self.info.leap_qadr])

    def tip_gap_mm(self, digit: str) -> float:
        a = self.data.body("thumb_tip_head").xpos
        b = self.data.body(f"{digit}_tip_head").xpos
        return 1000.0 * float(np.linalg.norm(a - b))

    def thumb_contacts(self) -> list[Contact]:
        """Contacts between the LEAP thumb's distal bodies and another digit's distal bodies."""
        mj, m, d = self.mj, self.model, self.data
        body_digit = {m.body(b).id: (dg, b) for dg, bs in DIGIT_BODIES.items() for b in bs}
        out = []
        force = np.zeros(6)
        for i in range(d.ncon):
            c = d.contact[i]
            b1, b2 = m.geom_bodyid[c.geom1], m.geom_bodyid[c.geom2]
            if b1 not in body_digit or b2 not in body_digit:
                continue
            (g1, n1), (g2, n2) = body_digit[b1], body_digit[b2]
            if (g1 == "thumb") == (g2 == "thumb"):
                continue
            other, other_body = (g2, n2) if g1 == "thumb" else (g1, n1)
            mj.mj_contactForce(m, d, i, force)
            pad = d.body(other_body).xmat.reshape(3, 3) @ self._pad_normal_local[other_body]
            normal = c.frame[:3] * (1.0 if g1 == "thumb" else -1.0)  # thumb -> other digit
            angle = float(np.degrees(np.arccos(np.clip(-normal @ pad, -1.0, 1.0))))
            out.append(Contact(other, other_body, float(abs(force[0])), -1000.0 * c.dist, angle))
        return out

    def max_penetration_mm(self) -> float:
        d = self.data
        return max([0.0] + [-1000.0 * d.contact[i].dist for i in range(d.ncon)])
