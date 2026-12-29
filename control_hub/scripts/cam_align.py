#!/usr/bin/env python3
"""D435i external camera (cam_ext) OpenCV alignment server for Control Hub.

Overlays the approved open-bottom trapezoid guide (aluminum profile + black mat)
derived from the 2026-12-28 18:01 reference dataset, estimates live alignment
error along each edge using OpenCV, and serves a live MJPEG preview + JSON status
API for Control Hub's "카메라 정렬" mode.

Runs inside the recorder venv (which already has cv2, numpy, pyrealsense2, fastapi,
uvicorn, PyYAML):
    python3 control_hub/scripts/cam_align.py --port 8812 --rig recorder/config/rig.yaml
"""

from __future__ import annotations

import argparse
import asyncio
import math
import signal
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import yaml
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

# Reference geometry calibrated to 2026-12-28_1801_hamin/ep_0001 (640x480 D435i cam_ext)
REF_WIDTH = 640.0
REF_HEIGHT = 480.0

# Normalized (x / 640, y / 480) vertices so the overlay scales cleanly to any 4:3 frame.
# Outer open-bottom trapezoid: BL -> TL -> TR -> BR (bottom clipped by frame)
# Middle seam: ML -> MR (boundary between aluminum profile and black mat)
REF_POINTS_NORM: dict[str, tuple[float, float]] = {
    "BL": (0.0 / REF_WIDTH, 275.8 / REF_HEIGHT),
    "TL": (72.2 / REF_WIDTH, 188.0 / REF_HEIGHT),
    "TR": (493.2 / REF_WIDTH, 181.0 / REF_HEIGHT),
    "BR": (639.0 / REF_WIDTH, 383.3 / REF_HEIGHT),
    "ML": (21.2 / REF_WIDTH, 250.0 / REF_HEIGHT),
    "MR": (534.3 / REF_WIDTH, 238.1 / REF_HEIGHT),
}

# BGR colors matching the approved inspection overlay
COLOR_OUTER = (0, 255, 255)      # yellow solid open-bottom trapezoid
COLOR_SEAM = (0, 255, 100)       # bright green dashed profile/mat seam
COLOR_FILL = (255, 220, 0)       # subtle cyan interior tint
COLOR_DETECT_OK = (80, 255, 80)
COLOR_DETECT_WARN = (0, 200, 255)
COLOR_DETECT_BAD = (70, 90, 255)

DEFAULT_REF_PATH = (
    Path(__file__).resolve().parent.parent / "src" / "control_hub" / "static" / "cam_align_ref.jpg"
)
DEFAULT_RIG_PATH = Path(__file__).resolve().parents[2] / "recorder" / "config" / "rig.yaml"


@dataclass
class OverlayConfig:
    show_guide: bool = True
    show_detected: bool = True
    show_edges: bool = False
    ghost_alpha: float = 0.0
    fill_alpha: float = 0.08

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ConfigUpdate(BaseModel):
    show_guide: bool | None = None
    show_detected: bool | None = None
    show_edges: bool | None = None
    ghost_alpha: float | None = Field(default=None, ge=0.0, le=0.75)
    fill_alpha: float | None = Field(default=None, ge=0.0, le=0.35)


def scaled_points(width: int, height: int) -> dict[str, np.ndarray]:
    """Scale reference vertices to (width, height) pixel coordinates."""
    sx, sy = float(width), float(height)
    return {
        name: np.array([nx * sx, ny * sy], dtype=np.float64)
        for name, (nx, ny) in REF_POINTS_NORM.items()
    }


