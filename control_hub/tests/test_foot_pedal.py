from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from control_hub.cli import main as cli_main
from control_hub.config import ConfigError, PedalConfig, load_config
from control_hub.foot_pedal import (
    KEY_DOWN,
    KEY_REPEAT,
    KEY_UP,
    PedalController,
    RecorderClientError,
    parse_key_code,
    review_issues,
)
from control_hub.server import create_app


class FakeClock:
    def __init__(self, t: float = 100.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += dt
        return self.t


class FakeRecorder:
    def __init__(self) -> None:
        self.state = "idle"
        self.episode = 1
        self.problems: list[str] = []
        self.summary: dict[str, Any] | None = None
        self.offline = False
        self.calls: list[tuple[str, Any]] = []
        self.zero_result: dict[str, Any] = {"streams": {"tactile_a": {"ok": True}}}

    def get_state(self) -> dict[str, Any]:
        if self.offline:
            raise RecorderClientError("녹화기가 꺼져 있습니다")
        return {
            "recorder": {
                "state": self.state,
                "episode": self.episode,
                "summary": self.summary if self.state == "review" else None,
            },
            "problems": list(self.problems) if self.state == "idle" else [],
        }

    def start(self, force: bool = False) -> dict[str, Any]:
        self.calls.append(("start", force))
        self.state = "recording"
        return {"episode": self.episode}

    def stop(self) -> dict[str, Any]:
        self.calls.append(("stop", None))
        self.state = "review"
        return {"summary": self.summary or {}}

    def save(self, success: bool) -> dict[str, Any]:
        self.calls.append(("save", success))
        self.state = "idle"
        self.episode += 1
        return {"path": f"/tmp/ep_{self.episode - 1:04d}"}

    def discard(self) -> dict[str, Any]:
        self.calls.append(("discard", None))
        self.state = "idle"
        return {}

    def zero_tactile(self) -> dict[str, Any]:
        self.calls.append(("zero", None))
        return self.zero_result


def _make_controller(
    **overrides: Any,
) -> tuple[PedalController, FakeRecorder, FakeClock, list[str]]:
    cfg = PedalConfig(enabled=True, **overrides)
    rec = FakeRecorder()
    clock = FakeClock()
    return_calls: list[str] = []
    return_box = {"state": "off"}

    def start_return() -> None:
        return_calls.append("return")
        return_box["state"] = "starting"

    ctrl = PedalController(
        cfg,
        recorder=rec,
        start_return=start_return,
        return_state=lambda: return_box["state"],
        now=clock,
        wall_now=clock,
    )
    ctrl._return_box = return_box  # type: ignore[attr-defined]
    return ctrl, rec, clock, return_calls


# ---- key parsing & config ----


def test_parse_key_code_variants() -> None:
    assert parse_key_code("a") == (30, "KEY_A")
    assert parse_key_code("KEY_B") == (48, "KEY_B")
    assert parse_key_code("space") == (57, "KEY_SPACE")
    assert parse_key_code("f13") == (183, "KEY_F13")
    assert parse_key_code(46) == (46, "KEY_C")
    assert parse_key_code("46") == (46, "KEY_C")
    with pytest.raises(ValueError):
        parse_key_code("not_a_key")
    with pytest.raises(ValueError):
        parse_key_code(True)


def test_config_pedal_validation(tmp_path: Path) -> None:
    # Default config without pedal -> disabled
    base = tmp_path / "base.yaml"
    base.write_text("processes: {}\n", encoding="utf-8")
    assert load_config(base).pedal.enabled is False

    # Valid pedal block
    ok = tmp_path / "ok.yaml"
    ok.write_text(textwrap.dedent("""
        processes: {}
        pedal:
          keys: {left: f13, middle: f14, right: f15}
          return_confirm: double_tap
          middle_long_action: save_failure
          save_and_return: true
    """), encoding="utf-8")
    pcfg = load_config(ok).pedal
    assert pcfg.enabled is True
    assert pcfg.keys == {"left": 183, "middle": 184, "right": 185}
    assert pcfg.return_confirm == "double_tap"
    assert pcfg.middle_long_action == "save_failure"
    assert pcfg.save_and_return is True

    # Duplicate keys rejected
    dup = tmp_path / "dup.yaml"
    dup.write_text("processes: {}\npedal:\n  keys: {left: a, middle: a, right: c}\n",
                   encoding="utf-8")
    with pytest.raises(ConfigError, match="같은 키"):
        load_config(dup)

    # Invalid return_confirm rejected
    bad_rc = tmp_path / "bad_rc.yaml"
    bad_rc.write_text("processes: {}\npedal:\n  return_confirm: triple\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="return_confirm"):
        load_config(bad_rc)


def test_example_config_validates_with_pedal() -> None:
    example = Path(__file__).resolve().parents[1] / "config" / "hub.example.yaml"
    cfg = load_config(example)
    assert cfg.pedal.enabled is True
    assert cfg.pedal.keys == {"left": 30, "middle": 48, "right": 46}
    assert cfg.known_usb.get("3553:b001")


# ---- gesture & state machine ----


def test_left_pedal_start_stop_and_review_guard() -> None:
    ctrl, rec, clock, _ = _make_controller()
    # Idle with preflight problem -> blocked
    rec.problems = ["cam_wrist 끊김"]
    ev = ctrl.on_key(30, KEY_DOWN)
    assert ev is not None and ev["action"] == "blocked_preflight"
    assert rec.state == "idle"

    # Clear problems, wait past cooldown -> starts immediately on key-down
    rec.problems = []
    clock.advance(0.5)
    ev = ctrl.on_key(30, KEY_DOWN)
    assert ev is not None and ev["action"] == "start" and ev["ok"] is True
    assert rec.state == "recording"

    # Autorepeat & key-up do nothing
    assert ctrl.on_key(30, KEY_REPEAT) is None
    assert ctrl.on_key(30, KEY_UP) is None

    # Bounce within cooldown_s (0.35s) is ignored
    clock.advance(0.1)
    assert ctrl.on_key(30, KEY_DOWN) is None
    assert rec.state == "recording"

    # After cooldown -> stops recording into review
    clock.advance(0.5)
    ev = ctrl.on_key(30, KEY_DOWN)
    assert ev is not None and ev["action"] == "stop"
    assert rec.state == "review"
    ctrl.on_key(30, KEY_UP)

    # Pressing left in review does NOT start a new episode
    clock.advance(0.5)
    ev = ctrl.on_key(30, KEY_DOWN)
    assert ev is not None and ev["action"] == "review_pending" and ev["ok"] is False
    assert rec.state == "review"


def test_middle_pedal_save_discard_zero_and_issue_warning() -> None:
    ctrl, rec, clock, _ = _make_controller()

    # In idle: short tap ignored, long hold (>= 1.2s) triggers tactile zero at threshold
    ctrl.on_key(48, KEY_DOWN)
    clock.advance(0.2)
    ev = ctrl.on_key(48, KEY_UP)
    assert ev is not None and ev["action"] == "ignored"

    ctrl.on_key(48, KEY_DOWN)
    clock.advance(1.0)
    assert ctrl.tick() == []  # zero_press_s is 1.2s
    clock.advance(0.25)
    fired = ctrl.tick()
    assert len(fired) == 1 and fired[0]["action"] == "tactile_zero" and fired[0]["ok"] is True
    # Lifting foot after long-press already fired does not fire short press
    assert ctrl.on_key(48, KEY_UP) is None

    # In review (clean): short tap saves immediately on release
    rec.state = "review"
    rec.summary = {"flags": {"dropouts": {}}, "streams": {"hand": {"stats": {"count": 100}}}}
    ctrl.on_key(48, KEY_DOWN)
    clock.advance(0.2)
    ev = ctrl.on_key(48, KEY_UP)
    assert ev is not None and ev["action"] == "save_success" and ev["ok"] is True
    assert ("save", True) in rec.calls
    assert rec.state == "idle"

    # In review (with stream dropout): first short tap warns, second saves
    rec.state = "review"
    rec.summary = {"flags": {"dropouts": {"hand": 2}}, "streams": {}}
    assert review_issues(rec.summary)
    ctrl.on_key(48, KEY_DOWN)
    clock.advance(0.15)
    ev1 = ctrl.on_key(48, KEY_UP)
    assert ev1 is not None and ev1["action"] == "review_warning" and ev1["ok"] is False
    assert rec.state == "review"

    clock.advance(1.0)
    ctrl.on_key(48, KEY_DOWN)
    clock.advance(0.15)
    ev2 = ctrl.on_key(48, KEY_UP)
    assert ev2 is not None and ev2["action"] == "save_success" and ev2["ok"] is True
    assert rec.state == "idle"

    # In review: long hold (>= 0.9s) discards immediately on tick
    rec.state = "review"
    ctrl.on_key(48, KEY_DOWN)
    clock.advance(0.95)
    fired = ctrl.tick()
    assert len(fired) == 1 and fired[0]["action"] == "discard" and fired[0]["ok"] is True
    assert rec.state == "idle"
    assert ctrl.on_key(48, KEY_UP) is None

    # In recording: short tap ignored, long hold aborts & discards
    rec.state = "recording"
    ctrl.on_key(48, KEY_DOWN)
    clock.advance(0.2)
    ev = ctrl.on_key(48, KEY_UP)
    assert ev is not None and ev["action"] == "ignored"
    assert rec.state == "recording"

    ctrl.on_key(48, KEY_DOWN)
    clock.advance(0.95)
    fired = ctrl.tick()
    assert len(fired) == 1 and fired[0]["action"] == "discard"
    assert rec.state == "idle"


def test_middle_pedal_save_failure_and_one_stop_mode() -> None:
    ctrl, rec, clock, return_calls = _make_controller(
        middle_long_action="save_failure", save_and_return=True
    )
    rec.state = "review"
    ctrl.on_key(48, KEY_DOWN)
    clock.advance(0.95)
    fired = ctrl.tick()
    assert fired[0]["action"] == "save_failure"
    assert ("save", False) in rec.calls
    assert return_calls == []

    # Short tap in save_and_return mode saves success AND starts return_pose3
    rec.state = "review"
    ctrl.on_key(48, KEY_DOWN)
    clock.advance(0.2)
    ev = ctrl.on_key(48, KEY_UP)
    assert ev is not None and ev["action"] == "return_pose3" and ev["ok"] is True
    assert ("save", True) in rec.calls
    assert return_calls == ["return"]


def test_right_pedal_return_safety_long_press_and_double_tap() -> None:
    # Long-press mode
    ctrl, rec, clock, return_calls = _make_controller(return_confirm="long_press")
    # Short bump -> does NOT move arm
    ctrl.on_key(46, KEY_DOWN)
    clock.advance(0.2)
    ev = ctrl.on_key(46, KEY_UP)
    assert ev is not None and ev["action"] == "return_hint" and return_calls == []

    # Blocked while recording (even long press)
    rec.state = "recording"
    ctrl.on_key(46, KEY_DOWN)
    clock.advance(1.1)
    fired = ctrl.tick()
    assert fired[0]["action"] == "blocked_recording" and return_calls == []
    ctrl.on_key(46, KEY_UP)

    # Idle long press >= 1.0s -> triggers arm return
    rec.state = "idle"
    ctrl.on_key(46, KEY_DOWN)
    clock.advance(1.05)
    fired = ctrl.tick()
    assert fired[0]["action"] == "return_pose3" and return_calls == ["return"]
    ctrl.on_key(46, KEY_UP)

    # Already running -> busy
    ctrl.on_key(46, KEY_DOWN)
    clock.advance(1.05)
    fired = ctrl.tick()
    assert fired[0]["action"] == "return_busy" and len(return_calls) == 1
    ctrl.on_key(46, KEY_UP)

    # Double-tap mode
    ctrl2, _rec2, clock2, return_calls2 = _make_controller(return_confirm="double_tap")
    ctrl2.on_key(46, KEY_DOWN)
    ev1 = ctrl2.on_key(46, KEY_UP)
    assert ev1 is not None and ev1["action"] == "return_armed" and return_calls2 == []
    clock2.advance(1.0)
    ctrl2.on_key(46, KEY_DOWN)
    ev2 = ctrl2.on_key(46, KEY_UP)
    assert ev2 is not None and ev2["action"] == "return_pose3" and return_calls2 == ["return"]


def test_unmapped_key_and_pause() -> None:
    ctrl, rec, _, _ = _make_controller()
    ev = ctrl.on_key(2, KEY_DOWN)  # KEY_1 is not mapped
    assert ev is not None and ev["action"] == "unmapped_key"
    snap = ctrl.state_snapshot()
    assert snap["last_raw_key"]["name"] == "KEY_1"

    ctrl.set_runtime(paused=True)
    assert ctrl.on_key(30, KEY_DOWN) is None
    assert rec.state == "idle"


# ---- server endpoints & CLI ----


def test_server_pedal_endpoints_and_ws(config_path: Path, tmux) -> None:
    # Enable pedal in test config
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "\npedal:\n  enabled: true\n",
        encoding="utf-8",
    )
    app = create_app(config_path, tmux=tmux, background=False)
    fake_rec = FakeRecorder()
    app.state.pedal.controller._recorder = fake_rec

    with TestClient(app) as client:
        st = client.get("/api/state").json()
        assert st["pedal"]["enabled"] is True
        assert st["pedal"]["keys"] == {"left": "A", "middle": "B", "right": "C"}

        updated = client.post("/api/pedal/config", json={"paused": True, "save_and_return": True})
        assert updated.status_code == 200
        assert updated.json()["paused"] is True
        assert updated.json()["save_and_return"] is True

        # Bad simulate params
        assert client.post("/api/pedal/simulate", json={"pedal": "top"}).status_code == 400
        assert client.post("/api/pedal/simulate",
                           json={"pedal": "left", "gesture": "triple"}).status_code == 400

        # Simulate recording start over API + verify WebSocket push
        with client.websocket_connect("/ws/pedal") as ws:
            initial = ws.receive_json()
            assert initial["type"] == "pedal_state"
            sim = client.post("/api/pedal/simulate", json={"pedal": "left", "gesture": "short"})
            assert sim.status_code == 200
            assert sim.json()["event"]["action"] == "start"
            pushed = ws.receive_json()
            assert pushed["type"] == "pedal_event"
            assert pushed["event"]["action"] == "start"


def test_cli_pedal_status_missing_device(capsys) -> None:
    rc = cli_main(["pedal", "status", "--device", "/dev/input/by-id/does-not-exist-foot"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "disconnected" in out
