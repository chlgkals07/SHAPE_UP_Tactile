from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np
from tactile_rec.hub import Hub
from tactile_rec.streams.arm_zenoh import _OPEN_LOCK, use_client_mode

MS = 1_000_000
BRAKE_TIME_FROM_START_S = 0.05
OWN_ECHO_WINDOW_NS = 50 * MS


class CommandRejected(RuntimeError):
    pass


@dataclass(frozen=True)
class ArmConfig:
    topic: str
    time_from_start_ms: float
    max_start_jump_rad: float
    max_step_rad: tuple[float, ...]
    max_step_fault_rad: float
    joint_limits: tuple[tuple[float, float], ...]
    limit_action: str = "clamp"
    forbid_leader_stream: bool = True
    leader_active_ms: float = 500.0


class TrajectoryPublisher(Protocol):
    def open(self) -> None: ...

    def publish(self, joints: list[str], positions: np.ndarray,
                time_from_start_s: float) -> None: ...

    def close(self) -> None: ...


class ZenohTrajectoryPublisher:
    MSG_TYPE = "trajectory_msgs/msg/JointTrajectory"

    def __init__(self, topic: str, router_ip: str, router_port: int, domain_id: int):
        self.topic = topic
        self.router_ip = router_ip
        self.router_port = router_port
        self.domain_id = domain_id
        self._pub: Any = None
        self._header_cls: Any = None
        self._time_cls: Any = None
        self._duration_cls: Any = None
        self._point_cls: Any = None
        self._empty = np.array([], dtype=np.float64)

    def open(self) -> None:
        if self._pub is not None:
            return
        use_client_mode()
        import zenoh_ros2_sdk as z

        with _OPEN_LOCK:
            self._pub = z.ROS2Publisher(
                topic=self.topic,
                msg_type=self.MSG_TYPE,
                node_name="policy_runner_arm",
                domain_id=self.domain_id,
                router_ip=self.router_ip,
                router_port=self.router_port,
            )
            self._header_cls = z.get_message_class("std_msgs/msg/Header")
            self._time_cls = z.get_message_class("builtin_interfaces/msg/Time")
            self._duration_cls = z.get_message_class("builtin_interfaces/msg/Duration")
            self._point_cls = z.get_message_class("trajectory_msgs/msg/JointTrajectoryPoint")

    def publish(self, joints: list[str], positions: np.ndarray, time_from_start_s: float) -> None:
        if self._pub is None:
            self.open()
        total_ns = max(0, int(round(time_from_start_s * 1e9)))
        sec, nanosec = divmod(total_ns, 1_000_000_000)
        point = self._point_cls(
            positions=np.asarray(positions, dtype=np.float64),
            velocities=self._empty,
            accelerations=self._empty,
            effort=self._empty,
            time_from_start=self._duration_cls(sec=sec, nanosec=nanosec),
        )
        self._pub.publish(
            header=self._header_cls(stamp=self._time_cls(sec=0, nanosec=0), frame_id=""),
            joint_names=list(joints),
            points=[point],
        )

    def close(self) -> None:
        if self._pub is not None:
            self._pub.close()
            self._pub = None


def publisher_from_rig(hub: Hub, topic: str) -> ZenohTrajectoryPublisher:
    arm_cfg = hub.config.streams[hub.config.dataset.arm_state]
    if arm_cfg.get("type") != "arm_zenoh":
        raise RuntimeError(
            f"arm_state stream {hub.config.dataset.arm_state!r} has type {arm_cfg.get('type')!r}, "
            "expected 'arm_zenoh' for Zenoh arm publishing"
        )
    router = str(arm_cfg["router"])
    router_ip, _, port = router.partition(":")
    return ZenohTrajectoryPublisher(
        topic=topic,
        router_ip=router_ip,
        router_port=int(port or 7447),
        domain_id=int(arm_cfg["domain_id"]),
    )


