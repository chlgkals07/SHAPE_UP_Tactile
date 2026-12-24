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

With touch, s becomes one s_i per digit. A digit that feels the object stays where it is while the
operator closes on (its motors keep their preload); a digit that feels nothing while another one holds
the object closes ahead, up to ``ahead``. Opening is never held back. (An earlier version pushed every
idle sensor along its own normal: on this weak hand that shoved the object out and lost sensors.)

and the command is y + w (q - y): y = the ik_tactile_unbend command, w = the gate (the operator's
fingers close, and the thumb is not at one fingertip only), so an open hand and a pinch give y. The estimate of d is the minimum-variance estimate used to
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
    ahead: float = 0.3  # an idle digit closes at most this much further than the operator, in s
    rate: float = 0.6  # ... at this speed, 1/s
    hold: float = 0.3  # a touching digit stays at most this much behind the operator
    wrap_mm: float = 8.0  # a finger with one of tip and pad on the object brings the other in by up to this
    wrap_mm_s: float = 20.0
    on_n: float = 0.2
    rate_mm_s: float = 30.0  # advance of an idle sensor while another one holds the object
    fade_mm_s: float = 60.0
    max_mm: float = 10.0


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
                 prior: TactileMapConfig | None = None) -> None:
        super().__init__(cfg, calibration, fist_pose, chain, options or ThumbTactileConfig(unbend=True))
        self._map = c = prior or TactileMapConfig()
        with np.load(c.prior) as f:
            self._closed, self._start = np.array(f["full"]), np.array(f["open"])
            precision = np.linalg.inv(np.array(f["cov"])) / max(c.spread, 1e-9)
        # The DIP and the thumb carry no operator deviation: the synergy decides them.
        trust = np.diag(np.array([c.side_deg**-2.0, c.flex_deg**-2.0, c.flex_deg**-2.0, 0.0] * 3 + [0.0] * 4))
        self._system = trust + precision
        self._gain = np.linalg.solve(self._system, trust)
        self._touch: dict[str, float] = {}
        self._extra = np.zeros(len(LINK_JOINTS))  # s_i - s per digit
        self._s_last = 0.0
        self._wrap = {f: np.zeros(2) for f in PARTNER_SLICE}  # mm: tip, pad
        self._patch = {s["place"]: (s["link"], np.mean(s["taxels_m"], axis=0), np.array(s["frame_rot"])[:, 2])
                       for s in json.loads(SENSORS_JSON.read_text(encoding="utf-8"))["sensors"]}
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
        self.last_guide_weight = w = (1.0 - self.pinch_alone(human)) * (
            1.0 - smoothstep_weight(self.closing(human), *self._map.closing))
        if w == 0.0:
            self._extra[:] = 0.0
            for u in self._wrap.values():
                u[:] = 0.0
            return y[THUMB]
        q = self.synergy(y)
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
        per_joint = np.full(16, s)
        if self._map.touch:
            for extra, joints in zip(self._digit_closing(s), LINK_JOINTS.values()):
                per_joint[list(joints)] += extra
        q = self._start + per_joint * (self._closed - self._start) + self._gain @ own
        if self._map.touch and self._map.wrap_mm > 0.0:
            for f in PARTNER_SLICE:
                q[PARTNER_SLICE[f].start + 1:PARTNER_SLICE[f].stop] += self._wrap_step(f, q)
        return q

    def _wrap_step(self, f: str, q_deg: np.ndarray) -> np.ndarray:
        """MCP, PIP, DIP change (deg) that moves the idle one of finger f's two sensors onto the object
        and leaves the pressing depth of the other one unchanged: A dq = u, least joint motion."""
        c, u, places = self._map, self._wrap[f], (f"{f}_tip", f"{f}_pad")
        on = np.array([self._touch.get(p, 0.0) > c.on_n for p in places])
        if on.sum() == 1:
            u[~on] = np.minimum(u[~on] + c.wrap_mm_s * self._dt, c.wrap_mm)
        elif not on.any():
            u -= np.minimum(u, c.wrap_mm_s * self._dt)
        if not u.any():
            return np.zeros(3)
        first = PARTNER_SLICE[f].start
        joints = {str(first + k): np.radians(q_deg[first + k] + self._cfg.urdf_offset_deg[first + k]) for k in range(4)}
        rows = []
        for place in places:
            link, point, normal = self._patch[place]
            rot, _ = self._chain.link_pose(link, joints)
            rows.append((rot @ normal) @ self._chain.position_jacobian(link, joints, [str(first + k) for k in (1, 2, 3)], point)[1])
        a = np.array(rows) * 1000.0 * np.pi / 180.0  # mm per degree
        step = a.T @ np.linalg.solve(a @ a.T + 0.05 * np.eye(2), u)
        return np.clip(step, -40.0, 40.0)

    def _digit_closing(self, s: float) -> np.ndarray:
        """s_i - s for every digit, from which digits feel the object now."""
        c, step = self._map, s - self._s_last
        self._s_last = s
        on = np.array([max(self._touch.get(f"{d}_tip", 0.0), self._touch.get(f"{d}_pad", 0.0)) > c.on_n
                       for d in LINK_JOINTS])
        if on.any():
            self._extra[on] -= max(step, 0.0)  # closing on moves the others, not the ones that hold
            self._extra[~on] += c.rate * self._dt
        else:
            self._extra -= np.sign(self._extra) * np.minimum(np.abs(self._extra), c.rate * self._dt)
        # Within s of zero: when the operator opens, no digit is held closed or bent back.
        self._extra = np.clip(self._extra, -min(c.hold, s), min(c.ahead, s, max(c.s_max - s, 0.0)))
        return self._extra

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
