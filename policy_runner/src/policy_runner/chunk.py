from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass(frozen=True)
class ActionChunk:
    chunk_id: int
    obs_id: int
    t_obs_ns: int
    t_reply_ns: int
    actions: np.ndarray

    def aligned(self, offset: int, previous_tail: np.ndarray | None,
                blend_steps: int) -> tuple[np.ndarray, int]:
        """Return a plan starting at the handoff tick. Never edit the server's array."""
        plan = self.actions[offset:]
        if previous_tail is None or not blend_steps:
            return plan, 0
        n = min(blend_steps, len(previous_tail), len(plan))
        if not n:
            return plan, 0
        plan = plan.copy()
        alpha = np.arange(1, n + 1, dtype=np.float64)[:, None] / (n + 1)
        plan[:n] = (1 - alpha) * previous_tail[:n] + alpha * plan[:n]
        return plan, n


class TemporalEnsemble:
    """Raw predictions aligned to row zero of the current execution window, newest first."""

    def __init__(self, decay: float):
        self.decay = decay
        self.plans: list[np.ndarray] = []

    def clear(self) -> None:
        self.plans.clear()

    def update(self, plan: np.ndarray, k: int) -> np.ndarray:
        # Each plan already accounts for its own observation offset. Advance by
        # executed ticks only, never feed the previous weighted output back in.
        self.plans = [plan] + [old[k:] for old in self.plans if len(old) > k]
        if len(self.plans) == 1:
            return plan
        total = plan.astype(np.float64, copy=True)
        weights = np.ones(len(plan))
        for age, old in enumerate(self.plans[1:], 1):
            n = min(len(old), len(plan))
            weight = self.decay ** age
            total[:n] += weight * old[:n]
            weights[:n] += weight
        return total / weights[:, None]


def check_reply(reply: Any, pred_horizon: int, action_dim: int) -> list[str]:
    if not isinstance(reply, dict) or "actions" not in reply:
        return ["reply has no actions"]
    actions = reply["actions"]
    if not isinstance(actions, np.ndarray):
        return [f"actions is a {type(actions).__name__}, not an array"]
    if actions.shape != (pred_horizon, action_dim):
        return [f"actions shape {actions.shape}, expected {(pred_horizon, action_dim)}"]
    if actions.dtype.kind != "f":
        return [f"actions dtype {actions.dtype}, expected float"]
    if not np.isfinite(actions).all():
        return [f"actions has {int((~np.isfinite(actions)).sum())} non-finite values"]
    return []
