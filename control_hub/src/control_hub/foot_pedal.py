"""3-pedal USB foot switch controller for hands-free episode recording.

Reads Linux evdev events directly from ``/dev/input/by-id/...`` with ``EVIOCGRAB`` so pedal
presses work regardless of browser/window focus and never type stray characters into terminals
or editors. Zero external dependencies: uses ``struct``, ``fcntl`` and ``select`` directly.

Default 3-pedal layout (role-separated, safe against accidental bumps):
  - Left   (KEY_A): press-down immediately starts (idle) or stops (recording) an episode.
                    Ignored during review so an episode is never started before save/discard.
  - Middle (KEY_B): short press in review -> save as success (warns once if stream issues exist;
                    with ``save_and_return`` enabled, also returns the arm to pose_3).
                    long press (>= 0.9 s) in review/recording -> discard (or save_failure).
                    long press (>= 1.2 s) in idle -> tactile sensor zeroing.
  - Right  (KEY_C): long press (>= 1.0 s) or double-tap (configurable) in idle/review ->
                    start ``arm_return_pose3``. Always blocked while recording.
"""

from __future__ import annotations

import fcntl
import glob
import http.client
import json
import os
import select
import struct
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from control_hub.config import HubConfig, PedalConfig
from control_hub.pedal_keys import (
    DEFAULT_PEDAL_DEVICE,
    key_name,
    parse_key_code,
    short_key_label,
)
from control_hub.supervisor import HubError, Supervisor

# Linux input_event: struct timeval (2 native longs) + uint16 type + uint16 code + int32 value.
INPUT_EVENT = struct.Struct("llHHi")
EV_KEY = 1
KEY_UP = 0
KEY_DOWN = 1
KEY_REPEAT = 2
EVIOCGRAB = 0x40044590

DEFAULT_DEVICE = DEFAULT_PEDAL_DEVICE
AUTO_PATTERNS = (
    "/dev/input/by-id/*PCsensor*FootSwitch*event-kbd*",
    "/dev/input/by-id/*FootSwitch*event-kbd*",
    "/dev/input/by-id/*PCsensor*event-kbd*",
)
UDEV_RULE_HINT = (
    "sudo cp control_hub/udev/99-pcsensor-footswitch.rules /etc/udev/rules.d/ && "
    "sudo udevadm control --reload-rules && sudo udevadm trigger"
)

MISSED_LIMIT = 0.01  # matches recorder/ui/static/app.js judge()


__all__ = [
    "DEFAULT_DEVICE",
    "EV_KEY",
    "EVIOCGRAB",
    "INPUT_EVENT",
    "KEY_DOWN",
    "KEY_REPEAT",
    "KEY_UP",
    "UDEV_RULE_HINT",
    "FootPedalService",
    "PedalController",
    "RecorderClient",
    "RecorderClientError",
    "find_pedal_device",
    "key_name",
    "parse_key_code",
    "probe_device_status",
    "read_raw_key_events",
    "review_issues",
    "short_key_label",
]


def find_pedal_device(configured: str = DEFAULT_DEVICE) -> str | None:
    """Resolve the configured path (or ``auto``) to an existing input device path."""
    if configured and configured != "auto":
        if any(ch in configured for ch in "*?["):
            matches = sorted(glob.glob(configured))
            return matches[0] if matches else None
        return configured if os.path.exists(configured) else None
    for pattern in AUTO_PATTERNS:
        matches = sorted(glob.glob(pattern))
        if matches:
            return matches[0]
    return None