class ArmOmyCommand:
    def __init__(self, hub: Hub, cfg: ArmConfig, arm_state_max_age_ms: float,
                 publisher: TrajectoryPublisher | None = None):
        dataset = hub.config.dataset
        self.hub = hub
        self.cfg = cfg
        self.arm_state_name = dataset.arm_state
        self.arm_action_name = dataset.arm_action
        self.arm_dof = dataset.arm_dof
        self.joints = list(hub.streams[self.arm_state_name].spec.meta["joints"][:self.arm_dof])
        self.arm_state_max_age_ns = int(arm_state_max_age_ms * MS)
        self.leader_active_ns = int(cfg.leader_active_ms * MS)
        self._max_step = np.asarray(cfg.max_step_rad, dtype=np.float64)
        self._lower = np.asarray([lo for lo, _ in cfg.joint_limits], dtype=np.float64)
        self._upper = np.asarray([hi for _, hi in cfg.joint_limits], dtype=np.float64)
        self.publisher = publisher
        self._last_sent: np.ndarray | None = None
        self._need_start_check = True
        self._active_motion = False
        self._last_publish_ns = 0
        self._sent_count = 0
        self._clamped_step_count = 0
        self._clamped_limit_count = 0
        self._max_step_clamped_rad = 0.0
        self._max_limit_clamped_rad = 0.0

    def open(self) -> None:
        if self.publisher is None:
            self.publisher = publisher_from_rig(self.hub, self.cfg.topic)
        self.publisher.open()

    def _measured(self, now_ns: int) -> np.ndarray:
        sample = self.hub.streams[self.arm_state_name].latest()
        if sample is None:
            raise CommandRejected(f"{self.arm_state_name}: no samples yet")
        age_ns = now_ns - sample.t_recv_ns
        if age_ns > self.arm_state_max_age_ns:
            raise CommandRejected(
                f"{self.arm_state_name}: {age_ns / MS:.0f} ms old "
                f"(limit {self.arm_state_max_age_ns / MS:.0f} ms)"
            )
        measured = np.asarray(sample.data["pos"][:self.arm_dof], dtype=np.float64)
        if not np.isfinite(measured).all():
            raise CommandRejected(f"{self.arm_state_name}: non-finite joint positions")
        return measured

    def on_arm(self, now_ns: int) -> None:
        if self.cfg.forbid_leader_stream and self.arm_action_name in self.hub.streams:
            latest = self.hub.streams[self.arm_action_name].latest()
            if latest is not None:
                is_external = (
                    self._last_publish_ns == 0
                    or latest.t_recv_ns > self._last_publish_ns + OWN_ECHO_WINDOW_NS
                )
                if is_external and (now_ns - latest.t_recv_ns) <= self.leader_active_ns:
                    raise CommandRejected(
                        f"external publisher active on {self.cfg.topic} (leader teleop running?); "
                        "use arm_inference_pose3 (follower only)"
                    )
        self._measured(now_ns)
        self._last_sent = None
        self._need_start_check = True
        self._active_motion = False

    def on_hold(self, now_ns: int) -> None:
        self._need_start_check = True

    def on_chunk(self, raw_row: np.ndarray, t_ns: int) -> None:
        # A seamless handoff has no on_hold. Check the incoming target before
        # blending can hide a jump, then check the actual command in send().
        self._need_start_check = True
        self._checked_step(raw_row, t_ns)

    def _checked_step(self, row: np.ndarray, t_ns: int) -> tuple[np.ndarray, np.ndarray]:
        target = np.asarray(row, dtype=np.float64)[:self.arm_dof]
        if target.shape != (self.arm_dof,) or not np.isfinite(target).all():
            raise CommandRejected("arm target is missing or non-finite")

        measured = self._measured(t_ns)
        if self._need_start_check:
            diffs = np.abs(target - measured)
            worst = int(np.argmax(diffs))
            if float(diffs[worst]) > self.cfg.max_start_jump_rad:
                raise CommandRejected(
                    f"arm start jump on {self.joints[worst]}: {diffs[worst]:.3f} rad "
                    f"(limit {self.cfg.max_start_jump_rad:.3f} rad)"
                )

        prev = measured if self._last_sent is None else self._last_sent
        raw_step = target - prev
        abs_step = np.abs(raw_step)
        worst_step = int(np.argmax(abs_step))
        if float(abs_step[worst_step]) > self.cfg.max_step_fault_rad:
            raise CommandRejected(
                f"arm step jump on {self.joints[worst_step]}: {abs_step[worst_step]:.3f} rad "
                f"(fault limit {self.cfg.max_step_fault_rad:.3f} rad)"
            )

        return prev, raw_step

    def check_unfiltered(self, row: np.ndarray, t_ns: int) -> None:
        prev, step = self._checked_step(row, t_ns)
        if self.cfg.limit_action == "fault":
            self._check_limits(prev + np.clip(step, -self._max_step, self._max_step))

    def _check_limits(self, safe: np.ndarray) -> None:
        outside = (safe < self._lower) | (safe > self._upper)
        if outside.any():
            idx = int(np.flatnonzero(outside)[0])
            raise CommandRejected(
                f"arm soft limit on {self.joints[idx]}: {safe[idx]:.3f} rad "
                f"outside [{self._lower[idx]:.3f}, {self._upper[idx]:.3f}]"
            )

    def send(self, row: np.ndarray, t_ns: int) -> None:
        prev, raw_step = self._checked_step(row, t_ns)
        clamped_step = np.clip(raw_step, -self._max_step, self._max_step)
        step_cut = float(np.max(np.abs(raw_step - clamped_step)))
        if step_cut > 1e-9:
            self._clamped_step_count += 1
            self._max_step_clamped_rad = max(self._max_step_clamped_rad, step_cut)
        safe = prev + clamped_step

        if self.cfg.limit_action == "fault":
            self._check_limits(safe)
        elif ((safe < self._lower) | (safe > self._upper)).any():
            clipped = np.clip(safe, self._lower, self._upper)
            lim_cut = float(np.max(np.abs(safe - clipped)))
            if lim_cut > 1e-9:
                self._clamped_limit_count += 1
                self._max_limit_clamped_rad = max(self._max_limit_clamped_rad, lim_cut)
            safe = clipped

        if self.publisher is None:
            self.open()
        assert self.publisher is not None
        self.publisher.publish(self.joints, safe, self.cfg.time_from_start_ms / 1000.0)
        self._last_sent = safe.copy()
        self._need_start_check = False
        self._active_motion = True
        self._last_publish_ns = t_ns
        self._sent_count += 1

    def on_stop(self, now_ns: int) -> None:
        if self._active_motion and self.publisher is not None:
            sample = self.hub.streams[self.arm_state_name].latest()
            hold_pos: np.ndarray | None = None
            if sample is not None:
                pos = np.asarray(sample.data["pos"][:self.arm_dof], dtype=np.float64)
                if np.isfinite(pos).all():
                    hold_pos = pos
            if hold_pos is None:
                hold_pos = self._last_sent
            if hold_pos is not None:
                try:
                    self.publisher.publish(self.joints, hold_pos, BRAKE_TIME_FROM_START_S)
                    self._last_publish_ns = now_ns
                except OSError:
                    pass
        self._active_motion = False
        self._last_sent = None
        self._need_start_check = True

    def status(self) -> dict[str, Any]:
        return {
            "topic": self.cfg.topic,
            "sent": self._sent_count,
            "clamped_steps": self._clamped_step_count,
            "clamped_limits": self._clamped_limit_count,
            "max_step_clamped_deg": round(float(np.rad2deg(self._max_step_clamped_rad)), 2),
            "max_limit_clamped_deg": round(float(np.rad2deg(self._max_limit_clamped_rad)), 2),
            "last": self._last_sent.tolist() if self._last_sent is not None else None,
        }

    def close(self) -> None:
        if self.publisher is not None:
            self.publisher.close()
