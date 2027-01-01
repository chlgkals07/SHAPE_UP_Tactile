"""Tests run on CPU. Set DEXJOCO_SMOKE_ROOT to include actual simulation."""

import json
import os
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import jax
import numpy as np
import pytest
from flax import serialization
from rlt_online_rl.rrl_ac.config import (
    RRLACConfig,
    RRLACSystemConfig,
    save_rrl_ac_config_yaml,
)

import reevaluate as ev

NORM = {"low": [-1.0] * 22, "high": [1.0] * 22}
CFG = RRLACSystemConfig(
    rl=RRLACConfig(
        z_dim=8,
        actor_hidden_dim=8,
        z_embed_dim=4,
        proprio_embed_dim=4,
        action_embed_dim=4,
        action_norm_mode="quantile",
        window_stride=4,
    ),
    max_online_frames=100000,
    max_steps=13,
    train_scene_seeds=(),
)


class Sim:
    def reset(self, *, seed):
        self.step = 0
        self.scene = seed
        return {"obs": self.obs()}

    def obs(self):
        return {
            "base": np.array([self.scene]),
            "wrist": np.array([self.step]),
            "state": np.zeros(23, "f"),
            "prompt": "fold",
        }

    def step_chunk(self, actions, *, capture_intermediate):
        assert not capture_intermediate
        steps = min(12, 13 - self.step)
        self.step += steps
        return {
            "obs": self.obs(),
            "exec_actions": actions[:steps],
            "rewards": np.zeros(steps),
            "done": self.step == 13,
            "success": actions[0, 0] > 0.1,
        }


class Model:
    def __init__(self, **kwargs):
        self.action_stats = SimpleNamespace(
            q01=np.array(NORM["low"], "f"), q99=np.array(NORM["high"], "f")
        )

    def infer_single(self, obs, *, seed):
        return {
            "a_bar": np.zeros((12, 22), "f"),
            "z": np.zeros(8, "f"),
            "proprio": obs["state"],
        }


def weights(value=0.0):
    params = ev.ResidualChunkActor.from_config(CFG.rl).init_params(
        jax.random.PRNGKey(0)
    )
    params["trunk"]["layers"][-1]["b"] = np.full(12 * 22, value, np.float32)
    return params


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_complete_protocol(tmp_path, seed):
    for i, mode in enumerate(ev.MODES):
        run = tmp_path / f"rrl_ac_fold_glasses_explore_{mode}_k8_f100000_s{seed}"
        run.mkdir()
        save_rrl_ac_config_yaml(
            replace(CFG, seed=seed, rl=replace(CFG.rl, exploration_mode=mode)), run / "config.yaml"
        )
        ev.save(run / "action_norm_stats.json", NORM)
        ev.save(
            run / "summary.json",
            {
                "task_name": "fold_glasses",
                "seed": seed,
                "exploration_mode": mode,
                "online_frames": 100000,
                "best_val_step": 100,
                "total_learner_steps": 115000,
            },
        )
        for kind in ("last", "best"):
            (run / f"{kind}_actor.msgpack").write_bytes(
                serialization.to_bytes(weights(float(i == 3)))
            )
    cfg, norm, params, _ = ev.load_runs(tmp_path, ("last", "best"), train_seed=seed)
    models = []

    def factory(**kwargs):
        models.append(Model(**kwargs))
        return models[-1]

    result = ev.evaluate(
        cfg,
        norm,
        params,
        tmp_path,
        [2000, 2001, 2002],
        2,
        model_factory=factory,
        env_factory=lambda _: nullcontext(Sim()),
    )
    assert result["train_seed"] == seed
    assert f"학습 시드 {seed}에서" in (tmp_path / "results.md").read_text()
    assert len(models) == 1 and result["base_repeat_exact"] == 3
    assert len(result["vs_base"]) == 8
    assert (
        "eigen_tactile_last_vs_eigen_proprio_last"
        in (tmp_path / "results.md").read_text()
    )
    assert (
        result["comparisons"]["eigen_tactile_last_vs_eigen_proprio_last"]["rescued"]
        == 3
    )
    assert result["vs_base"]["iid_last"]["policy_successes"] == 0
    assert result["vs_base"]["eigen_tactile_last"]["policy_successes"] == 3
    for i in range(3):
        for label in ["base", *params, "base_repeat"]:
            row = json.loads((tmp_path / f"{2000 + i}_{label}.json").read_text())
            assert row["steps"] == 13 and row["worker"] == i % 2
            assert [c["seed"] for c in row["chunks"]] == [
                (2000 + i) * 10000 + j for j in range(2)
            ]
    ev.save(run / "action_norm_stats.json", {**NORM, "high": [2] * 22})
    with pytest.raises(ValueError, match="Incompatible"):
        ev.load_runs(tmp_path, ("last",), train_seed=seed)
    summary = json.loads((run / "summary.json").read_text())
    ev.save(run / "summary.json", {**summary, "seed": seed + 1})
    with pytest.raises(ValueError, match="Wrong run identity"):
        ev.load_runs(tmp_path, ("last",), train_seed=seed)


