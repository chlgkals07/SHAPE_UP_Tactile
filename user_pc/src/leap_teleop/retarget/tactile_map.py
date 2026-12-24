"""MAP retargeting with a tactile grasp prior (simulation only).

One quadratic problem per tick, over all 16 joint commands q (rad):

    (q - y)' R^-1 (q - y)                what the operator asks for: y = the ik_tactile_unbend command,
                                         R = how little each of its joints says about the grasp
  + w k (q - m)' S^-1 (q - m)            what grasps that load many sensors look like: N(m, S) fitted to
                                         closing commands found in simulation (``fit_prior``)
  + sum_i (n_i J_i (q - q0) - u_i)^2 / s^2   touch: idle sensor i goes u_i along its own normal, a
                                         sensor that holds the object keeps its depth (u_i = 0)

w is the power-grasp gate (closing of the operator's fingers), so an open hand or a pinch gives y. The
first two terms are the minimum-variance estimate used to reconstruct hand poses from few glove sensors
(Bianchi, Salaris, Bicchi, IJRR 2013), with a grasp prior of the ROBOT. S couples the joints: closing the
fingers also opposes the thumb, and a touch correction is shared by the joints that move together in
good grasps. Nothing about the object is used while teleoperating. Closed form, no iterations.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from leap_teleop.retarget.manus_leap import PARTNER_SLICE, THUMB, smoothstep_weight
from leap_teleop.retarget.thumb_tactile import ThumbTactileConfig, ThumbTactileRetargeter
from leap_teleop.retarget.touch_recruit import SENSORS_JSON
from leap_teleop.types import HumanHand, Reading

PRIOR = Path(__file__).resolve().parents[3] / "assets/grasp_prior/touch.npz"
LINK_JOINTS = {**{f: tuple(range(s.start, s.stop)) for f, s in PARTNER_SLICE.items()},
               "thumb": tuple(range(THUMB.start, THUMB.stop))}


@dataclass(frozen=True)
class TactileMapConfig:
    closing: tuple[float, float] = (0.2, 0.4)  # the gate, as in PowerGuideConfig
    prior: str = str(PRIOR)
    strength: float = 1.0  # k
    flex_deg: float = 10.0  # operator's MCP and PIP flexion, 1 sd
    dip_deg: float = 25.0
    side_deg: float = 12.0
    thumb_deg: float = 40.0
    touch: bool = False  # use the touch term
    on_n: float = 0.2
    rate_mm_s: float = 30.0  # advance of an idle sensor while another one holds the object
    fade_mm_s: float = 60.0
    max_mm: float = 25.0
    touch_mm: float = 3.0  # s of an advancing sensor
    hold_mm: float = 1.0  # ... of a sensor that already holds the object
    joint_max_deg: float = 40.0  # largest change by touch


def fit_prior(commands_deg: np.ndarray, floor_deg: float = 4.0) -> tuple[np.ndarray, np.ndarray]:
    """Mean and covariance (deg) of closing commands (n, 16)."""
    q = np.asarray(commands_deg, dtype=np.float64)
    return q.mean(0), np.cov(q.T) + floor_deg**2 * np.eye(q.shape[1])


class TactileMapRetargeter(ThumbTactileRetargeter):
    def __init__(self, cfg, calibration, fist_pose, chain, options: ThumbTactileConfig | None = None,
                 prior: TactileMapConfig | None = None, sensors_json: Path = SENSORS_JSON) -> None:
        super().__init__(cfg, calibration, fist_pose, chain, options or ThumbTactileConfig(unbend=True))
        self._map = c = prior or TactileMapConfig()
        with np.load(c.prior) as f:
            self._mean = np.array(f["mean"])
            self._precision = np.linalg.inv(np.array(f["cov"]))
        sd = np.array([c.side_deg, c.flex_deg, c.flex_deg, c.dip_deg] * 3 + [c.thumb_deg] * 4)
        self._trust = np.diag(sd**-2.0)
        self._patch = {s["place"]: (s["link"], np.mean(s["taxels_m"], axis=0), np.array(s["frame_rot"])[:, 2])
                       for s in json.loads(Path(sensors_json).read_text(encoding="utf-8"))["sensors"]}
        self._places = tuple(self._patch)
        self._touch: dict[str, float] = {}
        self._advance = np.zeros(len(self._places))  # mm
        self._now: float | None = None
        self._dt = 0.0
        self.last_guide_weight = 0.0

    def feel(self, newtons: dict[str, float]) -> None:
        """Newest pressing force per sensor place."""
        self._touch = dict(newtons)

    def __call__(self, reading: Reading) -> np.ndarray:
        if self._now is not None and reading.timestamp > self._now:
            self._dt = min(reading.timestamp - self._now, 0.1)
        self._now = reading.timestamp
        return super().__call__(reading)

    def thumb_ik(self, human: HumanHand, command: np.ndarray) -> np.ndarray:
        y = command.copy()  # fingers from the glove; the thumb IK may unbend them for a pinch
        y[THUMB] = super().thumb_ik(human, command)
        self.last_guide_weight = w = 1.0 - smoothstep_weight(self.closing(human), *self._map.closing)
        if w == 0.0:
            self._advance[:] = 0.0
            return y[THUMB]
        normal, held = self._trust + w * self._map.strength * self._precision, y
        q = np.linalg.solve(normal, self._trust @ y + w * self._map.strength * self._precision @ self._mean)
        if self._map.touch:
            q = q + w * self._touch_step(q, normal)
        q = np.clip(q, self._low(), self._high())
        command[:12] += w * (q[:12] - command[:12])
        return held[THUMB] + w * (q[THUMB] - held[THUMB])

    def _low(self) -> np.ndarray:
        if not hasattr(self, "_bounds"):
            lo, hi = self._chain.limits([str(i) for i in range(16)])
            lo, hi = lo.copy(), hi.copy()
            lo[THUMB], hi[THUMB] = self._lower, self._upper
            self._bounds = np.degrees(lo) - self._cfg.urdf_offset_deg, np.degrees(hi) - self._cfg.urdf_offset_deg
        return self._bounds[0]

    def _high(self) -> np.ndarray:
        self._low()
        return self._bounds[1]

    # ---- touch ---------------------------------------------------------------------------------
    def _faces(self, q_deg: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Per sensor: centre (m), outward normal, and d(centre)/dq (sensors, 3, 16) in mm per degree."""
        q = np.radians(q_deg + self._cfg.urdf_offset_deg)
        joints, names = {str(j): v for j, v in enumerate(q)}, [str(j) for j in range(16)]
        centres, normals, jacobians = [], [], []
        for link, point, normal in (self._patch[p] for p in self._places):
            rot, _ = self._chain.link_pose(link, joints)
            centre, jac = self._chain.position_jacobian(link, joints, names, point)
            centres.append(centre)
            normals.append(rot @ normal)
            jacobians.append(jac)
        return np.array(centres), np.array(normals), np.array(jacobians) * 1000.0 * np.pi / 180.0

    def _rows(self, q_deg: np.ndarray) -> np.ndarray:
        """(sensors, 16): speed of each sensor along its own outward normal, mm per degree."""
        _, normals, jacobians = self._faces(q_deg)
        return np.einsum("ik,ikj->ij", normals, jacobians)

    def _touch_step(self, q: np.ndarray, normal: np.ndarray) -> np.ndarray:
        c = self._map
        on = np.array([self._touch.get(p, 0.0) > c.on_n for p in self._places])
        if on.any():
            self._advance[~on] = np.minimum(self._advance[~on] + c.rate_mm_s * self._dt, c.max_mm)
        else:
            self._advance = np.maximum(self._advance - c.fade_mm_s * self._dt, 0.0)
        if not self._advance.any():
            return np.zeros(16)
        # Centimetres of advance turn the normals: solve half of it, then linearise again there.
        start, normals, jac = self._faces(q)
        weight, step = np.where(on, c.hold_mm, c.touch_mm) ** -2.0, np.zeros(16)
        for part in (0.5, 1.0):
            if step.any():
                centres, _, jac = self._faces(q + step)
            else:
                centres = start
            rows = np.einsum("ik,ikj->ij", normals, jac)
            moved = 1000.0 * np.sum((centres - start) * normals, axis=1)
            wanted = part * np.where(on, 0.0, self._advance) + rows @ step - moved
            step = np.linalg.solve(normal + (rows.T * weight) @ rows, (rows.T * weight) @ wanted)
            step = np.clip(step, -c.joint_max_deg, c.joint_max_deg)
        return step
