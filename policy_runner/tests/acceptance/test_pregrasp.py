"""Real runner and UDP serialization, passive sensors, fake arm and inference only."""

from __future__ import annotations

import json
import socket
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient
from tactile_rec.clock import FakeClock
from tactile_rec.streams.hand_udp import parse_packet
from test_arm_omy import POSE4, FakePublisher, arm_dict, push_arm

from policy_runner import config
from policy_runner.runner import Runner, StartError
from policy_runner.ui import make_app

from conftest import passive_rig, read_trace, runner_dict, write_yaml

MS = 1_000_000


class Bench:
    def __init__(self, files, tmp_path, receiver, mode):
        self.clock = FakeClock()
        self.hub, self.makers = passive_rig(tmp_path, self.clock)
        self.arm = FakePublisher()
        self.receiver = receiver
        raw = runner_dict(execution={"mode": mode, "prefetch_steps": 4, "blend_steps": 3},
                          hand_udp={"port": receiver.getsockname()[1]}, arm=arm_dict())
        cfg = config.load(files(runner=raw), allow_hand=True, allow_arm=True)
        self.runner = Runner(cfg, self.hub, arm_publisher=self.arm)
        self.target = np.array(cfg.pregrasp.target_deg) if cfg.pregrasp else np.zeros(16)
        self.calls = []
        self.runner.client.infer = self.infer
        push_arm(self.hub, POSE4, self.clock.now_ns())

    def infer(self, obs, timeout):
        self.calls.append(obs)
        return {"actions": np.tile(obs["state"], (50, 1))}

    def feedback(self, delay=40, *, error=0, age=0, echo=False, mode="live", cmd=None,
                 tick=True, arm=True):
        now = self.clock.advance(delay / 1000)
        if arm:
            push_arm(self.hub, POSE4, now)
        for name in self.runner.cfg.cameras:
            self.hub.streams[name].push(self.makers[name].make(now / 1e9), t_src_ns=now)
        pos = self.target.copy()
        pos[15] += error
        packet = parse_packet(json.dumps({
            "v": 1, "seq": now, "t_ns": now - age * MS, "mode": mode,
            "pos": pos.tolist(), "cmd": self.target.tolist() if cmd is None else cmd,
            "sent": None if echo else self.target.tolist(),
        }).encode())
        self.hub.streams["hand"].push(packet.hand, t_src_ns=packet.t_ns)
        if tick:
            self.runner.executor.tick(now)

    def packets(self):
        packets = []
        while True:
            try:
                packets.append(json.loads(self.receiver.recv(4096)))
            except BlockingIOError:
                return packets

    def settle(self):
        for _ in range(6):
            self.feedback()
        assert self.runner.executor.state == "HOLD"
        assert self.runner.worker.status()["waiting"]


@pytest.fixture
def bench(files, tmp_path, request):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.setblocking(False)
        b = Bench(files, tmp_path, receiver, getattr(request, "param", "live"))
        try:
            yield b
        finally:
            b.runner.disarm()
            b.runner.stop()


@pytest.mark.parametrize("bench", ["hand", "live"], indirect=True)
def test_every_episode_returns_to_pregrasp_before_inference(bench):
    b, r = bench, bench.runner
    assert b.target[[0, 12, 15]].tolist() == [-46.9, 91.3, 2.5]
    r.worker.start()
    try:
        for episode in range(2):
            r.arm()
            assert r.executor.state == "PREGRASP"
            assert r.executor.plan() is None
            prior = len(b.arm.sent)
            b.feedback(mode="waiting", error=70)
            first, = b.packets()
            assert first["hand_deg"] == b.target.tolist()
            for _ in range(7):
                b.feedback(error=6)
            assert r.status()["pregrasp"]["joint"] == "thumb_ip_flex"
            for _ in range(5):
                b.feedback(error=5)
            assert r.status()["pregrasp"]["stable_ms"] == 160
            # A bad frame between runner ticks must restart the dwell.
            b.feedback(20, error=-5.1, tick=False)
            b.feedback(20)
            assert r.status()["pregrasp"]["stable_ms"] == 0
            assert not r.worker.status()["waiting"]
            assert len(b.calls) == episode
            assert not r.executor.ticks["send"]
            assert len(b.arm.sent) == prior
            for _ in range(5):
                b.feedback(error=-2)
            assert r.executor.state == "HOLD"
            deadline = time.monotonic() + 2
            while not r.worker.status()["ready"] and time.monotonic() < deadline:
                time.sleep(0.005)
            assert len(b.calls) == episode + 1
            assert np.rad2deg(b.calls[-1]["state"][-1]) == pytest.approx(b.target[-1] - 2)
            assert all(p["hand_deg"] == b.target.tolist() for p in b.packets())
            b.feedback()
            assert r.executor.state == "RUNNING"
            assert len(b.arm.sent) == prior + (r.cfg.mode == "live")
            assert len(b.packets()) == 1
            r.disarm()
    finally:
        r.worker.stop()
    states = [e["state"] for e in read_trace(r.trace_path) if e["ev"] == "state"]
    assert states == ["PREGRASP", "HOLD", "RUNNING", "READY"] * 2
    confirmations = [e["pregrasp"] for e in read_trace(r.trace_path)
                     if e.get("reason") == "pregrasp confirmed"]
    assert [p["stable_ms"] for p in confirmations] == [200, 200]


