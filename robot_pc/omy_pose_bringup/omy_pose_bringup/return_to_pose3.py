#!/usr/bin/env python3
"""Return OMY follower (and leader, if running pose_3 sync controller) to pose_3."""

from __future__ import annotations

import sys
import time
from typing import Mapping, Sequence


def max_joint_diff(
    pos_map: Mapping[str, float],
    target_map: Mapping[str, float],
    joint_names: Sequence[str],
) -> float | None:
    """Return max absolute position difference across joint_names, or None if incomplete."""
    if not joint_names:
        return None
    diffs = []
    for name in joint_names:
        if name not in pos_map or name not in target_map:
            return None
        diffs.append(abs(pos_map[name] - target_map[name]))
    return max(diffs)


def adaptive_duration(
    start_pos: Sequence[float],
    end_pos: Sequence[float],
    max_speed: float = 0.25,
    min_duration: float = 3.5,
    max_duration: float = 10.0,
) -> float:
    """Compute bounded trajectory duration from the largest joint displacement."""
    if len(start_pos) != len(end_pos):
        raise ValueError('start_pos and end_pos must have the same length')
    if not start_pos:
        return min_duration
    max_delta = max(abs(e - s) for s, e in zip(start_pos, end_pos))
    raw = max_delta / max(max_speed, 0.05)
    return min(max(raw, min_duration), max_duration)


def build_quintic_points(
    start_pos: Sequence[float],
    end_pos: Sequence[float],
    duration: float,
    num_points: int = 100,
) -> list[tuple[float, list[float], list[float], list[float]]]:
    """Build quintic polynomial trajectory samples (t, pos, vel, acc)."""
    if len(start_pos) != len(end_pos):
        raise ValueError('start_pos and end_pos must have the same length')
    if num_points < 2:
        raise ValueError('num_points must be at least 2')
    if duration <= 0.0:
        raise ValueError('duration must be positive')

    points: list[tuple[float, list[float], list[float], list[float]]] = []
    deltas = [e - s for s, e in zip(start_pos, end_pos)]
    denom = float(num_points - 1)
    dur2 = duration * duration

    for i in range(num_points):
        s = i / denom
        t = s * duration
        s2 = s * s
        s3 = s2 * s
        s4 = s3 * s
        s5 = s4 * s

        pos_c = 10.0 * s3 - 15.0 * s4 + 6.0 * s5
        vel_c = (30.0 * s2 - 60.0 * s3 + 30.0 * s4) / duration
        acc_c = (60.0 * s - 180.0 * s2 + 120.0 * s3) / dur2

        pos = [sp + d * pos_c for sp, d in zip(start_pos, deltas)]
        vel = [d * vel_c for d in deltas]
        acc = [d * acc_c for d in deltas]
        points.append((t, pos, vel, acc))

    return points


