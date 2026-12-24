#!/usr/bin/env bash
set -euo pipefail

ROBOT_HOST="${ROBOT_HOST:-root@10.42.0.241}"
ROBOT_CONTAINER="${ROBOT_CONTAINER:-open_manipulator}"
ROBOT_WS="${ROBOT_WS:-/workspace/omy_ws}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROBOT_IP="${ROBOT_HOST#*@}"

echo "[deploy] Checking reachability to ${ROBOT_HOST}..."
if ! ping -c 1 -W 2 "${ROBOT_IP}" >/dev/null 2>&1; then
  echo "[deploy] ERROR: Cannot ping ${ROBOT_IP}. Power on the Robot PC and check Ethernet." >&2
  exit 1
fi

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=5 -o ControlMaster=no)

if ! ssh "${SSH_OPTS[@]}" "${ROBOT_HOST}" "docker inspect -f '{{.State.Running}}' '${ROBOT_CONTAINER}'" 2>/dev/null | grep -qx 'true'; then
  echo "[deploy] ERROR: Container '${ROBOT_CONTAINER}' is not running or SSH failed on ${ROBOT_HOST}." >&2
  exit 1
fi

echo "[deploy] Replacing ${ROBOT_WS}/src/{omy_leader_sync_controller,omy_pose_bringup} in container '${ROBOT_CONTAINER}'..."
ssh "${SSH_OPTS[@]}" "${ROBOT_HOST}" \
  "docker exec '${ROBOT_CONTAINER}' bash -c \"mkdir -p '${ROBOT_WS}/src' && rm -rf '${ROBOT_WS}/src/omy_leader_sync_controller' '${ROBOT_WS}/src/omy_pose_bringup'\""

tar -C "${SCRIPT_DIR}" -cf - omy_leader_sync_controller omy_pose_bringup \
  | ssh "${SSH_OPTS[@]}" "${ROBOT_HOST}" \
      "docker exec -i '${ROBOT_CONTAINER}' tar -C '${ROBOT_WS}/src' -xf -"

echo "[deploy] Building packages in ${ROBOT_WS}..."
ssh "${SSH_OPTS[@]}" "${ROBOT_HOST}" \
  "docker exec '${ROBOT_CONTAINER}' bash -c \"source /opt/ros/jazzy/setup.bash && source /root/ros2_ws/install/setup.bash && cd '${ROBOT_WS}' && colcon build --symlink-install --packages-select omy_leader_sync_controller omy_pose_bringup\""

echo "[deploy] Verifying package discovery..."
ssh "${SSH_OPTS[@]}" "${ROBOT_HOST}" \
  "docker exec '${ROBOT_CONTAINER}' bash -c \"source /opt/ros/jazzy/setup.bash && source /root/ros2_ws/install/setup.bash && source '${ROBOT_WS}/install/setup.bash' && ros2 pkg prefix omy_leader_sync_controller && ros2 pkg prefix omy_pose_bringup\""

echo "[deploy] Done."
