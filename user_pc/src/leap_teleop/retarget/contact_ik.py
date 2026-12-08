"""Contact retargeter (experimental, sim only for now): affine when apart, thumb + index IK near a pinch.

Why (docs/simulation/leap_retarget_sim.md, 12/02 diagnosis): the production thumb IK chases
"human CMC->tip x index scale", which lands ~110 mm off because the LEAP thumb is not a scaled
human thumb, solves the thumb alone while the index is fixed by angle, and gets stuck in flipped
branches. Here, as in DexPilot / 2506.09384 / HandITL / ViHaTeleop:

  Gate  w = ramp(d: FAR_MM -> D0_MM) * ramp(r: R1 -> R0),  r = d / |index tip - index MCP|
        (d = human thumb-index tip distance; the r gate keeps fist / power / key pinch affine)
  w = 0: the affine command, unchanged.
  w > 0: thumb joints 12-15 + index flexion 1-3 solved together for

    min  |(p_T - p_I) - g(d) u + press(d) n_I|^2            relative vector (DexPilot), cm
       + lam_pad max(0, cos(FACING_OK) + n_T . n_I)^2        sensor faces turned toward each other
       + 0.3 |q_I - q_I,aff|^2 + 0.02 |q_T - q_T,aff|^2 + 0.05 |q - q_prev|^2

    and the joints are blended:  q = q_aff + w (q* - q_aff)   (continuous in w: no jumps).

  p, n = pad point / outward normal of each Paxini tip sensor (taxel centroid, -x face);
  u = operator's thumb-from-index direction in the LEAP palm frame;
  g(d) = 0 below D0_MM, s*d*(d - D0)/(D1 - D0) up to D1_MM, s*d beyond (continuous, 2506.09384);
  press(d) = PRESS_MM at d <= PRESS_FULL_MM .. 0 at D0_MM (a real squeeze, also with ~13 mm
  glove error). Thumb and index kept in natural boxes; on entering, also seeded from a pinch pose.

Sim result (fake hand, V7, docs/simulation/leap_retarget_sim.md): pinch_index loads both the
thumb and index tip sensors (~1.8 N each); fist / power unchanged from affine.

The chain should be the hand that is driven (leap_v7 for our hand). Middle/ring pinches need
their fingertip keypoints, which HumanHand does not carry yet.
"""

from __future__ import annotations

import numpy as np

from leap_teleop.filters import OneEuroFilter
from leap_teleop.kinematics import Chain, least_squares
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter, human_palm_basis
from leap_teleop.types import Reading

THUMB = slice(12, 16)
INDEX_FLEX = slice(1, 4)
THUMB_NAMES, INDEX_NAMES = ("12", "13", "14", "15"), ("1", "2", "3")
FAR_MM, D0_MM, D1_MM = 70.0, 20.0, 50.0
PRESS_FULL_MM = 10.0  # full squeeze at or below this human tip distance (glove error ~13 mm)
# Tip-pinch gate: r = d(thumb tip, index tip) / d(index tip, index MCP). Fake hand: pinch 0,
# tripod 0.2, power 0.57, key pinch 0.7, fist 0.9 -- the thumb at the index tip vs wrapped round
# the finger. Full weight below R0, none above R1; fist/power/key pinch stay affine.
R0, R1 = 0.25, 0.45
LAM_PAD = 6.0  # 10 deg beyond the allowance ~ 2 mm of tip error
# The V7 tip sensors are domes and the LEAP thumb cannot bring its sensor face parallel to the
# index's in a natural pose (best ~28 deg, only with joint 15 at -58 deg; MuJoCo search), so the
# facing term is a hinge: only an angle between the two -x faces beyond this is penalised.
FACING_OK_DEG = 60.0
NATURAL_LO = np.radians([-20.0, -27.0, -20.0, -30.0])
NATURAL_HI = np.radians([120.0, 100.0, 109.0, 108.0])
# Index flexion 1-3 kept curled: the DIP may not straighten or hyperextend, so contact lands on
# the fingertip sensor rather than a straight finger's pad (what we want for tactile).
INDEX_LO = np.radians([-10.0, 0.0, 15.0])
PRESS_MM = 6.0  # at d = 0 the thumb pad aims this far into the index pad: a real squeeze
PINCH_SEED_THUMB = np.radians([28.0, 59.0, 51.0, 47.0])  # a contact pose found on the URDF
# Pad contact points and outward pad normals in the distal link frames: the centroid of the
# Paxini tip sensor's taxels (assets/leap_v7/sensors.json, index_tip / thumb_tip). The tip-head
# links sit on the finger centre line, so making those meet drives the fingers into each other
# and they collide edge-first; making the pad surfaces meet gives a pad-to-pad pinch.
PAD_POINT = {"fingertip": np.array([-6.7, -39.2, 14.2]) / 1000,
             "thumb_fingertip": np.array([-12.8, -52.3, -14.4]) / 1000}
PAD_NORMAL = np.array([-1.0, 0.0, 0.0])  # taxels lie on the -x face of both distal links
CM = 100.0
ITERATIONS = 15


