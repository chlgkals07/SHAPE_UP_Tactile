#!/usr/bin/env python3
"""Inference launch: start follower only and move home -> pose_4."""

from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.actions import ExecuteProcess
from launch.actions import LogInfo
from launch.actions import RegisterEventHandler
from launch.event_handlers import OnProcessExit
from launch.event_handlers import OnProcessStart
from launch.substitutions import LaunchConfiguration
from launch.substitutions import PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.substitutions import FindPackageShare


def generate_launch_description():
    control_type = LaunchConfiguration('ros2_control_type')
    start_follower = ExecuteProcess(
        cmd=[
            'ros2',
            'launch',
            'open_manipulator_bringup',
            'omy_f3m_follower_ai.launch.py',
            ['ros2_control_type:=', control_type],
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

    def _on_executor_exit(event, _context):
        if event.returncode != 0:
            return [
                LogInfo(
                    msg=(
                        f'[omy_pose_bringup] ERROR: joint_trajectory_executor exited '
                        f'with code {event.returncode}.'
                    )
                )
            ]
        return [
            LogInfo(
                msg='[omy_pose_bringup] READY: follower at pose_4; inference ready'
            )
        ]

    return LaunchDescription([
        DeclareLaunchArgument(
            'ros2_control_type',
            default_value='omy_f3m_smooth',
            choices=['omy_f3m_smooth', 'omy_f3m_position'],
            description='Follower profile for the inference session.',
        ),
        LogInfo(msg=['[omy_pose_bringup] Starting inference follower with ros2_control_type:=',
                     control_type]),
        start_follower,
        RegisterEventHandler(
            OnProcessStart(
                target_action=start_follower,
                on_start=[
                    LogInfo(
                        msg=(
                            '[omy_pose_bringup] Running joint_trajectory_executor '
                            '(home -> pose_4)...'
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
