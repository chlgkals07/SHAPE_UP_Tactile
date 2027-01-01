"""GeoRT-style learned map on real glove data: q = base(h) + residual(base(h), thumb-to-tip
vectors(h)), all 16 joints.

base     = affine fingers + the thumb_oppose "hybrid" thumb pose *before* its IK (no solver, no
           previous command), so the same hand always gives the same base and it cannot jump
           between two thumb solutions.
residual = the network of learned/train_geort.py, bounded per joint by its ``dmax``.

Fingers may close past the calibrated fist (``over_close``): squeezing harder keeps moving the
command inward. There is no fixed press and no tactile input. Without keypoints or Manus nodes
the residual is 0 (said once in the log). Checked in simulation only. Design: docs/simulation/geort_real_glove.md.
"""

from __future__ import annotations

import ast
from pathlib import Path

import numpy as np

from leap_teleop.learned.features import UNIT_MM, FeatureCalibration, features
from leap_teleop.learned.model import NumpyResidual
from leap_teleop.retarget.manus_leap import MIN_SPAN_DEG, RESET_GAP_S, THUMB, human_node
from leap_teleop.retarget.thumb_oppose import ThumbOpposeConfig, ThumbOpposeRetargeter

WEIGHTS = Path(__file__).resolve().parents[3] / "assets/geort/geort.npz"  # what --thumb geort runs
INPUT_DIM = 31
FLEX = np.array([1, 2, 3, 5, 6, 7, 9, 10, 11])
SLEW_DEG_S = 120.0  # hand/leap_v1.py
CLOSE_FROM_MM, CLOSED_AT_MM = 20.0, 8.0  # operator gap over their pinch keyframe
IP_MIN_DEG = -5.0  # joint 15; -20 is where it got stuck on the 12/29 bag


def net_input(base_deg, phi):
    """The network's input (numpy or torch, last axis): the robot's base command and where the
    operator's thumb is relative to the fingertips (features.py 20:35). Not the glove angles: the
    correction depends on the robot pose to fix, so it carries over to hand poses never recorded."""
    parts = (base_deg / 60.0, phi[..., 20:35])
    if isinstance(phi, np.ndarray):
        return np.concatenate(parts, -1)
    import torch

    return torch.cat(parts, -1)


class PinchPath:
    """The way into a pinch, at the driver's speed: take the pinch's shape with the thumb and finger
    held open, then close both in step. Going straight to a pinch pose loads both sensors in 5% of
    cases in physics (a housing meets the thumb first), this way in ~85%. The physics the map is
    trained on (learned/tactile_model.py) runs the same code.

    ``closed`` (3,): how far each finger's pinch is closed, 0-1. It follows the operator's gap, and
    starts only once the hand has the shape."""

    FINGER_DEG, THUMB_DEG, SHAPE_TOL_DEG = 40.0, 28.0, 12.0

    def __init__(self, sent: np.ndarray, step_deg: float) -> None:
        self.sent, self.step_deg, self.closed = np.array(sent, dtype=float), step_deg, np.zeros(3)

    def opened(self, target: np.ndarray, engaged: np.ndarray) -> np.ndarray:
        left = engaged * (1.0 - self.closed)
        share = engaged ** 4 / max(float((engaged ** 4).sum()), 1e-9)
        q = target.copy()
        q[[1, 5, 9]] -= self.FINGER_DEG * left
        q[14] -= self.THUMB_DEG * float(share @ left)
        return q

    def step(self, target, engaged, want) -> np.ndarray:
        """``engaged`` (3,): engagement of index, middle, ring; ``want`` (3,): closing asked for."""
        limit = self.step_deg
        rate = limit / self.FINGER_DEG
        off = np.abs(self.sent - self.opened(target, engaged))
        for k in range(3):
            shaped = max(off[4 * k:4 * k + 4].max(), off[12:].max()) < self.SHAPE_TOL_DEG
            if want[k] < self.closed[k]:
                self.closed[k] = max(want[k], self.closed[k] - rate)
            elif shaped and engaged[k] > 0.5:
                self.closed[k] = min(want[k], self.closed[k] + rate)
        self.sent = np.clip(self.opened(target, engaged), self.sent - limit, self.sent + limit)
        return self.sent.copy()


