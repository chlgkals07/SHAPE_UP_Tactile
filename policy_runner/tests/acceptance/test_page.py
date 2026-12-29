from __future__ import annotations

import time

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from policy_runner import config as runner_config
from policy_runner import fake_server
from policy_runner.episodes import EpisodeLog
from policy_runner.runner import Runner
from policy_runner.ui import make_app

from conftest import manifest_dict, read_trace, runner_dict


def wait_for(check, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("timed out")


def without_repeats(rows):
    return [row for i, row in enumerate(rows) if i == 0 or row != rows[i - 1]]


@pytest.fixture
def started(files):
    made = []

    def make(**faults):
        server = fake_server.start(port=0, metadata={"manifest": manifest_dict()}, **faults)
        raw = runner_dict(policy={"endpoint": f"ws://127.0.0.1:{server.port}"})
        runner = Runner(runner_config.load(files(runner=raw)))
        made.append((runner, server))
        runner.start()
        return runner, TestClient(make_app(runner))

    yield make
    for runner, server in made:
        runner.stop()
        server.stop()


def test_prompt_changes_only_in_ready_and_reaches_the_server(started):
    runner, client = started()
    seen = []
    infer = runner.client.infer
    runner.client.infer = lambda obs, timeout: (seen.append(obs["prompt"]), infer(obs, timeout))[1]
    assert client.post("/api/prompt", json={"text": "  "}).status_code == 422
    assert client.post("/api/prompt", json={"text": " Open the box "}).status_code == 200
    client.post("/api/arm")
    wait_for(lambda: seen)
    assert set(seen) == {"Open the box"}
    assert client.post("/api/prompt", json={"text": "other"}).status_code == 409
    assert runner.prompt == "Open the box"


def test_episode_is_recorded_labelled_and_survives_a_restart(started):
    runner, client = started()
    client.post("/api/arm")
    client.post("/api/arm")
    wait_for(lambda: runner.executor.ticks["send"] > 3)
    active = client.get("/api/state").json()["episodes"]["active"]
    assert client.post(f"/api/episodes/{active['id']}", json={"success": True}).status_code == 404
    client.post("/api/disarm")
    client.post("/api/disarm")
    episodes = client.get("/api/state").json()["episodes"]
    assert episodes["active"] is None and len(episodes["recent"]) == 1
    episode = episodes["recent"][0]
    assert episode["end"] == "stop" and episode["success"] is None
    assert episode["ticks"]["send"] > 3 and episode["prompt"] == "Pick up the cup"
    reply = client.post(f"/api/episodes/{episode['id']}", json={"success": True, "note": " 잡음 "})
    assert reply.status_code == 200
    again = EpisodeLog(runner.episodes.path, "later").status("fake")
    assert again["recent"][0]["success"] is True and again["recent"][0]["note"] == "잡음"
    assert (again["judged"], again["succeeded"]) == (1, 1)
    assert EpisodeLog(runner.episodes.path, "later").status("another")["judged"] == 0
    assert [e["ev"] for e in read_trace(runner.trace_path) if e["ev"].startswith("episode")] == [
        "episode", "episode_end"]


def test_fault_ends_the_episode_with_its_reason(started):
    runner, client = started(nan_every=2)
    client.post("/api/arm")
    wait_for(lambda: runner.executor.state == "FAULT" and not runner.episodes.active)
    episode = client.get("/api/state").json()["episodes"]["recent"][0]
    assert episode["end"].startswith("fault: ") and "non-finite" in episode["end"]
    client.post("/api/reset")
    assert client.post("/api/arm").json()["episodes"]["active"]["id"].endswith("-002")


def test_stopping_the_runner_ends_the_episode(started):
    runner, _ = started()
    runner.arm()
    runner.stop()
    assert runner.episodes.status("fake")["recent"][0]["end"] == "runner stopped"


def test_joint_history_and_plan(started):
    runner, client = started(delay_ms=60)
    before = client.get("/api/joints").json()
    assert before["plan"] is None and len(before["names"]) == 22
    client.post("/api/arm")
    wait_for(lambda: runner.executor.ticks["send"] > 12)
    data = client.get("/api/joints").json()
    ids = [row["id"] for row in data["rows"]]
    assert ids == sorted(set(ids))
    assert np.shape(data["plan"]["actions"]) == (50, 22)
    commands = [row["command"] for row in data["rows"]]
    assert any(c is None for c in commands) and any(c is not None for c in commands)
    sent = [e["action"] for e in read_trace(runner.trace_path) if e["ev"] == "send"]
    shown = [c for c in commands if c is not None]
    changes, expected = without_repeats(shown), without_repeats(np.round(sent, 4).tolist())
    assert len(changes) >= 2
    assert np.allclose(changes, expected[:len(changes)], atol=1e-3)
    first = next(i for i, c in enumerate(commands) if c is not None)
    assert all(c is not None for c in commands[first:])
    newer = client.get(f"/api/joints?after={ids[-1]}").json()["rows"]
    assert all(row["id"] > ids[-1] for row in newer)


def test_camera_views_live_and_model_input(started):
    runner, client = started()
    live = wait_for(lambda: (r := client.get("/api/camera/cam_wrist/live.jpg")).status_code == 200
                    and r)
    assert cv2.imdecode(np.frombuffer(live.content, np.uint8), 1).shape == (64, 48, 3)
    assert client.get("/api/camera/cam_wrist/input.jpg").status_code == 404
    assert client.get("/api/camera/nope/live.jpg").status_code == 404
    client.post("/api/arm")
    wait_for(lambda: runner.worker.last_input)
    client.post("/api/disarm")
    time.sleep(0.2)
    sent = runner.worker.last_input.images["cam_wrist"]
    shown = client.get("/api/camera/cam_wrist/input.jpg").content
    decoded = cv2.cvtColor(cv2.imdecode(np.frombuffer(shown, np.uint8), 1), cv2.COLOR_BGR2RGB)
    assert decoded.shape == sent.shape
    assert np.abs(decoded.astype(int) - sent.astype(int)).mean() < 12


def test_no_keepalive_ping_can_cut_a_long_first_compile(started):
    # openpi's server cannot answer pings while it compiles, which took 87 s on 2026-12-24.
    runner, _ = started()
    assert runner.client.connection.ping_interval is None


def test_a_full_disk_does_not_stop_the_ticks(started):
    runner, client = started(nan_every=2)
    runner.episodes.path.mkdir()
    client.post("/api/arm")
    wait_for(lambda: runner.executor.state == "FAULT" and not runner.episodes.active)
    last = client.get("/api/joints").json()["rows"][-1]["id"]
    wait_for(lambda: client.get(f"/api/joints?after={last}").json()["rows"])
    state = client.get("/api/state").json()
    assert any("not saved" in p for p in state["problems"])
    assert len(state["episodes"]["recent"]) == 1


def test_compare_chunk_modes_only_for_same_checkpoint_prompt_and_mode(tmp_path):
    log = EpisodeLog(tmp_path / "episodes.jsonl", "compare")
    for method, checkpoint, prompt, mode, success in [
        ("blend", "a", "cup", "arm", True),
        ("temporal", "a", "cup", "arm", False),
        ("temporal", "a", "cup", "arm", None),
        ("temporal", "b", "cup", "arm", True),
        ("temporal", "a", "cup", "live", True),
        ("temporal", "a", "box", "arm", True),
        (None, "a", "cup", "arm", True),
    ]:
        log.begin(0, checkpoint=checkpoint, prompt=prompt, mode=mode, chunk_mode=method)
        episode = log.end(10, "stop", {})
        log.label(episode["id"], success, "")
    status = log.status("a", mode="arm", prompt="cup")
    assert (status["judged"], status["succeeded"]) == (5, 4)
    assert status["by_chunk_mode"] == {
        "blend": {"judged": 1, "succeeded": 1},
        "temporal": {"judged": 1, "succeeded": 0},
    }
