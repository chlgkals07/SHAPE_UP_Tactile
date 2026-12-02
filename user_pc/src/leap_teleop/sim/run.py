"""Scripted human hand -> real retargeter -> LEAP Hand in MuJoCo, with videos and a metric table.

    MUJOCO_GL=egl python3 -m leap_teleop.sim.run                       # all gestures, all methods
    MUJOCO_GL=egl python3 -m leap_teleop.sim.run --gestures pinch_index --methods ik --gap-mm 13

The retargeter is the one leap_manus runs (ManusLeapRetargeter with config/manus_leap.yaml and
config/postures.yaml); only its input is synthetic. Calibration is done the way
tools/calibrate_manus.py does it, from the scripted open hand and fist.

Methods:
  affine      --thumb affine
  ik          --thumb ik, config as tracked (pinch blending etc.)
  ik_noblend  --thumb ik with pinch blending off (the IK before 12/01)
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np

from leap_teleop.config import ManusCalibration, load_manus_leap, load_postures
from leap_teleop.hand.joints import ANGLE_NAMES
from leap_teleop.kinematics import LEAP_URDF, Chain, load_chain
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter
from leap_teleop.sim.human_hand import (
    FINGERS, GESTURES, Gesture, HandPose, HumanHandModel, gesture_pose, trajectory,
)
from leap_teleop.tools.calibrate_manus import hand_scale, offsets_usable, open_thumb_offsets_mm
from leap_teleop.types import Reading

USER_PC = Path(__file__).resolve().parents[3]
METHODS = ("affine", "ik", "ik_noblend")
RATE_HZ = 50.0
LEAP_TIPS = {"thumb": "thumb_tip_head", "index": "index_tip_head", "middle": "middle_tip_head",
             "ring": "ring_tip_head"}
# A fixed, arbitrary wrist pose for the glove frame: the retargeter must not care.
GLOVE_FRAME = np.array([[0.0, -1.0, 0.0], [0.6, 0.0, -0.8], [0.8, 0.0, 0.6]])
GLOVE_ORIGIN = np.array([0.3, -0.1, 1.2])


@dataclass
class Result:
    gesture: str
    method: str
    gap_mm: float  # synthetic glove gap at contact
    human_gap_mm: float | None  # keypoint distance at hold (thumb tip vs target)
    leap_gap_mm: float | None  # LEAP thumb tip vs the same target on the LEAP hand
    ik_tip_residual_mm: float | None  # |LEAP thumb tip - IK tip target| at hold
    thumb_deg: list[float]
    index_deg: list[float]
    at_limit: list[str]
    max_jump_deg: float


def make_calibration(human: HumanHandModel, chain: Chain, cfg, fist_pose) -> ManusCalibration:
    """Same steps as tools/calibrate_manus.py, with the scripted open hand and fist."""
    open_hand = human.human_hand(gesture_pose(human, GESTURES["open"]), GLOVE_FRAME, GLOVE_ORIGIN)
    fist_hand = human.human_hand(gesture_pose(human, GESTURES["fist"]), GLOVE_FRAME, GLOVE_ORIGIN)
    calibration = ManusCalibration(open_hand.angles, fist_hand.angles, hand_scale(chain, open_hand))
    probe = ManusLeapRetargeter(cfg, calibration, fist_pose, chain, "ik")
    tip_mm, ip_mm = open_thumb_offsets_mm(probe, open_hand, cfg.urdf_offset_deg[12:16])
    if offsets_usable(tip_mm, ip_mm):
        calibration = replace(calibration, thumb_tip_offset_mm=tip_mm, thumb_ip_offset_mm=ip_mm)
    return calibration


def make_retargeter(method: str, cfg, calibration, fist_pose, chain) -> ManusLeapRetargeter:
    if method == "affine":
        return ManusLeapRetargeter(cfg, calibration, fist_pose, chain, "affine")
    if method == "ik":
        return ManusLeapRetargeter(cfg, calibration, fist_pose, chain, "ik")
    if method == "ik_noblend":
        return ManusLeapRetargeter(replace(cfg, pinch_blend_mm=(0.0, 0.0)), calibration, fist_pose,
                                   chain, "ik")
    raise ValueError(f"unknown method {method!r}; choose from {METHODS}")


def leap_point(chain: Chain, q_deg: np.ndarray, target: tuple) -> np.ndarray:
    """The LEAP counterpart of a human contact target (metres, URDF frame)."""
    q = {str(i): np.radians(v) for i, v in enumerate(q_deg)}
    kind = target[0]
    if kind == "tip":
        return chain.link_position(LEAP_TIPS[target[1]], q)
    if kind == "mid":
        return np.mean([chain.link_position(LEAP_TIPS[f], q) for f in target[1]], axis=0)
    if kind == "side":  # middle of the index middle phalanx (dip link origin .. fingertip origin)
        return 0.5 * (chain.link_position("dip", q) + chain.link_position("fingertip", q))
    raise ValueError(target)


def run_gesture(name: str, method: str, gap_mm: float, *, human, chain, cfg, fist_pose,
                calibration, record: bool = False):
    gesture: Gesture = GESTURES[name]
    retarget = make_retargeter(method, cfg, calibration, fist_pose, chain)
    goal = gesture_pose(human, gesture, gap_mm)
    frames, prev, max_jump = [], None, 0.0
    lo, hi = (np.degrees(x) for x in chain.limits([str(i) for i in range(16)]))
    hold_q = hold_hand = hold_targets = None
    t = 0.0
    for phase, pose in [("rest", HandPose())] * 5 + trajectory(HandPose(), goal, RATE_HZ):
        t += 1.0 / RATE_HZ
        hand = human.human_hand(pose, GLOVE_FRAME, GLOVE_ORIGIN)
        q = retarget(Reading(timestamp=t, human=hand))
        targets = retarget.thumb_targets(hand, retarget.affine(hand)) if method != "affine" else None
        if prev is not None:
            max_jump = max(max_jump, float(np.abs(q - prev).max()))
        prev = q
        if phase == "hold":
            hold_q, hold_hand, hold_targets = q, hand, targets
        if record:
            frames.append((phase, q.copy(), human.points(pose), targets))
    human_gap = leap_gap = residual = None
    if gesture.check is not None:
        hp = human.points(goal)
        human_gap = float(np.linalg.norm(hp["thumb"][3] - human.contact_point(goal, gesture.check)))
        leap_gap = 1000.0 * float(np.linalg.norm(
            leap_point(chain, hold_q, ("tip", "thumb")) - leap_point(chain, hold_q, gesture.check)))
    if hold_targets is not None:
        residual = 1000.0 * float(np.linalg.norm(
            leap_point(chain, hold_q, ("tip", "thumb")) - hold_targets[0]))
    at_limit = [ANGLE_NAMES[i] for i in range(12, 16)
                if hold_q[i] <= lo[i] + 0.5 or hold_q[i] >= hi[i] - 0.5]
    result = Result(name, method, gap_mm, human_gap, leap_gap, residual,
                    [round(float(v), 1) for v in hold_q[12:16]],
                    [round(float(v), 1) for v in hold_q[0:4]], at_limit, round(max_jump, 1))
    return result, frames


# ---- rendering ---------------------------------------------------------------------------
class Scene:
    """Offscreen MuJoCo renderer: LEAP Hand, IK targets, and the human hand beside it."""

    def __init__(self, chain: Chain, scale: float, width: int = 480, height: int = 480):
        import mujoco

        from leap_teleop.sim.assets import load_leap_model

        self.mj = mujoco
        self.model = load_leap_model()
        self.data = mujoco.MjData(self.model)
        self.renderer = mujoco.Renderer(self.model, height, width)
        self.model.vis.headlight.ambient[:] = 0.45
        self.model.vis.headlight.diffuse[:] = 0.6
        self.qadr = [self.model.joint(str(i)).qposadr[0] for i in range(16)]
        self.scale = scale
        # LEAP palm frame in URDF/world coordinates (same construction as the retargeter).
        across = chain.link_position("mcp_joint", {}) - chain.link_position("mcp_joint_3", {})
        across /= np.linalg.norm(across)
        along = np.array([0.0, 0.0, 1.0])
        normal = np.cross(across, along)
        self.basis = np.column_stack((across, along, normal))
        self.leap_index_mcp = chain.link_position("mcp_joint", {})
        self.cameras = {
            "palm": dict(lookat=[0.0, 0.03, 0.10], distance=0.42, azimuth=165, elevation=-20),
            "human": dict(lookat=[0.0, 0.03, 0.06], distance=0.55, azimuth=165, elevation=-20),
            "side": dict(lookat=[0.0, 0.03, 0.10], distance=0.42, azimuth=100, elevation=-15),
        }

    def _camera(self, name):
        cam = self.mj.MjvCamera()
        for k, v in self.cameras[name].items():
            setattr(cam, k, v)
        return cam

    def _sphere(self, pos, radius, rgba):
        scn = self.renderer.scene
        if scn.ngeom >= scn.maxgeom:
            return
        g = scn.geoms[scn.ngeom]
        self.mj.mjv_initGeom(g, self.mj.mjtGeom.mjGEOM_SPHERE, np.array([radius, 0, 0]),
                             np.asarray(pos, dtype=np.float64), np.eye(3).ravel(),
                             np.asarray(rgba, dtype=np.float32))
        scn.ngeom += 1

    def _bone(self, a, b, radius, rgba):
        scn = self.renderer.scene
        if scn.ngeom >= scn.maxgeom:
            return
        g = scn.geoms[scn.ngeom]
        self.mj.mjv_initGeom(g, self.mj.mjtGeom.mjGEOM_CAPSULE, np.zeros(3), np.zeros(3),
                             np.eye(3).ravel(), np.asarray(rgba, dtype=np.float32))
        self.mj.mjv_connector(g, self.mj.mjtGeom.mjGEOM_CAPSULE, radius,
                              np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64))
        scn.ngeom += 1

    def human_to_world(self, p_mm: np.ndarray, anchor_mm: np.ndarray) -> np.ndarray:
        """Human palm-frame point -> LEAP world, index MCP on index MCP, scaled by the retargeter's s."""
        return self.leap_index_mcp + self.scale * self.basis @ ((p_mm - anchor_mm) / 1000.0)

    def render(self, q_deg, human_pts=None, targets=None, camera="palm",
               show_leap: bool = True) -> np.ndarray:
        """One panel. show_leap=False draws only the (scaled) human hand at the LEAP's place."""
        for adr, v in zip(self.qadr, np.radians(q_deg)):
            self.data.qpos[adr] = v
        self.mj.mj_kinematics(self.model, self.data)
        opt = self.mj.MjvOption()
        if not show_leap:
            opt.geomgroup[:] = 0
        self.renderer.update_scene(self.data, self._camera(camera), opt)
        if show_leap and targets is not None:
            self._sphere(targets[0], 0.008, (1.0, 0.85, 0.0, 0.95))  # IK tip target
            self._sphere(targets[1], 0.006, (1.0, 0.5, 0.0, 0.95))   # IK IP target
        if not show_leap and human_pts is not None:
            anchor = human_pts["index"][0]
            skin = (0.93, 0.72, 0.58, 1.0)
            root = self.human_to_world(human_pts["wrist"], anchor)
            for chain_name in ("thumb",) + FINGERS:
                pts = [self.human_to_world(p, anchor) for p in human_pts[chain_name]]
                self._bone(root, pts[0], 0.005, skin)
                for a, b in zip(pts[:-1], pts[1:]):
                    self._bone(a, b, 0.008, skin)
                tip = (0.85, 0.25, 0.25, 1.0) if chain_name in ("thumb", "index") else skin
                self._sphere(pts[-1], 0.010, tip)
        return self.renderer.render()

    def panels(self, q_deg, human_pts, targets) -> np.ndarray:
        """[human hand (scaled) | LEAP + IK targets, palm view | LEAP, side view]"""
        return np.concatenate([
            self.render(q_deg, human_pts, None, "human", show_leap=False),
            self.render(q_deg, None, targets, "palm"),
            self.render(q_deg, None, targets, "side"),
        ], axis=1)