def engagement(x):
    """How much each joint follows the pinch map, from the network input (numpy or torch, last axis):
    0 while the operator's thumb is 60 mm or more off that fingertip (or along the finger), 1 from
    20 mm; with all three fingers bent (a fist or a power grasp on its way) only from 32 to 14 mm. The
    thumb follows the nearest finger."""
    np_in = isinstance(x, np.ndarray)
    if np_in:
        norm, clip, cat = lambda v: np.linalg.norm(v, axis=-1), np.clip, lambda v: np.concatenate(v, -1)
        top = lambda v: v.max(-1, keepdims=True)  # noqa: E731
    else:
        import torch

        norm, clip, cat = lambda v: v.norm(dim=-1), torch.clamp, lambda v: torch.cat(v, -1)
        top = lambda v: v.amax(-1, keepdim=True)  # noqa: E731
    vec, dip, gap = x[..., 16:25] * UNIT_MM, x[..., 25:28] * UNIT_MM, x[..., 28:31] * UNIT_MM
    dist = norm(vec.reshape(*vec.shape[:-1], 3, 3))
    bend = [x[..., j:j + 1] * 60.0 + x[..., j + 1:j + 2] * 60.0 for j in (1, 5, 9)]
    fist = clip((-top(cat([-b for b in bend])) - 60.0) / 30.0, 0.0, 1.0)  # least bent finger 60 -> 90 deg
    g = clip((60.0 - 28.0 * fist - gap) / (40.0 - 22.0 * fist), 0.0, 1.0)
    g = g * g * (3.0 - 2.0 * g) * clip((dip - dist) / 10.0, 0.0, 1.0)
    i, m, r = g[..., 0:1], g[..., 1:2], g[..., 2:3]
    return cat((i, i, i, i, m, m, m, m, r, r, r, r) + (top(g),) * 4)


def compose(x, out, middle):
    """Network input and output -> the command - base (deg). Out is [correction to the base (16) |
    pinch pose, from the middle of the joint range (16)]; between them ``engagement`` blends."""
    g = engagement(x)
    return (1.0 - g) * out[..., :16] + g * (middle + out[..., 16:] - x[..., :16] * 60.0)


