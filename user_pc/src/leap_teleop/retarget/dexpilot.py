"""DexPilot baseline: a numpy port of dex-retargeting 0.5.0 for the LEAP Hand (sim comparison).

What the literature runs on LEAP: dex-retargeting's ``leap_hand_right_dexpilot.yml``
(DexPilot, scaling 1.6, low_pass_alpha 0.2, tips thumb/index/middle/ring, wrist link "base").
The package needs torch (only for the Huber-loss gradient) and pinocchio + nlopt, and does not
install on Python 3.13, so this file ports ``DexPilotOptimizer`` + ``SeqRetargeting`` line by
line with the same parameters:

  vectors   thumb-index, thumb-middle, thumb-ring, index-middle, index-ring, middle-ring,
            and wrist->each tip (task - origin, robot vectors in the "base" frame)
  projection  a thumb-finger pair is projected once the HUMAN distance < 3 cm and released
              > 5 cm (hysteresis); projected pairs aim at eta1 = 1e-4 m (finger-finger 3e-2 m
              when both are projected and the human pair < 3 cm), weight 200 (400)
  others    target = human vector x 1.6, weight 1; wrist->tip weight 10
  cost      sum_k w_k huber_0.03(|robot_k - target_k|) / 10 + 4e-3 |q - q_last|^2
  solver    SLSQP from q_last in the joint limits (+-1e-3), ftol 1e-6; q_last starts at the
            middle of the limits; output low-pass y += 0.2 (q - y)

Differences, all small: scipy's SLSQP instead of nlopt's LD_SLSQP; the q_last term is in the
cost value as well as the gradient (dex-retargeting adds it to the gradient only); FK and an
analytic Jacobian from our URDF chain instead of pinocchio. Human points come into the LEAP
palm frame through the same palm alignment our other methods use (dex-retargeting uses the
MediaPipe wrist frame and ``operator2mano``).

Input: thumb/index tips from the keypoints, middle/ring tips from ``HumanHand.nodes``
("Middle/TIP", "Ring/TIP"; the Manus node publishes them, the sim fills them).
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
from scipy.optimize import minimize

from leap_teleop.kinematics import Chain
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter, human_palm_basis
from leap_teleop.types import HumanHand, Reading

JOINTS = tuple(str(i) for i in range(16))
TIP_LINKS = ("thumb_tip_head", "index_tip_head", "middle_tip_head", "ring_tip_head")
# generate_link_indices(4): 0 = wrist, 1..4 = thumb, index, middle, ring
ORIGIN = np.array([2, 3, 4, 3, 4, 4, 0, 0, 0, 0])
TASK = np.array([1, 1, 1, 2, 2, 3, 1, 2, 3, 4])
N_FINGERS, LEN_PROJ, LEN_S1 = 4, 6, 3
S2_ORIGIN, S2_TASK = [1, 2, 2], [0, 0, 1]
PROJECTED_DIST = np.array([1e-4] * 3 + [3e-2] * 3)
SCALING, LOW_PASS_ALPHA = 1.6, 0.2
HUBER_DELTA, NORM_DELTA = 0.03, 4e-3
PROJECT_DIST, ESCAPE_DIST = 0.03, 0.05


def human_tips(human: HumanHand) -> np.ndarray | None:
    """(5, 3) wrist, thumb, index, middle, ring tips (glove frame, m), or None if missing."""
    if human.keypoints is None or human.nodes is None:
        return None
    nodes = {name: np.asarray(pose[:3], dtype=np.float64) for name, pose in human.nodes}
    if "Middle/TIP" not in nodes or "Ring/TIP" not in nodes:
        return None
    return np.array([human.point("wrist"), human.point("thumb_tip"), human.point("index_tip"),
                     nodes["Middle/TIP"], nodes["Ring/TIP"]])


def _huber(r: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """torch SmoothL1Loss(beta) on distances: value and d/dr."""
    small = r < HUBER_DELTA
    value = np.where(small, 0.5 * r * r / HUBER_DELTA, r - 0.5 * HUBER_DELTA)
    return value, np.where(small, r / HUBER_DELTA, 1.0)


class DexPilotRetargeter:
    def __init__(self, cfg, calibration, fist_pose, chain: Chain,
                 calib_hands: Mapping[str, HumanHand] | None = None) -> None:
        """``calib_hands`` (e.g. the open hand and fist): fit the scale and the wrist origin to
        this operator and this hand (see ``fit_scale_origin``); None keeps the LEAP config
        (scale 1.6, human wrist = robot "base" origin), as dex-retargeting ships it."""
        self.base = ManusLeapRetargeter(cfg, calibration, fist_pose, chain, "affine")
        self.cfg = cfg
        self.chain = chain
        lo, hi = chain.limits(JOINTS)
        self.bounds = list(zip(lo - 1e-3, hi + 1e-3))
        self.last_qpos = (lo + hi) / 2.0
        self.scaling, self.origin = SCALING, np.zeros(3)
        if calib_hands:
            self.scaling, self.origin = self.fit_scale_origin(calib_hands.values())
        self.projected = np.zeros(LEN_PROJ, dtype=bool)
        self._lp: np.ndarray | None = None
        self._last: tuple[float, np.ndarray] | None = None

    def affine(self, human) -> np.ndarray:
        return self.base.affine(human)

    def thumb_targets(self, human, command=None):
        return None

    def __call__(self, reading: Reading) -> np.ndarray:
        if self._last is not None and reading.timestamp <= self._last[0]:
            return self._last[1].copy()
        human = reading.human
        points = human_tips(human)
        if points is None:  # no skeleton: the affine command
            out = self.base.affine(human)
        else:
            rotation = self.base._leap_basis @ human_palm_basis(human, self.cfg.flip_normal).T
            points = (points - points[0]) @ rotation.T  # LEAP palm frame, wrist at origin
            points[0] = -self.origin / self.scaling  # fitted wrist: s (tip - w) = s tip + o
            target = points[TASK] - points[ORIGIN]
            q = self._optimize(target)
            self.last_qpos = q
            self._lp = q.copy() if self._lp is None else self._lp + LOW_PASS_ALPHA * (q - self._lp)
            out = np.degrees(self._lp) - self.cfg.urdf_offset_deg
        self._last = (reading.timestamp, out)
        return out.copy()

    def palm_points(self, human: HumanHand) -> np.ndarray:
        rotation = self.base._leap_basis @ human_palm_basis(human, self.cfg.flip_normal).T
        points = human_tips(human)
        return (points - points[0]) @ rotation.T

    def fit_scale_origin(self, hands) -> tuple[float, np.ndarray]:
        """Least squares  robot_tip ~ o + s human_tip  (wrist frame) over the index, middle and
        ring tips of the given poses, the robot at the affine command of each pose. Thumb left
        out: its open pose is where the two hands differ most."""
        rows, rhs = [], []
        for human in hands:
            h = self.palm_points(human)
            q = dict(zip(JOINTS, np.radians(self.base.affine(human) + self.cfg.urdf_offset_deg)))
            for i, link in ((2, TIP_LINKS[1]), (3, TIP_LINKS[2]), (4, TIP_LINKS[3])):
                rows.append(np.column_stack([h[i], np.eye(3)]))
                rhs.append(self.chain.link_position(link, q))
        sol, *_ = np.linalg.lstsq(np.vstack(rows), np.concatenate(rhs), rcond=None)
        return float(sol[0]), sol[1:]

    def _optimize(self, target_vector: np.ndarray) -> np.ndarray:
        dist = np.linalg.norm(target_vector[:LEN_PROJ], axis=1)
        p = self.projected
        p[:LEN_S1][dist[:LEN_S1] < PROJECT_DIST] = True
        p[:LEN_S1][dist[:LEN_S1] > ESCAPE_DIST] = False
        p[LEN_S1:] = np.logical_and(p[:LEN_S1][S2_ORIGIN], p[:LEN_S1][S2_TASK])
        p[LEN_S1:] = np.logical_and(p[LEN_S1:], dist[LEN_S1:] <= 0.03)
        weight = np.where(p, np.array([200.0] * 3 + [400.0] * 3), 1.0)
        weight = np.concatenate([weight, np.full(N_FINGERS, LEN_PROJ + N_FINGERS, float)])
        normal = target_vector * self.scaling
        direction = target_vector[:LEN_PROJ] / (dist[:, None] + 1e-6)
        reference = np.where(p[:, None], direction * PROJECTED_DIST[:, None], normal[:LEN_PROJ])
        reference = np.concatenate([reference, normal[LEN_PROJ:]])
        last = np.clip(self.last_qpos, [b[0] for b in self.bounds], [b[1] for b in self.bounds])

        def objective(x: np.ndarray):
            q = dict(zip(JOINTS, x))
            pos, jac = [np.zeros(3)], [np.zeros((3, 16))]  # wrist = "base" origin
            for link in TIP_LINKS:
                p_link, j_link = self.chain.position_jacobian(link, q, JOINTS)
                pos.append(p_link)
                jac.append(j_link)
            pos, jac = np.array(pos), np.array(jac)
            robot_vec = pos[TASK] - pos[ORIGIN]
            diff = robot_vec - reference
            r = np.linalg.norm(diff, axis=1)
            value, slope = _huber(r)
            n = len(r)
            cost = float((value * weight).sum() / n + NORM_DELTA * np.sum((x - last) ** 2))
            g_vec = (slope * weight / n / np.maximum(r, 1e-12))[:, None] * diff  # d cost / d vec
            grad = np.zeros(16)
            for k in range(n):
                grad += g_vec[k] @ (jac[TASK[k]] - jac[ORIGIN[k]])
            grad += 2.0 * NORM_DELTA * (x - last)
            return cost, grad

        res = minimize(objective, last, jac=True, method="SLSQP", bounds=self.bounds,
                       options={"ftol": 1e-6, "maxiter": 100})
        return np.asarray(res.x)