def _bilinear_sample(img: np.ndarray, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """Fast bilinear sampling of a single-channel float32 image at (xs, ys)."""
    h, w = img.shape[:2]
    x0 = np.floor(xs).astype(np.int32)
    y0 = np.floor(ys).astype(np.int32)
    valid = (x0 >= 0) & (y0 >= 0) & (x0 < w - 1) & (y0 < h - 1)
    x0c = np.clip(x0, 0, w - 2)
    y0c = np.clip(y0, 0, h - 2)
    fx = xs - x0c
    fy = ys - y0c
    v00 = img[y0c, x0c]
    v10 = img[y0c, x0c + 1]
    v01 = img[y0c + 1, x0c]
    v11 = img[y0c + 1, x0c + 1]
    vals = (
        v00 * (1.0 - fx) * (1.0 - fy)
        + v10 * fx * (1.0 - fy)
        + v01 * (1.0 - fx) * fy
        + v11 * fx * fy
    )
    return np.where(valid, vals, np.nan)


def _robust_line_offsets(
    samples_t: list[float],
    samples_s: list[float],
    seg_length: float,
    inlier_px: float = 3.5,
    max_angle_deg: float = 10.0,
) -> tuple[float | None, float | None, list[int]]:
    """Robustly fit s(t) = a*t + b (offset along normal vs parameter t) using 2-pt RANSAC."""
    if len(samples_s) < 5:
        return None, None, []
    t_arr = np.asarray(samples_t, dtype=np.float64)
    s_arr = np.asarray(samples_s, dtype=np.float64)
    n = len(s_arr)
    max_slope = math.tan(math.radians(max_angle_deg)) * max(1.0, seg_length)

    # Deterministic 2-point RANSAC over well-separated pairs so occlusions
    # (cup, box, robot arm) cannot pull the line fit.
    best_inliers: np.ndarray = np.zeros(n, dtype=bool)
    best_score = -1.0
    step = max(1, n // 16)
    indices = list(range(0, n, step))
    if indices[-1] != n - 1:
        indices.append(n - 1)
    for ii, i in enumerate(indices):
        for j in indices[ii + 1 :]:
            dt = t_arr[j] - t_arr[i]
            if abs(dt) < 0.08:
                continue
            slope = (s_arr[j] - s_arr[i]) / dt
            if abs(slope) > max_slope:
                continue
            intercept = s_arr[i] - slope * t_arr[i]
            resid = np.abs(s_arr - (slope * t_arr + intercept))
            inliers = resid <= inlier_px
            count = int(inliers.sum())
            if count > best_score:
                best_score = float(count)
                best_inliers = inliers

    if best_inliers.sum() < 5:
        med = float(np.median(s_arr))
        inliers = np.abs(s_arr - med) <= inlier_px * 1.5
        if inliers.sum() < 5:
            return None, None, []
        best_inliers = inliers

    t_in = t_arr[best_inliers]
    s_in = s_arr[best_inliers]
    if np.ptp(t_in) > 0.05:
        slope, intercept = np.polyfit(t_in, s_in, 1)
        if abs(slope) > max_slope * 1.2:
            return None, None, []
    else:
        slope, intercept = 0.0, float(np.median(s_in))
    t_mid = float(np.mean(t_in))
    offset_mid = float(slope * t_mid + intercept)
    return offset_mid, float(slope), np.flatnonzero(best_inliers).tolist()


def _detect_edge_along_segment(
    gray_blur: np.ndarray,
    p0: np.ndarray,
    p1: np.ndarray,
    *,
    t_ranges: list[tuple[float, float]],
    n_samples: int,
    search_px: float,
    polarity: int,  # -1: bright->dark along normal, +1: dark->bright along normal
    min_grad: float,
    dark_ratio_max: float | None = None,
    dark_max: float | None = None,
) -> dict[str, Any]:
    """Sample perpendicular 1D profiles along p0->p1 to detect the matching physical edge.

    Normal n points 90 degrees clockwise from p0->p1 in image coordinates:
    for left-to-right segments (ML->MR, TL->TR), n points DOWN (+y).
    for top-to-bottom segments (TR->BR), n points LEFT (-x); caller interprets sign explicitly.
    """
    vec = p1 - p0
    length = float(np.linalg.norm(vec))
    if length < 1e-3:
        return {"ok": False}
    u = vec / length
    # Unit normal rotated +90 deg in image coords: (-uy, ux)
    normal = np.array([-u[1], u[0]], dtype=np.float64)

    ts: list[float] = []
    total_span = sum(max(0.0, b - a) for a, b in t_ranges)
    if total_span <= 0:
        return {"ok": False}
    for a, b in t_ranges:
        count = max(4, int(round(n_samples * (b - a) / total_span)))
        ts.extend(np.linspace(a, b, count).tolist())

    s_grid = np.arange(-search_px, search_px + 1.0, 1.0, dtype=np.float64)
    found_t: list[float] = []
    found_s: list[float] = []
    found_pts: list[tuple[float, float]] = []

    for t in ts:
        base = p0 + vec * t
        xs = base[0] + normal[0] * s_grid
        ys = base[1] + normal[1] * s_grid
        prof = _bilinear_sample(gray_blur, xs, ys)
        if np.isnan(prof).all():
            continue
        # Central difference over 4px window for crisp edge response
        if len(prof) < 11:
            continue
        diff = prof[4:] - prof[:-4]  # centered at s_grid[2:-2]
        valid_mask = ~np.isnan(diff)
        if not valid_mask.any():
            continue

        # Enforce side intensity constraints (e.g., black mat vs bright aluminum/wall)
        before = prof[:-4]  # s - 2
        after = prof[4:]    # s + 2
        # Slightly wider context 4px away from edge where available
        b_wide = np.concatenate([prof[:2], prof[:-6]]) if len(prof) >= 8 else before
        a_wide = np.concatenate([prof[6:], prof[-2:]]) if len(prof) >= 8 else after
        if polarity < 0:
            # bright -> dark along +normal
            bright_side = np.maximum(before, b_wide)
            dark_side = np.minimum(after, a_wide)
            cand = valid_mask & (diff <= -min_grad)
            if dark_ratio_max is not None:
                cand &= dark_side <= bright_side * dark_ratio_max
            if dark_max is not None:
                cand &= dark_side <= dark_max
            score = -diff
        else:
            # dark -> bright along +normal
            dark_side = np.minimum(before, b_wide)
            bright_side = np.maximum(after, a_wide)
            cand = valid_mask & (diff >= min_grad)
            if dark_ratio_max is not None:
                cand &= dark_side <= bright_side * dark_ratio_max
            if dark_max is not None:
                cand &= dark_side <= dark_max
            score = diff

        if not cand.any():
            continue
        # Prefer the strongest qualifying edge, gently biased toward smaller |s| when tied
        s_inner = s_grid[2:-2]
        weighted = np.where(cand, score - 0.12 * np.abs(s_inner), -1e9)
        idx = int(np.argmax(weighted))
        if weighted[idx] <= -1e8:
            continue
        # Parabolic sub-pixel refinement around peak
        s_peak = float(s_inner[idx])
        if 0 < idx < len(score) - 1 and np.isfinite(score[idx - 1 : idx + 2]).all():
            y1, y2, y3 = float(score[idx - 1]), float(score[idx]), float(score[idx + 1])
            denom = y1 - 2.0 * y2 + y3
            if abs(denom) > 1e-4:
                delta = np.clip(0.5 * (y1 - y3) / denom, -0.5, 0.5)
                s_peak += float(delta)

        pt = base + normal * s_peak
        found_t.append(t)
        found_s.append(s_peak)
        found_pts.append((float(pt[0]), float(pt[1])))

    offset, slope, inliers = _robust_line_offsets(found_t, found_s, length)
    if offset is None or slope is None:
        return {"ok": False, "samples": len(found_s), "total": len(ts)}

    inlier_pts = [found_pts[i] for i in inliers]
    # Angle error in degrees: atan2(ds, dt * length)
    angle_deg = math.degrees(math.atan2(slope, length))
    # Endpoints of detected fitted line segment over [min(t_in), max(t_in)]
    t_in = [found_t[i] for i in inliers]
    s_in = [found_s[i] for i in inliers]
    t_mean = float(np.mean(t_in))
    t0_f, t1_f = min(t_in), max(t_in)
    s0_f = offset + slope * (t0_f - t_mean)
    s1_f = offset + slope * (t1_f - t_mean)
    line_p0 = p0 + vec * t0_f + normal * s0_f
    line_p1 = p0 + vec * t1_f + normal * s1_f

    resid = np.abs(np.asarray(s_in) - (offset + slope * (np.asarray(t_in) - t_mean)))
    return {
        "ok": True,
        "offset_px": round(offset, 2),
        "angle_deg": round(angle_deg, 2),
        "inliers": len(inliers),
        "total": len(ts),
        "normal": (float(normal[0]), float(normal[1])),
        "line": [
            [round(float(line_p0[0]), 1), round(float(line_p0[1]), 1)],
            [round(float(line_p1[0]), 1), round(float(line_p1[1]), 1)],
        ],
        "points": [[round(x, 1), round(y, 1)] for x, y in inlier_pts],
        "residual_px": round(float(np.median(resid)), 2),
    }


def _detect_top_profile_edge(
    gray_blur: np.ndarray,
    tl: np.ndarray,
    tr: np.ndarray,
    search_px: float = 40.0,
) -> dict[str, Any]:
    """Detect the rear edge of the silver aluminum profile (TL -> TR).

    Above the profile is a uniform gray backdrop; at the rear edge of the profile
    there is a bright metallic bevel highlight immediately followed by horizontal T-slot grooves.
    """
    vec = tr - tl
    length = float(np.linalg.norm(vec))
    if length < 1e-3:
        return {"ok": False}
    u = vec / length
    normal = np.array([-u[1], u[0]], dtype=np.float64)  # points roughly down (+y)

    # Sample unobstructed regions: right of robot base and gap left of robot base
    ts = list(np.linspace(0.60, 0.92, 26)) + list(np.linspace(0.18, 0.34, 14))
    s_grid = np.arange(-search_px, search_px + 1.0, 1.0, dtype=np.float64)

    found_t: list[float] = []
    found_s: list[float] = []
    found_pts: list[tuple[float, float]] = []

    for t in ts:
        base = tl + vec * t
        xs = base[0] + normal[0] * s_grid
        ys = base[1] + normal[1] * s_grid
        prof = _bilinear_sample(gray_blur, xs, ys)
        if np.isnan(prof).any() or len(prof) < 16:
            continue
        # Backdrop sits at the top of the profile window (smooth, low gradient).
        # Scan top-to-bottom for the FIRST metallic bevel/groove step below the smooth backdrop.
        grad1 = np.abs(np.diff(prof))
        diff4 = prof[4:] - prof[:-4]
        s_inner = s_grid[2:-2]
        s_edge: float | None = None
        for idx in range(7, len(diff4) - 2):
            if abs(diff4[idx]) >= 10.0 and float(np.max(grad1[idx - 6 : idx])) <= 5.5:
                s_edge = float(s_inner[idx])
                break
        if s_edge is None:
            continue
        pt = base + normal * s_edge
        found_t.append(t)
        found_s.append(s_edge)
        found_pts.append((float(pt[0]), float(pt[1])))

    offset, slope, inliers = _robust_line_offsets(found_t, found_s, length, inlier_px=4.0)
    if offset is None or slope is None:
        return {"ok": False, "samples": len(found_s), "total": len(ts)}

    inlier_pts = [found_pts[i] for i in inliers]
    t_in = [found_t[i] for i in inliers]
    t_mean = float(np.mean(t_in))
    t0_f, t1_f = min(t_in), max(t_in)
    s0_f = offset + slope * (t0_f - t_mean)
    s1_f = offset + slope * (t1_f - t_mean)
    line_p0 = tl + vec * t0_f + normal * s0_f
    line_p1 = tl + vec * t1_f + normal * s1_f

    return {
        "ok": True,
        "offset_px": round(offset, 2),
        "angle_deg": round(math.degrees(math.atan2(slope, length)), 2),
        "inliers": len(inliers),
        "total": len(ts),
        "normal": (float(normal[0]), float(normal[1])),
        "line": [
            [round(float(line_p0[0]), 1), round(float(line_p0[1]), 1)],
            [round(float(line_p1[0]), 1), round(float(line_p1[1]), 1)],
        ],
        "points": [[round(x, 1), round(y, 1)] for x, y in inlier_pts],
    }


def analyze_alignment(frame_bgr: np.ndarray) -> dict[str, Any]:
    """Estimate live camera alignment against the approved clipped-trapezoid reference.

    Returns pixel errors along each landmark edge, overall dx/dy/roll/scale estimates,
    a 0-100 alignment score, status ("ok" | "warn" | "bad" | "unknown"), and Korean guidance.
    """
    h, w = frame_bgr.shape[:2]
    scale_ref = w / REF_WIDTH
    pts = scaled_points(w, h)
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gray_blur = cv2.GaussianBlur(gray, (5, 5), 1.0)

    # Adapt contrast thresholds to overall scene brightness (works in dim & bright lighting)
    p90 = float(np.percentile(gray_blur, 90))
    p10 = float(np.percentile(gray_blur, 10))
    span = max(35.0, p90 - p10)
    dark_cap = min(85.0, p10 + 0.38 * span)

    # 1. Aluminum profile <-> black mat horizontal seam (ML -> MR): normal points DOWN (+y)
    # Bright silver profile above -> dark black mat below
    seam = _detect_edge_along_segment(
        gray_blur,
        pts["ML"],
        pts["MR"],
        t_ranges=[(0.08, 0.90)],
        n_samples=64,
        search_px=55.0 * scale_ref,
        polarity=-1,
        min_grad=max(14.0, 0.16 * span),
        dark_ratio_max=0.68,
        dark_max=dark_cap,
    )

    # 2. Right black mat edge defined BR -> TR (up-left) so normal points RIGHT-UP
    # (out of black mat into bright wall: dark->bright, polarity +1).
    # Positive offset along +normal means the live right edge shifted outward/right (+dx > 0).
    right = _detect_edge_along_segment(
        gray_blur,
        pts["BR"],
        pts["TR"],
        t_ranges=[(0.05, 0.56)],  # y ~ 268..373 (pure black mat edge below the clip)
        n_samples=44,
        search_px=60.0 * scale_ref,
        polarity=+1,
        min_grad=max(12.0, 0.13 * span),
        dark_ratio_max=0.72,
        dark_max=dark_cap,
    )

    # 3. Left edge (BL -> TL): segment runs UP-RIGHT (dx>0, dy<0) -> u=(+0.63, -0.77) ->
    # normal=(-uy, ux)=(+0.77, +0.63) points RIGHT-DOWN (into the mat!).
    # Along +normal: bright background -> dark mat (polarity -1).
    # Positive offset along +normal means live left edge is shifted RIGHT/INWARD (+dx > 0).
    left = _detect_edge_along_segment(
        gray_blur,
        pts["BL"],
        pts["TL"],
        t_ranges=[(0.04, 0.28)],  # black mat left edge (BL -> ML)
        n_samples=24,
        search_px=45.0 * scale_ref,
        polarity=-1,
        min_grad=max(12.0, 0.13 * span),
        dark_ratio_max=0.72,
        dark_max=dark_cap,
    )
    # Fallback to left aluminum profile outer edge only when lower-left mat edge is occluded/clipped
    if not left.get("ok"):
        left = _detect_edge_along_segment(
            gray_blur,
            pts["BL"],
            pts["TL"],
            t_ranges=[(0.36, 0.88)],
            n_samples=32,
            search_px=45.0 * scale_ref,
            polarity=-1,
            min_grad=max(10.0, 0.08 * span),
        )

    # 4. Top rear edge of aluminum profile (TL -> TR): normal points DOWN (+y)
    top = _detect_top_profile_edge(gray_blur, pts["TL"], pts["TR"], search_px=40.0 * scale_ref)

    # Convert perpendicular offsets to intuitive image-plane shifts (in 640x480 equivalent px):
    # - dy_px > 0: live table appears LOWER than guide -> operator tilts/moves camera DOWN
    # - dx_px > 0: live table appears RIGHT of guide -> operator pans/moves camera RIGHT
    # - roll_deg > 0: live table tilts CLOCKWISE vs guide -> operator rotates camera CLOCKWISE
    # - width_px > 0: live table appears WIDER than guide -> camera is too close, move BACK
    dy_px: float | None = None
    if seam.get("ok"):
        dy_px = float(seam["offset_px"]) / scale_ref
    elif top.get("ok"):
        dy_px = float(top["offset_px"]) / scale_ref

    # Project left/right perpendicular offsets onto horizontal shift at the same y:
    # dn = nx * dx + ny * dy  =>  dx = (dn - ny * dy) / nx.
    dy_est = (dy_px or 0.0) * scale_ref
    dx_left: float | None = None
    if left.get("ok"):
        nx, ny = left["normal"]
        if abs(nx) > 0.2:
            dx_left = ((float(left["offset_px"]) - ny * dy_est) / nx) / scale_ref

    dx_right: float | None = None
    if right.get("ok"):
        nx, ny = right["normal"]
        if abs(nx) > 0.2:
            dx_right = ((float(right["offset_px"]) - ny * dy_est) / nx) / scale_ref

    dx_px: float | None = None
    width_px: float | None = None
    if dx_left is not None and dx_right is not None:
        dx_px = 0.5 * (dx_left + dx_right)
        width_px = dx_right - dx_left  # positive => wider (too close)
    elif dx_right is not None:
        dx_px = dx_right
    elif dx_left is not None:
        dx_px = dx_left

    roll_deg: float | None = None
    if seam.get("ok"):
        roll_deg = float(seam["angle_deg"])
    elif top.get("ok"):
        roll_deg = float(top["angle_deg"])

    # Compute overall alignment score (0..100) and status
    detected_count = sum(1 for e in (seam, right, left, top) if e.get("ok"))
    if not seam.get("ok") and not right.get("ok"):
        return {
            "status": "unknown",
            "score": 0,
            "detected_edges": detected_count,
            "dx_px": None,
            "dy_px": None,
            "roll_deg": None,
            "width_px": None,
            "guidance": [
                "테이블·검은 매트 경계를 찾지 못했습니다. 카메라 방향과 조명을 확인하세요."
            ],
            "edges": {"seam": seam, "right": right, "left": left, "top": top},
        }

    # Combine normalized error magnitudes
    err_terms: list[float] = []
    if dx_px is not None:
        err_terms.append(abs(dx_px))
    if dy_px is not None:
        err_terms.append(abs(dy_px))
    if roll_deg is not None:
        err_terms.append(abs(roll_deg) * 6.0)  # 1 deg ~ 6 px equivalent penalty
    if width_px is not None:
        err_terms.append(abs(width_px) * 0.4)

    max_err = max(err_terms) if err_terms else 0.0
    rms_err = math.sqrt(sum(e * e for e in err_terms) / max(1, len(err_terms)))
    # Smooth exponential-like score: 0px -> 100%, 4px -> ~91%, 10px -> ~74%, 25px -> ~35%
    score = int(round(max(0.0, min(100.0, 100.0 * math.exp(-rms_err / 24.0)))))

    ok_xy = (dx_px is None or abs(dx_px) <= 5.0) and (dy_px is None or abs(dy_px) <= 5.0)
    ok_roll = roll_deg is None or abs(roll_deg) <= 0.8
    ok_width = width_px is None or abs(width_px) <= 12.0

    if ok_xy and ok_roll and ok_width and detected_count >= 2:
        status = "ok"
    elif max_err <= 16.0:
        status = "warn"
    else:
        status = "bad"

    guidance: list[str] = []
    if status == "ok":
        guidance.append("정렬 완료 — 기준 구도와 잘 맞습니다")
    else:
        if dx_px is not None and abs(dx_px) > 5.0:
            direction = "오른쪽" if dx_px > 0 else "왼쪽"
            guidance.append(f"카메라를 {direction}으로 이동/회전 ({abs(dx_px):.1f} px)")
        if dy_px is not None and abs(dy_px) > 5.0:
            direction = "아래로 숙이기" if dy_px > 0 else "위로 들기"
            guidance.append(f"카메라를 {direction} ({abs(dy_px):.1f} px)")
        if roll_deg is not None and abs(roll_deg) > 0.8:
            direction = "시계 방향" if roll_deg > 0 else "반시계 방향"
            guidance.append(f"수평 맞추기: {direction} {abs(roll_deg):.1f}°")
        if width_px is not None and abs(width_px) > 12.0:
            direction = "뒤로 (멀리)" if width_px > 0 else "앞으로 (가까이)"
            guidance.append(f"거리 조정: 카메라를 {direction} (폭 차이 {abs(width_px):.0f} px)")
        if not guidance:
            guidance.append("미세 조정 후 기준선에 맞춰 주세요")

    return {
        "status": status,
        "score": score,
        "detected_edges": detected_count,
        "dx_px": None if dx_px is None else round(dx_px, 1),
        "dy_px": None if dy_px is None else round(dy_px, 1),
        "roll_deg": None if roll_deg is None else round(roll_deg, 2),
        "width_px": None if width_px is None else round(width_px, 1),
        "guidance": guidance,
        "edges": {"seam": seam, "right": right, "left": left, "top": top},
    }


def _draw_dashed_line(
    img: np.ndarray,
    p0: np.ndarray,
    p1: np.ndarray,
    color: tuple[int, int, int],
    thickness: int = 2,
    dash_px: float = 12.0,
) -> None:
    dist = float(np.linalg.norm(p1 - p0))
    n_seg = max(2, int(dist / dash_px))
    for i in range(0, n_seg, 2):
        t0 = i / n_seg
        t1 = min((i + 1.2) / n_seg, 1.0)
        q0 = tuple(np.round(p0 + (p1 - p0) * t0).astype(int))
        q1 = tuple(np.round(p0 + (p1 - p0) * t1).astype(int))
        cv2.line(img, q0, q1, color, thickness, cv2.LINE_AA)


def render_overlay(
    frame_bgr: np.ndarray,
    cfg: OverlayConfig,
    ref_bgr: np.ndarray | None = None,
    metrics: dict[str, Any] | None = None,
) -> np.ndarray:
    """Render the approved clipped-trapezoid alignment overlay onto a BGR frame."""
    h, w = frame_bgr.shape[:2]
    out = frame_bgr.copy()

    # Optional Canny edge highlight mode (for high-contrast manual inspection)
    if cfg.show_edges:
        gray = cv2.cvtColor(out, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(cv2.GaussianBlur(gray, (5, 5), 1.0), 40, 120)
        darkened = (out.astype(np.float32) * 0.45).astype(np.uint8)
        darkened[edges > 0] = (255, 255, 255)
        out = darkened

    # Optional translucent reference ghost frame blend
    if cfg.ghost_alpha > 0.005 and ref_bgr is not None:
        ref = ref_bgr
        if ref.shape[:2] != (h, w):
            ref = cv2.resize(ref, (w, h), interpolation=cv2.INTER_AREA)
        alpha = float(np.clip(cfg.ghost_alpha, 0.0, 0.75))
        out = cv2.addWeighted(ref, alpha, out, 1.0 - alpha, 0.0)

    pts = scaled_points(w, h)

    if cfg.show_guide:
        # 1. Subtle translucent cyan tint inside clipped trapezoid (open at bottom/frame edges)
        if cfg.fill_alpha > 0.001:
            fill_layer = out.copy()
            poly_all = np.array(
                [
                    [0, h - 1],
                    np.round(pts["BL"]).astype(int),
                    np.round(pts["TL"]).astype(int),
                    np.round(pts["TR"]).astype(int),
                    np.round(pts["BR"]).astype(int),
                    [w - 1, h - 1],
                ],
                dtype=np.int32,
            )
            cv2.fillPoly(fill_layer, [poly_all], COLOR_FILL)
            fa = float(np.clip(cfg.fill_alpha, 0.0, 0.35))
            out = cv2.addWeighted(fill_layer, fa, out, 1.0 - fa, 0.0)

        # 2. Aluminum profile <-> black mat horizontal seam (bright green dashed line)
        _draw_dashed_line(out, pts["ML"], pts["MR"], COLOR_SEAM, thickness=2, dash_px=12.0)

        # 3. Outer open-bottom trapezoid contour (BL -> TL -> TR -> BR, NO bottom edge)
        pts_outer = np.array(
            [
                np.round(pts["BL"]).astype(int),
                np.round(pts["TL"]).astype(int),
                np.round(pts["TR"]).astype(int),
                np.round(pts["BR"]).astype(int),
            ],
            dtype=np.int32,
        )
        cv2.polylines(
            out, [pts_outer], isClosed=False, color=COLOR_OUTER, thickness=2, lineType=cv2.LINE_AA
        )

        # 4. Small crisp corner rings at TL, TR, ML, MR
        for name, color in (
            ("TL", COLOR_OUTER),
            ("TR", COLOR_OUTER),
            ("ML", COLOR_SEAM),
            ("MR", COLOR_SEAM),
        ):
            cx, cy = int(round(pts[name][0])), int(round(pts[name][1]))
            cv2.circle(out, (cx, cy), 4, color, 1, cv2.LINE_AA)

    # Optional detected live edges overlay (shows where the real table edge sits)
    if cfg.show_detected and metrics is not None:
        edges_map = metrics.get("edges") or {}
        for edge in edges_map.values():
            if not edge.get("ok") or "line" not in edge:
                continue
            off = abs(float(edge.get("offset_px", 0.0)))
            color = (
                COLOR_DETECT_OK
                if off <= 5.0
                else COLOR_DETECT_WARN
                if off <= 14.0
                else COLOR_DETECT_BAD
            )
            p0 = tuple(int(round(v)) for v in edge["line"][0])
            p1 = tuple(int(round(v)) for v in edge["line"][1])
            cv2.line(out, p0, p1, color, 2, cv2.LINE_AA)

    return out


def load_cam_ext_config(rig_path: Path | None) -> dict[str, Any]:
    """Read cam_ext parameters from recorder rig.yaml if available."""
    defaults = {
        "serial": "",
        "width": 640,
        "height": 480,
        "fps": 30,
        "rotation_deg": 0,
        "exposure_us": 0,
    }
    if rig_path is None or not rig_path.is_file():
        return defaults
    try:
        raw = yaml.safe_load(rig_path.read_text(encoding="utf-8")) or {}
        cam = (raw.get("streams") or {}).get("cam_ext") or {}
        for key in defaults:
            if key in cam and cam[key] is not None:
                defaults[key] = cam[key]
        defaults["serial"] = str(defaults["serial"] or "")
    except Exception as exc:  # noqa: BLE001
        print(f"[cam-align] failed reading {rig_path}: {exc}", flush=True)
    return defaults


def _rotate_bgr(image: np.ndarray, rotation_deg: int) -> np.ndarray:
    deg = rotation_deg % 360
    if deg == 90:
        return cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE)
    if deg == 180:
        return cv2.rotate(image, cv2.ROTATE_180)
    if deg == 270:
        return cv2.rotate(image, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return image


class FrameProvider:
    """Background frame reader supporting RealSense D435i, static image, or synthetic fake."""

    def __init__(
        self,
        source: str,
        cam_cfg: dict[str, Any],
        image_path: Path | None = None,
        ref_bgr: np.ndarray | None = None,
    ) -> None:
        self.source = source
        self.cam_cfg = cam_cfg
        self.image_path = image_path
        self.ref_bgr = ref_bgr
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._frame: np.ndarray | None = None
        self._seq = 0
        self._ts = 0.0
        self._fps = 0.0
        self._error: str | None = None
        self._camera_info: dict[str, Any] = {
            "source": source,
            "serial": cam_cfg.get("serial", ""),
            "model": "",
            "width": int(cam_cfg.get("width", 640)),
            "height": int(cam_cfg.get("height", 480)),
        }
        self._metrics: dict[str, Any] | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="cam-align-reader", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def latest(self) -> tuple[int, np.ndarray | None, dict[str, Any] | None]:
        with self._lock:
            frame = None if self._frame is None else self._frame.copy()
            metrics = self._metrics
            return self._seq, frame, metrics

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": self._frame is not None and self._error is None,
                "seq": self._seq,
                "fps": round(self._fps, 1),
                "error": self._error,
                "camera": dict(self._camera_info),
                "alignment": self._metrics,
                "updated_at": self._ts,
            }

    def _publish(self, frame: np.ndarray, info_update: dict[str, Any] | None = None) -> None:
        now = time.monotonic()
        metrics = analyze_alignment(frame)
        with self._lock:
            dt = now - self._ts if self._ts > 0 else 0.0
            if 0.001 < dt < 5.0:
                inst = 1.0 / dt
                self._fps = inst if self._fps <= 0 else 0.8 * self._fps + 0.2 * inst
            self._frame = frame
            self._metrics = metrics
            self._seq += 1
            self._ts = now
            self._error = None
            if info_update:
                self._camera_info.update(info_update)
            self._camera_info["width"] = int(frame.shape[1])
            self._camera_info["height"] = int(frame.shape[0])

    def _set_error(self, message: str) -> None:
        with self._lock:
            self._error = message

    def _run(self) -> None:
        if self.source == "image":
            self._run_image()
        elif self.source == "fake":
            self._run_fake()
        else:
            self._run_realsense()

    def _run_image(self) -> None:
        src_path = self.image_path or DEFAULT_REF_PATH
        img = cv2.imread(str(src_path))
        if img is None:
            self._set_error(f"이미지를 읽을 수 없습니다: {src_path}")
            return
        self._publish(img, {"model": f"Static image ({src_path.name})", "serial": "static"})
        while not self._stop.wait(0.25):
            # Re-publish periodically so stream/fps stays alive
            self._publish(img)

    def _run_fake(self) -> None:
        base = self.ref_bgr
        if base is None:
            base = np.full((480, 640, 3), 150, dtype=np.uint8)
        t0 = time.monotonic()
        while not self._stop.is_set():
            # Gentle synthetic breathing motion to demonstrate live metrics in fake mode
            phase = time.monotonic() - t0
            dx = 3.0 * math.sin(phase * 0.7)
            dy = 2.0 * math.cos(phase * 0.5)
            mat = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy]], dtype=np.float32)
            shifted = cv2.warpAffine(
                base, mat, (base.shape[1], base.shape[0]), borderMode=cv2.BORDER_REPLICATE
            )
            self._publish(shifted, {"model": "Fake D435i (simulation)", "serial": "fake-d435i"})
            self._stop.wait(1.0 / 15.0)

    def _run_realsense(self) -> None:
        try:
            import pyrealsense2 as rs
        except ImportError as exc:
            self._set_error(f"pyrealsense2 를 불러오지 못했습니다: {exc}")
            return

        serial = str(self.cam_cfg.get("serial") or "")
        width = int(self.cam_cfg.get("width", 640))
        height = int(self.cam_cfg.get("height", 480))
        fps = int(self.cam_cfg.get("fps", 30))
        rotation = int(self.cam_cfg.get("rotation_deg", 0))
        exposure_us = int(self.cam_cfg.get("exposure_us", 0))

        while not self._stop.is_set():
            pipeline = None
            try:
                devices = list(rs.context().query_devices())
                if serial:
                    serials = {
                        dev.get_info(rs.camera_info.serial_number)
                        for dev in devices
                        if dev.supports(rs.camera_info.serial_number)
                    }
                    if serial not in serials:
                        self._set_error(f"D435i (serial {serial}) 가 연결되어 있지 않습니다")
                        self._stop.wait(1.5)
                        continue
                elif not devices:
                    self._set_error("연결된 RealSense 카메라가 없습니다")
                    self._stop.wait(1.5)
                    continue

                pipeline = rs.pipeline()
                rs_cfg = rs.config()
                if serial:
                    rs_cfg.enable_device(serial)
                rs_cfg.enable_stream(rs.stream.color, width, height, rs.format.bgr8, fps)
                profile = pipeline.start(rs_cfg)
                dev = profile.get_device()
                cam_info = {
                    "serial": dev.get_info(rs.camera_info.serial_number)
                    if dev.supports(rs.camera_info.serial_number)
                    else serial,
                    "model": dev.get_info(rs.camera_info.name)
                    if dev.supports(rs.camera_info.name)
                    else "RealSense D435i",
                    "usb": dev.get_info(rs.camera_info.usb_type_descriptor)
                    if dev.supports(rs.camera_info.usb_type_descriptor)
                    else "",
                }
                if exposure_us > 0:
                    for sensor in dev.query_sensors():
                        if sensor.supports(rs.option.enable_auto_exposure) and sensor.supports(
                            rs.option.exposure
                        ):
                            sensor.set_option(rs.option.enable_auto_exposure, 0)
                            sensor.set_option(rs.option.exposure, float(exposure_us))

                print(
                    f"[cam-align] opened {cam_info['model']} (serial {cam_info['serial']}, "
                    f"{width}x{height}@{fps})",
                    flush=True,
                )

                while not self._stop.is_set():
                    frames = pipeline.wait_for_frames(1500)
                    color = frames.get_color_frame()
                    if not color:
                        continue
                    bgr = np.asanyarray(color.get_data()).copy()
                    if rotation:
                        bgr = _rotate_bgr(bgr, rotation)
                    self._publish(bgr, cam_info)
            except Exception as exc:  # noqa: BLE001
                self._set_error(f"카메라 열기/읽기 실패: {exc}")
                print(f"[cam-align] error: {exc}", flush=True)
                self._stop.wait(2.0)
            finally:
                if pipeline is not None:
                    try:
                        pipeline.stop()
                    except Exception:  # noqa: BLE001
                        pass


