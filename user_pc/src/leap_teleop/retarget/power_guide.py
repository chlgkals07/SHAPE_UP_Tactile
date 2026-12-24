"""Power-grasp guide (``leap_manus --grasp power``): fewer free directions, still the operator's hand.

A thumb opposed to three curled fingers is hard to show with a glove and nothing in the hand: in the
2026-12-24 teleop recordings the thumb stood at the index finger, and the middle and ring sensors
faced sideways (61 and 84 deg off the thumb). This mode does not pick a stored grasp and knows no
object. Once the operator's hand closes it removes three things from the ``ik_tactile_unbend`` command,
and leaves the rest to the operator:

  fingers together   flexion = mean of the three + finger_free x (own - mean)      (a postural synergy)
  phalanges coupled  DIP = dip_ratio x PIP; side joints scaled by side_free, so the pads stay parallel
  thumb opposed      its target relative to the virtual finger (mean fingertip) keeps the operator's
                     direction along the fingers and off the palm; the part ACROSS the palm, beside the
                     fingers, is scaled by 1 - oppose. The opening is the operator's thumb distance to
                     the nearest fingertip, and the thumb sensor is turned to the virtual finger

How far and how fast the hand closes, the thumb opening, and finger_free of each finger's own motion stay
free. Everything scales with w, a smoothstep of the mean closing: an open hand gives the base command, and
so does a pinch (the thumb at one fingertip only, ThumbTactileRetargeter.pinch_alone).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from leap_teleop.kinematics import least_squares
from leap_teleop.retarget.manus_leap import (CM, PARTNER_JOINTS, PARTNER_SLICE, THUMB, THUMB_JOINTS, _unit,
                                             human_palm_basis, human_tip, smoothstep_weight)
from leap_teleop.retarget.thumb_tactile import FINGERS, ThumbTactileConfig, ThumbTactileRetargeter
from leap_teleop.types import HumanHand


@dataclass(frozen=True)
class PowerGuideConfig:
    closing: tuple[float, float] = (0.2, 0.4)  # mean finger closing (0 open, 1 fist): off .. full
    finger_free: float = 0.4  # 1 = every finger on its own, 0 = all three move as one
    dip_ratio: float = 0.5
    dip_free: float = 0.3  # share of the glove's own DIP that is kept
    side_free: float = 0.3
    oppose: float = 0.8  # 0 = the operator's own thumb offset across the palm, 1 = centred on the fingers
    virtual: tuple[str, ...] = FINGERS  # whose mean fingertip the thumb works against
    face: float = 4.0  # thumb sensor toward the virtual finger
    press_mm: float = 10.0  # thumb target this much further toward it


class PowerGuideRetargeter(ThumbTactileRetargeter):
    def __init__(self, cfg, calibration, fist_pose, chain, options: ThumbTactileConfig | None = None,
                 guide: PowerGuideConfig | None = None) -> None:
        super().__init__(cfg, calibration, fist_pose, chain, options or ThumbTactileConfig(unbend=True))
        self._guide = guide or PowerGuideConfig()
        self.last_guide_weight = 0.0
        self._q_guide: np.ndarray | None = None

    def guide_weight(self, human: HumanHand) -> float:
        closed = 1.0 - smoothstep_weight(self.closing(human), *self._guide.closing)
        return closed * (1.0 - self.pinch_alone(human))

    def shape_fingers(self, command: np.ndarray) -> None:
        """Couple the finger joints of ``command`` (degrees) in place."""
        g, first = self._guide, np.array([PARTNER_SLICE[f].start for f in FINGERS])
        shaped = command.copy()
        for joint in (1, 2, 3):
            own = command[first + joint]
            shaped[first + joint] = own.mean() + g.finger_free * (own - own.mean())
        shaped[first + 3] = g.dip_free * shaped[first + 3] + (1.0 - g.dip_free) * g.dip_ratio * shaped[first + 2]
        shaped[first] = g.side_free * command[first]
        command[:12] = shaped[:12]

    def thumb_ik(self, human: HumanHand, command: np.ndarray) -> np.ndarray:
        self.last_guide_weight = weight = self.guide_weight(human)
        tips = [human_tip(human, f) for f in self._guide.virtual]
        guided = command.copy()  # from the glove, without the pinch's unbending
        thumb = super().thumb_ik(human, command)  # the normal mode, also keeps its warm start
        if weight == 0.0 or any(t is None for t in tips):
            self._q_guide = None
            return thumb
        self.shape_fingers(guided)
        command[:12] += weight * (guided[:12] - command[:12])
        return thumb + weight * (self._opposed(human, command, tips, thumb) - thumb)

    def _opposed(self, human: HumanHand, command: np.ndarray, tips, thumb: np.ndarray) -> np.ndarray:
        g, opt, offset = self._guide, self._opt, self._cfg.urdf_offset_deg
        q = np.radians(command + offset)
        virtual = np.mean([self.sensor_face(f, dict(zip(PARTNER_JOINTS[f], q[PARTNER_SLICE[f]])))[0]
                           for f in g.virtual], axis=0)
        # The operator's thumb from their own virtual finger, in palm axes: across, along, normal.
        away = self.human_scale(human) * (human_palm_basis(human, self._cfg.flip_normal).T
                                          @ (human.point("thumb_tip") - np.mean(tips, axis=0)))
        away[0] *= 1.0 - g.oppose
        toward = -_unit(self._leap_basis @ away)
        # How open the grip is: the thumb's distance to the NEAREST fingertip. The distance to the
        # mean of three spread fingertips never gets small, and the grasp would not squeeze.
        gap = min(float(np.linalg.norm(human.point("thumb_tip") - t)) for t in tips)
        opening = self.human_scale(human) * max(0.0, gap - opt.eps_mm / 1000.0) - g.press_mm / 1000.0
        target = virtual - opening * toward
        start = np.radians(thumb + offset[THUMB]) if self._q_guide is None else self._q_guide
        previous = np.clip(start, self._lower, self._upper)
        w_face, w_post, w_s = np.sqrt((g.face, opt.posture, opt.smooth))

        def residual(x: np.ndarray) -> np.ndarray:
            rot, ip = self._chain.link_pose("thumb_fingertip", dict(zip(THUMB_JOINTS, x)))
            return np.concatenate(((ip + rot @ self._centre - target) * CM,
                                   [w_face * (1.0 - (rot @ self._normal) @ toward)],
                                   w_post * (x[1:3] - self._rest), w_s * (x - previous)))

        self._q_guide = least_squares(residual, previous, self._lower, self._upper, iterations=10)
        return np.degrees(self._q_guide) - offset[THUMB]
