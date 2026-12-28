"""Input features of the learned retargeting map (numpy; the same code at training and run time).

phi(h), 35 values, all normalised by the operator's calibration:
  [0:20]  glove angles as open -> fist ratios (|span| < 5 deg: / 60 deg)
  [20:29] thumb tip - index / middle / ring tip, human palm axes, / 50 mm
  [29:32] |thumb tip - f DIP node|, / 50 mm (tip vs middle phalanx, the tip_gate information)
  [32:35] calibrated gap g_f = |thumb tip - f tip| - contact_mm[f], / 50 mm

``PinchInfo`` (the pinch targets the losses use) comes from the same reading. Needs the
keypoints and the Manus nodes (TIP and DIP of index/middle/ring); without them ``features``
returns None and the map falls back to its base.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from leap_teleop.retarget.manus_leap import DIP_NODE, human_node, human_palm_basis, human_tip
from leap_teleop.types import HumanHand

FINGERS = ("index", "middle", "ring")
FEATURE_DIM = 35
UNIT_MM = 50.0
PINCH_FAR_MM, PINCH_NEAR_MM = 40.0, 5.0  # calibrated gap: pinch weight 0 -> 1
GATE_MM = (0.0, 10.0)  # |thumb - DIP| - |thumb - tip|: 0 -> 1 (thumb at the tip, not along the finger)


@dataclass(frozen=True)
class FeatureCalibration:
    open_angles: np.ndarray  # (20,) deg
    closed_angles: np.ndarray  # (20,) deg
    contact_mm: np.ndarray  # (3,) the glove's thumb-tip to f-tip distance when the operator pinches f
    flip_normal: bool = False

    def to_dict(self) -> dict:
        return {"open_angles": self.open_angles.tolist(), "closed_angles": self.closed_angles.tolist(),
                "contact_mm": self.contact_mm.tolist(), "flip_normal": self.flip_normal}

    @classmethod
    def from_dict(cls, d: dict) -> "FeatureCalibration":
        return cls(np.array(d["open_angles"]), np.array(d["closed_angles"]), np.array(d["contact_mm"]),
                   bool(d.get("flip_normal", False)))


@dataclass(frozen=True)
class PinchInfo:
    vec_mm: np.ndarray  # (3, 3) thumb tip - f tip, human palm axes, mm
    gap_mm: np.ndarray  # (3,) calibrated gap (negative = squeezing past the calibrated contact)
    gate: np.ndarray  # (3,) 1 = thumb at f's tip
    weight: np.ndarray  # (3,) pinch weight = ramp(gap) x gate


def ramp(x, lo, hi):
    return np.clip((x - lo) / (hi - lo), 0.0, 1.0)


def features(h: HumanHand, cal: FeatureCalibration) -> tuple[np.ndarray, PinchInfo] | None:
    if h.keypoints is None or h.nodes is None:
        return None
    thumb = h.point("thumb_tip")
    tips = [human_tip(h, f) for f in FINGERS]
    dips = [human_node(h, DIP_NODE[f]) for f in FINGERS]
    if any(p is None for p in tips + dips):
        return None
    span = cal.closed_angles - cal.open_angles
    delta = h.angles - cal.open_angles
    ratio = np.where(np.abs(span) >= 5.0, delta / np.where(np.abs(span) >= 5.0, span, 1.0), delta / 60.0)
    basis = human_palm_basis(h, cal.flip_normal).T  # rows: across, along, normal
    vec = np.array([basis @ (thumb - t) for t in tips]) * 1000.0
    dist = np.linalg.norm(vec, axis=1)
    dip_dist = np.array([np.linalg.norm(thumb - d) for d in dips]) * 1000.0
    gap = dist - cal.contact_mm
    gate = ramp(dip_dist - dist, *GATE_MM)
    weight = ramp(PINCH_FAR_MM - gap, 0.0, PINCH_FAR_MM - PINCH_NEAR_MM) * gate
    phi = np.concatenate((np.clip(ratio, -0.5, 1.5), (vec / UNIT_MM).ravel(), dip_dist / UNIT_MM, gap / UNIT_MM))
    return phi.astype(np.float32), PinchInfo(vec, gap, gate, weight)
