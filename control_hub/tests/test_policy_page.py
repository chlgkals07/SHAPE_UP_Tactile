from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from control_hub.config import ConfigError, load_config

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
    real, fake = processes["policy_server"], processes["policy_fake_server"]
    assert "policy_fake_server" in real.conflicts and "policy_server" in fake.conflicts
    assert real.ready.check == fake.ready.check == "policy_server_up"
    assert {p.id for p in processes.values() if p.page == "policy"} == {
        "policy_server", "policy_fake_server", "policy", "leap_policy"}
