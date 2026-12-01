#!/usr/bin/env bash
# 16관절을 차례로 joint_test 한다. 관절마다 MOVE 를 입력해야 움직인다. 추가 인자는 모든 관절에 그대로 간다.
#   scripts/joint_sweep.sh --delta 5
#   scripts/joint_sweep.sh --delta -5 --joints "index_pip_flex thumb_ip_flex"
set -u
joints="index_mcp_side index_mcp_flex index_pip_flex index_dip_flex
middle_mcp_side middle_mcp_flex middle_pip_flex middle_dip_flex
ring_mcp_side ring_mcp_flex ring_pip_flex ring_dip_flex
thumb_cmc_side thumb_cmc_flex thumb_mcp_flex thumb_ip_flex"
args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --joints) joints="$2"; shift 2 ;;
    *) args+=("$1"); shift ;;
  esac
done
n=0; failed=()
for j in $joints; do
  n=$((n + 1))
  echo "===== [$n] $j"
  python3 -m leap_teleop.tools.joint_test --joint "$j" \
    --motor-calibration-file config/hardware_motors.yaml "${args[@]}" || failed+=("$j")
done
echo "===== done: ${#failed[@]} failed ${failed[*]:-}"
[ ${#failed[@]} -eq 0 ]
