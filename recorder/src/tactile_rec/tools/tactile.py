"""`tactile-rec tactile <stream> [--zero]`: which modules the board reports, and their no-load values.

A setup tool, not a recorder stream: it opens the board itself so it still reports when a module
is missing or extra (the stream refuses to start then). With --zero it runs the board's own
calibration first (zero at the current load, the recorder's Z), so nothing may touch the sensors.
"""

from __future__ import annotations

import time
from typing import Any

import numpy as np

from tactile_rec.config import Config
from tactile_rec.tactile import NEWTON_PER_COUNT, Module, TactileLayout, decode_payload

NOISE_OK_COUNTS = 1.0  # |mean| and std at no load, in counts (1 count = 0.1 N)


def compare_modules(board: list[str], places: dict[str, str]) -> tuple[list[str], list[str]]:
    """(reported but not configured, configured but not reported)."""
    return [n for n in board if n not in places], [n for n in places if n not in board]


def summarise(decoded: dict[str, dict[str, np.ndarray]]) -> list[dict[str, Any]]:
    """Per module: resultant mean/std (counts), taxel Fz max and the share of non-zero taxels."""
    rows = []
    for name, data in decoded.items():
        res = data["resultant"].astype(np.float64)
        tax = data["distributed"].astype(np.float64)
        mean, std = res.mean(0), res.std(0)
        rows.append({
            "module": name, "mean": mean, "std": std,
            "taxel_fz_max": float(tax[..., 2].max()) if tax.size else 0.0,
            "taxel_nonzero": float((tax != 0).any(-1).mean()) if tax.size else 0.0,
            "ok": bool(np.all(np.abs(mean) <= NOISE_OK_COUNTS) and np.all(std <= NOISE_OK_COUNTS)),
        })
    return rows


def run(config: Config, name: str, seconds: float, zero: bool, out=print) -> int:
    cfg = config.streams.get(name)
    if cfg is None or cfg.get("type") != "paxini":
        out(f"error: {name!r} is not a paxini stream in the config")
        return 2
    places = {str(k): str(v) for k, v in cfg["places"].items()}

    from paxini_sdk import HighSpeedHandBoard, registers
    from paxini_sdk.exceptions import TimeoutError as PaxiniTimeoutError
    from paxini_sdk.protocol import parse_auto_push

    board = HighSpeedHandBoard(str(cfg["port"]), baudrate=int(cfg["baudrate"]))
    board.open()
    frames, error_frames, zero_error = [], 0, None
    try:
        # A reader that was killed leaves the board pushing frames, which garbles the config reply.
        board.disable_auto_push()
        push = board.read_auto_push_config()
        names = [registers.MODULE_NAMES[m] for m in push.active_modules]
        counts = [push.point_counts.get(m, 0) for m in push.active_modules]
        unknown, absent = compare_modules(names, places)
        out(f"modules {len(names)}/{len(places)}")
        for module_name, points in zip(names, counts):
            out(f"  {module_name:14s} -> {places.get(module_name, '(설정에 없음)'):12s} {points} taxel")
        for module_name in absent:
            out(f"  {module_name:14s} -> {places[module_name]:12s} MISSING")
        if zero:
            try:
                board.calibrate()
                out("zero: ok")
            except Exception as failure:  # noqa: BLE001 - reported below, values still shown
                zero_error = f"{type(failure).__name__}: {failure}"
                out(f"zero: FAILED {zero_error}")
        layout = TactileLayout(
            tuple(Module(n, int(p), n) for n, p in zip(names, counts)),
            bool(push.has_resultant), bool(push.has_distributed),
        )
        board.enable_auto_push()
        try:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                try:
                    raw = board.transport.read_auto_push_frame(timeout=0.2)
                except PaxiniTimeoutError:
                    continue
                parsed = parse_auto_push(raw)
                error_frames += bool(parsed.error_code)
                payload = np.frombuffer(parsed.valid_data, dtype=np.uint8)
                if payload.size == layout.payload_size:
                    frames.append(payload.copy())
        finally:
            board.disable_auto_push()
    finally:
        board.close()

    out(f"frames {len(frames)} ({len(frames) / seconds:.1f} Hz), board error frames {error_frames}")
    if not frames:
        out("FAIL: no frames")
        return 1
    rows = summarise(decode_payload(np.array(frames), layout))
    out(f"{'module':14s} {'mean Fx Fy Fz (N)':>22s} {'std (N)':>18s} {'taxel Fz max':>12s} {'taxel≠0':>8s}")
    for row in rows:
        mean_n = np.round(row["mean"] * NEWTON_PER_COUNT, 2).tolist()
        std_n = np.round(row["std"] * NEWTON_PER_COUNT, 2).tolist()
        mark = "" if row["ok"] else "  <- 하중이 있거나 영점이 필요"
        out(f"{row['module']:14s} {mean_n!s:>22s} {std_n!s:>18s} "
            f"{row['taxel_fz_max'] * NEWTON_PER_COUNT:12.1f} {100 * row['taxel_nonzero']:7.0f}%{mark}")
    if all(not row["std"].any() for row in rows):
        out("note: 흔들림이 전부 0이다. 보드 deadband일 수 있으니 손끝을 한 번 눌러 반응을 본다")
    failed = bool(unknown or absent or zero_error or not all(r["ok"] for r in rows))
    out("FAIL" if failed else "PASS")
    return 1 if failed else 0
