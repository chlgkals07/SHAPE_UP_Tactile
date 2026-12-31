#!/usr/bin/env bash
# One paired evaluation for the original 2026-12-31 Fold Glasses sequence.
set -euo pipefail
cd "$(dirname "$0")"
export TZ=Asia/Seoul XLA_PYTHON_CLIENT_PREALLOCATE=false
root=/workspace/users/jiwoo
train="$root/openpi-RLT-dexjoco/logs/fold_synergy_s0_20261231_142205"
export CODE="$train/code"
runs="$root/dexjoco_rlt_runs"
output="$runs/fold_glasses_paired_s0_20261231_142205"
log="$train/sequence.log"
[[ $(whoami) == jiwoo && -n "${TMUX:-}" ]] || exit 2
exec 9>>queue.lock
flock -n 9 || { echo "Already queued"; exit 2; }
echo "$$" > queue.pid

state() {
    printf '%s %s\n' "$(date -Is)" "$*" | tee status.tmp
    mv status.tmp status
}
finish() {
    local rc=$?
    set +e
    if (( rc )); then state "FAILED rc=$rc"; else state "DONE $output"; fi
    nvidia-smi
    tmux ls
    ls /workspace
}
trap finish EXIT
fail() { echo "$*" >&2; exit 1; }
[[ ! -e "$output" ]] || fail "Existing output: $output"
trainer=$(cat "$train/sequence.pid")
state "WAIT_TRAINING pid=$trainer"
while ! grep -q '^EXIT ' "$log"; do
    if ! ps -ww -p "$trainer" -o user=,args= | grep -Eq '^jiwoo +.*run_fold_glasses_synergy_seq\.sh --train'; then
        # Recheck in case the exit line arrived between grep and ps.
        grep -q '^EXIT ' "$log" || fail "Training process disappeared without an exit record"
        break
    fi
    sleep 30
done
grep -q '^EXIT 0 ' "$log" || fail "Training failed: $(grep '^EXIT ' "$log" | tail -1)"
for mode in iid eigen_global eigen_proprio eigen_tactile; do
    grep -q "^DONE $mode " "$log" || fail "Missing DONE for $mode"
done
state CHECKING
sha256sum --quiet -c evaluator.sha256
bash run.sh
whoami
cat /workspace/README.md
nvidia-smi
tmux ls
ls -d "$runs"/rrl_ac_fold_glasses_explore_*
python3 - <<'PY'
ports = [int(row.split()[1].split(':')[-1], 16) for f in ['/proc/net/tcp','/proc/net/tcp6']
         for row in open(f).readlines()[1:] if row.split()[3]=='0A']
print("Occupied ports (evaluation uses private pipes):", sorted(set(ports) & {8000,9101,9102}))
PY
# Leave other jobs running. File cache is reclaimable within the shared cgroup.
while true; do
    vram=$(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits -i 0)
    ram=$(python3 - <<'PY'
from pathlib import Path
p = Path('/sys/fs/cgroup')
mem = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines()
               if line.startswith('MemAvailable:'))) * 1024
limit = (p/'memory.max').read_text().strip()
if limit != 'max':
    cache = int(dict(line.split() for line in (p/'memory.stat').read_text().splitlines())['inactive_file'])
    mem = min(mem, int(limit) - int((p/'memory.current').read_text()) + cache)
print(mem // 2**20)
PY
)
    if (( vram >= 38*1024 && ram >= 32*1024 )); then break; fi
    state "WAIT_RESOURCES free_mib gpu=$vram ram=$ram"
    sleep 60
done
/workspace/miniforge3/bin/nvitop -1
[[ ! -e "$output" ]] || fail "Existing output: $output"
state "RUNNING $output"
bash run.sh --run --kind both --episodes 50 --workers 4 --output "$output" &
pid=$!
echo "$pid" > evaluation.pid
wait "$pid"
[[ -s "$output/summary.json" && -s "$output/results.md" ]] || fail "Missing final results"