def create_app(
    provider: FrameProvider,
    ref_bgr: np.ndarray | None = None,
    stream_hz: float = 15.0,
) -> FastAPI:
    cfg_lock = threading.Lock()
    overlay_cfg = OverlayConfig()

    app = FastAPI(title="Control Hub Camera Alignment", docs_url=None, redoc_url=None)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )
    app.state.provider = provider
    app.state.overlay_cfg = overlay_cfg

    def get_cfg() -> OverlayConfig:
        with cfg_lock:
            return OverlayConfig(**overlay_cfg.to_dict())

    def encode_frame(raw: bool = False) -> bytes | None:
        _, frame, metrics = provider.latest()
        if frame is None:
            return None
        vis = frame if raw else render_overlay(frame, get_cfg(), ref_bgr=ref_bgr, metrics=metrics)
        ok, buf = cv2.imencode(".jpg", vis, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        return buf.tobytes() if ok else None

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        st = provider.status()
        return {"ok": True, "camera_ok": st["ok"], "error": st["error"]}

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        st = provider.status()
        st["config"] = get_cfg().to_dict()
        st["has_reference"] = ref_bgr is not None
        st["reference_points"] = {
            k: [round(nx * REF_WIDTH, 1), round(ny * REF_HEIGHT, 1)]
            for k, (nx, ny) in REF_POINTS_NORM.items()
        }
        return st

    @app.post("/api/config")
    def api_config(body: ConfigUpdate) -> dict[str, Any]:
        with cfg_lock:
            for field in ("show_guide", "show_detected", "show_edges", "ghost_alpha", "fill_alpha"):
                val = getattr(body, field)
                if val is not None:
                    setattr(overlay_cfg, field, val)
            return {"ok": True, "config": overlay_cfg.to_dict()}

    @app.get("/snapshot.jpg")
    def snapshot(raw: bool = False) -> Response:
        data = encode_frame(raw=raw)
        if data is None:
            raise HTTPException(503, "아직 카메라 프레임이 없습니다")
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        period = 1.0 / max(1.0, stream_hz)

        async def frames() -> Any:
            last_seq = -1
            last_cfg_sig = ""
            while True:
                cfg_now = get_cfg()
                cfg_sig = str(cfg_now.to_dict())
                seq, frame, metrics = provider.latest()
                if frame is not None and (seq != last_seq or cfg_sig != last_cfg_sig):
                    last_seq = seq
                    last_cfg_sig = cfg_sig
                    vis = await asyncio.to_thread(render_overlay, frame, cfg_now, ref_bgr, metrics)
                    ok, buf = await asyncio.to_thread(
                        cv2.imencode, ".jpg", vis, [int(cv2.IMWRITE_JPEG_QUALITY), 82]
                    )
                    if ok:
                        yield (
                            b"--frame\r\nContent-Type: image/jpeg\r\n\r\n"
                            + buf.tobytes()
                            + b"\r\n"
                        )
                await asyncio.sleep(period)

        return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame")

    @app.get("/")
    def root() -> HTMLResponse:
        return HTMLResponse(
            "<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
            "<title>D435i 카메라 정렬</title>"
            "<style>body{margin:0;background:#111;color:#eee;font:14px system-ui;"
            "display:grid;place-items:center;min-height:100vh}"
            "img{max-width:100%;height:auto;border-radius:8px}</style></head>"
            "<body><img src='/stream' alt='D435i camera alignment'></body></html>"
        )

    return app


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="D435i OpenCV camera alignment server for Control Hub"
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8812, help="Bind port (default: 8812)")
    parser.add_argument(
        "--rig", type=Path, default=DEFAULT_RIG_PATH, help="Path to recorder rig.yaml"
    )
    parser.add_argument("--serial", default="", help="Override RealSense serial")
    parser.add_argument("--ref", type=Path, default=DEFAULT_REF_PATH, help="Reference JPEG path")
    parser.add_argument(
        "--source",
        choices=("realsense", "fake", "image"),
        default="realsense",
        help="Frame source (default: realsense)",
    )
    parser.add_argument(
        "--image", type=Path, default=None, help="Static image path for --source image"
    )
    parser.add_argument("--fps", type=float, default=15.0, help="MJPEG stream preview Hz")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    args = parse_args(argv)
    cam_cfg = load_cam_ext_config(args.rig)
    if args.serial:
        cam_cfg["serial"] = args.serial

    ref_bgr = cv2.imread(str(args.ref)) if args.ref and args.ref.is_file() else None
    provider = FrameProvider(args.source, cam_cfg, image_path=args.image, ref_bgr=ref_bgr)
    provider.start()
    app = create_app(provider, ref_bgr=ref_bgr, stream_hz=args.fps)

    def _handle_signal(_signum: int, _frame: Any) -> None:
        provider.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_signal)

    print(
        f"[cam-align] READY on http://{args.host}:{args.port} (source={args.source}, "
        f"serial={cam_cfg.get('serial') or 'auto'})",
        flush=True,
    )
    try:
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            log_level="warning",
            timeout_graceful_shutdown=2,
        )
    finally:
        provider.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
