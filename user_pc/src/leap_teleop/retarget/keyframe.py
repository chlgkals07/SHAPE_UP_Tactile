"""Keyframe (pose-space) retargeter (experimental, sim only for now).

Why: a distance-gated pinch IK (contact_ik) and the production thumb IK move the thumb at
500-900 deg/s for a 40 deg/s human thumb (sim, 12/08): the affine thumb never opposes, so the
whole opposition swing happens in the last ~25 mm of the approach. Smooth methods (BiDex,
DexPilot) keep one continuous target; DexPilot on our hand is smooth but never loads the
thumb tip sensor and does not close a fist.

Here the IK runs offline, once per calibration pose, and the live map only interpolates:

  calibration  the operator holds K poses (open, fist, pinches, tripod, key, power). For each
               pose k: human features f_k, the affine command a_k, and a robot pose q_k --
               pinch poses solved by a contact IK onto the Paxini tip sensors (thumb + that
               finger, many seeds, offline), the others q_k = a_k.
  live         q(f) = affine(f) + sum_k w_k(f) (q_k - a_k) / sum_k w_k(f),
               w_k = exp(-|f - f_k|^2 / (2 sigma^2))     (Nadaraya-Watson, Gaussian)

  f = thumb's 4 angles + mean flexion of index / middle / ring / pinky (degrees).

Properties: the output is a convex mix of keyframe residuals (bounded, no overshoot); it is
smooth in f, and |dq/dt| <= |affine'| + (max |residual| / sigma) |df/dt| roughly, so the robot
thumb's speed scales with the operator's. Whatever offset the glove has at a pinch (Manus
pinch error 28-36 mm, FSGlove) is in f_k, so the keyframe absorbs it. Between keyframes the
pinch is only as good as the interpolation.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import numpy as np

from leap_teleop.filters import OneEuroFilter
from leap_teleop.kinematics import Chain, least_squares
from leap_teleop.retarget import contact_ik as C
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter
from leap_teleop.types import HumanHand, Reading

SENSORS_JSON = Path(__file__).resolve().parents[3] / "assets" / "leap_v7" / "sensors.json"
THUMB = ("12", "13", "14", "15")
FINGER = {  # side joint, flexion joints, distal link, Paxini tip sensor
    "index": ("0", ("1", "2", "3"), "fingertip", "index_tip"),
    "middle": ("4", ("5", "6", "7"), "fingertip_2", "middle_tip"),
    "ring": ("8", ("9", "10", "11"), "fingertip_3", "ring_tip"),
}
SIGMA_DEG = 20.0
SEEDS = 40


def pad_points() -> dict[str, np.ndarray]:
    """Tip-sensor taxel centroid per distal link (link frame, m)."""
    out = {"thumb_fingertip": C.PAD_POINT["thumb_fingertip"],
           **{spec[2]: C.PAD_POINT["fingertip"] for spec in FINGER.values()}}
    if SENSORS_JSON.is_file():
        for s in json.loads(SENSORS_JSON.read_text())["sensors"]:
            if s["place"].endswith("_tip"):
                out[s["link"]] = np.asarray(s["taxels_m"]).mean(0)
    return out


def features(human: HumanHand) -> np.ndarray:
    a = np.asarray(human.angles, dtype=np.float64)
    fingers = a[4:].reshape(4, 4)
    return np.concatenate([a[:4], fingers[:, 1:].mean(1)])


def solve_pinch(chain: Chain, command_deg: np.ndarray, offset_deg: np.ndarray, finger: str,
                pads: Mapping[str, np.ndarray], seeds: int = SEEDS, rng_seed: int = 0,
                press_mm: float = C.PRESS_MM) -> np.ndarray:
    """Command (deg) with the thumb tip sensor pressed onto ``finger``'s tip sensor.

    Same terms as contact_ik at d = 0: pad points meet with ``press_mm`` of squeeze (0: just
    touching, for a pre-contact label), the sensor
    faces within FACING_OK_DEG, priors to the affine command; thumb + that finger's flexion.
    """
    side, flex, link, _ = FINGER[finger]
    q_cmd = np.radians(command_deg + offset_deg)
    names = THUMB + flex
    idx = [int(n) for n in names]
    q_aff = q_cmd[idx]
    fixed = {str(i): q_cmd[i] for i in range(16)}
    lo_t, hi_t = chain.limits(THUMB)
    lo_f, hi_f = chain.limits(flex)
    lo = np.concatenate([np.maximum(lo_t, C.NATURAL_LO), np.maximum(lo_f, C.INDEX_LO)])
    hi = np.concatenate([np.minimum(hi_t, C.NATURAL_HI), hi_f])
    cos_ok = float(np.cos(np.radians(C.FACING_OK_DEG)))
    press = press_mm / 1000.0

    def residual(x):
        q = dict(fixed, **dict(zip(names, x)))
        rot_t, pos_t = chain.link_pose("thumb_fingertip", q)
        rot_f, pos_f = chain.link_pose(link, q)
        p_t = pos_t + rot_t @ pads["thumb_fingertip"]
        p_f = pos_f + rot_f @ pads[link]
        n_t, n_f = rot_t @ C.PAD_NORMAL, rot_f @ C.PAD_NORMAL
        return np.concatenate((
            (p_t - p_f + press * n_f) * C.CM * 2.0,
            np.sqrt(C.LAM_PAD) * np.atleast_1d(max(0.0, cos_ok + n_t @ n_f)),
            np.sqrt(0.3) * (x[4:] - q_aff[4:]),
            np.sqrt(0.02) * (x[:4] - q_aff[:4]),
        ))

    rng = np.random.default_rng(rng_seed)
    starts = [np.clip(q_aff, lo, hi),
              np.clip(np.concatenate([C.PINCH_SEED_THUMB, q_aff[4:]]), lo, hi)]
    starts += [np.concatenate([rng.uniform(lo[:4], hi[:4]), np.clip(q_aff[4:], lo[4:], hi[4:])])
               for _ in range(seeds)]
    best, best_cost = None, np.inf
    for x0 in starts:
        x = least_squares(residual, x0, lo, hi, iterations=60)
        r = residual(x)
        if r @ r < best_cost:
            best, best_cost = x, float(r @ r)
    out = np.asarray(command_deg, dtype=np.float64).copy()
    out[idx] = np.degrees(best) - offset_deg[idx]
    return out


def dexpilot_thumb(cfg, calibration, fist_pose, chain: Chain, human: HumanHand) -> np.ndarray:
    """DexPilot's thumb (deg) for a held pose: an opposed thumb that matches the hand's
    fingertip geometry, for keyframes without a contact target (fist, power, key pinch)."""
    from leap_teleop.retarget.dexpilot import DexPilotRetargeter

    dp = DexPilotRetargeter(cfg, calibration, fist_pose, chain)
    out = None
    for k in range(60):  # converge the warm start and the low-pass filter on a held pose
        out = dp(Reading(timestamp=float(k + 1), human=human))
    return out[12:16]


class KeyframeRetargeter:
    def __init__(self, cfg, calibration, fist_pose, chain: Chain,
                 keyframes: Mapping[str, tuple[HumanHand, str | None]],
                 sigma_deg: float = SIGMA_DEG, kernel: str = "idw", power: float = 1.5) -> None:
        """``keyframes``: name -> (the operator's glove reading at that pose, target): a finger
        name (pinch, contact IK), "dexpilot" (affine fingers + DexPilot's opposed thumb) or
        None (the affine command). Solved here, offline (a few seconds)."""
        self.base = ManusLeapRetargeter(cfg, calibration, fist_pose, chain, "affine")
        self.sigma = sigma_deg
        self.kernel, self.power = kernel, power
        pads = pad_points()
        f, res = [], []
        self.robot_keyframes = {}
        for name, (human, finger) in keyframes.items():
            a = self.base.affine(human)
            if finger is None:
                q = a
            elif finger == "dexpilot":
                q = a.copy()
                q[12:16] = dexpilot_thumb(cfg, calibration, fist_pose, chain, human)
            else:
                q = solve_pinch(chain, a, cfg.urdf_offset_deg, finger, pads)
            self.robot_keyframes[name] = q
            f.append(features(human))
            res.append(q - a)
        self.f = np.array(f)
        self.res = np.array(res)
        self.names = list(keyframes)
        self._filter = OneEuroFilter(cfg.one_euro_min_cutoff, cfg.one_euro_beta)
        self._last: tuple[float, np.ndarray] | None = None
        self.last_weights: dict[str, float] = {}

    def affine(self, human) -> np.ndarray:
        return self.base.affine(human)

    def thumb_targets(self, human, command=None):
        return None

    def weights(self, human: HumanHand) -> np.ndarray:
        d = np.linalg.norm(self.f - features(human), axis=1)
        if self.kernel == "gauss":
            w = np.exp(-(d ** 2 - d.min() ** 2) / (2.0 * self.sigma ** 2))
        else:  # inverse distance (Shepard): exact at keyframes, blends along the whole path
            if d.min() < 1e-6:
                return (d < 1e-6).astype(float) / np.sum(d < 1e-6)
            w = (d.min() / d) ** self.power
        return w / w.sum()

    def __call__(self, reading: Reading) -> np.ndarray:
        if self._last is not None and reading.timestamp <= self._last[0]:
            return self._last[1].copy()
        human = reading.human
        w = self.weights(human)
        self.last_weights = dict(zip(self.names, np.round(w, 3)))
        command = self.base.affine(human) + w @ self.res
        out = self._filter.filter(command, reading.timestamp)
        self._last = (reading.timestamp, out)
        return out.copy()
