#!/usr/bin/env python3
"""Launch OMY-L100 leader with smooth Current-Mode startup sync to pose_3."""

from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.actions import GroupAction
from launch.actions import IncludeLaunchDescription
from launch.actions import LogInfo
from launch.actions import RegisterEventHandler
from launch.conditions import IfCondition
from launch.conditions import UnlessCondition
from launch.event_handlers import OnProcessExit
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import Command
from launch.substitutions import FindExecutable
from launch.substitutions import LaunchConfiguration
from launch.substitutions import PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.actions import PushRosNamespace
from launch_ros.substitutions import FindPackageShare


def generate_launch_description():
    declared_arguments = [
        DeclareLaunchArgument(
            'prefix',
            default_value='""',
            description='Prefix of the joint and link names',
        ),
        DeclareLaunchArgument(
            'use_sim',
            default_value='false',
            description='Start robot in Gazebo simulation.',
        ),
        DeclareLaunchArgument(
            'use_mock_hardware',
            default_value='false',
            description='Use mock hardware mirroring command.',
        ),
        DeclareLaunchArgument(
            'mock_sensor_commands',
            default_value='false',
            description='Enable mock sensor commands.',
        ),
        DeclareLaunchArgument(
            'port_name',
            default_value='/dev/ttyUSB0',
            description='Port name for hardware connection.',
        ),
        DeclareLaunchArgument(
            'use_self_collision_avoidance',
            default_value='true',
            description='Whether to launch the self-collision detection node',
        ),
        DeclareLaunchArgument(
            'ros2_control_type',
            default_value='omy_l100_current',
            description='Type of ros2_control',
        ),
    ]

    prefix = LaunchConfiguration('prefix')
    use_self_collision_avoidance = LaunchConfiguration('use_self_collision_avoidance')
    use_sim = LaunchConfiguration('use_sim')
    use_mock_hardware = LaunchConfiguration('use_mock_hardware')
    mock_sensor_commands = LaunchConfiguration('mock_sensor_commands')
    port_name = LaunchConfiguration('port_name')
    ros2_control_type = LaunchConfiguration('ros2_control_type')

    urdf_file = Command([
        PathJoinSubstitution([FindExecutable(name='xacro')]),
        ' ',
        PathJoinSubstitution([
            FindPackageShare('open_manipulator_description'),
            'urdf',
            'omy_l100',
            'omy_l100.urdf.xacro',
        ]),
        ' ',
        'prefix:=', prefix,
        ' ',
        'use_sim:=', use_sim,
        ' ',
        'use_mock_hardware:=', use_mock_hardware,
        ' ',
        'mock_sensor_commands:=', mock_sensor_commands,
        ' ',
        'port_name:=', port_name,
        ' ',
        'ros2_control_type:=', ros2_control_type,
    ])

    controller_manager_config = PathJoinSubstitution([
        FindPackageShare('omy_pose_bringup'),
        'config',
        'leader_pose3_controller_manager.yaml',
    ])

    control_node = Node(
        package='controller_manager',
        executable='ros2_control_node',
        parameters=[{'robot_description': urdf_file}, controller_manager_config],
        output='both',
        condition=UnlessCondition(use_sim),
    )

    active_controller_spawner = Node(
        package='controller_manager',
        executable='spawner',
        arguments=[
            'gravity_compensation_controller',
            'spring_actuator_controller',
            'joint_state_broadcaster',
        ],
        parameters=[{'robot_description': urdf_file}],
        output='both',
    )

    inactive_broadcaster_spawner = Node(
        package='controller_manager',
        executable='spawner',
        namespace='leader',
        arguments=[
            'joint_trajectory_command_broadcaster',
            '--inactive',
            '-c',
            '/leader/controller_manager',
        ],
        parameters=[{'robot_description': urdf_file}],
        output='both',
    )

    activate_leader_teleop = Node(
        package='omy_pose_bringup',
        executable='activate_leader_teleop',
        output='screen',
    )

    robot_state_publisher_node = Node(
        package='robot_state_publisher',
        executable='robot_state_publisher',
        parameters=[{
            'robot_description': urdf_file,
            'use_sim_time': use_sim,
            'frame_prefix': 'leader_',
        }],
        output='both',
    )

    self_collision_launch = IncludeLaunchDescription(
        PythonLaunchDescriptionSource(PathJoinSubstitution([
            FindPackageShare('open_manipulator_collision'),
            'self_collision.launch.py',
        ])),
        condition=IfCondition(use_self_collision_avoidance),
    )

    def _on_broadcaster_spawned(event, _context):
        if event.returncode != 0:
            return [
                LogInfo(
                    msg=(
                        f'[omy_pose_bringup] ERROR: inactive_broadcaster_spawner '
                        f'exited with code {event.returncode}.'
                    )
                )
            ]
        return [activate_leader_teleop]

    leader_with_namespace = GroupAction(
        actions=[
            PushRosNamespace('leader'),
            control_node,
            active_controller_spawner,
            robot_state_publisher_node,
            self_collision_launch,
            RegisterEventHandler(
                OnProcessExit(
                    target_action=active_controller_spawner,
                    on_exit=[inactive_broadcaster_spawner],
                )
            ),
            RegisterEventHandler(
                OnProcessExit(
                    target_action=inactive_broadcaster_spawner,
                    on_exit=_on_broadcaster_spawned,
                )
            ),
        ]
    )

    return LaunchDescription(declared_arguments + [leader_with_namespace])