class GeoRTMapRetargeter(ThumbOpposeRetargeter):
    def __init__(self, cfg, calibration, fist_pose, chain, weights: Path | None = None,
                 feature_cal: FeatureCalibration | None = None, over_close: float = 1.25) -> None:
        super().__init__(cfg, calibration, fist_pose, chain, oppose=ThumbOpposeConfig(mode="hybrid"))
        self.over_close = over_close
        self.net = None if weights is None else NumpyResidual(weights)
        if feature_cal is None and self.net is not None:
            # the contact distances are the operator's from training; angles from this calibration
            d = ast.literal_eval(self.net.meta)["calibration"]
            feature_cal = FeatureCalibration(calibration.open_angles, calibration.closed_angles,
                                             np.array(d["contact_mm"]), cfg.flip_normal)
        self.feature_cal = feature_cal
        lo, hi = chain.limits([str(i) for i in range(16)])
        self.q_lower = np.degrees(lo) - cfg.urdf_offset_deg
        self.q_upper = np.degrees(hi) - cfg.urdf_offset_deg
        self.q_upper[12] = min(self.q_upper[12], self._opp.j12_max_deg)
        self.last_residual = np.zeros(16)
        self._path, self._path_t, self._warned = None, None, False
        self._engaged, self._gap = np.zeros(3), np.full(3, np.inf)

    def __call__(self, reading) -> np.ndarray:
        q = super().__call__(reading)
        if self.net is None:
            return q
        if self._path is None or reading.timestamp - self._path_t > RESET_GAP_S:
            self._path = PinchPath(q, 0.0)
            self._path.sent = self._path.opened(q, self._engaged)
        elif reading.timestamp > self._path_t:
            self._path.step_deg = SLEW_DEG_S * (reading.timestamp - self._path_t)
            want = np.clip((CLOSE_FROM_MM - self._gap) / (CLOSE_FROM_MM - CLOSED_AT_MM), 0.0, 1.0)
            self._path.step(q, self._engaged, want)
        self._path_t = reading.timestamp
        return self._path.sent.copy()

    def base(self, human) -> np.ndarray:
        q = super().affine(human)
        ratio = (human.angles[list(self._cfg.sources)] - self._h_open)[FLEX] / np.where(
            np.abs(self._span[FLEX]) >= MIN_SPAN_DEG, self._span[FLEX], np.inf)
        q[FLEX] += (np.clip(ratio, 1.0, self.over_close) - 1.0) * self._fist[FLEX]
        if human.keypoints is not None:
            offset = self._cfg.urdf_offset_deg
            engage = self._active_finger_frame(human, q, self._finger_closings(human))[0]
            j12 = self._desired_j12_rad(self._metacarpal_opp_deg(human), engage)
            j13 = float(np.radians(self._opp.j13_rest_deg + offset[13]))
            q[THUMB] = np.degrees(self._decoupled_thumb_q(human, j12, j13, engage)) - offset[THUMB]
            q[15] = max(q[15], IP_MIN_DEG)
        return np.clip(q, self.q_lower, self.q_upper)

    # The network corrects the base it was trained on, so that base's thumb is kept here, as of
    # 2026-12-29: a later change of thumb_oppose.py would shift the base under the same weights.
    def _metacarpal_opp_deg(self, human) -> float:
        opp = self._opp
        cmc, dist = human.point("thumb_cmc"), human_node(human, "Thumb/PIP")
        v = self._to_leap_axes_m(human, (human.point("thumb_ip") if dist is None else dist) - cmc)
        az = float(np.degrees(np.arctan2(v[0], v[1]))) - opp.open_az_deg
        d = human.angles[list(self._cfg.sources)] - self._h_open
        ergo = float(d[12] + 0.45 * max(d[13], 0.0))
        return max(az, ergo) if max(az, ergo) >= 0.0 else min(az, ergo)

    def _decoupled_thumb_q(self, human, j12_star, j13_star, engage) -> np.ndarray:
        offset = self._cfg.urdf_offset_deg
        d = human.angles[list(self._cfg.sources)] - self._h_open
        j14 = -12.0 * (0.4 + 0.6 * engage) - 0.55 * max(d[13], 0.0) + 0.85 * d[14]
        j15 = 2.0 + 1.65 * (0.72 * d[15] + 0.28 * max(d[14], 0.0))
        q = [j12_star, j13_star, np.radians(j14 + offset[14]), np.radians(j15 + offset[15])]
        return np.clip(q, self._lower, self._upper)

    def affine(self, human) -> np.ndarray:  # the whole command; __call__ only filters it
        q = self.base(human)
        out = None if self.net is None else features(human, self.feature_cal)
        self.last_residual, self._engaged = np.zeros(16), np.zeros(3)
        if out is not None:
            x = net_input(q, out[0])
            self.last_residual, self._engaged = self.correction(x), engagement(x)[[0, 4, 8]]
            self._gap = out[1].gap_mm
        elif self.net is not None and not self._warned:
            self._warned = True
            print("[teleop] geort: no keypoints or Manus nodes in the glove message, the learned part is off")
        return np.clip(q + self.last_residual, self.q_lower, self.q_upper)

    def correction(self, x: np.ndarray) -> np.ndarray:
        return compose(x, self.net(x), 0.5 * (self.q_lower + self.q_upper))

    def thumb_ik(self, human, command) -> np.ndarray:
        return command[THUMB]
