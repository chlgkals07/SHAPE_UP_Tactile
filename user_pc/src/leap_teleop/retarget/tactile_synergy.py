"""Tactile closing synergy: a power-grasp mode whose finger ratios were chosen for the tactile sensors
(``leap_manus --thumb tactile --grasp synergy``; checked in simulation only).

Offline (sim/closing_synergy.py) ONE closing command m* is searched that holds many random objects with
the thumb opposed and as many fingertip and middle-phalanx sensors on them as possible. It is
object-blind: the hand's weak motors give way, so one command settles differently on every object, and
the ratio in which the joints close decides which phalanx meets it. Online, per tick (deg):

    q = m(s) + a e          m(s) = m0 + s (m* - m0)
    command = y + w (q - y)

  s  how far to close: the operator's mean MCP and PIP flexion, on the scale of m
  e  each finger's own MCP, PIP and side motion beside that mean; a = finger_free, side_free. The DIPs
     and the thumb follow the synergy only: that is where the freedom is taken away
  y  the ik_tactile_unbend command; w = the gate: 0 for an open hand and for a pinch (pinch_alone)

Linear in the operator's input: no solver, no solution branches to jump between, nothing about the object.

With contact feedback (``touch``) s becomes one s_i per digit:
  arrest    a digit that feels the object follows the operator's further closing only to ``hold`` behind
  catch up  a digit that feels nothing while another one holds the object closes ahead, up to ``ahead``
  wrap      a finger with one of tip and pad on the object brings the other in by up to ``wrap_mm``; the
            pressing depth of the first stays: least-norm dq of [n_tip J_tip; n_pad J_pad] dq = (0, u)
Opening is never held back. ``source`` "current" guesses contact from the motor currents instead of the
tactile sensors (arrest and catch up only: it cannot tell tip AND pad from tip).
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

SYNERGY = Path(__file__).resolve().parents[3] / "assets/grasp_synergy/leap_v7.npz"
CURL = [1, 2, 5, 6, 9, 10]  # MCP and PIP flexion of the three fingers
LINK_JOINTS = {**{f: tuple(range(s.start, s.stop)) for f, s in PARTNER_SLICE.items()},
               "thumb": tuple(range(THUMB.start, THUMB.stop))}


@dataclass(frozen=True)
class SynergyConfig:
    closing: tuple[float, float] = (0.2, 0.4)  # the gate, as in PowerGuideConfig
    file: str = str(SYNERGY)
    finger_free: float = 0.9  # share of each finger's own MCP and PIP motion that is kept
    side_free: float = 0.7
    dead_deg: float = 0.0  # MCP and PIP deviations below this are taken as noise, larger ones lose it
    s_max: float = 1.3
    touch: bool = False  # use contact feedback
    source: str = "tactile"  # or "current": touch guessed from the motor currents (touch_from_current)
    contact_ma: float = 80.0
    on_n: float = 0.2
    ahead: float = 0.3  # an idle digit closes at most this much further than the operator, in s
    rate: float = 0.6  # ... at this speed, 1/s
    hold: float = 0.1  # a touching digit stays at most this much behind the operator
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


class TactileSynergyRetargeter(ThumbTactileRetargeter):
    def __init__(self, cfg, calibration, fist_pose, chain, options: ThumbTactileConfig | None = None,
                 synergy: SynergyConfig | None = None) -> None:
        super().__init__(cfg, calibration, fist_pose, chain, options or ThumbTactileConfig(unbend=True))
        self._syn = c = synergy or SynergyConfig()
        with np.load(c.file) as f:
            self._closed, self._start = np.array(f["full"]), np.array(f["open"])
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
        if self._syn.source == "tactile":
            self._touch = dict(newtons)

    def feel_current(self, error_deg: np.ndarray, speed_dps: np.ndarray) -> None:
        """Command - measured angle and joint speed, for source "current"."""
        if self._syn.source == "current":
            self._touch = touch_from_current(error_deg, speed_dps, self._syn.contact_ma)

    def __call__(self, reading: Reading) -> np.ndarray:
        if self._now is not None and reading.timestamp > self._now:
            self._dt = min(reading.timestamp - self._now, 0.1)
        self._now = reading.timestamp
        return super().__call__(reading)

    def thumb_ik(self, human: HumanHand, command: np.ndarray) -> np.ndarray:
        y = command.copy()  # fingers from the glove; the thumb IK may unbend them for a pinch
        y[THUMB] = super().thumb_ik(human, command)
        self.last_guide_weight = w = (1.0 - self.pinch_alone(human)) * (
            1.0 - smoothstep_weight(self.closing(human), *self._syn.closing))
        if w == 0.0:
            self._extra[:] = 0.0
            for u in self._wrap.values():
                u[:] = 0.0
            return y[THUMB]
        q = self.synergy(y)
        q = np.clip(q, self._low(), self._high())
        command[:12] += w * (q[:12] - command[:12])
        return y[THUMB] + w * (q[THUMB] - y[THUMB])

    def synergy(self, y: np.ndarray, fingers=tuple(PARTNER_SLICE)) -> np.ndarray:
        """m(s) + a e for the operator's command ``y`` (deg); s and the mean over ``fingers``."""
        curl = [PARTNER_SLICE[f].start + k for f in fingers for k in (1, 2)]
        self.last_closing = s = float(np.clip((y[curl].mean() - self._start[curl].mean())
                                              / (self._closed[curl].mean() - self._start[curl].mean()),
                                              0.0, self._syn.s_max))
        own = np.zeros(16)
        for joint in (0, 1, 2):
            at = [PARTNER_SLICE[f].start + joint for f in fingers]
            if joint == 0:
                own[at] = self._syn.side_free * y[at]
                continue
            e = y[at] - y[at].mean()
            own[at] = self._syn.finger_free * np.sign(e) * np.maximum(np.abs(e) - self._syn.dead_deg, 0.0)
        per_joint = np.full(16, s)
        if self._syn.touch:
            for extra, joints in zip(self._digit_closing(s), LINK_JOINTS.values()):
                per_joint[list(joints)] += extra
        q = self._start + per_joint * (self._closed - self._start) + own
        if self._syn.touch and self._syn.wrap_mm > 0.0 and self._syn.source == "tactile":  # current: tip OR pad
            for f in PARTNER_SLICE:
                q[PARTNER_SLICE[f].start + 1:PARTNER_SLICE[f].stop] += self._wrap_step(f, q)
        return q

    def _wrap_step(self, f: str, q_deg: np.ndarray) -> np.ndarray:
        """MCP, PIP, DIP change (deg) that moves the idle one of finger f's two sensors onto the object
        and leaves the pressing depth of the other one unchanged: A dq = u, least joint motion."""
        c, u, places = self._syn, self._wrap[f], (f"{f}_tip", f"{f}_pad")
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
        c, step = self._syn, s - self._s_last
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
