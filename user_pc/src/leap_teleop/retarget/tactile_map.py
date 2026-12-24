"""Tactile closing synergy: a power-grasp mode learned from what the sensors feel (simulation only).

Offline (sim/closing_synergy.py), ONE closing command m* is searched that loads as many tactile sensors
as possible over many random objects while still holding them. It is object-blind: the hand's weak
motors give way, so the same command settles differently on every object, and the RATIO in which the
joints close decides which phalanx meets it. The search also leaves a covariance S: how far each joint
may move before the sensors are lost.

Online, one small quadratic problem per tick gives all 16 joint commands (deg):

    q = m(s) + d,   m(s) = m0 + s (m* - m0)          how far to close: the operator's mean finger flexion
    d = argmin (d - e)' R^-1 (d - e) + d' (k S)^-1 d   what is left to each finger: e = the operator's own
                                                     deviation from the mean of the three fingers
        + sum_i (n_i J_i d' - u_i)^2 / t_i^2         touch (optional): an idle sensor goes u_i along its
                                                     normal, a sensor that holds the object stays

and the command is y + w (q - y): y = the ik_tactile_unbend command, w = the gate (closing of the
operator's fingers), so an open hand gives y. The estimate of d is the minimum-variance estimate used to
rebuild hand poses from few glove sensors (Bianchi, Salaris, Bicchi, IJRR 2013), with a covariance of the
ROBOT's grasps. Closed form, linear in the operator's input: no solution branches to jump between.
Nothing about the object is used.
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
CURL = [1, 2, 5, 6, 9, 10]  # MCP and PIP flexion of the three fingers
LINK_JOINTS = {**{f: tuple(range(s.start, s.stop)) for f, s in PARTNER_SLICE.items()},
               "thumb": tuple(range(THUMB.start, THUMB.stop))}


@dataclass(frozen=True)
class TactileMapConfig:
    closing: tuple[float, float] = (0.2, 0.4)  # the gate, as in PowerGuideConfig
    prior: str = str(PRIOR)
    spread: float = 4.0  # k: 0 = the synergy alone, large = every finger its own deviation
    flex_deg: float = 10.0  # 1 sd: how loosely the operator's own flexion, side motion is followed
    side_deg: float = 20.0
    s_max: float = 1.3
    touch: bool = False  # use the touch term
    source: str = "tactile"  # or "current": touch guessed from the motor currents (touch_from_current)
    contact_ma: float = 80.0
    on_n: float = 0.2
    rate_mm_s: float = 30.0  # advance of an idle sensor while another one holds the object
    fade_mm_s: float = 60.0
    max_mm: float = 10.0
    touch_mm: float = 3.0  # s of an advancing sensor
    hold_mm: float = 1.0  # ... of a sensor that already holds the object
    joint_max_deg: float = 40.0  # largest change by touch


def touch_from_current(error_deg: np.ndarray, speed_dps: np.ndarray, contact_ma: float,
                       ma_per_deg: float = 26.4, lag_s: float = 0.03) -> dict[str, float]:
    """Which sensor places probably press, without tactile data: {place: 1.0 or 0.0}.

    A force on the fingertip bends the last joint back; a force on the middle phalanx leaves the last
    joint free and loads only the joints before it. ``error_deg``: command - measured, 16 joints; the
    part that a moving joint lags anyway is taken off. The thumb has both sensors on its last link, so
    only its tip is reported. It cannot tell the sensor from the bare side of the same link."""
    push = ma_per_deg * (np.asarray(error_deg) - lag_s * np.asarray(speed_dps))
    out = {}
    for f, s in PARTNER_SLICE.items():
        mcp, pip, dip = push[s.start + 1:s.stop] > contact_ma
        out[f"{f}_tip"], out[f"{f}_pad"] = float(dip), float((mcp or pip) and not dip)
    out["thumb_tip"] = float(np.abs(push[THUMB]).max() > contact_ma)
    out["thumb_pad"] = 0.0
    return out


class TactileMapRetargeter(ThumbTactileRetargeter):
    def __init__(self, cfg, calibration, fist_pose, chain, options: ThumbTactileConfig | None = None,
                 prior: TactileMapConfig | None = None, sensors_json: Path = SENSORS_JSON) -> None:
        super().__init__(cfg, calibration, fist_pose, chain, options or ThumbTactileConfig(unbend=True))
        self._map = c = prior or TactileMapConfig()
        with np.load(c.prior) as f:
            self._closed, self._start = np.array(f["full"]), np.array(f["open"])
            precision = np.linalg.inv(np.array(f["cov"])) / max(c.spread, 1e-9)
        # The DIP and the thumb carry no operator deviation: the synergy decides them.
        trust = np.diag(np.array([c.side_deg**-2.0, c.flex_deg**-2.0, c.flex_deg**-2.0, 0.0] * 3 + [0.0] * 4))
        self._system = trust + precision
        self._gain = np.linalg.solve(self._system, trust)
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
        if self._map.source == "tactile":
            self._touch = dict(newtons)

    def feel_current(self, error_deg: np.ndarray, speed_dps: np.ndarray) -> None:
        """Command - measured angle and joint speed, for source "current"."""
        if self._map.source == "current":
            self._touch = touch_from_current(error_deg, speed_dps, self._map.contact_ma)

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
        q = self.synergy(y)
        if self._map.touch:
            q = q + w * self._touch_step(q, self._system)
        q = np.clip(q, self._low(), self._high())
        command[:12] += w * (q[:12] - command[:12])
        return y[THUMB] + w * (q[THUMB] - y[THUMB])

    def synergy(self, y: np.ndarray) -> np.ndarray:
        """m(s) + d for the operator's command ``y`` (deg)."""
        flex = y[CURL]
        self.last_closing = s = float(np.clip((flex.mean() - self._start[CURL].mean())
                                              / (self._closed[CURL].mean() - self._start[CURL].mean()),
                                              0.0, self._map.s_max))
        own = np.zeros(16)
        for joint in (0, 1, 2):
            values = y[[joint, joint + 4, joint + 8]]
            own[[joint, joint + 4, joint + 8]] = values - (values.mean() if joint else 0.0)
        return self._start + s * (self._closed - self._start) + self._gain @ own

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
