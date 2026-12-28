"""Fingertip grasps of small standard objects with the measured motors: the precision side of grasp_bench.py.

The hand goes from open to a recorded pinch. The arm is not simulated, so the object is put where the
operator would bring the hand: between the tactile faces of thumb and finger(s) at the moment the opening of
THIS method's hand passes the object's width + 8 mm, then shifted up to 5 mm sideways and turned up to 10 deg
(same draw for every method). From then on it is free, on dry friction, and grasp_bench.run does the rest:
stop at ``SQUEEZE_N``, hold, lift, six pulls with the object's weight.

  good   thumb and every finger of the pinch press with their FINGERTIP SENSOR, and all six pulls hold
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget.manus_leap import human_tip
from leap_teleop.sim import grasp_bench as gb
from leap_teleop.sim.glove_recording import GloveRecording
from leap_teleop.sim.pinch_paths import faces

SQUEEZE_N = 3.0
AHEAD_MM, SHIFT_MM, TILT_DEG = 8.0, 5.0, 10.0
# Half sizes along (pinch axis, 2 others), m: the printed blocks 10/30/50 x 40 x 25 mm and the 25 mm cylinder.
OBJECTS = {"block10": (0.005, 0.020, 0.0125), "block30": (0.015, 0.020, 0.0125),
           "block50": (0.025, 0.020, 0.0125), "cyl25": (0.0125, 0.0175, 0.0125)}


def pinch_clips(rec, fingers, open_hand, n: int = 3, over_mm: float = 6.0, seconds: float = 2.5,
                hold_s: float = 0.5) -> list[GloveRecording]:
    """``n`` closings to the pinches held in ``rec``, spread over its length. Most takes are one long pinch,
    so the way there is the operator's open hand blended into the held one (grasp_bench.from_open); the
    pinch itself, with all its small finger motion, is recorded."""
    d = np.array([np.mean([1000 * np.linalg.norm(h.point("thumb_tip") - human_tip(h, f)) for f in fingers])
                  for h in rec.hands])
    near = d < d.min() + over_mm
    length = round(hold_s / float(np.median(np.diff(rec.t))))
    starts = [i for i in range(len(d) - length) if near[i:i + length].all()]
    out = []
    for i in (np.array(starts)[np.linspace(0, len(starts) - 1, n).astype(int)] if starts else []):
        part = replace(rec, name=f"{rec.name[-3:]}_{rec.t[i]:.1f}", t=rec.t[i:i + length] - rec.t[i],
                       hands=rec.hands[i:i + length])
        out.append(gb.from_open(part, open_hand, seconds))
    return out


def real_closings(rec, fingers, open_mm: float = 40.0, near_mm: float = 16.0, within_s: float = 4.0,
                  after_s: float = 0.5, slower: float = 3.0) -> list[GloveRecording]:
    """Every recorded closing of the thumb onto ``fingers`` (or onto the first of them), played ``slower``
    times slower: these takes pinch air (median 0.23 s for 30 to 90 % of the way); around objects the same
    operator takes 0.71 s (2026-12-24)."""
    d = np.array([np.mean([1000 * np.linalg.norm(h.point("thumb_tip") - human_tip(h, f)) for f in fingers])
                  for h in rec.hands])
    out, i = [], 0
    while i < len(d):
        if d[i] <= near_mm:
            before = np.flatnonzero((d[:i] > open_mm) & (rec.t[:i] > rec.t[i] - within_s))
            end = int(np.searchsorted(rec.t, rec.t[i] + after_s))
            if len(before) and end < len(d) and np.median(d[i:end]) < near_mm + 4.0:
                a = max(int(np.flatnonzero((d[:i] > min(d[max(i - 240, 0):i].max(), 90.0) - 1.0))[-1]), 0)
                out.append(replace(rec, name=f"{rec.name[-3:]}r{rec.t[i]:.1f}", t=slower * (rec.t[a:end] - rec.t[a]), hands=rec.hands[a:end]))
            later = np.flatnonzero(d[i:] > open_mm)
            if not len(later):
                break
            i += int(later[0])
        i += 1
    return out


def draw(seed: int, name: str) -> gb.Trial:
    """``along_mm``/``across_mm``: sideways shift; ``yaw_deg``/``roll_deg``: tilt about the two other axes."""
    r = np.random.default_rng(seed)
    shift = r.uniform(-SHIFT_MM, SHIFT_MM, 2)
    tilt = r.uniform(-TILT_DEG, TILT_DEG, 2)
    return gb.Trial("cylinder" if name.startswith("cyl") else "box", OBJECTS[name], float(r.uniform(0.03, 0.10)),
                    float(r.uniform(0.5, 1.0)), 0.0, *map(float, shift), *map(float, tilt), float(r.uniform(0.1, 0.3)))


def _quat(rot: np.ndarray) -> tuple:
    import mujoco

    q = np.zeros(4)
    mujoco.mju_mat2Quat(q, np.asarray(rot, dtype=float).ravel())
    return tuple(q)


def place(rec, operator, method: str, trial: gb.Trial, fingers):
    """(trial with its orientation, position): between the faces, as the docstring says."""
    s = gb.BenchSession(rec, operator, method)
    chain, gaps = load_chain(LEAP_URDF), []
    for t in np.arange(0.0, rec.t[-1] + 0.3, 0.02):  # the hand alone, with its motors
        s.at = min(float(t), float(rec.t[-1]))
        s.tick(float(t))
        q = np.degrees(s.data.qpos[s.info.leap_qadr]) - s.cfg.urdf_offset_deg
        f = faces(s.cfg, chain, q, (*fingers, "thumb"))
        a = np.mean([f[k][0] for k in fingers], axis=0)
        gaps.append((1000 * np.linalg.norm(f["thumb"][0] - a), a, f["thumb"][0]))
        if gaps[-1][0] <= 2000 * trial.size[0] + AHEAD_MM:
            break
    _, a, b = min(gaps, key=lambda g: g[0])
    x = (b - a) / np.linalg.norm(b - a)
    y = np.cross([0.0, 0.0, 1.0], x)
    y /= np.linalg.norm(y)
    base = np.column_stack((x, y, np.cross(x, y)))
    turn = gb._rotate(np.array([0.0, 1.0, 0.0]), trial.yaw_deg) @ gb._rotate(np.array([0.0, 0.0, 1.0]), trial.roll_deg)
    pos = (a + b) / 2 + base[:, 1:] @ (np.array([trial.along_mm, trial.across_mm]) / 1000)
    return replace(trial, quat=_quat(base @ turn)), pos


def run(rec, operator, method: str, name: str, seed: int, fingers, **kw) -> dict:
    trial = draw(seed, name)
    placed, pos = place(rec, operator, method, trial, fingers)
    r = gb.run(rec, operator, method, placed, placement=pos, squeeze_n=SQUEEZE_N, more_max=1e-6, **kw)
    need = [gb.SENSORS.index(f"{d}_tip") for d in ("thumb", *fingers)]
    r.update(object=name, seed=seed, fingers=list(fingers), sensed=bool(all(r["on"][i] for i in need)))
    r["good"] = r["sensed"] and r["held"] == 6
    return r
