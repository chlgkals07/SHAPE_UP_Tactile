#!/usr/bin/env python3
"""Teleop launch: move follower (home -> pose_3) then sync leader to pose_3 in Current Mode."""

from launch import LaunchDescription
from launch.actions import ExecuteProcess
from launch.actions import LogInfo
from launch.actions import RegisterEventHandler
from launch.event_handlers import OnProcessExit
from launch.event_handlers import OnProcessStart
from launch.substitutions import PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.substitutions import FindPackageShare


def generate_launch_description():
    start_follower = ExecuteProcess(
        cmd=[
            'ros2',
            'launch',
            'open_manipulator_bringup',
            'omy_f3m_follower_ai.launch.py',
        ],
        output='screen',
    )

    trajectory_params_file = PathJoinSubstitution([
        FindPackageShare('omy_pose_bringup'),
        'config',
        'follower_pose3_initial_positions.yaml',
    ])

    joint_trajectory_executor = Node(
        package='open_manipulator_bringup',
        executable='joint_trajectory_executor',
        parameters=[trajectory_params_file],
        output='screen',
    )

    start_leader = ExecuteProcess(
        cmd=[
            'ros2',
            'launch',
            'omy_pose_bringup',
            'omy_l100_leader_pose3.launch.py',
        ],
        output='screen',
    )

    def _on_executor_exit(event, _context):
        if event.returncode != 0:
            return [
                LogInfo(
                    msg=(
                        f'[omy_pose_bringup] ERROR: joint_trajectory_executor exited '
                        f'with code {event.returncode}; leader launch aborted.'
                    )
                )
            ]
        return [
            LogInfo(
                msg=(
                    '[omy_pose_bringup] Follower reached pose_3. '
                    'Starting omy_l100_leader_pose3.launch.py...'
                )
            ),
            start_leader,
        ]

    return LaunchDescription([
        LogInfo(msg='[omy_pose_bringup] Starting omy_f3m_follower_ai.launch.py...'),
        start_follower,
        RegisterEventHandler(
            OnProcessStart(
                target_action=start_follower,
                on_start=[
                    LogInfo(
                        msg=(
                            '[omy_pose_bringup] Running joint_trajectory_executor '
                            '(home -> pose_3)...'
                        )
                    ),
                    joint_trajectory_executor,
                ],
            )
        ),
        RegisterEventHandler(
            OnProcessExit(
                target_action=joint_trajectory_executor,
                on_exit=_on_executor_exit,
            )
        ),
    ])
