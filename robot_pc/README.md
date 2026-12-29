# Robot PC `pose_3` Bringup 패키지

순정 `omy_ai` 기준으로 텔레옵과 추론 시작 시 follower(OMY-F3M)와 leader(OMY-L100)를 `pose_3` 자세로 이동시키기 위한 패키지 모음입니다.
`third_party/open_manipulator` 서브모듈이나 Robot PC의 `omy_leap_bringup`, `/root/ros2_ws`는 수정하지 않고 `/workspace/omy_ws/src/`에 별도 패키지로 배포합니다.

## 포함된 패키지

- [omy_leader_sync_controller](file:///home/shape/SHAPE_UP_Tactile/robot_pc/omy_leader_sync_controller): `om_gravity_compensation_controller` 기반 C++ 컨트롤러. Current Mode(토크 끊김 없음)로 leader를 `pose_3`까지 이동해 홀드 대기(`/leader/sync_ready`)하다가, 작업자가 손으로 잡고 약 2°(`0.035 rad`, `0.04 s`) 움직이면 `/leader/nudge_detected`를 발행하고 모든 토크(중력보상·마찰보상·PID)를 `0.15 s` 동안 `0 Nm`으로 감쇠한 뒤 `ZERO_TORQUE` 상태에서 `/leader/torque_released`를 발행합니다.
- [omy_pose_bringup](file:///home/shape/SHAPE_UP_Tactile/robot_pc/omy_pose_bringup):
  - `omy_ai_pose3.launch.py` (텔레옵): follower `home -> pose_3` 이동 완료 후 leader를 Current Mode로 `pose_3`에 홀드 대기시킵니다. 작업자가 leader를 잡고 살짝 움직이면 `gravity_compensation_controller`를 비활성화(기존 12/07 중력보상 OFF 동작과 동일)하고 `joint_trajectory_command_broadcaster`를 활성화해 텔레옵을 시작합니다.
  - `omy_inference_pose3.launch.py` (추론): follower를 기본 `omy_f3m_smooth`로 실행하고 `home -> pose_4`로 이동합니다. 텔레옵과 데이터 수집은 기존 `omy_ai_pose3.launch.py` 설정을 유지합니다.
  - `activate_leader_teleop`: `/leader/sync_ready` → `/leader/nudge_detected` → `/leader/torque_released` 2단계 핸드셰이크를 수행하고 `switch_controller`로 `gravity_compensation_controller` 비활성화 + `joint_trajectory_command_broadcaster` 활성화를 처리합니다. (감쇠 중 관절 오차가 `0.35 rad`를 넘으면 먼저 중력보상만 끄고, `0.20 rad` 이내로 맞출 때 broadcaster를 켭니다.)
  - `return_to_pose3`: 에피소드 종료 후 `arm_pose3` / `arm_inference_pose3`를 끄지 않고 follower와 leader를 `pose_3`로 부드럽게 복귀시킵니다 (`arm_pose3` 실행 중에는 leader broadcaster 해제 → `gravity_compensation_controller` 재활성화로 복귀 및 홀드 대기 → 약 2° 넛지 시 중력보상 OFF + broadcaster 재활성화, `arm_inference_pose3` 실행 중에는 follower만 복귀).

## `pose_4` 기준 관절 값 (rad)

[omy_saved_poses.yaml](file:///home/shape/SHAPE_UP_Tactile/data/omy_saved_poses.yaml)의 `pose_4` (`omy_ai_pose3` 모드, 2026-12-28 기록):

| 관절 | Follower (`joint1..6`, `rh_r1_joint`) | Leader (`joint1..6`) |
|---|---:|---:|
| `joint1` | `-0.039836` | `-0.039884` |
| `joint2` | `-0.631892` | `-0.632000` |
| `joint3` | `1.946550` | `1.946622` |
| `joint4` | `-0.058004` | `-0.058291` |
| `joint5` | `1.644847` | `1.645961` |
| `joint6` | `-0.038350` | `-0.038350` |
| `rh_r1_joint` | `0.0` | *(6-DOF)* |

## 배포 (Robot PC 전원 ON 이후)

```bash
chmod +x ./robot_pc/deploy_to_robot.sh
./robot_pc/deploy_to_robot.sh
```

필요 시 환경 변수로 대상이나 경로를 바꿀 수 있습니다 (`ROBOT_HOST`, `ROBOT_CONTAINER`, `ROBOT_WS`).

```bash
ROBOT_HOST=root@10.42.0.241 ROBOT_CONTAINER=open_manipulator ROBOT_WS=/workspace/omy_ws ./robot_pc/deploy_to_robot.sh
```

이 스크립트는 `/workspace/omy_ws/src/omy_leader_sync_controller`와 `/workspace/omy_ws/src/omy_pose_bringup`만 교체하고 빌드합니다 (`omy_leap_bringup`과 `/root/ros2_ws`는 건드리지 않습니다).

## 실행 명령 (컨테이너 내부 또는 Control Hub)

- **텔레옵 (`pose_3` 자동 정렬)**
  ```bash
  ros2 launch omy_pose_bringup omy_ai_pose3.launch.py
  ```
- **추론 (`pose_4`, follower 단독, 기본 Smooth)**
  ```bash
  ros2 launch omy_pose_bringup omy_inference_pose3.launch.py
  ```

Control Hub의 모델 실행 화면에서 `팔 추론용 bringup`을 시작하면 Smooth가 적용됩니다. 프로파일은 초기 자세 이동부터 에피소드 사이의 자세 복귀까지 유지됩니다. 기존 Position과 비교하려면 시작 전에 팔 모터 프로파일을 변경하거나 위 명령 끝에 `ros2_control_type:=omy_f3m_position`을 붙입니다.

기존 Hub 설정으로도 업데이트된 추론 launch의 기본값은 Smooth입니다. 선택 메뉴를 추가하려면 [hub.example.yaml](../control_hub/config/hub.example.yaml)의 `arm_inference_pose3.flags`를 사용 중인 Hub 설정에 반영합니다. 수집 화면의 `arm_pose3`와 공용 `arm_stock`은 이 옵션을 사용하지 않습니다.

## 안전 및 게인 튜닝 안내

- **첫 실행 시**: 작업 공간을 비우고 비상 정지 수단을 준비하며, LEAP Hand는 주먹 상태로 둡니다. 런치 즉시 follower가 `home -> pose_3`로 이동하고, 이어서 leader가 `pose_3`로 이동해 공중 홀드 대기합니다. `준비됨`이 뜨면 leader를 손으로 잡고 약 2° 살짝 움직이면 중력보상이 꺼지며 텔레옵이 시작됩니다.
- **종료 시**: Control Hub "끄기" 또는 `Ctrl+C`로 종료하면 토크가 풀려 팔이 처질 수 있으므로 follower와 leader를 손으로 받친 상태에서 끄세요.
- **게인/토크 및 넛지 민감도 조정**: [leader_pose3_controller_manager.yaml](file:///home/shape/SHAPE_UP_Tactile/robot_pc/omy_pose_bringup/config/leader_pose3_controller_manager.yaml)의 `startup_sync_*` 파라미터로 조절합니다.
  - 움직임이 너무 느리거나 정상상태 오차가 크면 `startup_sync_kp`·`startup_sync_ki`·`startup_sync_max_torque`를 소폭 올립니다.
  - 떨림이나 오버슈트가 보이면 `startup_sync_kp`를 낮추거나 `startup_sync_kd`를 올립니다.
  - 홀드 해제 민감도는 `startup_sync_nudge_threshold`(기본 `0.035 rad` ≈ 2.0°)와 `startup_sync_nudge_confirm_time`(기본 `0.04 s`)으로 조절합니다.
  - 수정 후 `./robot_pc/deploy_to_robot.sh`를 다시 실행하면 반영됩니다.
