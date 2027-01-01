"""Either-or options (retargeting method) and "the arm stays still while recording"."""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import combinations
from pathlib import Path

import pytest
import yaml

from control_hub.command import build_command
from control_hub.config import ConfigError, load_config
from control_hub.server import recording_problem
from control_hub.supervisor import HubError, Supervisor

EXAMPLE = Path(__file__).parent.parent / "config" / "hub.example.yaml"
FLAGS = [{"id": "ik", "group": "엄지", "arg": "", "default": True},
         {"id": "affine", "group": "엄지", "arg": "--thumb affine"},
         {"id": "dry", "arg": "--dry-run"}]


def write(tmp_path, flags=FLAGS, url="http://127.0.0.1:1/"):
    path = tmp_path / "hub.yaml"
    path.write_text(yaml.safe_dump({
        "log_dir": str(tmp_path / "logs"),
        "processes": {"hand": {"cmd": "true", "flags": flags},
                      "back": {"cmd": "true", "not_while_recording": True}},
        "checks": {"ui": {"http": url, "link": "열기"}}}), encoding="utf-8")
    return load_config(path)


def test_exactly_one_option_of_a_group(tmp_path, tmux):
    cfg = write(tmp_path)
    sup = Supervisor(cfg, tmux)
    proc = cfg.processes["hand"]
    assert sup._pick(proc, []) == ["ik"] and sup._pick(proc, ["dry"]) == ["ik", "dry"]
    assert sup._pick(proc, ["affine"]) == ["affine"]
    with pytest.raises(HubError, match="하나만"):
        sup.start("hand", ["ik", "affine"])
    assert "true --thumb affine" in build_command(cfg, proc, ["affine"])
    assert build_command(cfg, proc, ["ik"]) == "bash -c true"  # an empty arg adds nothing


def test_a_group_needs_one_default(tmp_path):
    with pytest.raises(ConfigError, match="엄지"):
        write(tmp_path, [{**f, "default": False} for f in FLAGS])


@pytest.fixture
def recorder():
    answer = {"body": b"{}"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(answer["body"])

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/", answer
    server.shutdown()
    server.server_close()


def test_the_arm_does_not_return_while_recording(tmp_path, tmux, recorder):
    url, answer = recorder
    cfg = write(tmp_path, url=url)
    sup = Supervisor(cfg, tmux, recording=lambda: recording_problem(cfg))
    answer["body"] = json.dumps({"recorder": {"state": "recording"}}).encode()
    with pytest.raises(HubError, match="녹화 중"):
        sup.start("back", confirmed=True)
    answer["body"] = b"busy"
    with pytest.raises(HubError, match="확인하지 못했습니다"):
        sup.start("back", confirmed=True)
    sup.start("hand")  # nothing to do with the arm
    answer["body"] = json.dumps({"recorder": {"state": "review"}}).encode()
    sup.start("back", confirmed=True)


def test_a_recorder_that_is_off_does_not_block_the_arm(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert recording_problem(write(tmp_path, url=f"http://127.0.0.1:{port}/")) is None


def test_example_config_keeps_shared_ports_apart_and_starts_for_real():
    cfg = load_config(EXAMPLE)
    port = ["leap_manus", "leap_leader", "leap_policy", "leap_zero", "leap_check",
            "leap_torque_test", "leap_joint_sweep", "leap_fist"]
    paxini = ["recorder", "policy", "tactile_values", "tactile_zero", "check_tactile_a"]
    for group in (port, paxini):
        for a, b in combinations(group, 2):
            assert b in cfg.processes[a].conflicts, (a, b)
    for pid in ("leap_manus", "leap_leader", "leap_policy"):
        flags = {f.id: f for f in cfg.processes[pid].flags}
        assert not flags["dry_run"].default
        assert any(c.unless_flag == "dry_run" for c in cfg.processes[pid].confirm_start)
    for pid in ("arm_return_pose3", "pack", "unpack"):
        assert cfg.processes[pid].not_while_recording and cfg.processes[pid].confirm_start


@pytest.mark.parametrize("name", ["hub.example.yaml", "hub.fake.yaml"])
def test_the_retargeting_menu_offers_the_old_ik_the_new_one_and_the_guides(name):
    proc = load_config(EXAMPLE.with_name(name)).processes["leap_manus"]
    menu = {f.id: f for f in proc.flags if f.group == "리타게팅 방식"}
    assert [f.id for f in menu.values() if f.default] == ["thumb_ik"]  # nothing changes unless it is chosen
    assert {k: f.arg for k, f in menu.items()} == {
        "thumb_ik": "--thumb ik", "thumb_tactile": "--thumb tactile",
        "oppose_decoupled_fan": "--thumb decoupled_fan",
        "oppose_hybrid_fan": "--thumb hybrid_fan",
        "oppose_decoupled": "--thumb decoupled",
        "oppose_hybrid": "--thumb hybrid",
        "geort": "--thumb geort",
        "guide": "--thumb tactile --grasp primitives", "guide_top": "--thumb tactile --grasp top",
        "affine": "--thumb affine"}
    curr = {f.id: f for f in proc.flags if f.group == "전류 제한"}
    assert [f.id for f in curr.values() if f.default] == ["curr_550"]
    assert {k: f.arg for k, f in curr.items()} == {
        "curr_550": "--current-limit 550", "curr_450": "--current-limit 450", "curr_350": "--current-limit 350"}
    kp = {f.id: f for f in proc.flags if f.group == "위치 강성"}
    assert [f.id for f in kp.values() if f.default] == ["kp_600"]
    assert {k: f.arg for k, f in kp.items()} == {
        "kp_600": "--kp 600", "kp_800": "--kp 800", "kp_1000": "--kp 1000"}
