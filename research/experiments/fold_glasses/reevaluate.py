"""Paired Fold Glasses evaluation using the training snapshot. See run.sh for the CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import jax
import numpy as np
from flax import serialization
from rlt_online_rl.rrl_ac.config import load_rrl_ac_config_yaml
from rlt_online_rl.rrl_ac.networks import ResidualChunkActor
from rlt_online_rl.rrl_ac.pi05_vla import FrozenPi05VLA
from rlt_online_rl.rrl_ac.pipeline import (
    PrioritizedGpuLock,
    collect_episode,
    paired_eval_summary,
)
from rlt_online_rl.rrl_ac.sim_worker import DexJoCoPipeEnv

MODES = ("iid", "eigen_global", "eigen_proprio", "eigen_tactile")
ROOT = Path("/workspace/users/jiwoo/dexjoco_rlt_runs")


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def fingerprint(value):
    a = np.asarray(value)
    if a.dtype.kind in "fc" and not np.isfinite(a).all():
        raise ValueError("Non-finite observation or prediction")
    h = hashlib.sha256(f"{a.dtype}:{a.shape}".encode())
    h.update(a.tobytes())
    return h.hexdigest()


def restore_actor(blob, template):
    # Validate keys as well as tensor dimensions. Flax can ignore surplus dict keys.
    raw = serialization.msgpack_restore(blob)
    expected = serialization.to_state_dict(template)
    if jax.tree.structure(raw) != jax.tree.structure(expected):
        raise ValueError("Actor parameter tree mismatch")
    for x, y in zip(jax.tree.leaves(raw), jax.tree.leaves(expected), strict=True):
        if x.shape != y.shape or x.dtype != y.dtype or not np.isfinite(x).all():
            raise ValueError("Actor shape, dtype or finite-value check failed")
    return serialization.from_state_dict(template, raw)


def load_runs(root, kinds, modes=MODES, *, train_seed=0):
    params, manifest, pending = {}, {}, []
    reference = None
    for mode in modes:
        path = root / f"rrl_ac_fold_glasses_explore_{mode}_k8_f100000_s{train_seed}"
        if not (path / "summary.json").is_file():
            pending.append(mode)
            continue
        cfg = load_rrl_ac_config_yaml(path / "config.yaml")
        cfg.validate_experiment()
        summary = json.loads((path / "summary.json").read_text())
        for data in (
            summary,
            {**asdict(cfg), "exploration_mode": cfg.rl.exploration_mode},
        ):
            if (data["task_name"], data["seed"], data["exploration_mode"]) != (
                "fold_glasses",
                train_seed,
                mode,
            ):
                raise ValueError(f"Wrong run identity: {path}")
        if summary["online_frames"] < 100_000 or cfg.max_online_frames != 100_000:
            raise ValueError(f"Incomplete frame budget: {path}")
        if (
            cfg.rl.action_norm_mode != "quantile"
            or cfg.rl.action_representation != "abs"
            or cfg.use_tactile
            or not cfg.paxini_pads
            or cfg.test_include_train_scenes
            or cfg.test_trials_per_scene != 1
            or cfg.test_heldout_scenes is not None
            or (cfg.test_seed_start, cfg.test_episodes) != (2000, 50)
            or (cfg.rl.proprio_dim, cfg.rl.action_dim, cfg.rl.chunk_len) != (23, 22, 12)
        ):
            raise ValueError(f"Unexpected evaluation protocol: {path}")
        norm = json.loads((path / "action_norm_stats.json").read_text())
        signature = asdict(cfg)
        signature.pop("output_dir")
        signature["rl"].pop("exploration_mode")
        if reference is None:
            reference, first_cfg, first_norm = signature, cfg, norm
            actor = ResidualChunkActor.from_config(cfg.rl)
            template = jax.eval_shape(actor.init_params, jax.random.PRNGKey(0))
        elif reference != signature or first_norm != norm:
            raise ValueError(f"Incompatible configuration or normalization: {path}")
        for kind in kinds:
            file = path / f"{kind}_actor.msgpack"
            key = f"{mode}_{kind}"
            blob = file.read_bytes()
            params[key] = restore_actor(blob, template)
            manifest[key] = {
                "path": str(file),
                "sha256": hashlib.sha256(blob).hexdigest(),
                "step": summary[
                    "best_val_step" if kind == "best" else "total_learner_steps"
                ],
            }
    if pending:
        raise FileNotFoundError(
            f"Checked {list(params)}. Awaiting completed runs: {pending}"
        )
    return first_cfg, first_norm, params, manifest


class AuditedPi05(FrozenPi05VLA):
    """Record the actual transformed batch before inference, inside the serialized GPU call."""

    def _prepare_single_input(self, obs):
        data, tactile = super()._prepare_single_input(obs)
        leaves, tree = jax.tree.flatten(data)
        self.input_digest = hashlib.sha256(
            (str(tree) + "".join(fingerprint(value) for value in leaves)).encode()
        ).hexdigest()
        return data, tactile


class Trace:
    """One per rollout. The real model and its compiled inference function are shared."""

    def __init__(self, model, seed):
        self.model = model
        self.seed = seed
        self.chunks = []

    def infer_single(self, obs, *, seed):
        if seed != self.seed * 10_000 + len(self.chunks):
            raise ValueError("Unexpected VLA seed")
        row = {
            "seed": seed,
            **{k: fingerprint(obs[k]) for k in ("base", "wrist", "state", "prompt")},
        }
        features = self.model.infer_single(obs, seed=seed)
        if isinstance(self.model, AuditedPi05):
            row["transformed"] = self.model.input_digest
        row.update({k: fingerprint(features[k]) for k in ("proprio", "z", "a_bar")})
        self.chunks.append(row)
        return features


def first_difference(base, other, *, repeat):
    # Actors are allowed to change the first applied action and all subsequent observations.
    for i, (left, right) in enumerate(zip(base["chunks"], other["chunks"])):
        for key in left:
            if key == "executed" and not repeat:
                continue
            if left[key] != right[key]:
                return {"chunk": i, "field": key}
        if not repeat:
            return None
    if len(base["chunks"]) != len(other["chunks"]):
        return {
            "chunk": min(len(base["chunks"]), len(other["chunks"])),
            "field": "length",
        }
    for key in ("steps", "success"):
        if base[key] != other[key]:
            return {"field": key}
    return None


def make_env(cfg):
    return DexJoCoPipeEnv(
        dexjoco_root=cfg.dexjoco_root,
        task_yaml=cfg.task_yaml,
        chunk_len=cfg.rl.chunk_len,
        window_stride=cfg.rl.window_stride,
        control_hz=cfg.control_hz,
        max_steps=cfg.max_steps,
        paxini_pads=cfg.paxini_pads,
        use_tactile=False,
    )


def rollout(cfg, env, model, lock, actor, apply, params, seed):
    trace = Trace(model, seed)
    raw = collect_episode(
        env=env,
        vla=trace,
        vla_lock=lock,
        actor=actor,
        actor_apply_fn=apply,
        get_actor_snapshot=lambda: (0, params),
        cfg=cfg.rl,
        action_stats=model.action_stats,
        seed=seed,
        deterministic=True,
        capture_intermediate=False,
        exploration_rng=np.random.default_rng(
            cfg.seed + 999 + seed - cfg.test_seed_start
        ),
        vla_seed_base=seed * 10_000,
    )
    h = cfg.rl.chunk_len
    if (
        raw is None
        or not 0 < raw.steps <= cfg.max_steps
        or len(trace.chunks) != (raw.steps + h - 1) // h
    ):
        raise RuntimeError("Incomplete rollout")
    for i, chunk in enumerate(trace.chunks):
        chunk["executed"] = fingerprint(raw.a_exec[i * h : (i + 1) * h])
    return {
        "seed": seed,
        "trial": 0,
        "success": bool(raw.success),
        "steps": int(raw.steps),
        "chunks": trace.chunks,
    }


def write_report(output, result):
    n = len(result["seeds"])
    lines = [
        "# Fold Glasses 동일 π0.5 재평가",
        "",
        (
            f"학습 시드 {result['train_seed']}에서 테스트 시드 {min(result['seeds'])}~{max(result['seeds'])}를 사용했다. "
            f"원본 반복 검사 {result['base_repeat_exact']}/{n}개가 일치했다."
        ),
        "",
        "| 정책 | 성공 | 성공률 |",
        "|---|---:|---:|",
    ]
    for name, successes in result["successes"].items():
        lines.append(f"| `{name}` | {successes}/{n} | {successes / n:.1%} |")
    if result["vs_base"]:
        lines += [
            "",
            (
                "Last가 주 평가다. Best는 별도 검증 장면으로 선택했다. "
                "차이와 구간은 %p 단위이며, 95% 구간은 동일 테스트 장면을 짝지어 재표집했다. "
                "학습 시드 사이의 불확실성은 포함하지 않는다."
            ),
            "",
            "| 비교 | 차이 | 95% 구간 | 실패→성공 | 성공→실패 |",
            "|---|---:|---:|---:|---:|",
        ]
        pairs = {f"{key}_vs_base": v for key, v in result["vs_base"].items()}
        for name, row in (pairs | result["comparisons"]).items():
            lo, hi = row["paired_bootstrap_95"]
            lines.append(
                f"| `{name}` | {100 * row['rate_diff']:+.1f} | [{lo * 100:+.1f}, {hi * 100:+.1f}] "
                f"| {row['rescued']} | {row['lost']} |"
            )
    (output / "results.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def evaluate(
    cfg,
    norm,
    params,
    output,
    seeds,
    workers,
    *,
    model_factory=AuditedPi05,
    env_factory=make_env,
):
    seeds = list(seeds)
    if not seeds or len(set(seeds)) != len(seeds) or workers < 1:
        raise ValueError("Expected distinct test seeds and positive worker count")
    workers = min(workers, len(seeds))
    actor = ResidualChunkActor.from_config(cfg.rl)
    apply = jax.jit(actor.apply)
    # Load once, before the workers start. No online replay, critic, explorer or optimizer.
    model = model_factory(
        config_name=cfg.vla_config_name,
        checkpoint_dir=cfg.vla_checkpoint_dir,
        chunk_len=cfg.rl.chunk_len,
        action_dim=cfg.rl.action_dim,
        proprio_dim=cfg.rl.proprio_dim,
        batch_buckets=(1,),
        seed=cfg.seed,
    )
    for key, stats in (
        ("low", model.action_stats.q01),
        ("high", model.action_stats.q99),
    ):
        if not np.array_equal(np.asarray(norm[key], np.float32), stats):
            raise ValueError(f"Checkpoint quantile mismatch: {key}")
    order = {"base": None, **params, "base_repeat": None}
    stop = threading.Event()

    def process(worker):
        results = {}
        try:
            with env_factory(cfg) as env:
                for seed in seeds[worker::workers]:
                    scene = {}
                    for label, weights in order.items():
                        if stop.is_set():
                            return results
                        row = rollout(
                            cfg, env, model, lock, actor, apply, weights, seed
                        )
                        row["worker"] = worker
                        save(output / f"{seed}_{label}.json", row)
                        if label != "base":
                            mismatch = first_difference(
                                scene["base"], row, repeat=label == "base_repeat"
                            )
                            if mismatch:
                                stop.set()
                                detail = dict(seed=seed, policy=label, **mismatch)
                                save(output / f"{seed}_mismatch.json", detail)
                                raise RuntimeError(
                                    f"Reproducibility check failed: {detail}"
                                )
                        scene[label] = row
                        print(
                            f"worker={worker} seed={seed} {label} steps={row['steps']} success={row['success']}",
                            flush=True,
                        )
                    results[seed] = scene
        except Exception:
            stop.set()
            raise
        return results

    with (
        PrioritizedGpuLock(single_thread=True) as lock,
        ThreadPoolExecutor(max_workers=workers) as pool,
    ):
        by_seed = {
            seed: scene
            for part in pool.map(process, range(workers))
            for seed, scene in part.items()
        }
    rows = {label: [by_seed[s][label] for s in seeds] for label in order}
    paired = {name: paired_eval_summary(rows["base"], rows[name]) for name in params}
    comparisons = {}
    for kind in ("last", "best"):
        tactile = f"eigen_tactile_{kind}"
        if tactile in rows:
            for mode in ("eigen_proprio", "iid"):
                ref = f"{mode}_{kind}"
                if ref in rows:
                    comparisons[f"{tactile}_vs_{ref}"] = paired_eval_summary(
                        rows[ref], rows[tactile]
                    )
    result = {
        "train_seed": cfg.seed,
        "seeds": seeds,
        "base_repeat_exact": len(seeds),
        "successes": {
            label: sum(r["success"] for r in records) for label, records in rows.items()
        },
        "vs_base": paired,
        "comparisons": comparisons,
    }
    write_report(output, result)
    save(output / "summary.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--train-seed", type=int, choices=(0, 1, 2), default=0)
    parser.add_argument("--runs", type=Path, default=ROOT)
    parser.add_argument(
        "--kind", choices=("last", "best", "both", "base"), default="both"
    )
    parser.add_argument(
        "--episodes", type=int, choices=range(1, 51), metavar="1..50", default=50
    )
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=4)
    parser.add_argument(
        "--run",
        action="store_true",
        help="Run in tmux. Default checks files on CPU only.",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.run and (
        not os.environ.get("TMUX")
        or os.getuid() == 0
        or os.environ.get("XLA_PYTHON_CLIENT_PREALLOCATE") != "false"
    ):
        parser.error(
            "Use a personal tmux session with XLA_PYTHON_CLIENT_PREALLOCATE=false"
        )
    kinds = ("last", "best") if args.kind == "both" else (args.kind,)
    if args.kind == "base":
        kinds = ()
    try:
        cfg, norm, params, manifest = load_runs(args.runs, kinds, train_seed=args.train_seed)
    except FileNotFoundError as exc:
        parser.exit(1, f"{exc}\n")
    seeds = list(range(cfg.test_seed_start, cfg.test_seed_start + args.episodes))
    if not args.run:
        print(f"Ready: {list(params)}, seeds {seeds[0]}..{seeds[-1]}. No model loaded.")
        return
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    output = args.output or args.runs / f"fold_glasses_paired_s{cfg.seed}_{stamp}"
    output.mkdir(parents=True, exist_ok=False)
    print(output, flush=True)
    save(
        output / "manifest.json",
        {
            "actors": manifest,
            "seeds": seeds,
            "workers": args.workers,
            "reference_config": asdict(cfg),
            "training_manifest_sha256": hashlib.sha256(
                (Path(os.environ["CODE"]).parent / "source.sha256").read_bytes()
            ).hexdigest(),
            "task_sha256": hashlib.sha256(Path(cfg.task_yaml).read_bytes()).hexdigest(),
            "normalization": norm,
            "jax": jax.__version__,
            "device": str(jax.devices()[0]),
            "code": os.environ.get("CODE"),
            "xla_flags": os.environ.get("XLA_FLAGS"),
            "evaluator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        },
    )
    result = evaluate(cfg, norm, params, output, seeds, args.workers)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
