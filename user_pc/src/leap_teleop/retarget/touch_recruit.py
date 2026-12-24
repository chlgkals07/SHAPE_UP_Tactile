"""Bring the idle tactile sensors into a whole-hand grasp (sim only so far).

A glove command decides how far each finger closes; it does not know which phalanx meets the
object, so in the cup/bottle bench either the fingertips or the middle-phalanx pads touch, rarely
both. This wraps a retargeter and uses the freedom the operator does not control, driven by touch:

  finger (MCP, PIP, DIP; sensors: tip, pad): with n . v the speed of a sensor along its own outward
  normal, A(q) = [n_tip J_tip; n_pad J_pad] is 2 x 3. When only one of the two feels the object,
      dq = A^+ (0, u)
  advances the other by u mm and leaves the first one's pressing depth unchanged (it may slide
  along the surface). Holding the tip still instead gives the pad only 0.5 mm per 10 deg.
  thumb (12-15): when a finger holds the object and the thumb feels nothing, it advances toward
  the virtual finger (mean of the index and middle tip sensors) until it touches.

u grows at a fixed rate until touch, is bounded, and fades when the finger loses the object. All
of it is scaled by the base's whole-hand weight: an open hand or a pinch gives the base command.
Nothing about the object is assumed. Without touch data the output is the base command.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from leap_teleop.retarget.manus_leap import PARTNER_SLICE, THUMB, _unit
from leap_teleop.types import Reading

SENSORS_JSON = Path(__file__).resolve().parents[3] / "assets/leap_v7/sensors.json"
DIGITS = {**{f: tuple(range(s.start + 1, s.stop)) for f, s in PARTNER_SLICE.items()},
          "thumb": tuple(range(THUMB.start, THUMB.stop))}


@dataclass(frozen=True)
class TouchRecruitConfig:
    on_n: float = 0.3  # a sensor feels the object above this
    rate_mm_s: float = 30.0  # advance of the idle sensor
    fade_mm_s: float = 60.0  # back to the operator's command when the digit feels nothing
    regain_s: float = 0.5  # keep looking for a lost contact this long, then fade
    finger_max_mm: float = 30.0
    thumb_max_mm: float = 40.0
    joint_max_deg: float = 45.0  # largest change of any joint
    damping_mm: float = 5.0  # of the pseudo-inverse, near singular poses
    fingers: bool = True  # pad on the object -> wrap the tip around it
    seek_pad: bool = False  # tip on the object -> press the pad in: breaks a thumb-fingertip hold (bottle)
    thumb: bool = True
    thumb_balance: bool = False  # tip and pad of the thumb too: they share one link, and it lost contacts


class TouchRecruitRetargeter:
    def __init__(self, base, chain, options: TouchRecruitConfig | None = None,
                 sensors_json: Path = SENSORS_JSON) -> None:
        self.base, self._chain, self._opt = base, chain, options or TouchRecruitConfig()
        self._offset = base._cfg.urdf_offset_deg
        self._patch = {}
        for s in json.loads(Path(sensors_json).read_text(encoding="utf-8"))["sensors"]:
            self._patch[s["place"]] = (s["link"], np.mean(s["taxels_m"], axis=0),
                                       np.array(s["frame_rot"])[:, 2])
        self._touch: dict[str, float] = {}
        self._advance = {d: np.zeros(2) for d in DIGITS}  # mm: tip, pad
        self._holding: dict[str, np.ndarray] = {}  # which of tip, pad touched last
        self._lost_s: dict[str, float] = {}
        self._reach = 0.0  # mm: thumb toward the virtual finger
        self._last: tuple[float, np.ndarray] | None = None

    def __getattr__(self, name):  # affine, thumb_targets, ... for callers of the base
        if name.startswith("__") or name == "base":
            raise AttributeError(name)
        return getattr(self.base, name)

    def feel(self, newtons: dict[str, float]) -> None:
        """Newest pressing force per sensor place ("index_tip", "index_pad", ...)."""
        self._touch = dict(newtons)

    def _pose(self, place: str, joints: dict) -> tuple[np.ndarray, np.ndarray]:
        link, point, normal = self._patch[place]
        rotation, position = self._chain.link_pose(link, joints)
        return position + rotation @ point, rotation @ normal

    def _jacobian(self, place: str, digit: str, q: np.ndarray) -> np.ndarray:
        """(3, n) m/rad of the sensor centre for the digit's flexion (or thumb) joints."""
        joints = self._joints(digit, q)
        here, step, columns = self._pose(place, joints)[0], 1e-4, []
        for j in DIGITS[digit]:
            moved = dict(joints)
            moved[str(j)] += step
            columns.append((self._pose(place, moved)[0] - here) / step)
        return np.array(columns).T

    @staticmethod
    def _joints(digit: str, q: np.ndarray) -> dict:
        s = THUMB if digit == "thumb" else PARTNER_SLICE[digit]
        return {str(j): q[j] for j in range(s.start, s.stop)}

    def _solve(self, rows: np.ndarray, advance_mm: np.ndarray) -> np.ndarray:
        damp = (self._opt.damping_mm / 1000.0) ** 2
        return rows.T @ np.linalg.solve(rows @ rows.T + damp * np.eye(len(rows)), advance_mm / 1000.0)

    def _update(self, dt: float, weight: float) -> None:
        opt = self._opt
        feels = {p: self._touch.get(p, 0.0) > opt.on_n for p in self._patch}
        fingers = [f for f in PARTNER_SLICE if feels[f"{f}_tip"] or feels[f"{f}_pad"]]
        for digit, u in self._advance.items():
            limit = opt.thumb_max_mm if digit == "thumb" else opt.finger_max_mm
            touch = np.array([feels[f"{digit}_tip"], feels[f"{digit}_pad"]])
            on = weight > 0.0 and (opt.thumb and opt.thumb_balance if digit == "thumb" else opt.fingers)
            if on and touch.any():
                if touch[1] or opt.seek_pad:
                    u[~touch] += opt.rate_mm_s * dt
                self._holding[digit] = touch
                self._lost_s[digit] = 0.0
            elif on and digit in self._holding and self._lost_s[digit] < opt.regain_s:
                # The sensor that held the object slipped off: press that one again, do not start over.
                u[self._holding[digit]] += opt.rate_mm_s * dt
                self._lost_s[digit] += dt
            elif not (on and digit == "thumb" and fingers):
                u -= np.minimum(u, opt.fade_mm_s * dt)
            np.clip(u, 0.0, limit, out=u)
        thumb = feels["thumb_tip"] or feels["thumb_pad"]
        if weight > 0.0 and opt.thumb and fingers:
            self._reach += 0.0 if thumb else opt.rate_mm_s * dt
        else:
            self._reach -= min(self._reach, opt.fade_mm_s * dt)
        self._reach = min(self._reach, opt.thumb_max_mm)

    def __call__(self, reading: Reading) -> np.ndarray:
        if self._last is not None and reading.timestamp <= self._last[0]:
            return self._last[1].copy()
        command = self.base(reading)
        dt = 0.0 if self._last is None else min(reading.timestamp - self._last[0], 0.1)
        weight = float(getattr(self.base, "last_grasp_weight", 0.0))
        self._update(dt, weight)
        q, bound = np.radians(command + self._offset), np.radians(self._opt.joint_max_deg)
        output = command.copy()
        for digit, u in self._advance.items():
            reach = self._reach if digit == "thumb" else 0.0
            if weight == 0.0 or (not u.any() and reach == 0.0):
                continue
            joints, change = self._joints(digit, q), np.zeros(len(DIGITS[digit]))
            if reach:
                centre = self._pose("thumb_tip", joints)[0]
                virtual = np.mean([self._pose(f"{f}_tip", self._joints(f, q))[0]
                                   for f in ("index", "middle")], axis=0)
                change += self._solve(self._jacobian("thumb_tip", digit, q),
                                      reach * _unit(virtual - centre))
            if u.any():
                places = (f"{digit}_tip", f"{digit}_pad")
                rows = np.array([self._pose(p, joints)[1] @ self._jacobian(p, digit, q) for p in places])
                change += self._solve(rows, u)
            index = list(DIGITS[digit])
            output[index] += weight * np.degrees(np.clip(change, -bound, bound))
        self._last = (reading.timestamp, output)
        return output.copy()