def write_video(path: Path, images: list[np.ndarray], fps: float = RATE_HZ) -> None:
    import imageio.v2 as imageio

    path.parent.mkdir(parents=True, exist_ok=True)
    with imageio.get_writer(path, fps=fps, codec="libx264", quality=7, macro_block_size=8) as w:
        for im in images:
            w.append_data(im)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=USER_PC / "config/manus_leap.yaml")
    parser.add_argument("--postures", type=Path, default=USER_PC / "config/postures.yaml")
    parser.add_argument("--gestures", nargs="+", default=list(GESTURES), choices=list(GESTURES))
    parser.add_argument("--methods", nargs="+", default=list(METHODS), choices=METHODS)
    parser.add_argument("--gap-mm", type=float, default=0.0,
                        help="glove-like thumb gap at contact (Manus reports 10-35 mm)")
    parser.add_argument("--out", type=Path, default=USER_PC / "sim_out")
    parser.add_argument("--no-video", action="store_true", help="metrics only (no MuJoCo needed)")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    cfg = load_manus_leap(args.config)
    fist_pose = load_postures(args.postures)[1]
    chain = load_chain(LEAP_URDF)
    human = HumanHandModel()
    calibration = make_calibration(human, chain, cfg, fist_pose)
    print(f"[sim] scale {calibration.scale:.3f}, open thumb offset tip "
          f"{np.round(calibration.thumb_tip_offset_mm, 1).tolist()} mm")
    scene = None if args.no_video else Scene(chain, calibration.scale)
    results = []
    for name in args.gestures:
        for method in args.methods:
            result, frames = run_gesture(name, method, args.gap_mm, human=human, chain=chain,
                                         cfg=cfg, fist_pose=fist_pose, calibration=calibration,
                                         record=scene is not None)
            results.append(result)
            print(f"[sim] {name:13s} {method:10s} human gap {fmt(result.human_gap_mm)} "
                  f"LEAP gap {fmt(result.leap_gap_mm)} IK residual {fmt(result.ik_tip_residual_mm)} "
                  f"thumb {result.thumb_deg} limit {result.at_limit} jump {result.max_jump_deg}")
            if scene is not None:
                images = [scene.panels(q, hp, tg) for _, q, hp, tg in frames]
                write_video(args.out / f"{name}__{method}__gap{args.gap_mm:g}.mp4", images)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"metrics_gap{args.gap_mm:g}.json").write_text(
        json.dumps([asdict(r) for r in results], indent=1, ensure_ascii=False), encoding="utf-8")
    return 0


def fmt(v: float | None) -> str:
    return "   -  " if v is None else f"{v:6.1f}"


if __name__ == "__main__":
    raise SystemExit(main())
