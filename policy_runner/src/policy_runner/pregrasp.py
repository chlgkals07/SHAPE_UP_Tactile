"""Episode start interlock. Only the executor thread sends targets."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from tactile_rec.stream import Stream
from tactile_rec.streams.specs import HAND_JOINTS, mode_code
from tactile_rec.types import Sample

from policy_runner.align_obs import AlignedObs
from policy_runner.commands.arm_omy import CommandRejected
from policy_runner.commands.hand_udp import HandUdpCommand

MS = 1_000_000


@dataclass(frozen=True)
class PregraspConfig:
    target_deg: tuple[float, ...]
    tolerance_deg: float
    settle_ms: int
    timeout_ms: int


class Pregrasp:
    def __init__(self, cfg: PregraspConfig, stream: Stream, max_age_ms: float,
                 command: HandUdpCommand):
        self.cfg = cfg
        self.stream = stream
        self.max_age_ns = int(max_age_ms * MS)
        self.command = command
        self.target = np.asarray(cfg.target_deg, dtype=np.float64)
        self.begin(0)

    def begin(self, now_ns: int) -> None:
        self.start_ns = now_ns
        self.first_send_ns: int | None = None
        self.stable_ns = 0
        self._verified_seq: int | None = None
        self.error_deg: float | None = None
        self.joint = ""
        self.problem = "waiting for LEAP feedback"

    def status(self, now_ns: int) -> dict:
        return {"error_deg": self.error_deg, "joint": self.joint,
                "tolerance_deg": self.cfg.tolerance_deg, "stable_ms": self.stable_ns / MS,
                "settle_ms": self.cfg.settle_ms, "elapsed_ms": (now_ns - self.start_ns) / MS,
                "timeout_ms": self.cfg.timeout_ms, "problem": self.problem}

    def _measured(self, sample: Sample) -> bool:
        # LogDriver can echo the command as pos but has no motor write (sent).
        return (0 < sample.t_src_ns <= sample.t_recv_ns
                and sample.t_recv_ns - sample.t_src_ns <= self.max_age_ns
                and all(np.isfinite(sample.data[key]).all() for key in ("sent", "pos")))

    def _on_target(self, sample: Sample) -> bool:
        data = sample.data
        return (self.first_send_ns is not None and sample.t_src_ns > self.first_send_ns
                and self._measured(sample) and data["mode"] == mode_code("live")
                and np.all(np.abs(data["cmd"] - self.target) <= 0.001)
                and np.all(np.abs(data["pos"] - self.target) <= self.cfg.tolerance_deg))

    def _window(self, now_ns: int) -> list[Sample]:
        since = now_ns - self.cfg.settle_ms * MS - 2 * self.max_age_ns
        return [s for s in self.stream.recent(since) if s.t_recv_ns <= now_ns]

    def _stable_ns(self, samples: list[Sample]) -> int:
        # Examine every 50 Hz packet, including excursions between 30 Hz runner ticks.
        newest = oldest = samples[-1].t_src_ns
        for sample in reversed(samples):
            if not 0 <= oldest - sample.t_src_ns <= self.max_age_ns or not self._on_target(sample):
                break
            # Carry the verified prefix forward even for dwell times longer than
            # the recorder ring buffer. A missing anchor forces a fresh window.
            if sample.seq == self._verified_seq:
                return newest - sample.t_src_ns + self.stable_ns
            oldest = sample.t_src_ns
        return newest - oldest

    def confirmed(self, now_ns: int, seq: int | None = None) -> bool:
        samples = self._window(now_ns)
        return bool(samples and (seq is None or samples[-1].seq == seq)
                    and now_ns - samples[-1].t_src_ns <= self.max_age_ns
                    and self._stable_ns(samples) >= self.cfg.settle_ms * MS)

    def check_input(self, obs: AlignedObs) -> str:
        # Alignment and retries run asynchronously. Check the actual selected sample too.
        if not self.confirmed(obs.t_obs_ns, obs.picks[self.stream.spec.name].seq):
            return "pregrasp lost before initial inference"
        return ""

    def tick(self, now_ns: int) -> bool:
        if now_ns - self.start_ns >= self.cfg.timeout_ms * MS:
            raise CommandRejected(f"pregrasp timeout ({self.cfg.timeout_ms} ms): {self.problem}")
        samples = self._window(now_ns)
        if (not samples or not self._measured(samples[-1])
                or now_ns - samples[-1].t_src_ns > self.max_age_ns):
            self.stable_ns, self._verified_seq = 0, None
            self.error_deg, self.joint = None, ""
            self.problem = "missing, stale or simulated LEAP feedback"
            return False

        self.command.send_degrees(self.target, now_ns)
        if self.first_send_ns is None:
            self.first_send_ns = now_ns
        errors = np.abs(samples[-1].data["pos"] - self.target)
        self.joint = HAND_JOINTS[int(errors.argmax())]
        self.error_deg = float(errors.max())
        self.stable_ns = self._stable_ns(samples)
        self._verified_seq = samples[-1].seq if self.stable_ns else None
        if self.error_deg > self.cfg.tolerance_deg:
            self.problem = f"{self.joint} error {self.error_deg:.1f} deg"
        elif not self._on_target(samples[-1]):
            self.problem = "waiting for live pregrasp command feedback"
        elif self.stable_ns < self.cfg.settle_ms * MS:
            self.problem = "waiting for stable LEAP feedback"
        else:
            self.problem = ""
        return not self.problem
