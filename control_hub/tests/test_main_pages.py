"""The lists behind the main pages: long-form steps, page assignment, what "prepare" may start."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from control_hub.config import ConfigError, load_config
from control_hub.server import _step

EXAMPLES = Path(__file__).parent.parent / "config"
PROCESSES = {"a": {"cmd": "x", "short": "A"}, "b": {"cmd": "x"}, "t": {"cmd": "x", "kind": "tool"},
             "moves": {"cmd": "x", "confirm_start": ["비켰다"]}}


def load(tmp_path: Path, *profiles: dict):
    path = tmp_path / "hub.yaml"
    path.write_text(yaml.safe_dump({"processes": PROCESSES, "profiles": list(profiles)}),
                    encoding="utf-8")
    return load_config(path)


def test_long_step_reaches_the_page(tmp_path):
    cfg = load(tmp_path, {"id": "p", "page": "run", "steps": [
        {"process": ["a", "b"], "title": "줄", "first": "t", "prepare": True},
        {"process": "moves", "optional": True}]})
    first, second = cfg.profiles[0].steps
    assert cfg.profiles[0].page == "run" and cfg.processes["a"].short == "A"
    assert _step(first) == {"process": "a", "choices": ["a", "b"], "first": ["t"],
                            "title": "줄", "prepare": True}
    assert _step(second) == {"process": "moves", "optional": True}


@pytest.mark.parametrize("step", [
    {"process": "nope"}, {"process": []}, {"process": "a", "first": "b"},
    {"process": "a", "typo": 1}, {"process": "moves", "prepare": True},
    {"process": ["a", "moves"], "prepare": True}])
def test_bad_long_step_is_rejected(tmp_path, step):
    with pytest.raises(ConfigError, match=r"steps\[0\]"):
        load(tmp_path, {"id": "p", "steps": [step]})


def test_a_main_page_has_one_list(tmp_path):
    with pytest.raises(ConfigError):
        load(tmp_path, {"id": "p", "page": "run", "steps": ["a"]},
             {"id": "q", "page": "run", "steps": ["b"]})
    with pytest.raises(ConfigError):
        load(tmp_path, {"id": "p", "page": "logs", "steps": ["a"]})


@pytest.mark.parametrize("name", ["hub.example.yaml", "hub.fake.yaml"])
def test_examples_prepare_only_what_does_not_move(name):
    cfg = load_config(EXAMPLES / name)
    assert sorted(p.page for p in cfg.profiles if p.page) == ["policy", "run"]
    collect = next(p for p in cfg.profiles if p.page == "run")
    prepared = [s.process for s in collect.steps if s.prepare]
    assert prepared == ["zenohd", "manus", "recorder"]


def test_example_main_pages_offer_no_stand_ins():
    cfg = load_config(EXAMPLES / "hub.example.yaml")
    for profile in (p for p in cfg.profiles if p.page):
        for step in profile.steps:
            for pid in step.choices or ((step.process,) if step.process else ()):
                assert not cfg.processes[pid].trial, pid