@pytest.mark.parametrize(
    "bad_call,policy,chunk", [(3, "iid_last", 0), (6, "base_repeat", 1)]
)
def test_drift(tmp_path, bad_call, policy, chunk):
    class Drift(Model):
        calls = 0

        def infer_single(self, obs, *, seed):
            self.calls += 1
            out = super().infer_single(obs, seed=seed)
            if self.calls == bad_call:
                out["a_bar"][0, 0] = 1.0e-6
            return out

    with pytest.raises(RuntimeError, match="Reproducibility"):
        ev.evaluate(
            CFG,
            NORM,
            {"iid_last": weights()},
            tmp_path,
            [2000],
            1,
            model_factory=Drift,
            env_factory=lambda _: nullcontext(Sim()),
        )
    assert not (tmp_path / "summary.json").exists()
    assert not (tmp_path / "results.md").exists()
    assert json.loads((tmp_path / "2000_mismatch.json").read_text()) == {
        "seed": 2000,
        "policy": policy,
        "chunk": chunk,
        "field": "a_bar",
    }


def test_bad_inputs(tmp_path):
    with pytest.raises(FileNotFoundError, match="Awaiting"):
        ev.load_runs(tmp_path, ("last",))
    with pytest.raises(ValueError, match="VLA seed"):
        ev.Trace(Model(), 2000).infer_single({}, seed=0)
    params = weights()
    broken = {**params, "z_proj": {**params["z_proj"], "b": np.zeros(5, "f")}}
    with pytest.raises(ValueError, match="shape"):
        ev.restore_actor(serialization.to_bytes(broken), params)
    with pytest.raises(ValueError, match="finite"):
        ev.restore_actor(serialization.to_bytes(weights(float("nan"))), params)
    with pytest.raises(ValueError, match="quantile"):
        ev.evaluate(
            CFG,
            {**NORM, "high": [2] * 22},
            {},
            tmp_path,
            [2000],
            1,
            model_factory=Model,
        )


@pytest.mark.skipif("DEXJOCO_SMOKE_ROOT" not in os.environ, reason="needs local MuJoCo")
def test_mujoco(tmp_path):
    root = Path(os.environ["DEXJOCO_SMOKE_ROOT"]).resolve()
    cfg = replace(
        CFG,
        dexjoco_root=str(root),
        task_yaml=str(root / "configs/rand_obj/fold_glasses.yaml"),
    )

    class Hold(Model):
        def infer_single(self, obs, *, seed):
            out = super().infer_single(obs, seed=seed)
            out["a_bar"][:, :4] = [-0.443, 0.0, 1.517, 3.1415927]
            return out

    result = ev.evaluate(
        cfg, NORM, {"iid_last": weights()}, tmp_path, [2000], 1, model_factory=Hold
    )
    assert result["base_repeat_exact"] == 1


def test_transformed_fingerprint():
    model = ev.AuditedPi05.__new__(ev.AuditedPi05)
    model._input_transform = lambda obs: {
        "state": obs["state"],
        "tokenized_prompt": np.array([obs["token"]]),
    }
    obs = {"state": np.ones(23), "token": 1}
    model._prepare_single_input(obs)
    first = model.input_digest
    model._prepare_single_input(obs)
    assert model.input_digest == first
    model._prepare_single_input({**obs, "token": 2})
    assert model.input_digest != first


def test_base_probe(tmp_path):
    result = ev.evaluate(
        CFG,
        NORM,
        {},
        tmp_path,
        [2000],
        1,
        model_factory=Model,
        env_factory=lambda _: nullcontext(Sim()),
    )
    assert result["successes"] == {"base": 0, "base_repeat": 0}
    assert result["vs_base"] == {}
