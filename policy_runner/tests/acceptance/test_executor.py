from __future__ import annotations

import dataclasses
import math
import sys
from pathlib import Path

import numpy as np
import pytest
from tactile_rec.clock import FakeClock

from policy_runner.executor import Executor
from policy_runner.trace import Trace

from conftest import RecordingCommand, SimulatedInference, read_trace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "audit"))
from audit_trace import audit  # noqa: E402

MS = 1_000_000
DT = round(1e9 / 30)
STATE = np.linspace(-0.5, 0.5, 22).astype(np.float32)


class Bench:
    def __init__(self, tmp_path, k=10, latency_ms=150, **options):
        self.clock = FakeClock(start_ns=100 * 10**9)
        self.measured = STATE.copy()
        self.chunks = SimulatedInference(self.clock, latency_ms * MS, lambda: self.measured)
        self.command = RecordingCommand()
        self.trace_path = tmp_path / "trace.jsonl"
        self.trace = Trace(self.trace_path)
        self.executor = Executor(DT, k, self.chunks, [self.command], self.trace, **options)
        self.t0 = self.clock.now_ns()
        self.ticks = 0

    def now(self) -> int:
        return self.clock.now_ns()

    def step(self, n=1):
        for _ in range(n):
            self.clock.set_ns(self.t0 + self.ticks * DT)
            self.executor.tick(self.now())
            self.ticks += 1

    def events(self):
        self.trace.close()
        return read_trace(self.trace_path)


def test_nothing_is_sent_before_arm(tmp_path):
    bench = Bench(tmp_path)
    bench.step(30)
    assert bench.executor.state == "READY"
    assert bench.command.rows == []
    assert bench.chunks.requests == []


def test_rows_go_out_one_per_dt_from_adoption(tmp_path):
    bench = Bench(tmp_path, k=10, latency_ms=150)
    bench.executor.arm(bench.now())
    bench.step(15)
    times = [t for t, _ in bench.command.rows]
    assert len(times) == 10
    assert np.all(np.diff(times) == DT)
    assert times[0] == bench.t0 + math.ceil(150 * MS / DT) * DT
    events = bench.events()
    assert [e["due_ns"] for e in events if e["ev"] == "send"] == times
    assert audit(events) == []


def test_at_most_k_rows_per_chunk_then_a_new_request(tmp_path):
    bench = Bench(tmp_path, k=4, latency_ms=50)
    bench.executor.arm(bench.now())
    bench.step(7)
    assert len(bench.command.rows) == 4
    assert len(bench.chunks.requests) == 2
    assert bench.executor.state == "HOLD"


def test_executor_does_not_catch_up(tmp_path):
    bench = Bench(tmp_path, k=10, latency_ms=30)
    bench.executor.arm(bench.now())
    bench.step(3)
    sent_before = len(bench.command.rows)
    bench.ticks += 4
    bench.step(1)
    assert len(bench.command.rows) == sent_before + 1
    events = bench.events()
    assert sum(e["ev"] == "late" for e in events) == 4
    assert audit(events) == []


def test_hold_while_waiting_for_a_chunk(tmp_path):
    bench = Bench(tmp_path, k=10, latency_ms=300)
    bench.executor.arm(bench.now())
    bench.step(5)
    assert bench.executor.state == "HOLD"
    assert bench.command.rows == []


def test_a_late_tick_inside_its_dt_still_sends_the_row(tmp_path):
    bench = Bench(tmp_path, k=10, latency_ms=30)
    bench.executor.arm(bench.now())
    bench.step(3)
    sent = len(bench.command.rows)
    grid = bench.t0 + bench.ticks * DT
    bench.clock.set_ns(grid + 20 * MS)
    bench.executor.tick(bench.now(), grid)
    assert len(bench.command.rows) == sent + 1
    assert audit(bench.events()) == []


def test_a_slow_reply_is_still_executed(tmp_path):
    bench = Bench(tmp_path, k=10, latency_ms=600)
    bench.executor.arm(bench.now())
    bench.step(25)
    assert len(bench.command.rows) > 0
    assert audit(bench.events()) == []


