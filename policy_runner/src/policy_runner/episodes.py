from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any


class EpisodeLog:
    def __init__(self, path: Path, run_id: str):
        self.path = path
        self.run_id = run_id
        self._lock = threading.Lock()
        self._episodes: dict[str, dict[str, Any]] = load(path)
        self._active: dict[str, Any] | None = None
        self._count = 0

    @property
    def active(self) -> bool:
        return self._active is not None

    def begin(self, now_ns: int, **info: Any) -> dict[str, Any] | None:
        with self._lock:
            if self._active is not None:
                return None
            self._count += 1
            self._active = {
                "id": f"{self.run_id}-{self._count:03d}",
                "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "t_start_ns": now_ns,
                **info,
            }
            return dict(self._active)

    def end(self, now_ns: int, reason: str, ticks: dict[str, int]) -> dict[str, Any] | None:
        with self._lock:
            if self._active is None:
                return None
            episode, self._active = self._active, None
            episode.update(t_end_ns=now_ns, end=reason, ticks=dict(ticks),
                           duration_s=round((now_ns - episode["t_start_ns"]) / 1e9, 2),
                           success=None, note="")
            self._episodes[episode["id"]] = episode
            self._save(episode)
            return dict(episode)

    def label(self, episode_id: str, success: bool | None, note: str) -> dict[str, Any]:
        with self._lock:
            episode = {**self._episodes[episode_id], "success": success, "note": note}
            self._save(episode)
            return dict(episode)

    def status(self, checkpoint: str, limit: int = 20) -> dict[str, Any]:
        with self._lock:
            episodes = list(self._episodes.values())
            judged = [e["success"] for e in episodes
                      if e.get("checkpoint") == checkpoint and e.get("success") is not None]
            return {
                "active": dict(self._active) if self._active else None,
                "recent": [dict(e) for e in reversed(episodes[-limit:])],
                "judged": len(judged),
                "succeeded": sum(judged),
                "path": str(self.path),
            }

    def _save(self, episode: dict[str, Any]) -> None:
        line = json.dumps(episode, ensure_ascii=False)
        with self.path.open("a", encoding="utf-8") as file:
            file.write(line + "\n")
        self._episodes[episode["id"]] = episode


def load(path: Path) -> dict[str, dict[str, Any]]:
    episodes: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return episodes
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            episode = json.loads(line)
            episodes[episode["id"]] = episode
        except (json.JSONDecodeError, KeyError, TypeError):
            continue
    return episodes
