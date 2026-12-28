"""Hand control with few numbers: which common motion the operator makes, and how far it is closed
(``leap_manus --thumb tactile --grasp primitives``; checked in simulation only).

Most of what the glove adds to a grasp is not fast noise (under 0.4 deg above 5 Hz) but joints that do not
agree with each other: idle fingers follow 15-35 % of a pinch, and the last index joint straightens when the
one before it bends. A filter cannot remove that, fewer free joints can. The motions are named after the
fingers that take part:

    I  index pinch      IM   tripod                   IMR  wrap: the tactile closing synergy
    M  middle pinch     R    ring pinch (thumb IK)    MR   the wrap with a free index finger

A softmax over closing and thumb-finger distances gives one weight per motion (``modes``; fitted on labelled
takes with 5 deg of glove error, also half closed, sim/hand_modes.py). The motions are blended with these weights, and a
motion already under way gets a bonus, so a hand between two of them does not flicker.

  I, M, IM  a path found in simulation (sim/pinch_paths.py, sim/pinch_search.py) as a function of one number,
            the operator's thumb-finger distance: the tactile faces stay opposed all the way to the touch
  IMR, MR   one number too, the mean flexion of the fingers that take part (tactile_synergy.py). The thumb has
            its own way over that number (sim/wrap_thumb_search.py): it turns in front of the fingers first
            and closes then. A human thumb in a glove hardly opposes, so it is not asked for it

  top       (``--grasp top``) a mode of its own, chosen before the grasp and not read from the hand: the palm looks
            down on a standing cup, fingers and thumb stand around it in a circle and close together. One
            number, the mean closing of the fingers (sim/top_grasp_search.py). The other motions are off

Freedom that stays: a finger that takes no part follows the operator, minus the part idle fingers move
anyway (``idle``); in a wrap the side angles stay and each finger may keep ``finger_free`` of its own
deviation (0 by default: the fewer free joints, the more sensors in simulation). The gates fade everything out when the thumb is far (pinch) or the hand is open (wrap), and the
operator's hand is followed as before. No solver of its own and nothing about the object.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

from leap_teleop.retarget.manus_leap import PARTNER_SLICE, THUMB, human_tip, smoothstep_weight
from leap_teleop.retarget.tactile_synergy import SynergyConfig, TactileSynergyRetargeter
from leap_teleop.retarget.thumb_tactile import FINGERS, ThumbTactileConfig, ThumbTactileRetargeter
from leap_teleop.types import HumanHand, Reading

DATA = Path(__file__).resolve().parents[3] / "assets/grasp_synergy/primitives_leap_v7.npz"
MODES = {"I": (1, 0, 0), "M": (0, 1, 0), "R": (0, 0, 1), "IM": (1, 1, 0), "MR": (0, 1, 1), "IMR": (1, 1, 1)}
PINCHES = {"index": "I", "middle": "M", "tripod": "IM"}  # motions with a path; the ring's face stays 55 deg
# off the thumb's at every opening, so the thumb IK does that pinch


def mode_features(closing: np.ndarray, distance_mm: np.ndarray) -> np.ndarray:
    """(..., 13) from closing (0 open, 1 fist) and thumb distance of index, middle, ring."""
    c, d = np.clip(closing, 0.0, 1.2), np.asarray(distance_mm) / 100.0
    return np.concatenate((c, c - c.max(-1, keepdims=True), np.minimum(d, 1.2),
                           np.minimum(d - d.min(-1, keepdims=True), 0.8), np.ones((*c.shape[:-1], 1))), -1)


@dataclass(frozen=True)
class PrimitivesConfig:
    file: str = str(DATA)
    sharp: float = 2.0  # exponent on the mode probabilities: the leading motion takes over
    stay: float = 2.0  # logit bonus of the motion under way ...
    closed: float = 0.5  # ... once the most closed finger is closed this far (0 open, 1 fist)
    settle_s: float = 0.08  # the weights move with this time constant
    near_mm: tuple[float, float] = (45.0, 80.0)  # operator's thumb-finger distance: pinch path .. none
    idle: tuple[float, float] = (0.25, 0.6)  # closing of an idle finger: ignored .. followed fully
    pinch: float = 1.0  # strength of the pinch paths and of the idle fingers' rest
    wrap_thumb: bool = True  # False: the thumb closes in one ratio with the fingers (the version of 12/25)
    top: bool = False  # every closing is the top grasp
    top_gate: tuple[float, float] = (0.02, 0.25)  # closing (0 open, 1 fist): the operator's hand .. the top grasp
    top_closing: tuple[float, float] = (0.25, 0.65)  # closing at which the hand is ready (a wide claw) .. closed
    touch_mm: float = 20.0  # operator's distance at which the faces touch; the rest of the closing presses
    press_n: float = 2.0  # ... with this force (thumb_tactile.pressed), about what 350 mA give at a fingertip


class HandPrimitivesRetargeter(TactileSynergyRetargeter):
    def __init__(self, cfg, calibration, fist_pose, chain, options: ThumbTactileConfig | None = None,
                 synergy: SynergyConfig | None = None, primitives: PrimitivesConfig | None = None) -> None:
        self._prim = c = primitives or PrimitivesConfig()
        options = replace(options or ThumbTactileConfig(unbend=True), press_n=c.press_n)
        super().__init__(cfg, calibration, fist_pose, chain, options, synergy or SynergyConfig(finger_free=0.0))
        with np.load(c.file) as f:
            self._opening = np.array(f["opening_mm"])
            self._paths = {mode: np.array(f[name]) for name, mode in PINCHES.items()}  # (openings, 16) deg
            self._weights = np.array(f["mode_weights"])  # (13, 6)
            self._wrap_s, self._wrap_thumb = np.array(f["wrap_s"]), np.array(f["wrap_thumb"])  # (closings, 4) deg
            self._top_s, self._top = np.array(f["top_s"]), np.array(f["top"])  # (closings, 16) deg
            self._top_ready = float(f["top_ready_s"])
        self._presses = False  # the thumb IK does not press: thumb_ik here does, on the way that was chosen
        self._modes = np.zeros(len(MODES))
        self._time: float | None = None
        self._tick = 0.0

    def __call__(self, reading: Reading) -> np.ndarray:
        if self._time is None or reading.timestamp > self._time:
            self._tick = 0.0 if self._time is None else reading.timestamp - self._time
            self._time = reading.timestamp
        return super().__call__(reading)

    @property
    def last_modes(self) -> dict[str, float]:
        return dict(zip(MODES, self._modes.tolist()))

    def fingers(self, human: HumanHand) -> tuple[np.ndarray, np.ndarray]:
        """(closing 0..1.2, thumb distance mm) of index, middle and ring."""
        delta = human.angles[list(self._cfg.sources)] - self._h_open
        c, d = np.zeros(3), np.full(3, 200.0)
        for k, f in enumerate(FINGERS):
            joints = [PARTNER_SLICE[f].start + 1, PARTNER_SLICE[f].start + 2]
            c[k] = np.mean([delta[j] / max(self._span[j], 10.0) for j in joints])
            tip = human_tip(human, f)
            if tip is not None:
                d[k] = 1000.0 * float(np.linalg.norm(human.point("thumb_tip") - tip))
        return np.clip(c, 0.0, 1.2), d

    def modes(self, closing: np.ndarray, distance: np.ndarray) -> np.ndarray:
        """One weight per motion, sum 1. Once a finger is well closed the motion under way is held on to;
        before that the hand is still choosing."""
        started = self.last_guide_weight > 0.5 and float(closing.max()) > self._prim.closed
        logit = self._prim.sharp * (mode_features(closing, distance) @ self._weights)
        if started:
            logit = logit + self._prim.stay * self._modes
        now = np.exp(logit - logit.max())
        now /= now.sum()
        if self.last_guide_weight > 0.0 and self._prim.settle_s > 0.0:
            now = self._modes + (1.0 - np.exp(-self._tick / self._prim.settle_s)) * (now - self._modes)
        self._modes = now
        return now

    def synergy(self, y: np.ndarray, fingers=FINGERS) -> np.ndarray:
        q = super().synergy(y, fingers)
        if self._prim.wrap_thumb:
            q[THUMB] = [np.interp(self.last_closing, self._wrap_s, v) for v in self._wrap_thumb.T]
        return q

    def top_grasp(self, closing: float) -> np.ndarray:
        """Command (deg) of the top grasp at the operator's mean closing (0 open, 1 fist)."""
        ready, closed = self._prim.top_closing
        beyond = 1.0 + (closing - closed) / (closed - ready) * (1.0 - self._top_ready)
        s = beyond if closing > closed else np.interp(closing, (0.0, ready, closed), (0.0, self._top_ready, 1.0))
        self.last_closing = s = float(np.clip(s, 0.0, self._top_s[-1]))
        return np.clip([np.interp(s, self._top_s, v) for v in self._top.T], self._low(), self._high())

    def thumb_ik(self, human: HumanHand, command: np.ndarray) -> np.ndarray:
        c, y = self._prim, command.copy()
        y[THUMB] = ThumbTactileRetargeter.thumb_ik(self, human, command)
        y[:12] = command[:12]  # with the unbending of a pinch
        if c.top:
            closing = self.closing(human)
            self.last_guide_weight = w = 1.0 - smoothstep_weight(closing, *c.top_gate)
            q = y + w * (self.top_grasp(closing) - y)
            command[:12] = q[:12]
            return q[THUMB]
        closing, distance = self.fingers(human)
        weights = dict(zip(MODES, self.modes(closing, distance)))
        wrap = 1.0 - smoothstep_weight(self.closing(human), *self._syn.closing)
        # Idle fingers: the operator's own motion less what idle fingers do anyway.
        rest = y.copy()
        for k, f in enumerate(FINGERS):
            rest[PARTNER_SLICE[f]] *= 1.0 - smoothstep_weight(float(closing[k]), *c.idle)
        q, total = y.copy(), 0.0
        for mode, on in MODES.items():
            on = np.array(on, dtype=bool)
            taking, goal = [f for f, v in zip(FINGERS, on) if v], rest.copy()
            if mode in ("IMR", "MR"):
                w = wrap * weights[mode]
            else:
                d = float(distance[on].mean())
                w = c.pinch * weights[mode] * smoothstep_weight(d, *c.near_mm)
            if w <= 1e-3:
                continue
            if mode in ("IMR", "MR"):
                full = np.clip(self.synergy(y, taking), self._low(), self._high())
            elif mode in self._paths:
                opening = max(d - c.touch_mm, 0.0) * c.near_mm[1] / (c.near_mm[1] - c.touch_mm)
                full = np.array([np.interp(opening, self._opening, v) for v in self._paths[mode].T])
            else:
                full = y
            for digit in (THUMB, *(PARTNER_SLICE[f] for f in taking)):
                goal[digit] = full[digit]
            q += w * (goal - y)
            total += w
        self.last_guide_weight = total
        if c.press_n > 0.0:  # not in a wrap, and not in the ring pinch: its faces do not look at each other
            q = self.pressed(human, q, 1.0 - wrap * (weights["IMR"] + weights["MR"]) - (1.0 - wrap) * weights["R"])
        command[:12] = q[:12]
        return q[THUMB]
