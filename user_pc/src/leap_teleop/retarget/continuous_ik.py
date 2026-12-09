"""Per-frame IK with a continuous, gate-free objective (experimental, sim only).

The "IK-local" arm of the IK-vs-learned-map comparison (12/09): the same objective a learned
map would be trained on, solved at every frame for the current glove reading only.

  E(q; h) = || W (q - affine(h)) ||^2                         follow the hand
          + sum_f A_f(h) ( |p_t - p_f| - max(s_f, 0) )^2         pinch aperture  (broad)
          + sum_f C_f(h) ( || p_t - p_f - s_f n_f ||^2           sensor face to face (close)
                           + LAM_PAD hinge(cos_ok + n_t . n_f)^2 )
          + lam || q - q_prev ||^2                              optional time smoothing

  p_t, p_f, n_t, n_f: Paxini tip-sensor taxel centroids and pad normals (thumb, finger f);
  s_f = d_H,f - d_touch,f: the operator's thumb-finger tip distance minus the distance at
  their calibrated touch (glove error included), so s_f < 0 when they squeeze -> press;
  A_f = exp(-d^2 / 2 SIGMA_A^2), C_f = exp(-d^2 / 2 SIGMA_C^2) of the operator's distance:
  smooth weights, no on/off gate. Variables: thumb + flexion of index/middle/ring
  (side joints stay affine).

warm=True starts each solve from the previous solution (the usual teleop IK), warm=False
from the affine command (no memory).
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np

from leap_teleop.filters import OneEuroFilter
from leap_teleop.kinematics import Chain, least_squares
from leap_teleop.retarget import contact_ik as C
from leap_teleop.retarget.dexpilot import human_tips
from leap_teleop.retarget.keyframe import FINGER, THUMB, pad_points
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter
from leap_teleop.types import HumanHand, Reading

TIP_ROW = {"index": 2, "middle": 3, "ring": 4}  # rows of human_tips()
SIGMA_A_MM, SIGMA_C_MM = 50.0, 15.0
W_THUMB, W_FINGER = 0.02, 0.3  # prior to the affine command (per rad^2)
W_APERTURE = 1.0
ITERATIONS = 10


class ContinuousIKRetargeter:
    def __init__(self, cfg, calibration, fist_pose, chain: Chain,
                 keyframes: Mapping[str, tuple[HumanHand, str | None]] | None = None,
                 warm: bool = True, lam: float = 0.0) -> None:
        self.cfg, self.chain = cfg, chain
        self.affine_rt = ManusLeapRetargeter(cfg, calibration, fist_pose, chain, "affine")
        self.pads = pad_points()
        self.warm, self.lam = warm, lam
        self.names = THUMB + tuple(n for f in FINGER.values() for n in f[1])
        self.idx = [int(n) for n in self.names]
        lo, hi = chain.limits(self.names)
        nat_lo = np.concatenate([np.maximum(lo[:4], C.NATURAL_LO), lo[4:]])
        nat_hi = np.concatenate([np.minimum(hi[:4], C.NATURAL_HI), hi[4:]])
        self.lo, self.hi = nat_lo, nat_hi
        self.touch_mm = {f: 0.0 for f in TIP_ROW}  # operator's tip distance at their touch
        for f in TIP_ROW:  # the operator's calibrated pinch with that finger
            human = (keyframes or {}).get(f"pinch_{f}", (None, None))[0]
            if human is not None and human_tips(human) is not None:
                self.touch_mm[f] = self.human_dist_mm(human, f)
        self._filter = OneEuroFilter(cfg.one_euro_min_cutoff, cfg.one_euro_beta)
        self._prev: np.ndarray | None = None
        self._last: tuple[float, np.ndarray] | None = None

    # same interface as the other retargeters
    def affine(self, human) -> np.ndarray:
        return self.affine_rt.affine(human)

    def thumb_targets(self, human, command=None):
        return None

    @staticmethod
    def human_dist_mm(human: HumanHand, finger: str) -> float:
        tips = human_tips(human)
        return 1000.0 * float(np.linalg.norm(tips[1] - tips[TIP_ROW[finger]]))

    def _pad(self, q: Mapping[str, float], link: str):
        rot, pos = self.chain.link_pose(link, q)
        return pos + rot @ self.pads[link], rot @ C.PAD_NORMAL

    def solve(self, human: HumanHand, x0: np.ndarray | None = None) -> np.ndarray:
        """Command (deg) for one glove reading."""
        offset = self.cfg.urdf_offset_deg
        a = self.affine_rt.affine(human)
        q_aff = np.radians(a + offset)
        fixed = {str(i): q_aff[i] for i in range(16)}
        x_aff = q_aff[self.idx]
        terms = []
        if human_tips(human) is not None:
            for f in TIP_ROW:
                d = self.human_dist_mm(human, f)
                s = (d - self.touch_mm[f]) / 1000.0
                aw = W_APERTURE * np.exp(-0.5 * (d / SIGMA_A_MM) ** 2)
                cw = np.exp(-0.5 * (d / SIGMA_C_MM) ** 2)
                terms.append((FINGER[f][2], s, np.sqrt(aw), np.sqrt(cw)))
        prior = np.sqrt(np.array([W_THUMB] * 4 + [W_FINGER] * 9))
        cos_ok = float(np.cos(np.radians(C.FACING_OK_DEG)))
        prev = self._prev
        lam = np.sqrt(self.lam)

        def residual(x):
            q = dict(fixed, **dict(zip(self.names, x)))
            p_t, n_t = self._pad(q, "thumb_fingertip")
            out = [prior * (x - x_aff)]
            for link, s, aw, cw in terms:
                p_f, n_f = self._pad(q, link)
                rel = p_t - p_f
                out.append(np.atleast_1d(aw * (np.linalg.norm(rel) - max(s, 0.0)) * C.CM))
                out.append(cw * (rel - s * n_f) * C.CM * 2.0)
                out.append(np.atleast_1d(cw * np.sqrt(C.LAM_PAD) * max(0.0, cos_ok + n_t @ n_f)))
            if prev is not None and lam > 0.0:
                out.append(lam * (x - prev))
            return np.concatenate(out)

        start = x0 if x0 is not None else x_aff
        x = least_squares(residual, np.clip(start, self.lo, self.hi), self.lo, self.hi,
                          iterations=ITERATIONS)
        out = a.copy()
        out[self.idx] = np.degrees(x) - offset[self.idx]
        return out, x

    def __call__(self, reading: Reading) -> np.ndarray:
        if self._last is not None and reading.timestamp <= self._last[0]:
            return self._last[1].copy()
        cmd, x = self.solve(reading.human, self._prev if self.warm else None)
        self._prev = x
        out = self._filter.filter(cmd, reading.timestamp)
        self._last = (reading.timestamp, out)
        return out.copy()