@pytest.mark.parametrize("bad", [{"echo": True}, {"age": 101}, {"error": float("nan")},
                                 {"mode": "hold"}, {"cmd": [0] * 16}, {"error": 50}])
def test_timeout_without_fresh_measured_pose(bench, bad):
    b, r = bench, bench.runner
    r.arm()
    for _ in range(10):
        b.feedback(**bad)
    assert r.executor.state == "PREGRASP"
    assert not r.worker.status()["waiting"]
    now = b.clock.advance(4.6)
    r.executor.tick(now)
    r.record_tick(now)
    assert r.executor.state == "FAULT"
    assert "pregrasp timeout" in r.executor.last_problem
    assert not r.episodes.active and not b.arm.sent and not b.calls
    assert not r.worker.status()["waiting"]
    if "echo" in bad or "age" in bad or not np.isfinite(bad.get("error", 0)):
        assert not b.packets()
    r.reset()
    b.feedback()
    r.arm()
    assert r.executor.state == "PREGRASP"


def test_no_reusing_old_samples_and_stop_while_preparing(bench):
    b, r = bench, bench.runner
    for _ in range(8):
        b.feedback()
    client = TestClient(make_app(r))
    assert client.post("/api/arm").json()["state"] == "PREGRASP"
    r.executor.tick(b.clock.now_ns())
    b.feedback()
    for _ in range(8):
        r.executor.tick(b.clock.advance(.04))
    assert client.get("/api/state").json()["pregrasp"]["stable_ms"] == 0
    assert b.packets()
    assert client.post("/api/disarm").json()["state"] == "READY"
    b.feedback()
    assert not b.packets() and not b.arm.sent and not r.worker.status()["waiting"]


def test_live_rechecks_arm_before_first_request(bench):
    b, r = bench, bench.runner
    r.arm()
    for _ in range(7):
        b.feedback(arm=False)
    assert r.executor.state == "FAULT"
    assert "arm" in r.executor.last_problem
    assert not r.worker.status()["waiting"] and not b.arm.sent


def test_recheck_aligned_input_and_first_action(bench):
    b, r = bench, bench.runner
    r.arm()
    b.feedback()
    b.settle()
    b.feedback(error=15)
    wanted, generation = r.worker._next_request()
    assert r.worker._attempt(wanted, generation) is None
    assert "pregrasp lost" in r.worker.problems[-1]
    assert not b.calls
    for _ in range(6):
        b.feedback()
    chunk = r.worker._attempt(b.clock.now_ns(), generation)
    assert chunk is not None
    r.worker._ready = chunk
    b.feedback(error=10)
    assert r.executor.state == "FAULT"
    assert "pregrasp lost" in r.executor.last_problem
    assert not b.arm.sent and not r.executor.ticks["send"]


@pytest.mark.parametrize("bench", ["dry_run", "arm"], indirect=True)
def test_modes_without_hand_control_never_send_pregrasp(bench):
    b, r = bench, bench.runner
    r.arm()
    b.feedback()
    assert r.executor.state == "HOLD"
    assert r.worker.status()["waiting"]
    assert not b.packets()


@pytest.mark.parametrize("options", [{"tolerance_deg": float("nan")}, {"settle_ms": 0},
                                     {"timeout_ms": 200}, {"postures": "missing.yaml"},
                                     {"postures": "incomplete.yaml"}])
def test_invalid_pregrasp_settings_refused(files, tmp_path, options):
    write_yaml(tmp_path / "incomplete.yaml", {"pregrasp": {"thumb_ip_flex": 2.5}})
    raw = runner_dict(execution={"mode": "hand"}, pregrasp=options)
    with pytest.raises(config.ConfigError, match="pregrasp"):
        config.load(files(runner=raw), allow_hand=True)


def test_no_hand_output_with_synthetic_rig(files):
    cfg = config.load(files(), mode="hand", allow_hand=True)
    runner = Runner(cfg)
    try:
        with pytest.raises(StartError, match="measured LEAP"):
            runner.start()
    finally:
        runner.stop()


def test_missing_stream_and_udp_failure_do_not_start_inference(bench):
    b, r = bench, bench.runner
    r.arm()
    r.executor.tick(b.clock.advance(.1))
    assert not b.packets()
    r.executor.pregrasp.command.close()
    b.feedback()
    assert r.executor.state == "FAULT"
    assert not b.arm.sent and not r.worker.status()["waiting"]


def test_long_settle_period_and_sample_gap(bench):
    from dataclasses import replace

    b, r = bench, bench.runner
    gate = r.executor.pregrasp
    gate.cfg = replace(gate.cfg, settle_ms=2200)
    r.arm()
    for _ in range(18):
        b.feedback()
    b.feedback(delay=120)
    assert r.status()["pregrasp"]["stable_ms"] == 0
    for _ in range(54):
        b.feedback()
    assert r.status()["pregrasp"]["stable_ms"] == 2160
    b.feedback()
    assert r.executor.state == "HOLD"


def test_unreachable_pregrasp_refused(files, tmp_path):
    from tactile_rec.streams.specs import HAND_JOINTS

    pose = dict.fromkeys(HAND_JOINTS, 0.0)
    pose["ring_pip_flex"] = 117.0
    write_yaml(tmp_path / "impossible.yaml", {"pregrasp": pose})
    raw = runner_dict(execution={"mode": "hand"}, pregrasp={"postures": "impossible.yaml"})
    with pytest.raises(config.ConfigError, match="ring_pip_flex"):
        config.load(files(runner=raw), allow_hand=True)
