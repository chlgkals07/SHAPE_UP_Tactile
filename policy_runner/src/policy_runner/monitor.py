from __future__ import annotations

import itertools
import threading
from collections import deque
from typing import Any

import numpy as np

DECIMALS = 4


def finite_list(values: np.ndarray | None) -> list[float | None] | None:
    if values is None:
        return None
    return [round(float(v), DECIMALS) if np.isfinite(v) else None for v in values]


class JointHistory:
    def __init__(self, length: int):
        self._rows: deque[tuple] = deque(maxlen=length)
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def add(self, t_ns: int, measured: np.ndarray | None,
            command: list[float] | None) -> None:
        with self._lock:
            self._rows.append((next(self._ids), t_ns, measured, command))

    def after(self, last_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = [row for row in self._rows if row[0] > last_id]
        return [{"id": i, "t_ns": t_ns, "measured": finite_list(measured), "command": command}
                for i, t_ns, measured, command in rows]
