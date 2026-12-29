from __future__ import annotations

from pathlib import Path

import pytest

from policy_runner import config as runner_config
from policy_runner.manifest import Manifest

from conftest import manifest_dict, passive_hub, rig_dict, runner_dict


def problems_of(path, **kwargs) -> list[str]:
    with pytest.raises(runner_config.ConfigError) as caught:
        runner_config.load(path, **kwargs)
    return caught.value.problems


def test_loads_a_valid_config(files):
    cfg = runner_config.load(files())
    assert cfg.exec_horizon == 10
    assert cfg.dt_ns == round(1e9 / 30)
    assert cfg.required_streams == ("arm_state", "hand", "cam_wrist", "cam_ext")
    assert cfg.prompt == "Pick up the cup"
    assert cfg.prefetch_steps == cfg.blend_steps == 0


@pytest.mark.parametrize(("prefetch", "blend"), [
    (-1, 0), (10, 1), (4, -1), (4, 10), (0, 3), (True, 0), (4, 0.5),
])
def test_prefetch_and_blend_must_fit_execution_window(files, prefetch, blend):
    opts = {"prefetch_steps": prefetch, "blend_steps": blend}
    assert problems_of(files(runner=runner_dict(execution=opts)))


def test_prediction_includes_lead_and_overlap(files):
    opts = {"prefetch_steps": 4, "blend_steps": 3}
    path = files(runner=runner_dict(execution=opts), manifest=manifest_dict(pred_horizon=16))
    assert any("pred_horizon" in p for p in problems_of(path))


def test_rejects_respread_for_a_required_stream(files, tmp_path):
    rig = rig_dict(tmp_path, time={"hand": "respread"})
    problems = problems_of(files(rig=rig))
    assert any("hand" in p and "respread" in p for p in problems)


def test_rejects_src_time_on_a_remote_clock(files, tmp_path):
    rig = rig_dict(tmp_path, time={"hand": "src", "arm_state": "src"})
    problems = problems_of(files(rig=rig))
    assert any("arm_state" in p and "src" in p for p in problems)


@pytest.mark.parametrize("k", [0, 51])
def test_rejects_exec_horizon_outside_one_to_h(files, k):
    problems = problems_of(files(runner=runner_dict(execution={"exec_horizon": k})))
    assert any("exec_horizon" in p for p in problems)


def test_every_required_stream_needs_an_age_budget(files):
    runner = runner_dict(observation={"max_age_ms": {"arm_state": 50, "hand": 100}})
    problems = problems_of(files(runner=runner))
    assert any("cam_wrist" in p for p in problems)
    assert any("cam_ext" in p for p in problems)


def test_hand_mode_needs_explicit_permission(files):
    path = files(runner=runner_dict(execution={"mode": "hand"}))
    assert any("hand" in p for p in problems_of(path))
    assert runner_config.load(path, allow_hand=True).mode == "hand"


def test_manifest_mismatch_lists_every_field(tmp_path):
    hub = passive_hub(tmp_path)
    wrong = Manifest(**{**manifest_dict(), "fps": 15, "mount": "stock", "hand_action": "cmd",
                        "joint_names": ["a"] * 22, "cameras": ["cam_ext"]})
    text = " ".join(wrong.mismatches(hub))
    for word in ("fps", "mount", "hand_action", "joint_names", "cameras"):
        assert word in text


def test_matching_manifest_has_no_mismatch(tmp_path):
    assert Manifest(**manifest_dict()).mismatches(passive_hub(tmp_path)) == []


def test_config_mismatch_with_manifest_is_a_config_error(files, tmp_path):
    problems = problems_of(files(manifest=manifest_dict(fps=15)))
    assert any("fps" in p for p in problems)


def test_every_example_manifest_fits_the_example_rig():
    config = Path(__file__).resolve().parents[2] / "config"
    horizons = {}
    for name in ("manifest.example.yaml", "manifest.gr00t_n17.yaml", "manifest.ftp1.yaml"):
        cfg = runner_config.load(config / "runner.example.yaml", manifest=config / name)
        horizons[name] = cfg.manifest.pred_horizon
        assert ("tactile_a" in cfg.required_streams) == (name == "manifest.ftp1.yaml")
    assert horizons == {"manifest.example.yaml": 50, "manifest.gr00t_n17.yaml": 40,
                        "manifest.ftp1.yaml": 32}


@pytest.mark.parametrize("alpha", [0, -1, 1.01, True, "bad", float("nan")])
def test_invalid_smoothing_alpha(files, alpha):
    path = files(runner=runner_dict(execution={"smoothing_alpha": alpha}))
    assert any("smoothing_alpha" in p for p in problems_of(path))


@pytest.mark.parametrize("opts", [
    {"chunk_mode": "typo"}, {"ensemble_decay": 0}, {"ensemble_decay": True},
    {"ensemble_decay": float("nan")}, {"ensemble_decay": 1.1}, {"prefetch_steps": 0},
])
def test_temporal_needs_valid_decay_mode_and_prefetch(files, opts):
    execution = {"chunk_mode": "temporal", "prefetch_steps": 4, **opts}
    assert problems_of(files(runner=runner_dict(execution=execution)))


def test_temporal_cli_override_and_required_overlap(files):
    from policy_runner import cli

    opts = {"prefetch_steps": 4, "blend_steps": 3}
    path = files(runner=runner_dict(execution=opts))
    assert runner_config.load(path).chunk_mode == "blend"
    for command in ("check", "run"):
        args = cli.build_parser().parse_args([command, str(path), "--chunk-mode", "temporal"])
        cfg = cli.load_or_exit(args, False)
        assert cfg.chunk_mode == "temporal" and cfg.ensemble_decay == 0.5
        assert cfg.mode == "dry_run"
    opts["chunk_mode"] = "temporal"
    path = files(runner=runner_dict(execution=opts), manifest=manifest_dict(pred_horizon=14))
    assert any("overlap" in p for p in problems_of(path))