def test_fault_needs_explicit_reset(tmp_path):
    bench = Bench(tmp_path, k=10, latency_ms=30)
    bench.executor.arm(bench.now())
    bench.step(3)
    bench.chunks.fault = "server error"
    bench.step(1)
    assert bench.executor.state == "FAULT"
    sent = len(bench.command.rows)
    bench.chunks.fault = ""
    bench.step(10)
    assert bench.executor.state == "FAULT"
    assert len(bench.command.rows) == sent
    bench.executor.reset(bench.now())
    assert bench.executor.state == "READY"
    bench.executor.arm(bench.now())
    bench.step(5)
    assert len(bench.command.rows) > sent
    assert audit(bench.events()) == []


def test_disarm_stops_commands(tmp_path):
    bench = Bench(tmp_path, k=10, latency_ms=30)
    bench.executor.arm(bench.now())
    bench.step(4)
    bench.executor.disarm(bench.now())
    sent = len(bench.command.rows)
    bench.step(10)
    assert bench.executor.state == "READY"
    assert len(bench.command.rows) == sent


def expected(k: int, latency_ms: int, ticks: int):
    wait = math.ceil(latency_ms * MS / DT)
    cycle = wait + k
    rows = k * (ticks // cycle) + max(0, ticks % cycle - wait)
    chunks = ticks // cycle + (1 if ticks % cycle > wait else 0)
    return rows, chunks, ticks - rows


@pytest.mark.parametrize("k", [10, 25])
@pytest.mark.parametrize("latency_ms", [150, 280, 990])
def test_sixty_seconds_match_the_cycle_formula(tmp_path, k, latency_ms):
    bench = Bench(tmp_path, k=k, latency_ms=latency_ms)
    ticks = int(60 * 10**9 // DT)
    bench.executor.arm(bench.now())
    bench.step(ticks)
    events = bench.events()
    rows, chunks, holds = expected(k, latency_ms, ticks)
    assert len(bench.command.rows) == rows
    assert sum(e["ev"] == "chunk" for e in events) == chunks
    assert sum(e["ev"] == "hold" for e in events) == holds
    assert audit(events) == []


def test_prefetch_runs_at_row_six_and_hands_off_on_the_boundary(tmp_path):
    bench = Bench(tmp_path, latency_ms=97, prefetch_steps=4, blend_steps=3)
    bench.executor.arm(bench.now())
    bench.step(1803)
    assert bench.executor.ticks == {"send": 1800, "late": 0, "hold": 3}
    assert bench.chunks.requests == [bench.t0] + [
        bench.t0 + i * DT for i in range(9, 1803, 10)
    ]
    assert np.all(np.diff([t for t, _ in bench.command.rows]) == DT)
    events = bench.events()
    chunks = [e for e in events if e["ev"] == "chunk"]
    assert [(c["offset"], c["blended"]) for c in chunks] == [(3, 0)] + [(4, 3)] * 179
    assert audit(events) == []


def test_blend_uses_matching_future_rows_and_keeps_model_output_intact(tmp_path):
    bench = Bench(tmp_path, latency_ms=97, prefetch_steps=4, blend_steps=3)
    take = bench.chunks.take
    raw = []

    def ramp(t):
        chunk = take(t)
        if chunk is None:
            return None
        actions = chunk.actions + np.arange(50)[:, None] + 100 * chunk.chunk_id
        actions.setflags(write=False)
        raw.append(actions)
        return dataclasses.replace(chunk, actions=actions)

    bench.chunks.take = ramp
    bench.executor.arm(bench.now())
    bench.step(17)
    # Old plan starts at 3, so its continuation is 13..15. New plan starts at 4.
    expected = [raw[0][13 + i] * (1 - a) + raw[1][4 + i] * a
                for i, a in enumerate((0.25, 0.5, 0.75, 1.0))]
    np.testing.assert_allclose([v for _, v in bench.command.rows[10:]], expected)
    np.testing.assert_allclose(bench.executor.plan()["actions"][:4], expected)
    sends = [e for e in bench.events() if e["ev"] == "send"]
    assert [s["source_row"] for s in sends] == list(range(3, 13)) + [4, 5, 6, 7]


def test_audit_detects_wrong_compensation_and_blending_across_hold(tmp_path):
    bench = Bench(tmp_path, latency_ms=97, prefetch_steps=4, blend_steps=3)
    bench.executor.arm(bench.now())
    bench.step(14)
    events = bench.events()
    chunks = [e for e in events if e["ev"] == "chunk"]
    chunks[0]["blended"] = 3
    chunks[1]["offset"] = 0
    problems = audit(events)
    assert any("blended across" in p for p in problems)
    assert any("wrong observation offset" in p for p in problems)
    assert any("wrong source row" in p for p in problems)


@pytest.mark.parametrize("chunk_mode", ["blend", "temporal"])
def test_late_prefetch_waits_once_and_realigns_without_blending(tmp_path, chunk_mode):
    bench = Bench(tmp_path, latency_ms=97, prefetch_steps=4, blend_steps=3,
                  chunk_mode=chunk_mode)
    bench.executor.arm(bench.now())
    bench.step(10)
    bench.chunks.latency_ns = 150 * MS
    bench.measured += 1
    bench.step(4)
    assert bench.executor.state == "HOLD" and bench.executor.plan() is None
    assert len(bench.command.rows) == 10
    bench.step()
    assert len(bench.chunks.requests) == 2
    assert bench.executor.status(bench.now())["chunk"]["offset"] == 5
    assert bench.executor.status(bench.now())["chunk"]["blended"] == 0
    np.testing.assert_array_equal(bench.command.rows[-1][1], bench.measured)
    assert audit(bench.events()) == []


@pytest.mark.parametrize(("latency", "length"), [(600, 50), (97, 12)])
def test_never_executes_expired_or_truncated_prediction(tmp_path, latency, length):
    bench = Bench(tmp_path, latency_ms=latency, prefetch_steps=4, blend_steps=3)
    bench.chunks.pred_horizon = length
    bench.executor.arm(bench.now())
    bench.step(30)
    assert bench.executor.state == "FAULT"
    assert not bench.command.rows
    assert audit(bench.events()) == []


def test_missed_prefetch_trigger_still_requests_exactly_once(tmp_path):
    bench = Bench(tmp_path, latency_ms=30, prefetch_steps=4, blend_steps=3)
    bench.executor.arm(bench.now())
    bench.step(7)  # Sent 0..5
    bench.ticks += 2
    bench.step(3)  # Sent 8, 9, then next chunk
    assert bench.chunks.requests == [bench.t0, bench.t0 + 9 * DT]
    assert bench.executor.ticks == {"send": 9, "late": 2, "hold": 1}
    assert bench.executor.status(bench.now())["chunk"]["offset"] == 2
    assert audit(bench.events()) == []


def test_smoothing_continues_across_chunks_but_resets_on_stop(tmp_path):
    b = Bench(tmp_path, latency_ms=0, prefetch_steps=4, smoothing_alpha=0.5)
    b.executor.arm(b.now())
    b.step(6)
    b.measured += 1
    b.step(6)
    np.testing.assert_allclose(b.command.rows[10][1], STATE + 0.5, atol=1e-6)
    np.testing.assert_allclose(b.command.rows[11][1], STATE + 0.75, atol=1e-6)
    assert np.all(np.diff([t for t, _ in b.command.rows]) == DT)
    b.executor.disarm(b.now())
    b.executor.arm(b.now())
    b.step()
    np.testing.assert_allclose(b.command.rows[-1][1], b.measured)
    events = b.events()
    assert audit(events) == []
    handoff = [e for e in events if e["ev"] == "send"][10]
    np.testing.assert_allclose(handoff["unfiltered_action"], b.measured)


def test_smoothing_resets_on_hold(tmp_path):
    b = Bench(tmp_path, latency_ms=0, smoothing_alpha=0.5)
    b.executor.arm(b.now())
    b.step(11)
    assert b.executor.state == "HOLD"
    b.measured += 1
    b.step()
    np.testing.assert_allclose(b.command.rows[-1][1], b.measured)


def test_hand_limits_applied_before_ema_without_changing_arm_or_raw_plan(tmp_path):
    from leap_teleop.hand.leap_v1 import SIM_MAX_RADIANS, SIM_MIN_RADIANS

    b = Bench(tmp_path, latency_ms=0, smoothing_alpha=0.5, hand_start=6)
    b.measured[:] = 0
    b.measured[0] = 2
    b.measured[6] = -1.1
    b.measured[16] = 2.04
    b.executor.arm(b.now())
    b.step()
    before = b.command.rows[0][1]
    assert before[0] == 2
    assert before[6] == SIM_MIN_RADIANS[0]
    assert before[16] == SIM_MAX_RADIANS[10]
    assert b.executor.plan()["actions"][0, 16] == pytest.approx(2.04)
    b.executor.active.actions[1] = 0
    b.step()
    np.testing.assert_allclose(b.command.rows[1][1], before / 2)
    clips = b.executor.status(b.now())["hand_clips"]
    assert clips["rows"] == 1 and clips["joint"] == "ring_pip_flex"
    assert clips["max_deg"] == pytest.approx(np.rad2deg(2.04 - SIM_MAX_RADIANS[10]))
    b.executor.disarm(b.now())
    b.executor.arm(b.now())
    assert b.executor.status(b.now())["hand_clips"]["rows"] == 0
    events = b.events()
    first = next(e for e in events if e["ev"] == "send")
    assert first["unfiltered_action"][16] == pytest.approx(2.04)
    assert first["hand_clip_joint"] == "ring_pip_flex"
    assert audit(events) == []


@pytest.mark.parametrize("decay", [0.5, 1.0])
def test_temporal_matches_raw_predictions_on_the_same_tick(tmp_path, decay):
    b = Bench(tmp_path, latency_ms=97, prefetch_steps=4, blend_steps=3,
              chunk_mode="temporal", ensemble_decay=decay)
    take = b.chunks.take
    raw = []

    def ramp(t):
        chunk = take(t)
        if chunk is None:
            return None
        actions = chunk.actions + 100 * chunk.chunk_id + np.arange(50)[:, None]
        actions.setflags(write=False)
        raw.append(actions)
        return dataclasses.replace(chunk, actions=actions)

    b.chunks.take = ramp
    b.executor.arm(b.now())
    b.step(83)
    assert b.executor.ticks == {"send": 80, "late": 0, "hold": 3}
    assert b.chunks.requests == [b.t0] + [b.t0 + i * DT for i in range(9, 83, 10)]
    events = b.events()
    assert audit(events) == []
    sends = [e for e in events if e["ev"] == "send"]
    for tick, (_, action) in enumerate(b.command.rows):
        # First observation is three ticks before execution. Subsequent ones
        # are four ticks before the handoff. Expire each raw array independently.
        rows = []
        for j in range(tick // 10, -1, -1):
            index = tick - j * 10 + (3 if j == 0 else 4)
            if index < 50:
                rows.append(raw[j][index])
        expected = np.average(rows, axis=0, weights=decay ** np.arange(len(rows)))
        np.testing.assert_allclose(action, expected)
        assert sends[tick]["ensemble_count"] == len(rows)
    assert [e["ensemble_count"] for e in sends[50:60]] == [5] * 6 + [4] * 4


def test_temporal_then_ema_and_reset_after_skipped_tick_and_stop(tmp_path):
    b = Bench(tmp_path, latency_ms=0, prefetch_steps=4, chunk_mode="temporal",
              smoothing_alpha=0.5, ensemble_decay=0.5)
    b.executor.arm(b.now())
    b.step(10)
    b.measured += 3
    b.step()
    # Normalized weights 1/3 and 2/3, then EMA with previous command.
    np.testing.assert_allclose(b.command.rows[-1][1], STATE + 1, atol=1e-6)
    b.ticks += 1
    b.step()
    np.testing.assert_allclose(b.command.rows[-1][1], b.measured)
    b.executor.disarm(b.now())
    b.measured += 3
    b.executor.arm(b.now())
    b.step()
    np.testing.assert_allclose(b.command.rows[-1][1], b.measured)
    sends = [e for e in b.events() if e["ev"] == "send"]
    assert [e["ensemble_count"] for e in sends[-3:]] == [2, 1, 1]
