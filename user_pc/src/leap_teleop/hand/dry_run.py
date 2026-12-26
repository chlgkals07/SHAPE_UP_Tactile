"""HandDriver that only logs, for checking the pipeline without hardware."""

from __future__ import annotations

from collections.abc import Callable

import numpy as np

from leap_teleop.hand.leap_v1 import LeapHandFeedback


class LogDriver:
    """echo_feedback: report the last command as the measured pose, so that the policy runner,
    which needs a hand state, can run without the LEAP. There is no last_sent_degrees, so an
    episode recorded this way has no `sent` and is refused by the dataset converter."""

    def __init__(self, every: int = 25, out: Callable[[str], None] = print,
                 echo_feedback: bool = False) -> None:
        if every < 1:
            raise ValueError("every must be at least 1")
        self._every = every
        self._out = out
        self._count = 0
        self._echo_feedback = echo_feedback
        self._last: np.ndarray | None = None

    def start(self) -> None:
        self._out("[dry-run] start (no hardware)")
        if self._echo_feedback:
            self._out("[dry-run] the reported hand pose is the command, not a measurement")

    def command(self, angles_degrees: np.ndarray) -> None:
        if self._count % self._every == 0:
            # max first (older docs read it), then all 16 joints in ANGLE_NAMES order
            joints = " ".join(f"{a:.0f}" for a in np.asarray(angles_degrees, dtype=float))
            self._out(f"[dry-run] cmd max={float(np.max(angles_degrees)):.1f} deg | {joints}")
        self._count += 1
        self._last = np.array(angles_degrees, dtype=float)

    def read_feedback(self) -> LeapHandFeedback | None:
        if not self._echo_feedback or self._last is None:
            return None
        unknown = np.full(self._last.shape, np.nan)
        return LeapHandFeedback(self._last.copy(), unknown, unknown)

    def close(self) -> None:
        self._out("[dry-run] close")
