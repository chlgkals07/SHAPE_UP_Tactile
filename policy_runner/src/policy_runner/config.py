from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from leap_teleop.hand.leap_v1 import ANGLE_NAMES, SIM_MAX_RADIANS, SIM_MIN_RADIANS
from tactile_rec.config import Config, load_config
from tactile_rec.convert import align
from tactile_rec.hub import Hub
from tactile_rec.streams.specs import HAND_JOINTS
from tactile_rec.types import SRC_MONO

from policy_runner.align_obs import tactile_boards
from policy_runner.commands.arm_omy import ArmConfig
from policy_runner.manifest import Manifest
from policy_runner.pregrasp import PregraspConfig

MS = 1_000_000
MODES = ("dry_run", "hand", "arm", "live")
CHUNK_MODES = ("blend", "temporal")
LIMIT_ACTIONS = ("clamp", "fault")
ONLINE_TIME_MODES = (align.TIME_RECV, align.TIME_SRC)


class ConfigError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class RunnerConfig:
    rig: Config
    manifest: Manifest
    endpoint: str
    connect_timeout_s: float
    infer_timeout_s: float
    max_age_ms: dict[str, float]
    max_skew_ms: float
    mode: str
    exec_horizon: int
    hand_udp: tuple[str, int]
    ui: tuple[str, int]
    trace_dir: Path
    warmup_timeout_s: float
    max_failures: int
    obs_fail_after_ms: float
    arm: ArmConfig | None = None
    prefetch_steps: int = 0
    blend_steps: int = 0
    smoothing_alpha: float = 1.0
    pregrasp: PregraspConfig | None = None
    chunk_mode: str = "blend"
    ensemble_decay: float = 0.5

    @property
    def dt_ns(self) -> int:
        return round(1e9 / self.rig.dataset.fps)

    @property
    def cameras(self) -> tuple[str, ...]:
        return tuple(self.manifest.cameras)

    @property
    def boards(self) -> tuple[str, ...]:
        return tactile_boards(self.rig, self.manifest.tactile)

    @property
    def required_streams(self) -> tuple[str, ...]:
        return (self.rig.dataset.arm_state, self.rig.dataset.hand, *self.boards, *self.cameras)

    @property
    def prompt(self) -> str:
        return self.rig.session.text


