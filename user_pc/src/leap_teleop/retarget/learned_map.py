"""Learned retargeting map at run time (numpy only): q = base(h) + residual(phi(h)).

base = the per-finger GP residual retargeter (``gp_affine_nomid``) before its filter, a
function of the glove reading. residual = the exported network (``learned/model.py``). The sum
is clipped to the joint limits and thumb joint 12 <= thumb_palm_max_deg, then One Euro filtered
like every other retargeter. No other state: the same reading gives the same command before
the filter.

Without the features (no keypoints or Manus nodes) the residual is 0, i.e. the base.
Design: docs/simulation/learned_retarget_design.md.
"""

from __future__ import annotations

import ast
from pathlib import Path

import numpy as np

from leap_teleop.filters import OneEuroFilter
from leap_teleop.learned.features import FeatureCalibration, features
from leap_teleop.learned.model import NumpyResidual
from leap_teleop.retarget.residual_gp import ResidualGPRetargeter
from leap_teleop.types import Reading


class LearnedMapRetargeter:
    def __init__(self, cfg, calibration, fist_pose, chain, keyframes, weights: Path,
                 feature_cal: FeatureCalibration | None = None) -> None:
        self.cfg = cfg
        self.base = ResidualGPRetargeter(cfg, calibration, fist_pose, chain, keyframes, base="affine")
        self.net = NumpyResidual(weights)
        meta = ast.literal_eval(self.net.meta)
        self.feature_cal = feature_cal or FeatureCalibration.from_dict(meta["calibration"])
        lo, hi = chain.limits([str(i) for i in range(16)])
        self.lower = np.degrees(lo) - cfg.urdf_offset_deg
        self.upper = np.degrees(hi) - cfg.urdf_offset_deg
        palm = cfg.thumb_face.thumb_palm_max_deg
        if palm > 0:
            self.upper[12] = min(self.upper[12], palm)
        self._filter = OneEuroFilter(cfg.one_euro_min_cutoff, cfg.one_euro_beta)
        self._last: tuple[float, np.ndarray] | None = None
        self.last_residual = np.zeros(16)

    def affine(self, human) -> np.ndarray:
        return self.base.affine(human)

    def thumb_targets(self, human, command=None):
        return None

    def map(self, human) -> np.ndarray:
        """The unfiltered command (deg): a function of the reading only."""
        q = self.base.affine(human) + self.base.residual(human)
        out = features(human, self.feature_cal)
        self.last_residual = np.zeros(16) if out is None else self.net(out[0])
        return np.clip(q + self.last_residual, self.lower, self.upper)

    def __call__(self, reading: Reading) -> np.ndarray:
        if self._last is not None and reading.timestamp <= self._last[0]:
            return self._last[1].copy()
        out = self._filter.filter(self.map(reading.human), reading.timestamp)
        self._last = (reading.timestamp, out)
        return out.copy()
