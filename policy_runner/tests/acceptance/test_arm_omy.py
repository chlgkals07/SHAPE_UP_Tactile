from __future__ import annotations

import numpy as np
import pytest
from tactile_rec.clock import FakeClock

from policy_runner import cli
from policy_runner import config as runner_config
from policy_runner.chunk import ActionChunk
from policy_runner.commands.arm_omy import ArmConfig, ArmOmyCommand, CommandRejected
from policy_runner.commands.dry_run import DryRunCommand
from policy_runner.executor import FAULT, HOLD, READY, RUNNING, Executor
from policy_runner.trace import Trace

from conftest import passive_rig, runner_dict

MS = 1_000_000
DT_NS = round(1e9 / 30)


def arm_dict(**overrides):
    raw = {
        "topic": "/leader/joint_trajectory",
        "time_from_start_ms": 45,
        "max_start_jump_rad": 0.15,
        "max_step_rad": [0.05, 0.05, 0.05, 0.07, 0.05, 0.05],
        "max_step_fault_rad": 0.25,
        "joint_limits": [
            [-1.0, 1.3],
            [-1.6, 1.2],
            [0.2, 2.7],
            [-1.3, 0.9],
            [0.9, 2.4],
            [-0.6, 1.0],
        ],
        "limit_action": "clamp",
        "forbid_leader_stream": True,
        "leader_active_ms": 500,
    }
    raw.update(overrides)
    return raw


def arm_cfg(**overrides) -> ArmConfig:
    raw = arm_dict(**overrides)
    return ArmConfig(
        topic=raw["topic"],
        time_from_start_ms=float(raw["time_from_start_ms"]),
        max_start_jump_rad=float(raw["max_start_jump_rad"]),
        max_step_rad=tuple(float(v) for v in raw["max_step_rad"]),
        max_step_fault_rad=float(raw["max_step_fault_rad"]),
        joint_limits=tuple((float(a), float(b)) for a, b in raw["joint_limits"]),
        limit_action=raw["limit_action"],
        forbid_leader_stream=raw["forbid_leader_stream"],
        leader_active_ms=float(raw["leader_active_ms"]),
    )


class FakePublisher:
    def __init__(self):
        self.opened = False
        self.closed = False
        self.sent: list[tuple[list[str], np.ndarray, float]] = []

    def open(self) -> None:
        self.opened = True

    def publish(self, joints: list[str], positions: np.ndarray, time_from_start_s: float) -> None:
        self.sent.append((list(joints), positions.copy(), time_from_start_s))

    def close(self) -> None:
        self.closed = True


class OneChunkSource:
    def __init__(self, actions: np.ndarray):
        self.fault = ""
        self._actions = actions
        self._ready: ActionChunk | None = None
        self._id = 0

    def request(self, now_ns: int) -> None:
        self._id += 1
        self._ready = ActionChunk(self._id, self._id, now_ns, now_ns, self._actions)

    def take(self, now_ns: int) -> ActionChunk | None:
        chunk, self._ready = self._ready, None
        return chunk


def push_arm(hub, pos, t_ns, stream="arm_state"):
    arr = np.asarray(pos, dtype=np.float64)
    if stream == "arm_state":
        data = {"pos": arr, "vel": np.zeros_like(arr), "eff": np.zeros_like(arr)}
    else:
        data = {"pos": arr}
    hub.streams[stream].push(data, t_src_ns=t_ns, t_recv_ns=t_ns)


POSE4 = np.array([-0.04, -0.63, 1.95, -0.06, 1.64, -0.04])


def make_row(arm_pos):
    row = np.zeros(22, dtype=np.float32)
    row[:6] = arm_pos
    return row


def test_arm_and_live_modes_require_explicit_flags_and_arm_config(files):
    arm_only = files(runner=runner_dict(execution={"mode": "arm"}, arm=arm_dict()))
    with pytest.raises(runner_config.ConfigError, match="--allow-arm"):
        runner_config.load(arm_only)
    assert runner_config.load(arm_only, allow_arm=True).mode == "arm"

    live = files(runner=runner_dict(execution={"mode": "live"}, arm=arm_dict()))
    with pytest.raises(runner_config.ConfigError, match="--allow-hand"):
        runner_config.load(live, allow_arm=True)
    with pytest.raises(runner_config.ConfigError, match="--allow-arm"):
        runner_config.load(live, allow_hand=True)
    assert runner_config.load(live, allow_hand=True, allow_arm=True).mode == "live"

    no_arm_cfg = files(runner=runner_dict(execution={"mode": "arm"}))
    with pytest.raises(runner_config.ConfigError, match="arm:"):
        runner_config.load(no_arm_cfg, allow_arm=True)