def load(path: str | Path, allow_hand: bool = False, allow_arm: bool = False,
         manifest: str | Path | None = None, mode: str | None = None,
         chunk_mode: str | None = None) -> RunnerConfig:
    path = Path(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if manifest is not None:
        raw["manifest"] = str(Path(manifest).resolve())
    if mode is not None and isinstance(raw.get("execution"), dict):
        # Apply the per-run override before checking permissions and arm settings.
        raw["execution"]["mode"] = mode
    if chunk_mode is not None and isinstance(raw.get("execution"), dict):
        raw["execution"]["chunk_mode"] = chunk_mode
    return parse(raw, path.parent, allow_hand=allow_hand, allow_arm=allow_arm)


def _parse_pregrasp(raw: dict, base: Path) -> PregraspConfig:
    if not isinstance(raw, dict):
        raise TypeError("pregrasp must be a mapping")
    default = Path(__file__).resolve().parents[3] / "user_pc/config/postures.yaml"
    path = resolve(base, raw.get("postures", default))
    try:
        pose = yaml.safe_load(path.read_text(encoding="utf-8"))["pregrasp"]
    except (OSError, yaml.YAMLError, KeyError, TypeError) as error:
        raise ValueError(f"cannot read pregrasp from {path}: {error}") from error
    if not isinstance(pose, dict) or set(pose) != set(HAND_JOINTS):
        raise ValueError(f"pregrasp in {path} must contain all 16 LEAP joint names")
    target = tuple(pose[name] for name in HAND_JOINTS)
    tolerance = raw.get("tolerance_deg", 5.0)
    settle, timeout = raw.get("settle_ms", 200), raw.get("timeout_ms", 5000)
    if not all(type(v) in (float, int) and math.isfinite(v) for v in target):
        raise ValueError("pregrasp angles must be finite numbers in degrees")
    for name, value, lower, upper in zip(
            ANGLE_NAMES, target, SIM_MIN_RADIANS, SIM_MAX_RADIANS, strict=True):
        if not lower <= math.radians(value) <= upper:
            raise ValueError(f"pregrasp.{name}: {value} deg outside LEAP limits")
    if type(tolerance) not in (float, int) or not math.isfinite(tolerance) or tolerance <= 0:
        raise ValueError("pregrasp.tolerance_deg must be finite and positive")
    if type(settle) is not int or type(timeout) is not int or not 0 < settle < timeout:
        raise ValueError("pregrasp needs integer durations with 0 < settle_ms < timeout_ms")
    return PregraspConfig(target, tolerance, settle, timeout)


def _parse_arm(raw_arm: dict[str, Any] | None) -> ArmConfig | None:
    if raw_arm is None:
        return None
    if not isinstance(raw_arm, dict):
        raise TypeError("arm must be a mapping")
    raw_limits = raw_arm["joint_limits"]
    limits = tuple((float(pair[0]), float(pair[1])) for pair in raw_limits)
    max_step = tuple(float(v) for v in raw_arm["max_step_rad"])
    return ArmConfig(
        topic=str(raw_arm["topic"]),
        time_from_start_ms=float(raw_arm["time_from_start_ms"]),
        max_start_jump_rad=float(raw_arm["max_start_jump_rad"]),
        max_step_rad=max_step,
        max_step_fault_rad=float(raw_arm["max_step_fault_rad"]),
        joint_limits=limits,
        limit_action=str(raw_arm.get("limit_action", "clamp")),
        forbid_leader_stream=bool(raw_arm.get("forbid_leader_stream", True)),
        leader_active_ms=float(raw_arm.get("leader_active_ms", 500.0)),
    )


def parse(raw: dict[str, Any], base: Path, allow_hand: bool = False,
          allow_arm: bool = False) -> RunnerConfig:
    try:
        rig = load_config(resolve(base, raw["rig"]))
        manifest = Manifest.load(resolve(base, raw["manifest"]))
        policy, observation, execution = raw["policy"], raw["observation"], raw["execution"]
        arm = _parse_arm(raw.get("arm"))
        cfg = RunnerConfig(
            rig=rig,
            manifest=manifest,
            endpoint=str(policy["endpoint"]),
            connect_timeout_s=float(policy["connect_timeout_s"]),
            infer_timeout_s=float(policy["infer_timeout_ms"]) / 1000,
            max_age_ms={str(k): float(v) for k, v in observation["max_age_ms"].items()},
            max_skew_ms=float(observation["max_skew_ms"]),
            mode=str(execution["mode"]),
            exec_horizon=int(execution["exec_horizon"]),
            prefetch_steps=execution.get("prefetch_steps", 0),
            blend_steps=execution.get("blend_steps", 0),
            chunk_mode=execution.get("chunk_mode", "blend"),
            ensemble_decay=execution.get("ensemble_decay", 0.5),
            smoothing_alpha=execution.get("smoothing_alpha", 1.0),
            hand_udp=(str(raw["hand_udp"]["host"]), int(raw["hand_udp"]["port"])),
            ui=(str(raw["ui"]["host"]), int(raw["ui"]["port"])),
            trace_dir=resolve(base, raw["trace"]["dir"]),
            warmup_timeout_s=float(policy.get("warmup_timeout_s", 60)),
            max_failures=int(policy.get("max_failures", 3)),
            obs_fail_after_ms=float(observation.get("fail_after_ms", 1000)),
            arm=arm,
            pregrasp=(_parse_pregrasp(raw.get("pregrasp", {}), base)
                      if execution["mode"] in ("hand", "live") else None),
        )
    except (KeyError, TypeError, ValueError, IndexError) as error:
        raise ConfigError([f"{type(error).__name__}: {error}"]) from error
    problems = check(cfg, allow_hand=allow_hand, allow_arm=allow_arm)
    if problems:
        raise ConfigError(problems)
    return cfg


def resolve(base: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return (path if path.is_absolute() else base / path).resolve()


def _check_arm(arm: ArmConfig, arm_dof: int) -> list[str]:
    problems = []
    if not arm.topic.startswith("/"):
        problems.append(f"arm.topic: {arm.topic!r} must start with '/'")
    if arm.time_from_start_ms <= 0:
        problems.append("arm.time_from_start_ms: must be positive")
    if arm.max_start_jump_rad <= 0:
        problems.append("arm.max_start_jump_rad: must be positive")
    if arm.max_step_fault_rad <= 0:
        problems.append("arm.max_step_fault_rad: must be positive")
    if len(arm.max_step_rad) != arm_dof or any(v <= 0 for v in arm.max_step_rad):
        problems.append(f"arm.max_step_rad: need {arm_dof} positive values")
    if len(arm.joint_limits) != arm_dof:
        problems.append(f"arm.joint_limits: need {arm_dof} [lower, upper] pairs")
    else:
        for i, (lo, hi) in enumerate(arm.joint_limits):
            if lo >= hi:
                problems.append(f"arm.joint_limits[{i}]: lower {lo} must be < upper {hi}")
    if arm.limit_action not in LIMIT_ACTIONS:
        problems.append(f"arm.limit_action: {arm.limit_action!r} is not one of {LIMIT_ACTIONS}")
    if arm.leader_active_ms < 0:
        problems.append("arm.leader_active_ms: must be >= 0")
    return problems


def check(cfg: RunnerConfig, allow_hand: bool, allow_arm: bool = False) -> list[str]:
    dataset = cfg.rig.dataset
    problems = []
    if ANGLE_NAMES != HAND_JOINTS or dataset.arm_dof + len(HAND_JOINTS) != 22:
        problems.append("LEAP joint order or action dimension mismatch")
    if cfg.mode not in MODES:
        problems.append(f"execution.mode: {cfg.mode!r} is not one of {MODES}")
    if cfg.mode in ("hand", "live"):
        age = cfg.max_age_ms.get(dataset.hand, 0)
        if not math.isfinite(age) or age <= 0:
            problems.append(f"observation.max_age_ms.{dataset.hand} must be finite and positive")
    if cfg.mode in ("hand", "live") and not allow_hand:
        problems.append(f"execution.mode: {cfg.mode} sends targets to leap_teleop; start with "
                        "--allow-hand")
    if cfg.mode in ("arm", "live") and not allow_arm:
        problems.append(f"execution.mode: {cfg.mode} sends targets to the OMY arm; start with "
                        "--allow-arm")
    if cfg.mode in ("arm", "live") and cfg.arm is None:
        problems.append(f"arm: config section is required for execution.mode {cfg.mode!r}")
    if cfg.arm is not None:
        problems += _check_arm(cfg.arm, dataset.arm_dof)
    if not 1 <= cfg.exec_horizon <= cfg.manifest.pred_horizon:
        problems.append(f"execution.exec_horizon: {cfg.exec_horizon} is outside "
                        f"1..{cfg.manifest.pred_horizon}")
    if type(cfg.smoothing_alpha) not in (float, int) or not 0 < cfg.smoothing_alpha <= 1:
        problems.append("execution.smoothing_alpha: expected 0 < alpha <= 1")
    if cfg.chunk_mode not in CHUNK_MODES:
        problems.append(f"execution.chunk_mode: expected one of {CHUNK_MODES}")
    if type(cfg.ensemble_decay) not in (float, int) or not 0 < cfg.ensemble_decay <= 1:
        problems.append("execution.ensemble_decay: expected 0 < decay <= 1")
    for key in ("prefetch_steps", "blend_steps"):
        steps = getattr(cfg, key)
        if type(steps) is not int or not 0 <= steps < cfg.exec_horizon:
            problems.append(f"execution.{key}: expected an integer in 0..{cfg.exec_horizon - 1}")
    if not problems:
        if cfg.chunk_mode == "temporal":
            if not cfg.prefetch_steps:
                problems.append("temporal ensembling requires prefetch_steps > 0")
            if cfg.exec_horizon + cfg.prefetch_steps >= cfg.manifest.pred_horizon:
                problems.append("temporal ensembling needs overlap after exec_horizon + "
                                "prefetch_steps within pred_horizon")
        elif cfg.blend_steps and not cfg.prefetch_steps:
            problems.append("execution.blend_steps requires prefetch_steps > 0")
        elif cfg.exec_horizon + cfg.prefetch_steps + cfg.blend_steps > cfg.manifest.pred_horizon:
            problems.append("exec_horizon + prefetch_steps + blend_steps exceeds pred_horizon")
    fitted = {place for name in cfg.boards for place in cfg.rig.streams[name]["places"].values()}
    problems += [f"tactile {place}: required by the manifest but not on a dataset.tactile board"
                 for place in cfg.manifest.tactile if place not in fitted]
    for name in cfg.required_streams:
        if name not in cfg.rig.streams:
            problems.append(f"{name}: required by the manifest but not in the rig")
            continue
        if name not in cfg.max_age_ms:
            problems.append(f"observation.max_age_ms: no budget for {name}")
        mode = dataset.time.get(name, align.TIME_RECV)
        if mode not in ONLINE_TIME_MODES and name not in cfg.boards:
            problems.append(f"dataset.time.{name}: {mode} needs samples from the future; "
                            "use recv or src")
    if problems:
        return problems
    hub = Hub(cfg.rig)
    for name in cfg.required_streams:
        src_clock = hub.streams[name].spec.src_clock
        if dataset.time.get(name) == align.TIME_SRC and src_clock != SRC_MONO:
            problems.append(f"dataset.time.{name}: src on a {src_clock} clock cannot be mapped "
                            "while running; use recv")
    problems += [f"manifest {p}" for p in cfg.manifest.mismatches(hub)]
    return problems
