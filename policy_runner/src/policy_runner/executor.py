from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import Protocol

import numpy as np
from leap_teleop.hand.leap_v1 import ANGLE_NAMES, clip_sim_radians

from policy_runner.chunk import ActionChunk, TemporalEnsemble
from policy_runner.commands.arm_omy import CommandRejected
from policy_runner.pregrasp import Pregrasp
from policy_runner.trace import Trace

READY, PREGRASP, RUNNING, HOLD, FAULT = "READY", "PREGRASP", "RUNNING", "HOLD", "FAULT"
MS = 1_000_000


class ChunkSource(Protocol):
    fault: str

    def request(self, now_ns: int) -> None: ...

    def take(self, now_ns: int) -> ActionChunk | None: ...


class Command(Protocol):
    def send(self, row: np.ndarray, t_ns: int) -> None: ...


class Executor:
    def __init__(self, dt_ns: int, exec_horizon: int, chunks: ChunkSource,
                 commands: Sequence[Command], trace: Trace, *, prefetch_steps: int = 0,
                 blend_steps: int = 0, pregrasp: Pregrasp | None = None,
                 smoothing_alpha: float = 1.0, hand_start: int | None = None,
                 chunk_mode: str = "blend", ensemble_decay: float = 0.5):
        self.chunk_mode = chunk_mode
        self._ensemble = TemporalEnsemble(ensemble_decay) if chunk_mode == "temporal" else None
        self.hand_start = hand_start
        self._hand_clips = 0
        self._max_hand_clip_deg = 0.0
        self._max_hand_clip_joint = ""
        self.smoothing_alpha = smoothing_alpha
        self._filtered: np.ndarray | None = None
        self.pregrasp = pregrasp
        self.dt_ns = dt_ns
        self.k = exec_horizon
        self.prefetch_steps = prefetch_steps
        self.blend_steps = blend_steps
        self._prefetched = False
        self._plan: np.ndarray | None = None
        self._offset = 0
        self._blended = 0
        self.chunks = chunks
        self.commands = list(commands)
        self.trace = trace
        self.state = READY
        self.active: ActionChunk | None = None
        self.adopted: ActionChunk | None = None
        self.t_start_ns = 0
        self.cursor = 0
        self.last_problem = ""
        self.ticks = {"send": 0, "late": 0, "hold": 0}
        self._lock = threading.Lock()
        trace.write("config", 0, dt_ns=dt_ns, exec_horizon=exec_horizon,
                    chunk_mode=chunk_mode, ensemble_decay=ensemble_decay,
                    prefetch_steps=prefetch_steps, blend_steps=blend_steps,
                    smoothing_alpha=smoothing_alpha)

    def arm(self, now_ns: int) -> None:
        with self._lock:
            if self.state == READY:
                if not self._check_arm(now_ns):
                    return
                self.ticks = dict.fromkeys(self.ticks, 0)
                self._hand_clips = 0
                self._max_hand_clip_deg = 0.0
                self._max_hand_clip_joint = ""
                self.adopted = self._plan = None
                self.cursor = self._offset = self._blended = 0
                self._prefetched = False
                self.last_problem = ""
                if self.pregrasp is not None:
                    self.pregrasp.begin(now_ns)
                    self._enter(PREGRASP, now_ns, "arm")
                    return
                self._enter(HOLD, now_ns, "arm")
                self.chunks.request(now_ns)

    def _check_arm(self, now_ns: int) -> bool:
        try:
            for command in self.commands:
                on_arm = getattr(command, "on_arm", None)
                if on_arm is not None:
                    on_arm(now_ns)
        except (OSError, CommandRejected) as error:
            self._fail(now_ns, str(error))
            return False
        return True

    def disarm(self, now_ns: int) -> None:
        with self._lock:
            if self.state in (PREGRASP, RUNNING, HOLD):
                self.active = None
                self._enter(READY, now_ns, "disarm")
                self._notify_stop(now_ns)

    def reset(self, now_ns: int) -> None:
        with self._lock:
            if self.state == FAULT:
                self._enter(READY, now_ns, "reset")

    def fail(self, now_ns: int, reason: str) -> None:
        with self._lock:
            self._fail(now_ns, reason)

    def tick(self, now_ns: int, grid_ns: int | None = None) -> None:
        grid_ns = now_ns if grid_ns is None else grid_ns
        with self._lock:
            if self.state in (PREGRASP, RUNNING, HOLD) and self.chunks.fault:
                self._fail(now_ns, self.chunks.fault)
                return
            if self.state == PREGRASP:
                assert self.pregrasp is not None
                try:
                    ready = self.pregrasp.tick(now_ns)
                except (OSError, CommandRejected) as error:
                    self._fail(now_ns, str(error))
                    return
                if ready and self._check_arm(now_ns):
                    self._enter(HOLD, now_ns, "pregrasp confirmed")
                    self.chunks.request(now_ns)
                return
            if self.state not in (RUNNING, HOLD):
                return
            # Anchor a new plan to the latest due tick even after a scheduler stall.
            grid_ns += ((now_ns - grid_ns) // self.dt_ns) * self.dt_ns
            self._step(now_ns, grid_ns)

    def status(self, now_ns: int) -> dict:
        with self._lock:
            chunk = self.adopted
            return {
                "state": self.state,
                "problem": self.last_problem,
                "ticks": dict(self.ticks),
                "hand_clips": {"rows": self._hand_clips, "max_deg": self._max_hand_clip_deg,
                               "joint": self._max_hand_clip_joint},
                "pregrasp": (self.pregrasp.status(now_ns)
                             if self.state == PREGRASP and self.pregrasp else None),
                "chunk": {
                    "id": chunk.chunk_id if chunk else 0,
                    "age_ms": (now_ns - chunk.t_obs_ns) / MS if chunk else None,
                    "row": self.cursor,
                    "of": self.k,
                    "offset": self._offset,
                    "blended": self._blended,
                    "chunk_mode": self.chunk_mode,
                    "ensemble_size": len(self._ensemble.plans) if self._ensemble else 0,
                    "prefetch_steps": self.prefetch_steps,
                    "prefetched": self._prefetched,
                    "active": self.active is not None,
                },
            }

    def plan(self) -> dict | None:
        with self._lock:
            if self.active is None:
                return None
            return {"id": self.active.chunk_id, "t_start_ns": self.t_start_ns,
                    "actions": self._plan}

    def _step(self, now_ns: int, grid_ns: int) -> None:
        row = (now_ns - self.t_start_ns) // self.dt_ns if self.active is not None else 0
        tail = None
        for skipped in range(self.cursor, min(row, self.k)):
            self._late(now_ns, skipped)
        if row >= self.k:
            # Only consecutive plans share a time-aligned overlap. Never blend across HOLD.
            if row == self.k and self.cursor == self.k and self._plan is not None:
                tail = self._plan[self.k:]
            self.active = None
            if not self._prefetched:
                # Legacy sequential mode, or a stall that skipped the prefetch window.
                self.chunks.request(now_ns)
                self._hold(now_ns, "chunk done")
                return
        if self.active is None:
            if not self._adopt(now_ns, grid_ns, tail):
                if self.state != FAULT:
                    self._hold(now_ns, "waiting for a chunk")
                return
            row = 0
        if row < self.cursor:
            return
        self.cursor = row + 1
        self._send(now_ns, self.t_start_ns + row * self.dt_ns, row)
        if (self.state == RUNNING and not self._prefetched
                and row >= self.k - self.prefetch_steps):
            self._prefetched = True
            self.chunks.request(now_ns)

    def _adopt(self, now_ns: int, grid_ns: int, tail: np.ndarray | None) -> bool:
        chunk = self.chunks.take(now_ns)
        if chunk is None:
            return False
        if (self.adopted is None and self.pregrasp is not None
                and not self.pregrasp.confirmed(now_ns)):
            self._fail(now_ns, "pregrasp lost before first action")
            return False
        # Use actual observation age, including alignment, inference and time queued.
        age = now_ns - chunk.t_obs_ns
        offset = (age + self.dt_ns // 2) // self.dt_ns if self.prefetch_steps else 0
        if self.prefetch_steps and (age < 0 or age >= self.k * self.dt_ns):
            self._fail(now_ns, f"chunk {chunk.chunk_id} invalid age {age / MS:.1f} ms")
            return False
        if offset + self.k > len(chunk.actions):
            self._fail(now_ns, f"chunk {chunk.chunk_id} too short after offset {offset}")
            return False
        if self._ensemble is not None:
            if tail is None:
                self._ensemble.clear()
            self._plan = self._ensemble.update(chunk.actions[offset:], self.k)
        else:
            self._plan, self._blended = chunk.aligned(offset, tail, self.blend_steps)
        self._offset = offset
        self._prefetched = False
        self.trace.write("chunk", now_ns, chunk_id=chunk.chunk_id, obs_id=chunk.obs_id,
                         t_obs_ns=chunk.t_obs_ns, t_reply_ns=chunk.t_reply_ns,
                         ensemble_size=len(self._ensemble.plans) if self._ensemble else 0,
                         offset=offset, blended=self._blended)
        self.active, self.adopted, self.t_start_ns, self.cursor = chunk, chunk, grid_ns, 0
        self._enter(RUNNING, now_ns, f"chunk {chunk.chunk_id}")
        return True

    def _send(self, now_ns: int, due_ns: int, row: int) -> None:
        assert self.active is not None and self._plan is not None
        raw = target = action = self._plan[row]
        extra = {}
        if self.smoothing_alpha < 1 and self.hand_start is not None:
            # A saturated model target must not accumulate in the EMA state.
            hand = np.asarray(raw[self.hand_start:], dtype=np.float64)
            bounded = clip_sim_radians(hand)
            diff = np.abs(hand - bounded)
            worst = int(diff.argmax())
            if diff[worst] > 0:
                target = action = raw.astype(np.float64, copy=True)
                target[self.hand_start:] = bounded
                extra["hand_clip_deg"] = float(np.rad2deg(diff[worst]))
                extra["hand_clip_joint"] = ANGLE_NAMES[worst]
        try:
            if row == 0:
                for command in self.commands:
                    on_chunk = getattr(command, "on_chunk", None)
                    if on_chunk is not None:
                        on_chunk(self.active.actions[self._offset], now_ns)
            if self._ensemble is not None:
                sources = [p[row] for p in self._ensemble.plans if row < len(p)]
                extra["ensemble_count"] = len(sources)
                # A divergent raw arm prediction must not be hidden by averaging.
                if len(sources) > 1:
                    for command in self.commands:
                        check = getattr(command, "check_unfiltered", None)
                        if check is not None:
                            for source in sources:
                                check(source, now_ns)
            if self.smoothing_alpha < 1 and self._filtered is not None:
                # Check the unfiltered plan as well as the command that will be sent.
                for command in self.commands:
                    check = getattr(command, "check_unfiltered", None)
                    if check is not None:
                        check(target, now_ns)
                action = self._filtered + self.smoothing_alpha * (target - self._filtered)
            for command in self.commands:
                command.send(action, now_ns)
        except CommandRejected as error:
            self._fail(now_ns, str(error))
            return
        except OSError as error:
            self._fail(now_ns, f"command failed: {error}")
            return
        if "hand_clip_deg" in extra:
            self._hand_clips += 1
            if extra["hand_clip_deg"] > self._max_hand_clip_deg:
                self._max_hand_clip_deg = extra["hand_clip_deg"]
                self._max_hand_clip_joint = extra["hand_clip_joint"]
        if self.smoothing_alpha < 1:
            self._filtered = np.asarray(action, dtype=np.float64)
            extra["unfiltered_action"] = raw
        self.trace.write("send", now_ns, due_ns=due_ns, chunk_id=self.active.chunk_id, row=row,
                         source_row=self._offset + row, action=action, **extra)
        self.ticks["send"] += 1

    def _late(self, now_ns: int, row: int) -> None:
        assert self.active is not None
        self._filtered = None
        if self._ensemble is not None:
            self._ensemble.clear()
            self._plan = self._ensemble.update(self.active.actions[self._offset:], self.k)
        self.trace.write("late", now_ns, due_ns=self.t_start_ns + row * self.dt_ns,
                         chunk_id=self.active.chunk_id, row=row)
        self.ticks["late"] += 1

    def _hold(self, now_ns: int, reason: str) -> None:
        self._filtered = None
        if self._ensemble is not None:
            self._ensemble.clear()
        was_hold = self.state == HOLD
        self._enter(HOLD, now_ns, reason)
        if not was_hold:
            for command in self.commands:
                on_hold = getattr(command, "on_hold", None)
                if on_hold is not None:
                    on_hold(now_ns)
        self.trace.write("hold", now_ns)
        self.ticks["hold"] += 1

    def _fail(self, now_ns: int, reason: str) -> None:
        self.active = None
        self.last_problem = reason
        self._enter(FAULT, now_ns, reason)
        self._notify_stop(now_ns)

    def _notify_stop(self, now_ns: int) -> None:
        self._filtered = None
        if self._ensemble is not None:
            self._ensemble.clear()
        self._prefetched = False
        clear = getattr(self.chunks, "clear", None)
        if clear is not None:
            clear()
        for command in self.commands:
            on_stop = getattr(command, "on_stop", None)
            if on_stop is not None:
                on_stop(now_ns)

    def _enter(self, state: str, now_ns: int, reason: str) -> None:
        if state != self.state:
            fields = {}
            if self.pregrasp and PREGRASP in (self.state, state):
                fields["pregrasp"] = self.pregrasp.status(now_ns)
            self.state = state
            self.trace.write("state", now_ns, state=state, reason=reason, **fields)
