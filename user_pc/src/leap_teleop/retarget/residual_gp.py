"""Per-finger GP residual over a base retargeter, ResPilot-style (experimental, sim only).

ResPilot (arXiv:2409.09140, CoRL 2024; Manus Quantum + Allegro): "a small set of hand-labeled
calibration poses to learn a residual Gaussian Process between an optimization-based
retargeting method and the labeled robot configurations". Same structure here:

  q = base(h) + [ xi_thumb(h_thumb), xi_index(h_index), xi_middle(h_middle), xi_ring(h_ring) ]

  - one GP per robot finger; its input is only that human finger's 4 glove angles (ResPilot:
    "a separate residual GP for each robot finger which takes as input only the joint angles of
    the corresponding human finger"), output the residual of that robot finger's 4 joints;
  - partial labels: a pinch keyframe labels only the thumb and the pinched finger;
  - zero-mean GP: away from every keyframe the residual -> 0, i.e. the base retargeter;
  - midpoints (ResPilot "additionally recorded points halfway between these two extremes to
    constrain how the retargeter interpolated between them"): here generated, not recorded --
    the human pose halfway between open and each keyframe, labelled with the robot pose
    halfway between the two robot keyframes (straight-line robot motion for a straight-line
    human motion).

Differences from ResPilot: robot labels come from our contact IK onto the Paxini tip sensors
(pinches) or affine fingers + DexPilot thumb (fist/power/key) instead of a hand-designed set;
the base is affine or DexPilot (ResPilot: HKVM); independent output GPs with one shared,
marginal-likelihood-chosen length scale per finger (ResPilot: learned task covariance); plain
angles (ResPilot: cos/sin, which only matters near +-180 deg).
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np

from leap_teleop.filters import OneEuroFilter
from leap_teleop.kinematics import Chain
from leap_teleop.retarget.dexpilot import DexPilotRetargeter
from leap_teleop.retarget.keyframe import dexpilot_thumb, pad_points, solve_pinch
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter
from leap_teleop.types import HumanHand, Reading

ROBOT = {"index": slice(0, 4), "middle": slice(4, 8), "ring": slice(8, 12), "thumb": slice(12, 16)}
HUMAN = {"thumb": slice(0, 4), "index": slice(4, 8), "middle": slice(8, 12), "ring": slice(12, 16)}
LENGTH_SCALES = (10.0, 15.0, 20.0, 30.0, 40.0, 60.0, 80.0)  # deg, ML-II grid
NOISE_DEG = 2.0


class GP:
    """Zero-mean GP, RBF kernel on degrees, independent outputs sharing one length scale."""

    def __init__(self, x: np.ndarray, y: np.ndarray) -> None:
        self.x = np.asarray(x, float)
        self.var = max(float(np.mean(np.asarray(y) ** 2)), 1.0)  # signal variance, deg^2
        best = None
        for ell in LENGTH_SCALES:
            k = self._k(self.x, self.x, ell) + NOISE_DEG ** 2 * np.eye(len(self.x))
            chol = np.linalg.cholesky(k)
            alpha = np.linalg.solve(chol.T, np.linalg.solve(chol, y))
            nll = 0.5 * np.sum(y * alpha) + y.shape[1] * np.sum(np.log(np.diag(chol)))
            if best is None or nll < best[0]:
                best = (nll, ell, alpha)
        _, self.ell, self.alpha = best

    def _k(self, a, b, ell):
        d2 = np.sum((a[:, None, :] - b[None, :, :]) ** 2, axis=-1)
        return self.var * np.exp(-0.5 * d2 / ell ** 2)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        return (self._k(np.atleast_2d(x), self.x, self.ell) @ self.alpha)[0]


def _active(target) -> set[str]:
    if target is None or target == "dexpilot":
        return set(ROBOT)
    return {"thumb", target}


class ResidualGPRetargeter:
    def __init__(self, cfg, calibration, fist_pose, chain: Chain,
                 keyframes: Mapping[str, tuple[HumanHand, str | None]], base: str = "affine",
                 midpoints: Mapping[str, HumanHand] | None = None,
                 press_mm: float | None = None) -> None:
        """``keyframes`` as KeyframeRetargeter; ``midpoints``: "a~b" -> the glove reading
        halfway between keyframes a and b (labelled with the robot pose halfway between);
        ``press_mm``: squeeze of the pinch labels (None: solve_pinch's default)."""
        self.cfg = cfg
        self.affine_rt = ManusLeapRetargeter(cfg, calibration, fist_pose, chain, "affine")
        self.base_name = base
        self.dp = DexPilotRetargeter(cfg, calibration, fist_pose, chain) if base == "dexpilot" else None
        args = (cfg, calibration, fist_pose, chain)
        pads = pad_points()
        labels, active = {}, {}
        for name, (human, target) in keyframes.items():
            a = self.affine_rt.affine(human)
            if target is None:
                q = a
            elif target == "dexpilot":
                q = a.copy()
                q[12:16] = dexpilot_thumb(*args, human)
            else:
                kw = {} if press_mm is None else {"press_mm": press_mm}
                q = solve_pinch(chain, a, cfg.urdf_offset_deg, target, pads, **kw)
            labels[name], active[name] = q, _active(target)
        self.robot_keyframes = dict(labels)
        samples = [(keyframes[n][0], labels[n], active[n]) for n in keyframes]
        for name, human in (midpoints or {}).items():
            a, b = name.split("~")
            samples.append((human, 0.5 * (labels[a] + labels[b]), active[a] & active[b]))
        self.gps = {}
        for finger, rs in ROBOT.items():
            xs, ys = [], []
            for human, q, act in samples:
                if finger in act:
                    xs.append(human.angles[HUMAN[finger]])
                    ys.append((q - self._base_static(human, *args))[rs])
            self.gps[finger] = GP(np.array(xs), np.array(ys))
        self._filter = OneEuroFilter(cfg.one_euro_min_cutoff, cfg.one_euro_beta)
        self._last: tuple[float, np.ndarray] | None = None

    def _base_static(self, human, cfg, calibration, fist_pose, chain) -> np.ndarray:
        if self.dp is None:
            return self.affine_rt.affine(human)
        dp = DexPilotRetargeter(cfg, calibration, fist_pose, chain)
        out = None
        for k in range(60):  # a held pose: converge warm start + low-pass
            out = dp(Reading(timestamp=float(k + 1), human=human))
        return out

    def affine(self, human) -> np.ndarray:
        return self.affine_rt.affine(human)

    def thumb_targets(self, human, command=None):
        return None

    def residual(self, human: HumanHand) -> np.ndarray:
        out = np.zeros(16)
        for finger, rs in ROBOT.items():
            out[rs] = self.gps[finger](human.angles[HUMAN[finger]])
        return out

    def __call__(self, reading: Reading) -> np.ndarray:
        if self._last is not None and reading.timestamp <= self._last[0]:
            return self._last[1].copy()
        human = reading.human
        base = self.dp(reading) if self.dp is not None else self.affine_rt.affine(human)
        out = self._filter.filter(base + self.residual(human), reading.timestamp)
        self._last = (reading.timestamp, out)
        return out.copy()
