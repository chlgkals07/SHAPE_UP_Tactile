"""Loaders for the tracked YAML configuration files."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import yaml

from leap_teleop.hand.joints import ANGLE_NAMES
from leap_teleop.types import HAND_DOF, HUMAN_ANGLE_NAMES


def make_posture(changes: Mapping[str, float]) -> np.ndarray:
    """Build a HandCommand (degrees, ANGLE_NAMES order) from named joint values."""
    unknown = sorted(set(changes) - set(ANGLE_NAMES))
    if unknown:
        raise ValueError(f"Unknown LEAP Hand joint names: {unknown}")
    posture = np.zeros(HAND_DOF, dtype=np.float64)
    for name, value in changes.items():
        posture[ANGLE_NAMES.index(name)] = float(value)
    return posture


def _load_mapping(path: str | Path) -> dict:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping")
    return data


def load_postures(path: str | Path) -> tuple[np.ndarray, np.ndarray]:
    """Return (open_pose, fist_pose) as HandCommands."""
    data = _load_mapping(path)
    poses = []
    for key in ("open", "fist"):
        if key not in data:
            raise ValueError(f"{path} is missing the '{key}' posture")
        poses.append(make_posture(data[key] or {}))
    return poses[0], poses[1]


def load_named_posture(path: str | Path, name: str) -> np.ndarray:
    """Return a single named posture from postures.yaml as a HandCommand."""
    data = _load_mapping(path)
    if name not in data:
        raise ValueError(f"{path} is missing the '{name}' posture")
    return make_posture(data[name] or {})


@dataclass(frozen=True)
class LeaderGripperConfig:
    topic: str
    joint_name: str
    open_value: float
    closed_value: float


def load_leader_gripper(path: str | Path) -> LeaderGripperConfig:
    data = _load_mapping(path)
    try:
        cfg = LeaderGripperConfig(
            topic=str(data["topic"]),
            joint_name=str(data["joint_name"]),
            open_value=float(data["open_value"]),
            closed_value=float(data["closed_value"]),
        )
    except KeyError as missing:
        raise ValueError(f"{path} is missing {missing}") from None
    if cfg.open_value == cfg.closed_value:
        raise ValueError("open_value and closed_value must differ")
    return cfg


FACE_PARTNERS = ("index", "ring")
FACE_FINGERS = ("index", "middle", "ring")
FACE_DIGITS = ("thumb",) + FACE_FINGERS
FACE_SOURCES = ("cad", "measured")


@dataclass(frozen=True)
class SensorFace:
    """A Paxini sensor's active face in its URDF link frame (at the joint's zero angle)."""

    link: str
    center_m: np.ndarray  # face centre
    normal: np.ndarray  # outward unit normal of the active face
    source: str  # "cad" (sensors.json fit, not checked on the hand) or "measured"


@dataclass(frozen=True)
class ThumbFaceConfig:
    """Thumb IK face-alignment term (config/manus_leap.yaml thumb_face). Off by default.

    E = weight * w(d_h) * (1 + n_thumb . n_partner)^2, w: smoothstep from 0 at d_h = far
    to 1 at d_h = near (mm, the operator's thumb tip to partner tip), the same curve both ways.
    """

    enabled: bool = False
    partner: str = "index"
    weight: float = 0.0
    blend_mm: tuple[float, float] = (15.0, 50.0)  # (near, far)
    # pulp mode: w_f also needs the operator's thumb tip at f's tip, not along the finger:
    # (|thumb tip - f DIP node| - |thumb tip - f tip|) mm rising from tip_gate_mm[0] (gate 0) to
    # [1] (gate 1). Pinch ~ +20 mm, fist/key/power <= 0. No DIP node: gate 1. [0, 0]: off.
    tip_gate_mm: tuple[float, float] = (0.0, 10.0)
    # Pinch position term. "tip": as without thumb_face (thumb tip head onto the index tip head).
    # "sensor": the pinch blend goes to the partner's sensor face centre and the thumb point it
    # pulls slides from the tip head to the thumb sensor face centre (same blend weight).
    # "offset": no extra optimisation. Near a pinch with finger f (weight: pinch_blend_mm ramp x
    #   tip_gate), the existing thumb IK pulls toward f's tip *sensor face centre* + the operator's
    #   thumb-from-f vector (thumb point slides to the thumb face centre), and f's DIP is commanded
    #   dip_offset_deg * weight less flexed. A function of the hand pose: no memory.
    # "pulp": thumb and every finger close to it (fingers) solved together so the tip sensors'
    # pulp faces meet, opposed (retarget/pulp_pinch.py). The finger may leave its command by at
    # most finger_dev_deg * w, the thumb IP (ip_joint affine) its glove value by ip_dev_deg * w.
    target: str = "tip"
    fingers: tuple[str, ...] = FACE_FINGERS
    finger_dev_deg: float = 15.0
    ip_dev_deg: float = 30.0
    finger_prior: float = 0.3
    pulp_smooth: float = 0.3  # rad weight on the change from the last tick (thumb, finger offsets)
    # pulp mode: thumb joint 12 command at most this (LEAP deg); past it thumb_pip hits palm_lower
    # (V7 CAD: 113-117 deg for joint 13 <= 40 deg, more beyond). 0: no limit.
    thumb_palm_max_deg: float = 110.0
    # pulp mode: no face cost while the two faces are within this angle of opposed (0: always)
    face_tol_deg: float = 0.0
    # "offset": finger f's DIP is commanded this much less flexed, times its pinch weight
    dip_offset_deg: float = 20.0
    pip_offset_deg: float = 0.0  # "offset": same for the PIP (the joint before the DIP)
    # pulp mode: thumb joints 12-14 may leave the existing thumb IK command by thumb_dev_deg * beta
    thumb_dev_deg: float = 15.0
    max_rate_dps: float = 300.0  # pulp mode: thumb and finger offsets move at most this fast (0: off)
    press_mm: float = 3.0  # robot pulp gap = scale * operator gap - press_mm * w (force at touch)
    sensors: Mapping[str, SensorFace] = field(default_factory=dict)


@dataclass(frozen=True)
class ManusLeapConfig:
    """Tracked tuning for the Manus -> LEAP retargeter (config/manus_leap.yaml)."""

    topic: str
    sources: tuple[int, ...]  # per LEAP joint: index into HUMAN_ANGLE_NAMES
    side_gain: np.ndarray  # per LEAP joint, used by *_side joints
    side_max_deg: float
    side_floor_deg: float
    flex_max_deg: float
    flip_normal: bool
    ip_weight: float
    prior_weight: float
    smooth_weight: float
    one_euro_min_cutoff: float
    one_euro_beta: float
    urdf_offset_deg: np.ndarray
    fist_override_deg: Mapping[str, float]  # replaces postures.yaml fist targets for Manus
    ip_joint: str = "ik"  # "affine": thumb joint 15 follows the glove, IK solves 12-14
    thumb_ip_extend_max_deg: float = 0.0  # joint 15 may bend back past open by up to this
    # Hand-tuned shift of the thumb tip IK target, mm, LEAP palm axes (across, along, normal).
    thumb_tip_bias_mm: np.ndarray = field(default_factory=lambda: np.zeros(3))
    # Human thumb-index tip distance (mm) where the thumb target starts moving from the palm
    # frame toward the LEAP index tip (far) and where it fully follows the index tip (near).
    # far 0 = off.
    pinch_blend_mm: tuple[float, float] = (0.0, 0.0)  # (near, far)
    thumb_face: ThumbFaceConfig = field(default_factory=ThumbFaceConfig)


@dataclass(frozen=True)
class ManusCalibration:
    """Per-operator glove calibration (config/manus_calibration.yaml, gitignored)."""

    open_angles: np.ndarray  # HUMAN_ANGLE_NAMES order, degrees
    closed_angles: np.ndarray
    scale: float  # LEAP length / human length
    # Glove thumb target minus the LEAP open thumb, measured with the hand open (mm, LEAP palm
    # axes across/along/normal). Subtracted at run time so an open hand gives an open thumb.
    thumb_tip_offset_mm: np.ndarray = field(default_factory=lambda: np.zeros(3))
    thumb_ip_offset_mm: np.ndarray = field(default_factory=lambda: np.zeros(3))


def _vector3(value, name: str) -> np.ndarray:
    """Optional [x, y, z] list; missing means zeros."""
    if value is None:
        return np.zeros(3)
    vector = np.asarray(value, dtype=np.float64)
    if vector.shape != (3,) or not np.isfinite(vector).all():
        raise ValueError(f"{name} must be three finite numbers [across, along, normal]")
    return vector


def _human_vector(values: Mapping[str, float], name: str) -> np.ndarray:
    missing = sorted(set(HUMAN_ANGLE_NAMES) - set(values))
    unknown = sorted(set(values) - set(HUMAN_ANGLE_NAMES))
    if missing or unknown:
        raise ValueError(f"{name}: missing {missing}, unknown {unknown}")
    return np.array([float(values[n]) for n in HUMAN_ANGLE_NAMES], dtype=np.float64)


def load_manus_leap(path: str | Path) -> ManusLeapConfig:
    data = _load_mapping(path)
    try:
        joint_map = data["joint_map"]
        missing = sorted(set(ANGLE_NAMES) - set(joint_map))
        if missing:
            raise ValueError(f"{path}: joint_map is missing {missing}")
        unknown = sorted(set(joint_map.values()) - set(HUMAN_ANGLE_NAMES))
        if unknown:
            raise ValueError(f"{path}: joint_map uses unknown glove angles {unknown}")
        coupling, weights, one_euro = data["coupling"], data["thumb_ik"], data["one_euro"]
        gains = data.get("side_gain") or {}
        side_gain = make_posture({n: gains.get(n, 1.0) for n in ANGLE_NAMES})
        make_posture(gains)  # rejects unknown joint names
        fist_override = {str(k): float(v) for k, v in (data.get("fist_override_deg") or {}).items()}
        make_posture(fist_override)
        cfg = ManusLeapConfig(
            topic=str(data["topic"]),
            sources=tuple(HUMAN_ANGLE_NAMES.index(joint_map[n]) for n in ANGLE_NAMES),
            side_gain=side_gain,
            side_max_deg=float(coupling["side_max_deg"]),
            side_floor_deg=float(coupling["side_floor_deg"]),
            flex_max_deg=float(coupling["flex_max_deg"]),
            flip_normal=bool(weights.get("flip_normal", False)),
            ip_weight=float(weights["ip_weight"]),
            prior_weight=float(weights["prior_weight"]),
            smooth_weight=float(weights["smooth_weight"]),
            ip_joint=str(weights.get("ip_joint", "ik")),
            one_euro_min_cutoff=float(one_euro["min_cutoff"]),
            one_euro_beta=float(one_euro["beta"]),
            urdf_offset_deg=make_posture(data.get("urdf_offset_deg") or {}),
            fist_override_deg=fist_override,
            thumb_ip_extend_max_deg=float(data.get("thumb_ip_extend_max_deg", 0.0)),
            thumb_tip_bias_mm=_vector3(data.get("thumb_tip_bias_mm"), f"{path}: thumb_tip_bias_mm"),
            pinch_blend_mm=tuple(float(v) for v in (weights.get("pinch_blend_mm") or (0.0, 0.0))),
            thumb_face=_thumb_face(data.get("thumb_face"), path),
        )
    except KeyError as missing_key:
        raise ValueError(f"{path} is missing {missing_key}") from None
    if cfg.flex_max_deg <= 0.0 or cfg.side_max_deg < 0.0 or cfg.side_floor_deg < 0.0:
        raise ValueError(f"{path}: coupling limits must be non-negative (flex_max_deg > 0)")
    if cfg.thumb_ip_extend_max_deg < 0.0:
        raise ValueError(f"{path}: thumb_ip_extend_max_deg must be non-negative")
    near, far = cfg.pinch_blend_mm if len(cfg.pinch_blend_mm) == 2 else (-1.0, -1.0)
    if not (far == 0.0 or 0.0 <= near < far):
        raise ValueError(f"{path}: thumb_ik.pinch_blend_mm must be [near, far] with 0 <= near < far")
    if cfg.ip_joint not in ("ik", "affine"):
        raise ValueError(f"{path}: thumb_ik.ip_joint must be 'ik' or 'affine'")
    return cfg


def _thumb_face(data, path) -> ThumbFaceConfig:
    """Parse the optional thumb_face block. Missing block = off."""
    if not data:
        return ThumbFaceConfig()
    where = f"{path}: thumb_face"
    sensors = {}
    for digit, entry in (data.get("sensors") or {}).items():
        if digit not in FACE_DIGITS:
            raise ValueError(f"{where}.sensors: unknown digit {digit!r} (use {FACE_DIGITS})")
        normal = _vector3(entry.get("normal"), f"{where}.sensors.{digit}.normal")
        length = float(np.linalg.norm(normal))
        if abs(length - 1.0) > 0.05:
            raise ValueError(f"{where}.sensors.{digit}.normal must be a unit vector (|n| = {length:.3f})")
        source = str(entry.get("source", "cad"))
        if source not in FACE_SOURCES:
            raise ValueError(f"{where}.sensors.{digit}.source must be one of {FACE_SOURCES}")
        sensors[digit] = SensorFace(
            link=str(entry["link"]),
            center_m=_vector3(entry.get("center_mm"), f"{where}.sensors.{digit}.center_mm") / 1000.0,
            normal=normal / length,
            source=source,
        )
    near, far = (float(v) for v in data.get("blend_mm", (15.0, 50.0)))
    cfg = ThumbFaceConfig(
        enabled=bool(data.get("enabled", False)),
        partner=str(data.get("partner", "index")),
        weight=float(data.get("weight", 0.0)),
        blend_mm=(near, far),
        tip_gate_mm=tuple(float(v) for v in data.get("tip_gate_mm", (0.0, 10.0))),
        target=str(data.get("target", "tip")),
        fingers=tuple(str(f) for f in data.get("fingers", FACE_FINGERS)),
        finger_dev_deg=float(data.get("finger_dev_deg", 15.0)),
        ip_dev_deg=float(data.get("ip_dev_deg", 30.0)),
        finger_prior=float(data.get("finger_prior", 0.3)),
        pulp_smooth=float(data.get("pulp_smooth", 0.3)),
        press_mm=float(data.get("press_mm", 3.0)),
        max_rate_dps=float(data.get("max_rate_dps", 300.0)),
        face_tol_deg=float(data.get("face_tol_deg", 0.0)),
        dip_offset_deg=float(data.get("dip_offset_deg", 20.0)),
        pip_offset_deg=float(data.get("pip_offset_deg", 0.0)),
        thumb_dev_deg=float(data.get("thumb_dev_deg", 15.0)),
        thumb_palm_max_deg=float(data.get("thumb_palm_max_deg", 110.0)),
        sensors=sensors,
    )
    if cfg.target not in ("tip", "sensor", "pulp", "offset"):
        raise ValueError(f"{where}.target must be 'tip', 'sensor', 'pulp' or 'offset'")
    if not set(cfg.fingers) <= set(FACE_FINGERS):
        raise ValueError(f"{where}.fingers must be among {FACE_FINGERS}")
    if min(cfg.finger_dev_deg, cfg.ip_dev_deg, cfg.finger_prior) < 0.0:
        raise ValueError(f"{where}: finger_dev_deg, ip_dev_deg and finger_prior must be >= 0")
    if cfg.partner not in FACE_PARTNERS:
        raise ValueError(f"{where}.partner must be one of {FACE_PARTNERS}")
    if not 0.0 <= near < far:
        raise ValueError(f"{where}.blend_mm must be [near, far] with 0 <= near < far")
    if len(cfg.tip_gate_mm) != 2 or cfg.tip_gate_mm[0] > cfg.tip_gate_mm[1]:
        raise ValueError(f"{where}.tip_gate_mm must be [low, high] with low <= high")
    if cfg.weight < 0.0:
        raise ValueError(f"{where}.weight must be non-negative")
    if cfg.enabled:
        needed = ("thumb",) + (cfg.fingers if cfg.target in ("pulp", "offset") else (cfg.partner,))
        missing = [d for d in needed if d not in sensors]
        if missing:
            raise ValueError(f"{where}: enabled needs sensors for {missing}")
    return cfg


def load_manus_calibration(path: str | Path) -> ManusCalibration:
    data = _load_mapping(path)
    try:
        calibration = ManusCalibration(
            open_angles=_human_vector(data["open"], "open"),
            closed_angles=_human_vector(data["closed"], "closed"),
            scale=float(data["scale"]),
            thumb_tip_offset_mm=_vector3(data.get("thumb_tip_offset_mm"), f"{path}: thumb_tip_offset_mm"),
            thumb_ip_offset_mm=_vector3(data.get("thumb_ip_offset_mm"), f"{path}: thumb_ip_offset_mm"),
        )
    except KeyError as missing_key:
        raise ValueError(f"{path} is missing {missing_key}") from None
    if not np.isfinite(calibration.scale) or calibration.scale <= 0.0:
        raise ValueError(f"{path}: scale must be positive")
    return calibration


def save_manus_calibration(calibration: ManusCalibration, path: str | Path) -> None:
    payload = {
        "open": dict(zip(HUMAN_ANGLE_NAMES, calibration.open_angles.round(2).tolist())),
        "closed": dict(zip(HUMAN_ANGLE_NAMES, calibration.closed_angles.round(2).tolist())),
        "scale": round(float(calibration.scale), 4),
        "thumb_tip_offset_mm": calibration.thumb_tip_offset_mm.round(1).tolist(),
        "thumb_ip_offset_mm": calibration.thumb_ip_offset_mm.round(1).tolist(),
    }
    header = "# Manus 글러브 사용자 캘리브레이션 (tools/calibrate_manus.py가 생성). 단위: 도.\n"
    Path(path).write_text(header + yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
