"""Seed 1 and 2 repeats on the GPU server. CPU-only preview unless --train is explicit."""

import argparse
import fcntl
import hashlib
import json
import os
import pwd
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path("/workspace/users/jiwoo")
RUNS = ROOT / "dexjoco_rlt_runs"
CODE = ROOT / "openpi-RLT-dexjoco/logs/fold_synergy_s0_20261231_142205/code"
HERE = Path(__file__).resolve().parent
PYTHON = ROOT / "openpi-RLT/.venv/bin/python"
SCRIPTS = CODE / "rlt_online_rl/scripts"
MODES = ("iid", "eigen_global", "eigen_proprio", "eigen_tactile")
SOURCE = "6c89a1766b96dfe2ac16b522890d9eea68c9e92b044117611896240485cd1209"
TASK = "d5c12f639bb50591a70dafc9df111ded4dad53d42e41886d8bec6798515a23af"
CACHE = "f1442de80c4d4e57deb6c48c0e80a6d9f3b1a85a2e4e0920d90d73aa31679124"
KST = ZoneInfo("Asia/Seoul")


def parse_kst(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=KST)


def wait_until(start):
    print("WAIT_TIME", start.isoformat(), flush=True)
    while (remaining := start.timestamp() - time.time()) > 0:
        time.sleep(min(60, remaining))
    print("CHECKING", datetime.now(KST).isoformat(), flush=True)


def preflight():
    # This runs inside tmux at the requested time, before loading the learner.
    for cmd in (["whoami"], ["cat", "/workspace/README.md"], ["nvidia-smi"],
                ["tmux", "ls"], ["/workspace/miniforge3/bin/nvitop", "-1"]):
        subprocess.run(cmd, check=True, timeout=30)
    ports = set()
    for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        if table.exists():
            for row in table.read_text().splitlines()[1:]:
                fields = row.split()
                if fields[3] == "0A":
                    ports.add(int(fields[1].split(":")[-1], 16))
    print("Occupied ports (simulator uses private pipes):", sorted(ports & {8000, 9101, 9102}))
    print("Existing Fold Glasses runs:", sorted(p.name for p in RUNS.glob("*fold_glasses*")))


def run_dir(mode, seed):
    return RUNS / f"rrl_ac_fold_glasses_explore_{mode}_k8_f100000_s{seed}"


def train_args(mode, seed):
    return ["--config", str(run_dir(mode, 0) / "config.yaml"),
            "--seed", str(seed), "--output-dir", str(run_dir(mode, seed))]


def eval_dir(seed):
    return RUNS / f"fold_glasses_paired_s{seed}_repeat_20270101"


def verify_file(path, digest):
    with Path(path).open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != digest:
            raise ValueError(f"Changed input: {path}")


def preview(seeds):
    # Parse exactly the same flags as the real learner without invoking training.
    sys.path[:0] = [str(p) for p in (SCRIPTS, CODE / "rlt_online_rl/src",
                                   CODE / "src", CODE / "packages/openpi-client/src")]
    import run_rrl_ac as learner

    verify_file(CODE.parent / "source.sha256", SOURCE)
    subprocess.run(["sha256sum", "--quiet", "-c", "../source.sha256"], cwd=CODE, check=True)
    reference = learner.load_rrl_ac_config_yaml(run_dir("iid", 0) / "config.yaml")
    verify_file(reference.task_yaml, TASK)
    verify_file(reference.demo_cache_path, CACHE)
    if not (Path(reference.vla_checkpoint_dir) / "params").is_dir():
        raise FileNotFoundError(reference.vla_checkpoint_dir)
    if not os.access(ROOT / "dexjoco_sim/.venv/bin/python", os.X_OK):
        raise RuntimeError("Missing DexJoCo interpreter")
    for seed in seeds:
        if eval_dir(seed).exists():
            raise FileExistsError(eval_dir(seed))
        for mode in MODES:
            args = learner.parse_args(train_args(mode, seed))
            saved = learner.load_rrl_ac_config_yaml(args.config)
            expected = replace(reference, rl=replace(reference.rl, exploration_mode=mode),
                               seed=seed, output_dir=str(run_dir(mode, seed)))
            cfg = learner.apply_cli_overrides(saved, args)
            if saved.seed != 0 or cfg != expected or cfg.max_online_frames != 100000:
                raise ValueError(f"Configuration mismatch: {mode}, seed {seed}")
            if run_dir(mode, seed).exists():
                raise FileExistsError(cfg.output_dir)
            print(f"Verified {mode} seed={seed} frames={cfg.max_online_frames} "
                  f"val={cfg.val_seed_start}+{cfg.val_episodes} test={cfg.test_seed_start}+{cfg.test_episodes}")
        print(f"Paired evaluation: {eval_dir(seed)}")


def resources():
    gpu = int(subprocess.check_output(["nvidia-smi", "-i", "0", "--query-gpu=memory.free",
                                       "--format=csv,noheader,nounits"]))
    cg = Path("/sys/fs/cgroup")
    limit = (cg / "memory.max").read_text().strip()
    ram = int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                   if line.startswith("MemAvailable:"))) * 1024
    if limit != "max":
        inactive = int(dict(line.split() for line in (cg / "memory.stat").read_text().splitlines())["inactive_file"])
        ram = min(ram, int(limit) - int((cg / "memory.current").read_text()) + inactive)
    print(f"{datetime.now(KST).isoformat()} available GPU={gpu/1024:.2f} GiB RAM~{ram/2**30:.2f} GiB", flush=True)
    return gpu >= 38 * 1024 and ram >= 32 * 2**30