def probe_device_status(configured: str = DEFAULT_DEVICE) -> dict[str, Any]:
    """Inspect whether the FootSwitch device exists and is readable right now."""
    path = find_pedal_device(configured)
    if path is None:
        return {
            "found": False,
            "readable": False,
            "device": configured,
            "resolved": None,
            "status": "disconnected",
            "detail": f"풋 페달 장치를 찾지 못했습니다 ({configured})",
        }
    resolved = str(Path(path).resolve())
    readable = os.access(path, os.R_OK)
    if not readable:
        return {
            "found": True,
            "readable": False,
            "device": path,
            "resolved": resolved,
            "status": "permission_denied",
            "detail": f"권한 없음 ({path} → {resolved}). udev 규칙 설치가 필요합니다",
            "fix": UDEV_RULE_HINT,
        }
    return {
        "found": True,
        "readable": True,
        "device": path,
        "resolved": resolved,
        "status": "ready",
        "detail": f"읽기 가능 ({path} → {resolved})",
    }


def review_issues(summary: dict[str, Any] | None) -> list[str]:
    """Return serious episode issues that warrant confirmation before saving."""
    if not isinstance(summary, dict):
        return []
    bad: list[str] = []
    flags = summary.get("flags") or {}
    for name, count in (flags.get("dropouts") or {}).items():
        if count:
            bad.append(f"{name} 끊김 {count}회")
    for name, error in (flags.get("write_errors") or {}).items():
        bad.append(f"{name} 쓰기 실패 ({error})")
    if flags.get("disk_low"):
        bad.append("디스크 여유 부족으로 자동 정지")
    if flags.get("forced_start"):
        bad.append("점검 실패 상태에서 강제 시작")
    for name, spec in (summary.get("streams") or {}).items():
        stats = (spec or {}).get("stats") or {}
        count = int(stats.get("count") or 0)
        missed = int(stats.get("missed") or 0)
        dropped = int(stats.get("dropped_write") or 0)
        failed = int(stats.get("failed_write") or 0)
        if not count:
            bad.append(f"{name}: 기록된 값 없음")
        if dropped + failed:
            bad.append(f"{name}: 미저장 프레임 {dropped + failed}")
        if missed and missed > MISSED_LIMIT * (count + missed):
            bad.append(f"{name}: 빠짐 {missed}/{count + missed}")
        counters = (spec or {}).get("counters") or {}
        if int(counters.get("subscriber_errors") or 0) > 0:
            bad.append(f"{name}: 기록 실패 {counters['subscriber_errors']}")
    for name, zero in (summary.get("tactile_zero") or {}).items():
        if isinstance(zero, dict) and zero.get("ok") is False:
            bad.append(f"{name}: 마지막 영점 보정 실패")
    return bad


class RecorderClientError(Exception):
    """The recorder HTTP API refused the action or could not be reached."""


class RecorderClient:
    """Thin HTTP client for ``tactile_rec`` running alongside Control Hub."""

    def __init__(self, base_url_fn: Callable[[], str | None], timeout_s: float = 2.5) -> None:
        self._base_url_fn = base_url_fn
        self._timeout_s = timeout_s

    def _base_url(self) -> str:
        url = self._base_url_fn()
        if not url:
            raise RecorderClientError("설정에 녹화기 주소가 없습니다")
        return url

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        url = urljoin(self._base_url(), path)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:  # noqa: S310
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            detail_msg = f"HTTP {exc.code}"
            try:
                payload = json.loads(exc.read().decode("utf-8"))
                detail = payload.get("detail")
                if isinstance(detail, dict):
                    problems = detail.get("problems")
                    if problems:
                        detail_msg = " / ".join(str(p) for p in problems)
                    elif detail.get("message"):
                        detail_msg = str(detail["message"])
                elif isinstance(detail, str) and detail:
                    detail_msg = detail
            except (OSError, ValueError, TypeError):
                pass
            raise RecorderClientError(detail_msg) from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ConnectionRefusedError):
                raise RecorderClientError("녹화기가 꺼져 있습니다") from None
            raise RecorderClientError(f"녹화기 연결 실패: {exc.reason}") from None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise RecorderClientError(f"녹화기 응답 오류: {exc}") from None

    def get_state(self) -> dict[str, Any]:
        return self._request("GET", "/api/state")

    def start(self, force: bool = False) -> dict[str, Any]:
        return self._request("POST", "/api/record/start", {"force": force})

    def stop(self) -> dict[str, Any]:
        return self._request("POST", "/api/record/stop", {})

    def save(self, success: bool) -> dict[str, Any]:
        return self._request("POST", "/api/record/save", {"success": success})

    def discard(self) -> dict[str, Any]:
        return self._request("POST", "/api/record/discard", {})

    def zero_tactile(self) -> dict[str, Any]:
        return self._request("POST", "/api/tactile/zero", {})