@pytest.mark.parametrize("command", ["check", "run"])
@pytest.mark.parametrize(("mode", "flags"), [
    ("dry_run", []), ("hand", ["--allow-hand"]), ("arm", ["--allow-arm"]),
    ("live", ["--allow-hand", "--allow-arm"]),
])
def test_cli_mode_override_preserves_yaml_and_other_options(files, command, mode, flags):
    path = files(runner=runner_dict(execution={"mode": "live", "prefetch_steps": 4,
                                             "blend_steps": 3}, arm=arm_dict()))
    before = path.read_bytes()
    args = cli.build_parser().parse_args([command, str(path), "--mode", mode, *flags])
    cfg = cli.load_or_exit(args, args.allow_hand, args.allow_arm)
    assert cfg.mode == mode
    assert (cfg.exec_horizon, cfg.prefetch_steps, cfg.blend_steps) == (10, 4, 3)
    assert path.read_bytes() == before
    assert runner_config.load(path, allow_arm=True, allow_hand=True).mode == "live"


@pytest.mark.parametrize(("mode", "hand", "arm", "missing"), [
    ("hand", False, True, "--allow-hand"), ("arm", True, False, "--allow-arm"),
    ("live", False, True, "--allow-hand"), ("live", True, False, "--allow-arm"),
])
def test_cli_override_cannot_bypass_permissions(files, mode, hand, arm, missing):
    path = files(runner=runner_dict(arm=arm_dict()))
    with pytest.raises(runner_config.ConfigError, match=missing):
        runner_config.load(path, mode=mode, allow_hand=hand, allow_arm=arm)


def test_cli_override_needs_valid_mode_and_arm_config(files):
    path = files()
    with pytest.raises(runner_config.ConfigError, match="arm:"):
        runner_config.load(path, mode="arm", allow_arm=True)
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["run", str(path), "--mode", "other"])


def test_sends_smooth_single_point_and_brakes_on_disarm(tmp_path):
    clock = FakeClock(start_ns=10_000 * MS)
    hub, _ = passive_rig(tmp_path, clock)
    now = clock.now_ns()
    push_arm(hub, POSE4, now)
    pub = FakePublisher()
    cmd = ArmOmyCommand(hub, arm_cfg(), arm_state_max_age_ms=50, publisher=pub)
    dry = DryRunCommand()
    actions = np.stack([make_row(POSE4 + 0.01 * (i + 1)) for i in range(10)])
    ex = Executor(DT_NS, 3, OneChunkSource(actions), [cmd, dry], Trace(tmp_path / "t.jsonl"))

    ex.arm(now)
    assert ex.state == HOLD
    ex.tick(now)
    assert ex.state == RUNNING and len(pub.sent) == 1
    joints, pos, tfs = pub.sent[0]
    assert joints == [f"joint{i}" for i in range(1, 7)]
    assert tfs == pytest.approx(0.045)
    np.testing.assert_allclose(pos, POSE4 + 0.01, atol=1e-5)

    # Disarm sends one brake hold point at measured position
    measured_now = POSE4 + 0.008
    push_arm(hub, measured_now, now + 10 * MS)
    ex.disarm(now + 10 * MS)
    assert ex.state == READY and len(pub.sent) == 2
    np.testing.assert_allclose(pub.sent[1][1], measured_now, atol=1e-6)
    assert pub.sent[1][2] == pytest.approx(0.05)


def test_refuses_to_arm_when_external_leader_is_publishing(tmp_path):
    clock = FakeClock(start_ns=10_000 * MS)
    hub, _ = passive_rig(tmp_path, clock)
    now = clock.now_ns()
    push_arm(hub, POSE4, now, stream="arm_state")
    push_arm(hub, POSE4, now - 10 * MS, stream="arm_action")
    pub = FakePublisher()
    cmd = ArmOmyCommand(hub, arm_cfg(), arm_state_max_age_ms=50, publisher=pub)
    ex = Executor(DT_NS, 3, OneChunkSource(np.zeros((10, 22))), [cmd], Trace(tmp_path / "t.jsonl"))

    ex.arm(now)
    assert ex.state == FAULT
    assert "leader" in ex.last_problem
    assert pub.sent == []  # never published anything, including no brake


