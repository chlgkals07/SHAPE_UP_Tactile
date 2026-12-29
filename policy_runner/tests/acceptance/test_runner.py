from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from tactile_rec.streams.specs import HAND_JOINTS

from policy_runner import config as runner_config
from policy_runner import fake_server
from policy_runner.commands.hand_udp import HandUdpCommand
from policy_runner.runner import Runner, StartError
from policy_runner.ui import make_app

from conftest import manifest_dict, read_trace, runner_dict

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "audit"))
from audit_trace import audit  # noqa: E402


@pytest.fixture
def server():
    started = fake_server.start(port=0, delay_ms=60, metadata={"manifest": manifest_dict()})
    yield started
    started.stop()


def runner_for(files, server, **overrides) -> Runner:
    raw = runner_dict(policy={"endpoint": f"ws://127.0.0.1:{server.port}"}, **overrides)
    return Runner(runner_config.load(files(runner=raw)))


@pytest.mark.parametrize("chunk_mode", ["blend", "temporal"])
def test_dry_run_end_to_end_with_fake_server(files, server, chunk_mode):
    runner = runner_for(files, server, execution={"prefetch_steps": 4, "blend_steps": 3,
                                                  "chunk_mode": chunk_mode})
    runner.start()
    try:
        assert runner.status()["state"] == "READY"
        runner.arm()
        time.sleep(3.0)
        status = runner.status()
    finally:
        runner.stop()
    events = read_trace(runner.trace_path)
    assert audit(events) == []
    feedback = [e for e in events if e["ev"] == "feedback"]
    assert any(e["arm_recv_ns"] and len(e["arm_pos_rad"]) == 6
               and e["hand_src_ns"] and len(e["hand_pos_deg"]) == 16 for e in feedback)
    assert all(e["arm_sent_rad"] is None for e in feedback)
    assert sum(e["ev"] == "chunk" for e in events) >= 1
    assert sum(e["ev"] == "send" for e in events) >= 10
    assert status["chunk"]["id"] >= 1
    chunks = [e for e in events if e["ev"] == "chunk"]
    assert events[0]["chunk_mode"] == status["chunk"]["chunk_mode"] == chunk_mode
    if chunk_mode == "temporal":
        assert all(c["blended"] == 0 for c in chunks)
        assert any(c["ensemble_size"] == 5 for c in chunks)
        assert any(e.get("ensemble_count") == 5 for e in events)
    else:
        assert any(c["offset"] == 4 and c["blended"] == 3 for c in chunks[1:])
    assert not any(e["ev"] == "hold" and e["t_ns"] > chunks[0]["t_ns"] for e in events)


@pytest.mark.parametrize("bad_reply", [False, True])
def test_in_flight_prefetch_cannot_reach_a_new_episode(files, server, bad_reply):
    runner = runner_for(files, server, execution={"prefetch_steps": 4, "blend_steps": 3})
    pending = threading.Event()
    release = threading.Event()
    runner.start()
    calls = 0

    def infer(obs, timeout):
        nonlocal calls
        calls += 1
        if calls == 2:
            pending.set()
            assert release.wait(3)
            if bad_reply:
                return {"actions": np.full((50, 22), np.nan)}
        return {"actions": np.full((50, 22), calls, np.float32)}

    runner.client.infer = infer
    try:
        runner.arm()
        assert pending.wait(3)
        assert runner.worker.status()["waiting"]
        runner.disarm()
        runner.arm()
        release.set()
        deadline = time.monotonic() + 2
        while not runner.executor.ticks["send"] and time.monotonic() < deadline:
            time.sleep(0.005)
        assert runner.executor.state == "RUNNING"
        assert not runner.worker.fault
    finally:
        release.set()
        runner.stop()
    events = read_trace(runner.trace_path)
    start = max(i for i, e in enumerate(events) if e["ev"] == "episode")
    first = next(e for e in events[start:] if e["ev"] == "send")
    assert first["action"] == [3.0] * 22
    assert audit(events) == []


def test_start_refuses_a_server_with_another_manifest(files):
    other = fake_server.start(port=0, metadata={"manifest": manifest_dict(fps=15)})
    try:
        runner = runner_for(files, other)
        with pytest.raises(StartError) as caught:
            runner.start()
        assert "fps" in str(caught.value)
    finally:
        runner.stop()
        other.stop()


def test_ui_state_and_buttons(files, server):
    runner = runner_for(files, server)
    runner.start()
    try:
        client = TestClient(make_app(runner))
        state = client.get("/api/state").json()
        for key in ("state", "endpoint", "checkpoint", "streams", "infer", "chunk", "problems",
                    "mode", "ticks", "hand"):
            assert key in state
        assert state["state"] == "READY"
        assert client.post("/api/arm").status_code == 200
        time.sleep(1.0)
        running = client.get("/api/state").json()
        assert running["state"] in ("RUNNING", "HOLD")
        assert running["ticks"]["send"] + running["ticks"]["hold"] > 0
        assert running["hand"]["mode"] == "live"
        assert running["hand"]["lag_deg"] is not None
        assert client.post("/api/disarm").status_code == 200
        assert client.get("/api/state").json()["state"] == "READY"
        assert "<html" in client.get("/").text.lower()
    finally:
        runner.stop()


def test_hand_udp_sends_degrees_in_hand_joint_order():
    sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sink.bind(("127.0.0.1", 0))
    sink.settimeout(2)
    command = HandUdpCommand("127.0.0.1", sink.getsockname()[1], arm_dof=6)
    row = np.concatenate([np.zeros(6), np.deg2rad(np.arange(16, dtype=np.float64))])
    command.send(row.astype(np.float32), 123)
    command.send(row.astype(np.float32), 456)
    first = json.loads(sink.recv(65535))
    second = json.loads(sink.recv(65535))
    command.close()
    sink.close()
    assert first["v"] == 1 and first["t_ns"] == 123
    assert second["seq"] == first["seq"] + 1
    assert len(first["hand_deg"]) == len(HAND_JOINTS)
    assert np.allclose(first["hand_deg"], np.arange(16), atol=1e-3)
