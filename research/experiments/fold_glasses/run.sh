#!/usr/bin/env bash
# Read the exact training sources without installing or modifying them.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
userdir=/workspace/users/jiwoo
export CODE="${CODE:-$userdir/openpi-RLT-dexjoco/logs/fold_synergy_s0_20261231_142205/code}"
python="${OPENPI_PYTHON:-$userdir/openpi-RLT/.venv/bin/python}"
export XLA_PYTHON_CLIENT_PREALLOCATE=false PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
export PYTHONPATH="$CODE/rlt_online_rl/src:$CODE/rlt_online_rl/scripts:$CODE/src:$CODE/packages/openpi-client/src"
export OMP_NUM_THREADS=4 MKL_NUM_THREADS=4 OPENBLAS_NUM_THREADS=4
export XLA_FLAGS="${XLA_FLAGS:---xla_gpu_force_compilation_parallelism=1}"
export MUJOCO_GL="${MUJOCO_GL:-egl}"
if [[ " $* " == *" --run "* ]]; then
    [[ $(whoami) == jiwoo && -n "${TMUX:-}" ]] || { echo "Use jiwoo tmux" >&2; exit 2; }
    grep -q '^EXIT 0 ' "$CODE/../sequence.log" || { echo "Training sequence not complete" >&2; exit 1; }
    export JAX_PLATFORMS=cuda,cpu
else
    export CUDA_VISIBLE_DEVICES="" JAX_PLATFORMS=cpu
fi
(cd "$CODE" && sha256sum --quiet -c ../source.sha256)
exec "$python" "$here/reevaluate.py" "$@"