def test_own_brake_echo_does_not_block_re_arm(tmp_path):
    clock = FakeClock(start_ns=10_000 * MS)
    hub, _ = passive_rig(tmp_path, clock)
    t0 = clock.now_ns()
    push_arm(hub, POSE4, t0)
    pub = FakePublisher()
    cmd = ArmOmyCommand(hub, arm_cfg(), arm_state_max_age_ms=50, publisher=pub)

    cmd.on_arm(t0)
    cmd.send(make_row(POSE4 + 0.01), t0)
    cmd.on_stop(t0 + 20 * MS)
    # Simulate our own brake message echoing back on arm_action 10 ms later
    push_arm(hub, POSE4, t0 + 30 * MS, stream="arm_action")
    push_arm(hub, POSE4, t0 + 100 * MS, stream="arm_state")
    cmd.on_arm(t0 + 100 * MS)  # must succeed (not confused with external leader)

    # But an external message arriving >50 ms after our last publish DOES trigger rejection
    push_arm(hub, POSE4, t0 + 120 * MS, stream="arm_action")
    push_arm(hub, POSE4, t0 + 130 * MS, stream="arm_state")
    with pytest.raises(CommandRejected, match="leader"):
        cmd.on_arm(t0 + 130 * MS)


def test_faults_on_start_jump_without_moving_arm_or_hand(tmp_path):
    clock = FakeClock(start_ns=10_000 * MS)
    hub, _ = passive_rig(tmp_path, clock)
    now = clock.now_ns()
    push_arm(hub, POSE4, now)
    pub = FakePublisher()
    cmd = ArmOmyCommand(hub, arm_cfg(max_start_jump_rad=0.15), arm_state_max_age_ms=50,
                        publisher=pub)
    dry = DryRunCommand()
    wild = POSE4.copy()
    wild[1] += 0.30
    actions = np.stack([make_row(wild) for _ in range(10)])
    ex = Executor(DT_NS, 3, OneChunkSource(actions), [cmd, dry], Trace(tmp_path / "t.jsonl"))

    ex.arm(now)
    ex.tick(now)
    assert ex.state == FAULT
    assert "start jump" in ex.last_problem and "joint2" in ex.last_problem
    assert pub.sent == []
    assert dry.status()["sent"] == 0


def test_clamps_slew_rate_and_faults_on_excessive_single_step(tmp_path):
    clock = FakeClock(start_ns=10_000 * MS)
    hub, _ = passive_rig(tmp_path, clock)
    now = clock.now_ns()
    push_arm(hub, POSE4, now)
    pub = FakePublisher()
    cmd = ArmOmyCommand(hub, arm_cfg(max_start_jump_rad=0.20, max_step_rad=[0.04] * 6,
                                     max_step_fault_rad=0.25),
                        arm_state_max_age_ms=50, publisher=pub)
    cmd.on_arm(now)
    # Within start_jump (0.10 <= 0.20), exceeds max_step (0.04) -> clamped to +0.04
    cmd.send(make_row(POSE4 + np.array([0.10, 0, 0, 0, 0, 0])), now)
    assert pub.sent[0][1][0] == pytest.approx(POSE4[0] + 0.04, abs=1e-5)
    assert cmd.status()["clamped_steps"] == 1

    # Single step > max_step_fault_rad (0.30 > 0.25) -> CommandRejected
    push_arm(hub, POSE4 + np.array([0.04, 0, 0, 0, 0, 0]), now + DT_NS)
    with pytest.raises(CommandRejected, match="step jump"):
        cmd.send(make_row(POSE4 + np.array([0.34, 0, 0, 0, 0, 0])), now + DT_NS)


def test_soft_joint_limits_clamp_or_fault(tmp_path):
    clock = FakeClock(start_ns=10_000 * MS)
    hub, _ = passive_rig(tmp_path, clock)
    now = clock.now_ns()
    near_edge = POSE4.copy()
    near_edge[0] = 1.28  # limit upper is 1.30
    push_arm(hub, near_edge, now)

    pub = FakePublisher()
    cmd_clamp = ArmOmyCommand(hub, arm_cfg(limit_action="clamp"), arm_state_max_age_ms=50,
                              publisher=pub)
    cmd_clamp.on_arm(now)
    cmd_clamp.send(make_row(near_edge + np.array([0.05, 0, 0, 0, 0, 0])), now)
    assert pub.sent[0][1][0] == pytest.approx(1.30, abs=1e-5)
    assert cmd_clamp.status()["clamped_limits"] == 1

    cmd_fault = ArmOmyCommand(hub, arm_cfg(limit_action="fault"), arm_state_max_age_ms=50,
                              publisher=FakePublisher())
    cmd_fault.on_arm(now)
    with pytest.raises(CommandRejected, match="soft limit"):
        cmd_fault.send(make_row(near_edge + np.array([0.05, 0, 0, 0, 0, 0])), now)