@dataclass
class _HeldPedal:
    pedal: str
    pressed_at: float
    hold_s: float | None
    long_fired: bool = False


class PedalController:
    """Pure 3-pedal gesture detector & recording/return state machine.

    Thread-safe and clock-injectable so every gesture, debounce, safety block and timeout can be
    tested deterministically without real hardware.
    """

    def __init__(
        self,
        cfg: PedalConfig,
        recorder: Any,
        start_return: Callable[[], None],
        return_state: Callable[[], str | None],
        now: Callable[[], float] = time.monotonic,
        wall_now: Callable[[], float] = time.time,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._cfg = cfg
        self._recorder = recorder
        self._start_return = start_return
        self._return_state = return_state
        self._now = now
        self._wall_now = wall_now
        self._on_event = on_event

        self._lock = threading.Lock()
        self._paused = False
        self._save_and_return = cfg.save_and_return
        self._held: dict[str, _HeldPedal] = {}
        self._last_left_at: float = -1e9
        self._return_arm_until: float = -1e9
        self._warn_confirm_until: float = -1e9
        self._seq: int = 0
        self._last_event: dict[str, Any] | None = None
        self._last_raw_key: dict[str, Any] | None = None
        self._rebuild_key_lookup()

    def _rebuild_key_lookup(self) -> None:
        self._code_to_pedal: dict[int, str] = {
            code: pedal for pedal, code in self._cfg.keys.items()
        }

    def reload(self, cfg: PedalConfig) -> None:
        with self._lock:
            self._cfg = cfg
            self._save_and_return = cfg.save_and_return
            self._held.clear()
            self._return_arm_until = -1e9
            self._warn_confirm_until = -1e9
            self._rebuild_key_lookup()

    def set_runtime(self, *, paused: bool | None = None,
                    save_and_return: bool | None = None) -> dict[str, Any]:
        with self._lock:
            if paused is not None:
                self._paused = bool(paused)
                if self._paused:
                    self._held.clear()
                    self._return_arm_until = -1e9
                    self._warn_confirm_until = -1e9
            if save_and_return is not None:
                self._save_and_return = bool(save_and_return)
            return {"paused": self._paused, "save_and_return": self._save_and_return}

    def state_snapshot(self) -> dict[str, Any]:
        with self._lock:
            cfg = self._cfg
            return {
                "enabled": cfg.enabled,
                "paused": self._paused,
                "save_and_return": self._save_and_return,
                "return_confirm": cfg.return_confirm,
                "middle_long_action": cfg.middle_long_action,
                "keys": {p: short_key_label(n) for p, n in cfg.key_names.items()},
                "key_codes": dict(cfg.keys),
                "timings": {
                    "long_press_s": cfg.long_press_s,
                    "zero_press_s": cfg.zero_press_s,
                    "return_press_s": cfg.return_press_s,
                    "double_tap_window_s": cfg.double_tap_window_s,
                },
                "held": sorted(self._held.keys()),
                "last_event": dict(self._last_event) if self._last_event else None,
                "last_raw_key": dict(self._last_raw_key) if self._last_raw_key else None,
            }

    def _emit(self, pedal: str | None, gesture: str, action: str, ok: bool,
              message: str, tone: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            event = {
                "seq": self._seq,
                "t": round(self._wall_now(), 3),
                "pedal": pedal,
                "gesture": gesture,
                "action": action,
                "ok": ok,
                "tone": tone,
                "message": message,
            }
            self._last_event = event
        if self._on_event is not None:
            try:
                self._on_event(event)
            except Exception:  # noqa: BLE001 - listener must never break pedal loop
                pass
        return event

    def on_key(self, code: int, value: int, now: float | None = None) -> dict[str, Any] | None:
        """Feed one Linux ``EV_KEY`` event (``value``: 1=down, 0=up, 2=repeat)."""
        if value == KEY_REPEAT:
            return None
        ts = self._now() if now is None else now
        with self._lock:
            pedal = self._code_to_pedal.get(code)
            paused = self._paused
            if value == KEY_DOWN:
                self._last_raw_key = {
                    "code": code,
                    "name": key_name(code),
                    "label": short_key_label(key_name(code)),
                    "pedal": pedal,
                    "t": round(self._wall_now(), 3),
                }
        if pedal is None:
            if value == KEY_DOWN and not paused:
                name = key_name(code)
                return self._emit(
                    None, "unknown", "unmapped_key", False,
                    f"매핑되지 않은 페달 키 감지: {name} (code={code}). "
                    f"hub.yaml 의 pedal.keys 를 확인하세요",
                    tone="warn",
                )
            return None
        if paused:
            return None

        if value == KEY_DOWN:
            return self._on_pedal_down(pedal, ts)
        if value == KEY_UP:
            return self._on_pedal_up(pedal, ts)
        return None

    def tick(self, now: float | None = None) -> list[dict[str, Any]]:
        """Check held pedals for long-press thresholds; fires immediately at threshold."""
        ts = self._now() if now is None else now
        to_fire: list[str] = []
        with self._lock:
            if self._paused:
                return []
            for pedal, held in self._held.items():
                if not held.long_fired and held.hold_s is not None:
                    if ts - held.pressed_at >= held.hold_s:
                        held.long_fired = True
                        to_fire.append(pedal)
        events: list[dict[str, Any]] = []
        for pedal in to_fire:
            ev = self.trigger_pedal(pedal, "long", ts)
            if ev is not None:
                events.append(ev)
        return events

    def _hold_threshold_for(self, pedal: str) -> float | None:
        with self._lock:
            cfg = self._cfg
        if pedal == "left":
            return None  # left fires immediately on press-down
        if pedal == "right":
            return cfg.return_press_s if cfg.return_confirm == "long_press" else None
        if pedal == "middle":
            # In idle, middle long-press triggers tactile zeroing (slightly longer hold).
            try:
                rec_state = self._recorder.get_state().get("recorder", {}).get("state")
            except RecorderClientError:
                return cfg.long_press_s
            return cfg.zero_press_s if rec_state == "idle" else cfg.long_press_s
        return None

    def _on_pedal_down(self, pedal: str, ts: float) -> dict[str, Any] | None:
        if pedal == "left":
            with self._lock:
                if ts - self._last_left_at < self._cfg.cooldown_s:
                    return None
                self._last_left_at = ts
                self._held[pedal] = _HeldPedal(pedal, ts, None, long_fired=True)
            return self.trigger_pedal("left", "short", ts)

        hold_s = self._hold_threshold_for(pedal)
        with self._lock:
            self._held[pedal] = _HeldPedal(pedal, ts, hold_s, long_fired=False)
        return None

    def _on_pedal_up(self, pedal: str, ts: float) -> dict[str, Any] | None:
        with self._lock:
            held = self._held.pop(pedal, None)
        if held is None or held.long_fired:
            return None
        return self.trigger_pedal(pedal, "short", ts)

    def trigger_pedal(self, pedal: str, gesture: str = "short",
                      now: float | None = None) -> dict[str, Any]:
        """Execute a resolved pedal gesture (``left``/``middle``/``right`` x ``short``/``long``)."""
        ts = self._now() if now is None else now
        if pedal == "left":
            return self._handle_left()
        if pedal == "middle":
            return self._handle_middle(gesture, ts)
        if pedal == "right":
            return self._handle_right(gesture, ts)
        return self._emit(
            pedal, gesture, "unknown", False, f"알 수 없는 페달: {pedal}", tone="error"
        )

    # ---- pedal handlers ----

    def _fetch_recorder_state(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        try:
            return self._recorder.get_state(), None
        except RecorderClientError as exc:
            return None, self._emit(None, "error", "recorder_error", False, str(exc), tone="error")

    def _handle_left(self) -> dict[str, Any]:
        data, err = self._fetch_recorder_state()
        if err is not None:
            return err
        assert data is not None
        rec = data.get("recorder") or {}
        state = rec.get("state")
        if state == "idle":
            problems = data.get("problems") or []
            if problems:
                first = str(problems[0])
                more = f" 외 {len(problems) - 1}건" if len(problems) > 1 else ""
                return self._emit(
                    "left", "short", "blocked_preflight", False,
                    f"녹화 준비 안 됨: {first}{more}",
                    tone="warn",
                )
            try:
                res = self._recorder.start(force=False)
            except RecorderClientError as exc:
                return self._emit("left", "short", "start_failed", False,
                                  f"녹화 시작 실패: {exc}", tone="error")
            ep = res.get("episode")
            label = f"녹화 시작 (ep_{int(ep):04d})" if isinstance(ep, int) else "녹화 시작"
            return self._emit("left", "short", "start", True, label, tone=None)

        if state == "recording":
            try:
                self._recorder.stop()
            except RecorderClientError as exc:
                return self._emit("left", "short", "stop_failed", False,
                                  f"녹화 정지 실패: {exc}", tone="error")
            return self._emit("left", "short", "stop", True, "녹화 정지 · 검토 상태", tone=None)

        if state == "review":
            return self._emit(
                "left", "short", "review_pending", False,
                "검토 중입니다. 가운데 페달: 짧게=성공 저장 / 길게=버리기",
                tone="warn",
            )
        return self._emit("left", "short", "unknown_state", False,
                          f"알 수 없는 녹화 상태: {state}", tone="error")

    def _handle_middle(self, gesture: str, ts: float) -> dict[str, Any]:
        data, err = self._fetch_recorder_state()
        if err is not None:
            return err
        assert data is not None
        rec = data.get("recorder") or {}
        state = rec.get("state")
        with self._lock:
            cfg = self._cfg
            save_and_return = self._save_and_return

        if gesture == "long":
            if state == "idle":
                try:
                    res = self._recorder.zero_tactile()
                except RecorderClientError as exc:
                    return self._emit("middle", "long", "zero_failed", False,
                                      f"촉각 영점 보정 실패: {exc}", tone="error")
                streams = res.get("streams") or {}
                if not streams:
                    return self._emit("middle", "long", "zero_empty", False,
                                      "영점 보정할 촉각 보드가 없습니다", tone="warn")
                failed = [f"{k} ({v.get('error')})" for k, v in streams.items()
                          if not (v or {}).get("ok")]
                if failed:
                    return self._emit("middle", "long", "zero_failed", False,
                                      f"촉각 영점 보정 실패: {', '.join(failed)}", tone="error")
                return self._emit("middle", "long", "tactile_zero", True,
                                  f"촉각 영점 보정 완료 ({', '.join(streams)})", tone="zero")

            if state == "recording":
                try:
                    self._recorder.discard()
                except RecorderClientError as exc:
                    return self._emit("middle", "long", "discard_failed", False,
                                      f"중단·버리기 실패: {exc}", tone="error")
                return self._emit("middle", "long", "discard", True,
                                  "녹화를 중단하고 버렸습니다", tone=None)

            if state == "review":
                with self._lock:
                    self._warn_confirm_until = -1e9
                if cfg.middle_long_action == "save_failure":
                    try:
                        self._recorder.save(success=False)
                    except RecorderClientError as exc:
                        return self._emit("middle", "long", "save_failed", False,
                                          f"실패 저장 오류: {exc}", tone="error")
                    return self._emit("middle", "long", "save_failure", True,
                                      "실패로 저장했습니다", tone=None)
                try:
                    self._recorder.discard()
                except RecorderClientError as exc:
                    return self._emit("middle", "long", "discard_failed", False,
                                      f"버리기 실패: {exc}", tone="error")
                return self._emit("middle", "long", "discard", True,
                                  "에피소드를 버렸습니다", tone=None)

        # Short press on middle pedal
        if state == "review":
            issues = review_issues(rec.get("summary"))
            if issues:
                with self._lock:
                    armed = ts <= self._warn_confirm_until
                    if not armed:
                        self._warn_confirm_until = ts + cfg.warn_confirm_window_s
                    else:
                        self._warn_confirm_until = -1e9
                if not armed:
                    reason = issues[0]
                    window = f"{cfg.warn_confirm_window_s:g}초"
                    return self._emit(
                        "middle", "short", "review_warning", False,
                        f"확인 필요 ({reason}) — {window} 안에 한 번 더 밟으면 저장, "
                        "길게 밟으면 버리기",
                        tone="warn",
                    )
            else:
                with self._lock:
                    self._warn_confirm_until = -1e9

            try:
                self._recorder.save(success=True)
            except RecorderClientError as exc:
                return self._emit("middle", "short", "save_failed", False,
                                  f"성공 저장 실패: {exc}", tone="error")
            if save_and_return:
                ret_ev = self._trigger_return(pedal="middle", gesture="short",
                                              prefix="성공 저장 완료 · ")
                return ret_ev
            return self._emit("middle", "short", "save_success", True,
                              "성공으로 저장했습니다", tone=None)

        if state == "recording":
            return self._emit(
                "middle", "short", "ignored", False,
                f"녹화 중입니다. 중단·버리기는 가운데 페달을 {cfg.long_press_s:g}초 길게 밟으세요",
                tone="hint",
            )
        return self._emit(
            "middle", "short", "ignored", False,
            f"대기 중입니다. 왼쪽=녹화 시작 · 가운데 {cfg.zero_press_s:g}초=촉각 영점",
            tone="hint",
        )

    def _handle_right(self, gesture: str, ts: float) -> dict[str, Any]:
        with self._lock:
            cfg = self._cfg
        # Block while recording (also enforced by supervisor, checked here for fast clear message)
        try:
            rec_state = self._recorder.get_state().get("recorder", {}).get("state")
        except RecorderClientError:
            rec_state = None  # recorder may be off; supervisor still guards arm_return_pose3
        if rec_state == "recording":
            with self._lock:
                self._return_arm_until = -1e9
            return self._emit(
                "right", gesture, "blocked_recording", False,
                "녹화 중에는 팔을 복귀할 수 없습니다. 먼저 왼쪽 페달로 정지하세요",
                tone="error",
            )

        if cfg.return_confirm == "long_press":
            if gesture != "long":
                return self._emit(
                    "right", "short", "return_hint", False,
                    f"팔 복귀: 오른쪽 페달을 {cfg.return_press_s:g}초 길게 밟으세요",
                    tone="hint",
                )
            return self._trigger_return(pedal="right", gesture="long")

        # double_tap confirm mode
        with self._lock:
            armed = ts <= self._return_arm_until
            if not armed:
                self._return_arm_until = ts + cfg.double_tap_window_s
            else:
                self._return_arm_until = -1e9
        if not armed:
            return self._emit(
                "right", "short", "return_armed", True,
                f"한 번 더 밟으면 팔이 시작 자세로 복귀합니다 ({cfg.double_tap_window_s:g}초 안에)",
                tone="arm",
            )
        return self._trigger_return(pedal="right", gesture="double_tap")

    def _trigger_return(self, pedal: str, gesture: str, prefix: str = "") -> dict[str, Any]:
        cur = self._return_state()
        if cur is None:
            return self._emit(
                pedal, gesture, "return_missing", False,
                f"{prefix}팔 복귀 설정({self._cfg.return_process})이 없습니다",
                tone="error",
            )
        if cur in ("starting", "ready"):
            return self._emit(
                pedal, gesture, "return_busy", False,
                f"{prefix}이미 팔 복귀가 진행 중입니다",
                tone="hint",
            )
        try:
            self._start_return()
        except (HubError, KeyError, RuntimeError) as exc:
            return self._emit(pedal, gesture, "return_failed", False,
                              f"{prefix}복귀 시작 실패: {exc}", tone="error")
        return self._emit(
            pedal, gesture, "return_pose3", True,
            f"{prefix}팔 시작 자세 복귀를 시작합니다",
            tone="return",
        )


def _recorder_base_url(cfg: HubConfig) -> str | None:
    for check in cfg.checks.values():
        if check.kind == "http" and check.link and (check.page or "rec") == "rec":
            return check.target
    return None


class FootPedalService:
    """Background evdev listener that binds ``PedalController`` to Control Hub & Recorder."""

    def __init__(
        self,
        cfg: HubConfig,
        supervisor: Supervisor,
        recorder_client: RecorderClient | None = None,
    ) -> None:
        self._hub_cfg = cfg
        self._supervisor = supervisor
        self._lock = threading.Lock()
        self._status = "disabled" if not cfg.pedal.enabled else "disconnected"
        self._device_path: str | None = cfg.pedal.device
        self._detail = "비활성화됨" if not cfg.pedal.enabled else "연결 대기 중"
        self._fix: str | None = None
        self._listeners: set[Callable[[dict[str, Any]], None]] = set()
        self._stop = threading.Event()
        self._reload_ev = threading.Event()
        self._thread: threading.Thread | None = None

        self._recorder = recorder_client or RecorderClient(
            lambda: _recorder_base_url(self._hub_cfg)
        )
        self.controller = PedalController(
            cfg.pedal,
            recorder=self._recorder,
            start_return=self._start_return_pose3,
            return_state=self._return_process_state,
            on_event=self._notify_listeners,
        )

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            self._listeners.add(fn)

    def remove_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            self._listeners.discard(fn)

    def _notify_listeners(self, event: dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(event)
            except Exception:  # noqa: BLE001
                pass

    def _return_process_state(self) -> str | None:
        pid = self._hub_cfg.pedal.return_process
        if pid not in self._hub_cfg.processes:
            return None
        return self._supervisor.status().get(pid, {}).get("state", "off")

    def _start_return_pose3(self) -> None:
        pid = self._hub_cfg.pedal.return_process
        self._supervisor.start(pid, flags=None, confirmed=True)

    def reload(self, cfg: HubConfig) -> None:
        with self._lock:
            self._hub_cfg = cfg
            if not cfg.pedal.enabled:
                self._status = "disabled"
                self._detail = "비활성화됨"
                self._fix = None
            else:
                self._device_path = cfg.pedal.device
        self.controller.reload(cfg.pedal)
        self._reload_ev.set()

    def set_runtime(self, *, paused: bool | None = None,
                    save_and_return: bool | None = None) -> dict[str, Any]:
        return self.controller.set_runtime(paused=paused, save_and_return=save_and_return)

    def simulate(self, pedal: str, gesture: str = "short") -> dict[str, Any]:
        return self.controller.trigger_pedal(pedal, gesture)

    def snapshot(self) -> dict[str, Any]:
        ctrl = self.controller.state_snapshot()
        with self._lock:
            return {
                **ctrl,
                "status": self._status,
                "device": self._device_path,
                "detail": self._detail,
                "fix": self._fix,
            }

    def _set_status(self, status: str, detail: str, device: str | None = None,
                    fix: str | None = None) -> None:
        with self._lock:
            self._status = status
            self._detail = detail
            if device is not None:
                self._device_path = device
            self._fix = fix

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="foot-pedal", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._reload_ev.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def _open_device(self, cfg: PedalConfig) -> tuple[int | None, str | None]:
        path = find_pedal_device(cfg.device)
        if path is None:
            self._set_status("disconnected", f"풋 페달 미연결 ({cfg.device})", cfg.device, None)
            return None, None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except PermissionError:
            resolved = str(Path(path).resolve())
            self._set_status(
                "permission_denied",
                f"읽기 권한 없음 ({path} → {resolved})",
                path,
                UDEV_RULE_HINT,
            )
            return None, None
        except OSError as exc:
            self._set_status("error", f"장치 열기 실패: {exc}", path, None)
            return None, None

        if cfg.grab:
            try:
                fcntl.ioctl(fd, EVIOCGRAB, 1)
            except OSError as exc:
                os.close(fd)
                self._set_status("error", f"장치 점유(EVIOCGRAB) 실패: {exc}", path, None)
                return None, None
        keys_text = " / ".join(
            short_key_label(cfg.key_names[p]) for p in ("left", "middle", "right")
        )
        self._set_status("connected", f"연결됨 ({keys_text})", path, None)
        return fd, path

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._reload_ev.clear()
            cfg = self._hub_cfg.pedal
            if not cfg.enabled:
                self._set_status("disabled", "비활성화됨", cfg.device, None)
                self._reload_ev.wait(1.0)
                continue

            fd, _path = self._open_device(cfg)
            if fd is None:
                self._reload_ev.wait(1.5)
                continue

            buf = bytearray()
            try:
                while not self._stop.is_set() and not self._reload_ev.is_set():
                    try:
                        ready, _, _ = select.select([fd], [], [], 0.05)
                    except OSError:
                        break
                    if ready:
                        try:
                            chunk = os.read(fd, INPUT_EVENT.size * 16)
                        except BlockingIOError:
                            chunk = b""
                        except OSError:
                            break
                        if not chunk:
                            break
                        buf.extend(chunk)
                        while len(buf) >= INPUT_EVENT.size:
                            raw = bytes(buf[:INPUT_EVENT.size])
                            del buf[:INPUT_EVENT.size]
                            _sec, _usec, ev_type, code, value = INPUT_EVENT.unpack(raw)
                            if ev_type == EV_KEY:
                                self.controller.on_key(code, value)
                    self.controller.tick()
            finally:
                if cfg.grab:
                    try:
                        fcntl.ioctl(fd, EVIOCGRAB, 0)
                    except OSError:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass
                if not self._stop.is_set() and not self._reload_ev.is_set():
                    self._set_status(
                        "disconnected", "풋 페달 연결이 끊어졌습니다", cfg.device, None
                    )
                    self._reload_ev.wait(1.0)


# ---- CLI utilities (probe / learn) ----

def read_raw_key_events(device: str = DEFAULT_DEVICE, grab: bool = True):
    """Generator yielding ``(code, value, monotonic_ts)`` for each ``EV_KEY`` event."""
    path = find_pedal_device(device)
    if path is None:
        raise FileNotFoundError(f"풋 페달 장치를 찾지 못했습니다 ({device})")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    if grab:
        try:
            fcntl.ioctl(fd, EVIOCGRAB, 1)
        except OSError:
            os.close(fd)
            raise
    buf = bytearray()
    try:
        while True:
            ready, _, _ = select.select([fd], [], [], 0.1)
            if not ready:
                continue
            chunk = os.read(fd, INPUT_EVENT.size * 16)
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= INPUT_EVENT.size:
                raw = bytes(buf[:INPUT_EVENT.size])
                del buf[:INPUT_EVENT.size]
                _sec, _usec, ev_type, code, value = INPUT_EVENT.unpack(raw)
                if ev_type == EV_KEY and value != KEY_REPEAT:
                    yield code, value, time.monotonic()
    finally:
        if grab:
            try:
                fcntl.ioctl(fd, EVIOCGRAB, 0)
            except OSError:
                pass
        os.close(fd)
