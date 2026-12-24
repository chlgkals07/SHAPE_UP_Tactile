#!/usr/bin/env python3
"""Coordinate pose_3 hold readiness, nudge-based gravity-comp OFF, and broadcaster activation."""

from __future__ import annotations

import sys
import time
from typing import Mapping, Sequence


def max_joint_diff(
    follower_map: Mapping[str, float],
    leader_map: Mapping[str, float],
    joint_names: Sequence[str],
) -> float | None:
    """Return max absolute position difference across joint_names, or None if incomplete."""
    if not joint_names:
        return None
    diffs = []
    for name in joint_names:
        if name not in follower_map or name not in leader_map:
            return None
        diffs.append(abs(follower_map[name] - leader_map[name]))
    return max(diffs)


def main(args: list[str] | None = None) -> None:
    from builtin_interfaces.msg import Duration
    from controller_manager_msgs.srv import SwitchController
    import rclpy
    from rclpy.node import Node
    from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
    from sensor_msgs.msg import JointState
    from std_msgs.msg import Bool

    class ActivateLeaderTeleop(Node):
        def __init__(self) -> None:
            super().__init__('activate_leader_teleop')
            self.declare_parameter(
                'arm_joints',
                ['joint1', 'joint2', 'joint3', 'joint4', 'joint5', 'joint6'],
            )
            self.declare_parameter('max_ready_diff_rad', 0.15)
            self.declare_parameter('max_teleop_diff_rad', 0.35)
            self.declare_parameter('rejoin_diff_rad', 0.20)
            self.declare_parameter('broadcaster_name', 'joint_trajectory_command_broadcaster')
            self.declare_parameter('gravity_controller_name', 'gravity_compensation_controller')

            self.arm_joints = list(
                self.get_parameter('arm_joints').get_parameter_value().string_array_value
            )
            self.max_ready_diff_rad = float(self.get_parameter('max_ready_diff_rad').value)
            self.max_teleop_diff_rad = float(self.get_parameter('max_teleop_diff_rad').value)
            self.rejoin_diff_rad = float(self.get_parameter('rejoin_diff_rad').value)
            self.broadcaster_name = str(self.get_parameter('broadcaster_name').value)
            self.gravity_controller_name = str(
                self.get_parameter('gravity_controller_name').value
            )

            self.follower_pos: dict[str, float] = {}
            self.leader_pos: dict[str, float] = {}
            self.sync_ready = False
            self.nudge_detected = False
            self.torque_released = False
            self.nudge_logged = False
            self.phase = 'WAITING_READY'  # WAITING_READY -> WAITING_NUDGE
            self.last_log_time = 0.0
            self.switch_future = None
            self.pending_action: str | None = None
            self.switch_attempts = 0
            self.max_switch_attempts = 3
            self.exit_code: int | None = None

            latched_qos = QoSProfile(
                depth=1,
                durability=DurabilityPolicy.TRANSIENT_LOCAL,
                reliability=ReliabilityPolicy.RELIABLE,
            )

            self.create_subscription(JointState, '/joint_states', self._on_follower, 10)
            self.create_subscription(JointState, '/leader/joint_states', self._on_leader, 10)
            self.create_subscription(Bool, '/leader/sync_ready', self._on_sync_ready, latched_qos)
            self.create_subscription(
                Bool, '/leader/nudge_detected', self._on_nudge_detected, latched_qos
            )
            self.create_subscription(
                Bool, '/leader/torque_released', self._on_torque_released, latched_qos
            )
            self.switch_cli = self.create_client(
                SwitchController,
                '/leader/controller_manager/switch_controller',
            )

            self.timer = self.create_timer(0.1, self._tick)
            self.get_logger().info(
                f'[omy_pose_bringup] Waiting for leader/follower pose_3 hold '
                f'(ready_tol={self.max_ready_diff_rad:.3f} rad, '
                f'teleop_tol={self.max_teleop_diff_rad:.3f} rad)...'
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

        def _log_wait(self, text: str, *, warn: bool = False) -> None:
            now = time.monotonic()
            if now - self.last_log_time >= 2.0:
                self.last_log_time = now
                if warn:
                    self.get_logger().warn(f'[omy_pose_bringup] {text}')
                else:
                    self.get_logger().info(f'[omy_pose_bringup] {text}')

        def _call_switch(
            self,
            *,
            activate: list[str],
            deactivate: list[str],
            action: str,
        ) -> None:
            req = SwitchController.Request()
            req.activate_controllers = activate
            req.deactivate_controllers = deactivate
            req.strictness = SwitchController.Request.STRICT
            req.activate_asap = True
            req.timeout = Duration(sec=5, nanosec=0)

            self.pending_action = action
            self.switch_attempts += 1
            self.switch_future = self.switch_cli.call_async(req)

        def _handle_switch_result(self) -> None:
            if not self.switch_future.done():
                return
            action = self.pending_action
            self.pending_action = None
            try:
                resp = self.switch_future.result()
            except Exception as exc:  # noqa: BLE001
                self.get_logger().error(
                    f'[omy_pose_bringup] switch_controller ({action}) failed: {exc}'
                )
                self.switch_future = None
                if self.switch_attempts >= self.max_switch_attempts:
                    self.exit_code = 1
                return

            self.switch_future = None
            if not resp.ok:
                self.get_logger().error(
                    f'[omy_pose_bringup] switch_controller ({action}) returned ok=False '
                    f'(attempt {self.switch_attempts}/{self.max_switch_attempts})'
                )
                if self.switch_attempts >= self.max_switch_attempts:
                    self.exit_code = 1
                return

            if action == 'activate_broadcaster':
                self.get_logger().info(
                    '[omy_pose_bringup] READY: follower and leader synced at pose_3 '
                    '(broadcaster active @ 300 Hz; hold active — nudge leader ~2 deg '
                    'to disable gravity comp)'
                )
                self.switch_attempts = 0
                self.phase = 'WAITING_NUDGE'
            elif action == 'deactivate_gravity':
                self.get_logger().info(
                    '[omy_pose_bringup] TELEOP ACTIVE: gravity_compensation_controller '
                    'deactivated (OFF); broadcaster active'
                )
                self.exit_code = 0

        def _tick(self) -> None:
            if self.switch_future is not None:
                self._handle_switch_result()
                return

            diff = max_joint_diff(self.follower_pos, self.leader_pos, self.arm_joints)
            if diff is None:
                self._log_wait('Waiting for /joint_states and /leader/joint_states...')
                return

            if not self.switch_cli.service_is_ready():
                self._log_wait('Waiting for /leader/controller_manager/switch_controller...')
                return

            if self.phase == 'WAITING_READY':
                if not self.sync_ready:
                    self._log_wait(
                        f'Leader moving to pose_3 (max_diff={diff:.3f} rad, '
                        f'sync_ready={self.sync_ready})'
                    )
                    return
                if diff > self.max_ready_diff_rad:
                    self._log_wait(
                        f'Waiting for pose_3 alignment (max_diff={diff:.3f} rad > '
                        f'{self.max_ready_diff_rad:.3f} rad)',
                        warn=True,
                    )
                    return
                self.get_logger().info(
                    f'[omy_pose_bringup] Leader/follower synced at pose_3 '
                    f'(max_diff={diff:.3f} rad); activating {self.broadcaster_name}...'
                )
                self._call_switch(
                    activate=[self.broadcaster_name],
                    deactivate=[],
                    action='activate_broadcaster',
                )
                return

            if self.phase == 'WAITING_NUDGE':
                if self.nudge_detected and not self.nudge_logged:
                    self.nudge_logged = True
                    self.get_logger().info(
                        '[omy_pose_bringup] Nudge detected; ramping leader torque to 0...'
                    )
                if not self.torque_released:
                    self._log_wait(
                        f'Holding pose_3 (max_diff={diff:.3f} rad; '
                        f'nudge leader ~2 deg to disable gravity comp)'
                    )
                    return

                self.get_logger().info(
                    f'[omy_pose_bringup] Torque released (max_diff={diff:.3f} rad); '
                    f'deactivating {self.gravity_controller_name}...'
                )
                self._call_switch(
                    activate=[],
                    deactivate=[self.gravity_controller_name],
                    action='deactivate_gravity',
                )
                return

    rclpy.init(args=args)
    node = ActivateLeaderTeleop()
    try:
        while rclpy.ok() and node.exit_code is None:
            rclpy.spin_once(node, timeout_sec=0.1)
    except KeyboardInterrupt:
        node.exit_code = 0
    finally:
        code = node.exit_code if node.exit_code is not None else 0
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
    sys.exit(code)


if __name__ == '__main__':
    main()