def test_stale_arm_state_rejects_command(tmp_path):
    clock = FakeClock(start_ns=10_000 * MS)
    hub, _ = passive_rig(tmp_path, clock)
    now = clock.now_ns()
    push_arm(hub, POSE4, now - 100 * MS)
    cmd = ArmOmyCommand(hub, arm_cfg(), arm_state_max_age_ms=50, publisher=FakePublisher())
    with pytest.raises(CommandRejected, match="100 ms old"):
        cmd.send(make_row(POSE4), now)


@pytest.mark.parametrize("chunk_mode", ["blend", "temporal"])
def test_seamless_handoff_cannot_hide_jump_with_blending(tmp_path, chunk_mode):
    clock = FakeClock(start_ns=10_000 * MS)
    hub, _ = passive_rig(tmp_path, clock)
    now = clock.now_ns()
    pub = FakePublisher()
    cmd = ArmOmyCommand(hub, arm_cfg(), arm_state_max_age_ms=50, publisher=pub)
    dry = DryRunCommand()
    source = OneChunkSource(np.tile(make_row(POSE4), (50, 1)))
    ex = Executor(DT_NS, 10, source, [cmd, dry], Trace(tmp_path / "trace.jsonl"),
                  prefetch_steps=4, blend_steps=3, chunk_mode=chunk_mode)
    push_arm(hub, POSE4, now)
    ex.arm(now)
    for i in range(11):
        t = now + i * DT_NS
        push_arm(hub, POSE4, t)
        if i == 6:
            # Offset 4 jumps by 0.20 rad, but its 25% blend would only move 0.05 rad.
            source._actions = source._actions.copy()
            source._actions[4, 0] += 0.20
        ex.tick(t)
    assert ex.state == FAULT and "start jump" in ex.last_problem
    assert dry.status()["sent"] == 10
    assert len(pub.sent) == 11  # ten targets, then the brake
    np.testing.assert_allclose(pub.sent[-1][1], POSE4)


@pytest.mark.parametrize("start,delta,reason", [(0., .3, "step jump"), (1.28, .04, "soft limit")])
def test_smoothing_cannot_mask_unsafe_arm_row(tmp_path, start, delta, reason):
    clock = FakeClock()
    hub, _ = passive_rig(tmp_path, clock)
    pub = FakePublisher()
    cmd = ArmOmyCommand(hub, arm_cfg(limit_action="fault"), 50, publisher=pub)
    pose = POSE4.copy()
    pose[0] = start
    actions = np.tile(make_row(pose), (50, 1))
    actions[1, 0] += delta
    ex = Executor(DT_NS, 10, OneChunkSource(actions), [cmd], Trace(tmp_path / "trace.jsonl"),
                  smoothing_alpha=0.25)
    now = clock.now_ns()
    push_arm(hub, pose, now)
    ex.arm(now)
    ex.tick(now)
    ex.tick(now + DT_NS)
    assert ex.state == FAULT and reason in ex.last_problem
    assert ex.ticks["send"] == 1
    np.testing.assert_allclose(pub.sent[-1][1], pose)


def test_temporal_does_not_hide_outlier_in_old_future_row(tmp_path):
    clock = FakeClock(start_ns=10_000 * MS)
    hub, _ = passive_rig(tmp_path, clock)
    pub = FakePublisher()
    cmd = ArmOmyCommand(hub, arm_cfg(), 50, publisher=pub)
    steady = np.tile(make_row(POSE4), (50, 1))
    source = OneChunkSource(steady.copy())
    source._actions[11, 0] += 0.3  # Would be only 0.1 rad after averaging.
    ex = Executor(DT_NS, 10, source, [cmd], Trace(tmp_path / "trace.jsonl"),
                  prefetch_steps=4, chunk_mode="temporal")
    now = clock.now_ns()
    push_arm(hub, POSE4, now)
    ex.arm(now)
    for i in range(12):
        t = now + i * DT_NS
        if i == 6:
            source._actions = steady
        push_arm(hub, POSE4, t)
        ex.tick(t)
    assert ex.state == FAULT and "step jump" in ex.last_problem
    assert ex.ticks["send"] == 11
    np.testing.assert_allclose(pub.sent[-1][1], POSE4)