def wait_for_resources(name):
    while not resources():
        print("WAIT_RESOURCES", name, "need 38 GiB VRAM and 32 GiB RAM, retry in 60s", flush=True)
        time.sleep(60)


def launch(log, name, cmd, env):
    wait_for_resources(name)
    print(datetime.now().isoformat(), "START", name, flush=True)
    with (log / f"{name}.log").open("x") as out:
        with subprocess.Popen(cmd, cwd=CODE, env=env, stdout=out, stderr=subprocess.STDOUT) as child:
            (log / f"{name}.pid").write_text(str(child.pid))
            if child.wait():
                raise RuntimeError(f"Failed {name}, rc={child.returncode}, see {out.name}")
    print(datetime.now().isoformat(), "DONE", name, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--train", action="store_true")
    parser.add_argument("--start-kst", type=parse_kst, metavar="YYYY-MM-DDTHH:MM",
                        help="Earliest server start in Korea time. Requires --train to arm.")
    parser.add_argument("--seed", type=int, choices=(1, 2), help="Default: both in sequence")
    args = parser.parse_args()
    seeds = [args.seed] if args.seed else [1, 2]
    if pwd.getpwuid(os.getuid()).pw_name != "jiwoo" or (args.train and not os.environ.get("TMUX")):
        parser.error("Requires jiwoo and, for training, a server tmux session")
    os.environ.update(TZ="Asia/Seoul", XLA_PYTHON_CLIENT_PREALLOCATE="false", CODE=str(CODE),
                      OPENPI_PYTHON=str(PYTHON), PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1",
                      OMP_NUM_THREADS="4", OPENBLAS_NUM_THREADS="4", MKL_NUM_THREADS="4",
                      XLA_FLAGS="--xla_gpu_force_compilation_parallelism=1", MUJOCO_GL="egl")
    time.tzset()
    os.environ.pop("DEXJOCO_ENABLE_TACTILE", None)
    if args.train and os.environ.get("CUDA_VISIBLE_DEVICES") in ("", "-1"):
        parser.error("CUDA disabled in launch environment")
    gpu_env = dict(os.environ, JAX_PLATFORMS="cuda,cpu")
    os.environ.update(CUDA_VISIBLE_DEVICES="", JAX_PLATFORMS="cpu")
    if args.start_kst and args.start_kst.timestamp() <= time.time():
        parser.error("Scheduled time must be in the future")
    if not args.train:
        if args.start_kst:
            print("Preview only, earliest start", args.start_kst.isoformat())
        preview(seeds)
        resources()
        print("CPU preview only. No training, evaluation or queue started.")
        return
    with (HERE / "replicate.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        log = HERE / datetime.now().strftime("logs_%Y%m%d_%H%M%S")
        log.mkdir()
        (log / "runner.pid").write_text(str(os.getpid()))
        print("Logs", log, flush=True)
        try:
            if args.start_kst:
                wait_until(args.start_kst)
            preflight()
            wait_for_resources("preflight")
            preview(seeds)
            for seed in seeds:
                for mode in MODES:
                    launch(log, f"s{seed}_{mode}", ["bash", SCRIPTS / "run_rrl_ac.sh",
                           *train_args(mode, seed), "--train"], gpu_env)
                    out = run_dir(mode, seed)
                    summary = json.loads((out / "summary.json").read_text())
                    if (summary["seed"] != seed or summary["exploration_mode"] != mode
                            or summary["online_frames"] < 100000):
                        raise ValueError(f"Incomplete training: {out}")
                    files = ["last_actor.msgpack", "best_actor.msgpack", "last_state.msgpack", "eval.jsonl"]
                    if mode != "iid":
                        files.extend(["last_explorer.msgpack", "synergy_basis.npz"])
                    for file in files:
                        if not (out / file).stat().st_size:
                            raise ValueError(f"Empty {out / file}")
                check = ["bash", HERE / "run.sh", "--train-seed", str(seed), "--kind", "both",
                         "--episodes", "50", "--workers", "4", "--output", str(eval_dir(seed))]
                subprocess.run(check, check=True)
                launch(log, f"s{seed}_paired", [*check, "--run"], gpu_env)
                result = json.loads((eval_dir(seed) / "summary.json").read_text())
                if (result["train_seed"] != seed or result["base_repeat_exact"] != 50
                        or len(result["successes"]) != 10 or not (eval_dir(seed) / "results.md").is_file()):
                    raise ValueError(f"Incomplete evaluation: {eval_dir(seed)}")
            print("COMPLETE", datetime.now(KST).isoformat(), flush=True)
        except BaseException:
            print("FAILED", datetime.now(KST).isoformat(), flush=True)
            raise
        finally:
            for cmd in (["nvidia-smi"], ["tmux", "ls"], ["ls", "/workspace"]):
                subprocess.run(cmd, check=False)


if __name__ == "__main__":
    main()