def main(args: list[str] | None = None) -> None:
    from builtin_interfaces.msg import Duration
    from control_msgs.action import FollowJointTrajectory
    from controller_manager_msgs.srv import ListControllers, SwitchController
    import rclpy
    from rclpy.action import ActionClient
    from rclpy.node import Node
    from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
    from sensor_msgs.msg import JointState
    from std_msgs.msg import Bool
    from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint

    class ReturnToPose3(Node):
        def __init__(self) -> None:
            super().__init__('return_to_pose3')
            self.declare_parameter(
                'arm_joints',
                ['joint1', 'joint2', 'joint3', 'joint4', 'joint5', 'joint6'],
            )
            self.declare_parameter(
                'follower_joints',
                ['joint1', 'joint2', 'joint3', 'joint4', 'joint5', 'joint6', 'rh_r1_joint'],
            )
            self.declare_parameter(
                'follower_target',
                [0.002529, -0.541555, 1.943925, -0.533358, 1.561089, 0.03346, 0.0],
            )
            self.declare_parameter('max_speed_rad_s', 0.25)
            self.declare_parameter('min_duration_s', 3.5)
            self.declare_parameter('max_duration_s', 10.0)
            self.declare_parameter('follower_tol_rad', 0.02)
            self.declare_parameter('max_ready_diff_rad', 0.15)
            self.declare_parameter('max_teleop_diff_rad', 0.35)
            self.declare_parameter('rejoin_diff_rad', 0.20)
            self.declare_parameter('broadcaster_name', 'joint_trajectory_command_broadcaster')
            self.declare_parameter('gravity_controller_name', 'gravity_compensation_controller')
            self.declare_parameter(
                'expected_leader_controller_type',
                'omy_leader_sync_controller/LeaderSyncGravityCompensationController',
            )

            self.arm_joints = list(
                self.get_parameter('arm_joints').get_parameter_value().string_array_value
            )
            self.follower_joints = list(
                self.get_parameter('follower_joints').get_parameter_value().string_array_value
            )
            self.follower_target = list(
                self.get_parameter('follower_target').get_parameter_value().double_array_value
            )
            self.max_speed_rad_s = float(self.get_parameter('max_speed_rad_s').value)
            self.min_duration_s = float(self.get_parameter('min_duration_s').value)
            self.max_duration_s = float(self.get_parameter('max_duration_s').value)
            self.follower_tol_rad = float(self.get_parameter('follower_tol_rad').value)
            self.max_ready_diff_rad = float(self.get_parameter('max_ready_diff_rad').value)
            self.max_teleop_diff_rad = float(self.get_parameter('max_teleop_diff_rad').value)
            self.rejoin_diff_rad = float(self.get_parameter('rejoin_diff_rad').value)
            self.broadcaster_name = str(self.get_parameter('broadcaster_name').value)
            self.gravity_controller_name = str(
                self.get_parameter('gravity_controller_name').value
            )
            self.expected_leader_type = str(
                self.get_parameter('expected_leader_controller_type').value
            )

            if len(self.follower_joints) != len(self.follower_target):
                raise RuntimeError(
                    'follower_joints and follower_target must have the same length'
                )

            self.follower_target_map = dict(zip(self.follower_joints, self.follower_target))
            self.follower_pos: dict[str, float] = {}
            self.leader_pos: dict[str, float] = {}
            self.sync_ready = False
            self.nudge_detected = False
            self.torque_released = False
            self.active_goal_handle = None
            self.last_log_time = 0.0

            self.create_subscription(JointState, '/joint_states', self._on_follower, 10)
            self.action_cli = ActionClient(
                self, FollowJointTrajectory, '/arm_controller/follow_joint_trajectory'
            )
            self.list_cli = self.create_client(
                ListControllers, '/leader/controller_manager/list_controllers'
            )
            self.switch_cli = self.create_client(
                SwitchController, '/leader/controller_manager/switch_controller'
            )

        def _on_follower(self, msg: JointState) -> None:
            for name, pos in zip(msg.name, msg.position):
                self.follower_pos[name] = pos

        def _on_leader(self, msg: JointState) -> None:
            for name, pos in zip(msg.name, msg.position):
                self.leader_pos[name] = pos

        def _on_sync_ready(self, msg: Bool) -> None:
            self.sync_ready = bool(msg.data)

        def _on_nudge_detected(self, msg: Bool) -> None:
            self.nudge_detected = bool(msg.data)

        def _on_torque_released(self, msg: Bool) -> None:
            self.torque_released = bool(msg.data)

        def _log_throttled(self, text: str, *, warn: bool = False) -> None:
            now = time.monotonic()
            if now - self.last_log_time >= 2.0:
                self.last_log_time = now
                if warn:
                    self.get_logger().warn(f'[omy_pose_bringup] {text}')
                else:
                    self.get_logger().info(f'[omy_pose_bringup] {text}')

        def _spin_until(self, pred, timeout_s: float) -> bool:
            deadline = time.monotonic() + timeout_s
            while rclpy.ok() and time.monotonic() < deadline:
                if pred():
                    return True
                rclpy.spin_once(self, timeout_sec=0.05)
            return pred()

        def _call_future(self, future, timeout_s: float = 6.0):
            if not self._spin_until(future.done, timeout_s):
                return None
            return future.result()

        def _call_switch(
            self, *, activate: list[str], deactivate: list[str], label: str
        ) -> bool:
            req = SwitchController.Request()
            req.activate_controllers = activate
            req.deactivate_controllers = deactivate
            req.strictness = SwitchController.Request.STRICT
            req.activate_asap = True
            req.timeout = Duration(sec=5, nanosec=0)

            self.get_logger().info(
                f'[omy_pose_bringup] switch_controller ({label}): '
                f'activate={activate}, deactivate={deactivate}'
            )
            resp = self._call_future(self.switch_cli.call_async(req), timeout_s=7.0)
            if resp is None or not resp.ok:
                self.get_logger().error(
                    f'[omy_pose_bringup] switch_controller ({label}) failed '
                    f'(resp={resp})'
                )
                return False
            return True

        def _subscribe_leader_topics(self) -> None:
            latched_qos = QoSProfile(
                depth=1,
                durability=DurabilityPolicy.TRANSIENT_LOCAL,
                reliability=ReliabilityPolicy.RELIABLE,
            )
            self.create_subscription(JointState, '/leader/joint_states', self._on_leader, 10)
            self.create_subscription(Bool, '/leader/sync_ready', self._on_sync_ready, latched_qos)
            self.create_subscription(
                Bool, '/leader/nudge_detected', self._on_nudge_detected, latched_qos
            )
            self.create_subscription(
                Bool, '/leader/torque_released', self._on_torque_released, latched_qos
            )

        def _cancel_goal(self) -> None:
            if self.active_goal_handle is not None:
                try:
                    self.active_goal_handle.cancel_goal_async()
                except Exception:  # noqa: BLE001
                    pass
                self.active_goal_handle = None

        def _move_follower_to_pose3(self) -> bool:
            diff = max_joint_diff(
                self.follower_pos, self.follower_target_map, self.follower_joints
            )
            if diff is not None and diff <= self.follower_tol_rad:
                self.get_logger().info(
                    f'[omy_pose_bringup] Follower already at pose_3 (max_err={diff:.4f} rad).'
                )
                return True

            start_pos = [self.follower_pos[j] for j in self.follower_joints]
            duration = adaptive_duration(
                start_pos,
                self.follower_target,
                max_speed=self.max_speed_rad_s,
                min_duration=self.min_duration_s,
                max_duration=self.max_duration_s,
            )
            self.get_logger().info(
                f'[omy_pose_bringup] Returning follower to pose_3 '
                f'(max_err={diff:.3f} rad, duration={duration:.2f} s)...'
            )

            goal = FollowJointTrajectory.Goal()
            traj = JointTrajectory()
            traj.joint_names = list(self.follower_joints)
            for t, pos, vel, acc in build_quintic_points(
                start_pos, self.follower_target, duration
            ):
                pt = JointTrajectoryPoint()
                pt.positions = pos
                pt.velocities = vel
                pt.accelerations = acc
                sec = int(t)
                pt.time_from_start = Duration(sec=sec, nanosec=int((t - sec) * 1e9))
                traj.points.append(pt)
            goal.trajectory = traj
            goal.goal_time_tolerance = Duration(sec=0, nanosec=0)

            send_future = self.action_cli.send_goal_async(goal)
            goal_handle = self._call_future(send_future, timeout_s=5.0)
            if goal_handle is None or not goal_handle.accepted:
                self.get_logger().error(
                    '[omy_pose_bringup] Follower FollowJointTrajectory goal rejected or timed out.'
                )
                return False

            self.active_goal_handle = goal_handle
            result_future = goal_handle.get_result_async()
            deadline = time.monotonic() + duration + 5.0
            while rclpy.ok() and time.monotonic() < deadline:
                cur_diff = max_joint_diff(
                    self.follower_pos, self.follower_target_map, self.follower_joints
                )
                if cur_diff is not None and cur_diff <= self.follower_tol_rad:
                    self.active_goal_handle = None
                    self.get_logger().info(
                        f'[omy_pose_bringup] Follower reached pose_3 (max_err={cur_diff:.4f} rad).'
                    )
                    return True
                if result_future.done():
                    self.active_goal_handle = None
                    wrapped = result_future.result()
                    if wrapped is not None and wrapped.result.error_code == 0:
                        self.get_logger().info(
                            '[omy_pose_bringup] Follower trajectory completed successfully.'
                        )
                        return True
                    self.get_logger().error(
                        f'[omy_pose_bringup] Follower trajectory finished with error '
                        f'(wrapped={wrapped}).'
                    )
                    return False
                rclpy.spin_once(self, timeout_sec=0.05)

            self._cancel_goal()
            self.get_logger().error('[omy_pose_bringup] Follower move to pose_3 timed out.')
            return False

        def run(self) -> int:
            # 1) Wait for follower action server and joint_states
            self.get_logger().info(
                '[omy_pose_bringup] Waiting for follower action server and /joint_states...'
            )
            action_deadline = time.monotonic() + 5.0
            while rclpy.ok() and time.monotonic() < action_deadline:
                if self.action_cli.server_is_ready():
                    break
                rclpy.spin_once(self, timeout_sec=0.1)
            if not self.action_cli.server_is_ready():
                self.get_logger().error(
                    '[omy_pose_bringup] /arm_controller/follow_joint_trajectory not available. '
                    "Start '팔 텔레옵 기본 자세 (pose_3)' or '팔 추론용 bringup' first."
                )
                return 1

            if not self._spin_until(
                lambda: all(j in self.follower_pos for j in self.follower_joints),
                timeout_s=5.0,
            ):
                self.get_logger().error(
                    '[omy_pose_bringup] /joint_states missing follower joints.'
                )
                return 1

            # 2) Detect whether pose_3 leader is running
            has_leader = False
            grav_active = False
            broadcaster_active = False

            if self._spin_until(self.list_cli.service_is_ready, timeout_s=1.5):
                resp = self._call_future(
                    self.list_cli.call_async(ListControllers.Request()), timeout_s=5.0
                )
                if resp is None:
                    self.get_logger().error(
                        '[omy_pose_bringup] Failed to query /leader/controller_manager/list_controllers.'
                    )
                    return 1
                controllers = {c.name: c for c in resp.controller}
                grav = controllers.get(self.gravity_controller_name)
                if grav is None or grav.type != self.expected_leader_type:
                    self.get_logger().error(
                        "리더 자동 복귀는 '팔 텔레옵 기본 자세 (pose_3)' 실행 상태에서만 지원됩니다 "
                        f"(detected={grav.type if grav else 'missing'})."
                    )
                    return 1
                if self.broadcaster_name not in controllers:
                    self.get_logger().error(
                        f"[omy_pose_bringup] '{self.broadcaster_name}' not loaded on "
                        '/leader/controller_manager.'
                    )
                    return 1
                grav_active = grav.state == 'active'
                broadcaster_active = controllers[self.broadcaster_name].state == 'active'
                has_leader = True
            else:
                self.get_logger().info(
                    '[omy_pose_bringup] No leader controller_manager detected; '
                    'running follower-only return to pose_3.'
                )

            # 3) Disconnect leader broadcaster & trigger fresh leader pose_3 sync move
            if has_leader:
                if not self._spin_until(self.switch_cli.service_is_ready, timeout_s=5.0):
                    self.get_logger().error(
                        '[omy_pose_bringup] /leader/controller_manager/switch_controller not available.'
                    )
                    return 1

                if grav_active:
                    to_deactivate = [self.gravity_controller_name]
                    if broadcaster_active:
                        to_deactivate.append(self.broadcaster_name)
                    if not self._call_switch(
                        activate=[], deactivate=to_deactivate, label='reset_leader_sync'
                    ):
                        return 1
                    broadcaster_active = False

                to_deactivate = [self.broadcaster_name] if broadcaster_active else []
                if not self._call_switch(
                    activate=[self.gravity_controller_name],
                    deactivate=to_deactivate,
                    label='start_leader_sync',
                ):
                    return 1

                self._subscribe_leader_topics()

            # 4) Move follower directly from current pose -> pose_3
            if not self._move_follower_to_pose3():
                return 1

            # 5) Follower-only (inference) mode complete
            if not has_leader:
                self.get_logger().info('[omy_pose_bringup] READY: follower returned to pose_3')
                return 0

            # 6) Wait for leader hold readiness, nudge release, and gravity-comp OFF resume
            self.get_logger().info(
                '[omy_pose_bringup] Waiting for leader to finish returning to pose_3...'
            )
            while rclpy.ok():
                diff = max_joint_diff(self.follower_pos, self.leader_pos, self.arm_joints)
                if diff is not None and self.sync_ready and diff <= self.max_ready_diff_rad:
                    break
                diff_txt = f'{diff:.3f}' if diff is not None else 'n/a'
                self._log_throttled(
                    f'Leader returning to pose_3 (max_diff={diff_txt} rad, '
                    f'sync_ready={self.sync_ready})'
                )
                rclpy.spin_once(self, timeout_sec=0.1)

            if not rclpy.ok():
                return 0

            if not self._call_switch(
                activate=[self.broadcaster_name],
                deactivate=[],
                label='activate_broadcaster_at_pose3',
            ):
                return 1

            self.get_logger().info(
                '[omy_pose_bringup] READY: follower and leader returned to pose_3 '
                '(broadcaster active @ 300 Hz; hold active — nudge leader ~2 deg '
                'to disable gravity comp)'
            )

            nudge_logged = False
            while rclpy.ok():
                if self.nudge_detected and not nudge_logged:
                    nudge_logged = True
                    self.get_logger().info(
                        '[omy_pose_bringup] Nudge detected; ramping leader torque to 0...'
                    )
                if self.torque_released:
                    break
                diff = max_joint_diff(self.follower_pos, self.leader_pos, self.arm_joints)
                diff_txt = f'{diff:.3f}' if diff is not None else 'n/a'
                self._log_throttled(
                    f'Holding pose_3 (max_diff={diff_txt} rad; '
                    'nudge leader ~2 deg to disable gravity comp)'
                )
                rclpy.spin_once(self, timeout_sec=0.1)

            if not rclpy.ok():
                return 0

            if not self._call_switch(
                activate=[],
                deactivate=[self.gravity_controller_name],
                label='deactivate_gravity',
            ):
                return 1
            self.get_logger().info(
                '[omy_pose_bringup] TELEOP ACTIVE: gravity_compensation_controller '
                'deactivated (OFF); broadcaster active'
            )
            return 0

    rclpy.init(args=args)
    node = ReturnToPose3()
    code = 0
    try:
        code = node.run()
    except KeyboardInterrupt:
        node._cancel_goal()
        code = 0
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
    sys.exit(code)


if __name__ == '__main__':
    main()
