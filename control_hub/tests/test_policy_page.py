from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from control_hub.command import script_for
from control_hub.config import ConfigError, load_config
from control_hub.supervisor import HubError, Supervisor

EXAMPLES = Path(__file__).parent.parent / "config"


def write(tmp_path: Path, checks: dict) -> Path:
    path = tmp_path / "hub.yaml"
    path.write_text(yaml.safe_dump({"processes": {"a": {"cmd": "x"}}, "checks": checks}),
                    encoding="utf-8")
    return path


def test_link_check_without_page_is_the_recorder_page(tmp_path):
    cfg = load_config(write(tmp_path, {"ui": {"http": "http://127.0.0.1:8800/", "link": "열기"}}))
    assert cfg.checks["ui"].page == "rec"


def test_policy_page_check(tmp_path):
    cfg = load_config(write(tmp_path, {
        "rec": {"http": "http://127.0.0.1:8800/", "link": "녹화기 열기"},
        "pol": {"http": "http://127.0.0.1:8810/", "link": "정책 열기", "page": "policy"},
    }))
    assert cfg.checks["rec"].page == "rec"
    assert cfg.checks["pol"].page == "policy"


def test_unknown_page_is_rejected(tmp_path):
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, {"x": {"http": "http://127.0.0.1:1/", "link": "x",
                                           "page": "nope"}}))


@pytest.mark.parametrize("name", ["hub.example.yaml", "hub.fake.yaml"])
def test_examples_have_one_page_per_link_check(name):
    cfg = load_config(EXAMPLES / name)
    pages = sorted(c.page for c in cfg.checks.values() if c.link)
    assert pages == ["policy", "rec"]


def test_process_page_puts_it_on_that_page(tmp_path):
    path = tmp_path / "hub.yaml"
    path.write_text(yaml.safe_dump({"processes": {"a": {"cmd": "x", "page": "policy"},
                                                  "b": {"cmd": "x"}}}), encoding="utf-8")
    cfg = load_config(path)
    assert (cfg.processes["a"].page, cfg.processes["b"].page) == ("policy", "")
    path.write_text(yaml.safe_dump({"processes": {"a": {"cmd": "x", "page": "nope"}}}),
                    encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_example_model_servers_exclude_each_other_and_share_the_health_check():
    processes = load_config(EXAMPLES / "hub.example.yaml").processes
    servers = {"policy_server", "policy_server_gr00t", "policy_server_ftp1", "policy_fake_server"}
    for pid in servers:
        assert servers - {pid} <= set(processes[pid].conflicts)
        assert processes[pid].ready.check == "policy_server_up"
    assert {p.id for p in processes.values() if p.page == "policy"} == (
        servers | {"policy", "leap_policy"})


@pytest.mark.parametrize("name", ["hub.example.yaml", "hub.fake.yaml"])
def test_runner_modes_are_exclusive_and_require_separate_permissions(name, tmux):
    cfg = load_config(EXAMPLES / name)
    proc = cfg.processes["policy"]
    sup = Supervisor(cfg, tmux)
    assert [f.id for f in proc.flags if f.default] == ["mode_dry_run"]
    assert sup._pick(proc, []) == ["mode_dry_run"]
    with pytest.raises(HubError, match="하나만"):
        sup._pick(proc, ["mode_hand", "mode_arm"])
    for mode in ("dry_run", "hand", "arm", "live"):
        chosen = sup._pick(proc, [f"mode_{mode}"])
        cmd = script_for(cfg, proc, chosen)
        assert cmd.endswith(f"--mode {mode}")
        assert "--allow-" not in cmd and cmd.count("--mode ") == 1
    chosen = sup._pick(proc, ["allow_arm", "mode_live", "allow_hand"])
    assert script_for(cfg, proc, chosen).endswith("--mode live --allow-hand --allow-arm")
    if name == "hub.example.yaml":
        chosen = sup._pick(proc, ["mode_hand", "allow_hand", "ftp1"])
        assert script_for(cfg, proc, chosen).endswith(
            "--mode hand --allow-hand --manifest config/manifest.ftp1.yaml")