class ContactRetargeter:
    def __init__(self, cfg, calibration, fist_pose, chain: Chain) -> None:
        self.base = ManusLeapRetargeter(cfg, calibration, fist_pose, chain, "affine")
        self.chain = chain
        self.cfg = cfg
        self.scale = calibration.scale
        lo_t, hi_t = chain.limits(THUMB_NAMES)
        lo_i, hi_i = chain.limits(INDEX_NAMES)
        self.lo = np.concatenate([np.maximum(lo_t, NATURAL_LO), np.maximum(lo_i, INDEX_LO)])
        self.hi = np.concatenate([np.minimum(hi_t, NATURAL_HI), hi_i])
        self.facing_ok_deg = FACING_OK_DEG
        self._prev: np.ndarray | None = None
        self._filter = OneEuroFilter(cfg.one_euro_min_cutoff, cfg.one_euro_beta)
        self._last: tuple[float, np.ndarray] | None = None
        self.last_targets = None

    # same helper the session uses for drawing
    def affine(self, human) -> np.ndarray:
        return self.base.affine(human)

    def thumb_targets(self, human, command=None):
        return self.last_targets

    def __call__(self, reading: Reading) -> np.ndarray:
        human = reading.human
        if self._last is not None and reading.timestamp <= self._last[0]:
            return self._last[1].copy()
        command = self.base.affine(human)
        d_mm = float(np.linalg.norm(human.point("thumb_tip") - human.point("index_tip"))) * 1000
        reach_mm = float(np.linalg.norm(human.point("index_tip") - human.point("index_mcp"))) * 1000
        ratio = d_mm / max(reach_mm, 1e-6)
        w = float(np.clip((FAR_MM - d_mm) / (FAR_MM - D0_MM), 0.0, 1.0)
                  * np.clip((R1 - ratio) / (R1 - R0), 0.0, 1.0))
        self.last_targets = None
        if w > 0.0 and human.keypoints is not None:
            command = self._solve(human, command, d_mm, w)
        else:
            self._prev = None
        out = self._filter.filter(command, reading.timestamp)
        self._last = (reading.timestamp, out)
        return out.copy()

    def _gap(self, d_mm: float) -> float:
        if d_mm <= D0_MM:
            return 0.0
        if d_mm >= D1_MM:
            return self.scale * d_mm
        return self.scale * d_mm * (d_mm - D0_MM) / (D1_MM - D0_MM)

    def _points(self, x: np.ndarray, side: float):
        thumb = dict(zip(THUMB_NAMES, x[:4]))
        index = dict(zip(INDEX_NAMES, x[4:]), **{"0": side})
        rot_t, pos_t = self.chain.link_pose("thumb_fingertip", thumb)
        rot_i, pos_i = self.chain.link_pose("fingertip", index)
        return (pos_t + rot_t @ PAD_POINT["thumb_fingertip"],
                pos_i + rot_i @ PAD_POINT["fingertip"],
                rot_t @ PAD_NORMAL, rot_i @ PAD_NORMAL)

    def _solve(self, human, command: np.ndarray, d_mm: float, w: float) -> np.ndarray:
        offset = self.cfg.urdf_offset_deg
        q_aff = np.radians(np.concatenate([command[THUMB] + offset[THUMB],
                                           command[INDEX_FLEX] + offset[INDEX_FLEX]]))
        side = float(np.radians(command[0] + offset[0]))
        rotation = self.base._leap_basis @ human_palm_basis(human, self.cfg.flip_normal).T
        u = rotation @ (human.point("thumb_tip") - human.point("index_tip"))
        u /= max(np.linalg.norm(u), 1e-9)
        target_vec = u * self._gap(d_mm) / 1000.0
        prev = q_aff if self._prev is None else self._prev
        cos_ok = float(np.cos(np.radians(self.facing_ok_deg)))
        press = PRESS_MM / 1000.0 * float(np.clip((D0_MM - d_mm) / (D0_MM - PRESS_FULL_MM), 0.0, 1.0))

        def residual(x):
            tip_t, tip_i, n_t, n_i = self._points(x, side)
            return np.concatenate((
                ((tip_t - tip_i) - target_vec + press * n_i) * CM * 2.0,
                np.sqrt(LAM_PAD) * np.atleast_1d(max(0.0, cos_ok + n_t @ n_i)),
                np.sqrt(0.3) * (x[4:] - q_aff[4:]),
                np.sqrt(0.02) * (x[:4] - q_aff[:4]),
                np.sqrt(0.05) * (x - prev),
            ))

        # Both seeds only when entering pinch mode; afterwards warm start only, so the solution
        # cannot hop between branches from one tick to the next.
        seeds = [np.clip(prev, self.lo, self.hi)]
        if self._prev is None:
            seeds.append(np.clip(np.concatenate([PINCH_SEED_THUMB, q_aff[4:]]), self.lo, self.hi))
        best, best_cost = None, np.inf
        for seed in seeds:
            x = least_squares(residual, seed, self.lo, self.hi, iterations=ITERATIONS)
            r = residual(x)
            if r @ r < best_cost:
                best, best_cost = x, float(r @ r)
        self._prev = best
        tip_t, tip_i, _, _ = self._points(best, side)
        self.last_targets = (tip_i + target_vec, tip_i + target_vec)
        # Blend the joints, not the cost: the command is continuous in w by construction, so
        # entering / leaving pinch mode cannot jump (a w-weighted cost lagged and then snapped).
        out = command.copy()
        out[THUMB] += w * (np.degrees(best[:4]) - offset[THUMB] - command[THUMB])
        out[INDEX_FLEX] += w * (np.degrees(best[4:]) - offset[INDEX_FLEX] - command[INDEX_FLEX])
        return out
