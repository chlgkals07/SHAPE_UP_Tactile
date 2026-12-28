"""DexPilot-style vector retargeting onto the tactile faces (simulation only, a comparison method).

DexPilot (arXiv:1910.03135) matches the vectors between fingertips and pulls the thumb pairs together
near a pinch. Here every vector ends on a SENSOR FACE, the thumb-to-middle-phalanx vectors are added,
and in a closed hand facing sensors are asked to look at each other. All 16 joints are solved:

    sum_f |v_f(q) - s v_f^h|^2          thumb tip sensor -> finger tip sensor f
  + a w sum_f |p_f(q) - s p_f^h|^2      thumb tip sensor -> finger pad f (operator: DIP..IP midpoint)
  + b w sum_f (1 + n_thumb . n_f)^2     faces opposed, w = the power gate
  + |(q - y) / sd|^2 + smoothness       y = the ik_tactile_unbend command
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from leap_teleop.kinematics import least_squares
from leap_teleop.retarget.manus_leap import CM, THUMB, human_node, human_palm_basis, human_tip, smoothstep_weight
from leap_teleop.retarget.tactile_synergy import LINK_JOINTS
from leap_teleop.retarget.thumb_tactile import FINGERS, ThumbTactileConfig, ThumbTactileRetargeter
from leap_teleop.retarget.touch_recruit import SENSORS_JSON


@dataclass(frozen=True)
class VectorPadsConfig:
    closing: tuple[float, float] = (0.2, 0.4)
    pads: float = 0.5
    face: float = 4.0
    press_mm: float = 10.0
    prior_deg: float = 15.0
    smooth: float = 0.2
    iterations: float = 3


class VectorPadsRetargeter(ThumbTactileRetargeter):
    def __init__(self, cfg, calibration, fist_pose, chain, options: VectorPadsConfig | None = None,
                 sensors_json: Path = SENSORS_JSON) -> None:
        super().__init__(cfg, calibration, fist_pose, chain, ThumbTactileConfig(unbend=True))
        self._vec, self._q_all = options or VectorPadsConfig(), None
        self._patch = {s["place"]: (s["link"], np.mean(s["taxels_m"], axis=0), np.array(s["frame_rot"])[:, 2])
                       for s in json.loads(Path(sensors_json).read_text(encoding="utf-8"))["sensors"]}
        lo, hi = chain.limits([str(i) for i in range(16)])
        self._all = lo.copy(), hi.copy()
        self._all[0][THUMB], self._all[1][THUMB] = self._lower, self._upper

    def _face_at(self, place: str, q: np.ndarray):
        link, point, normal = self._patch[place]
        rot, pos = self._chain.link_pose(link, {str(j): q[j] for j in LINK_JOINTS[place.split("_")[0]]})
        return pos + rot @ point, rot @ normal

    def thumb_ik(self, human, command):
        y = command.copy()
        y[THUMB] = super().thumb_ik(human, command)
        c = self._vec
        w = 1.0 - smoothstep_weight(self.closing(human), *c.closing)
        thumb, pairs = human.point("thumb_tip"), []
        rotation = self.human_scale(human) * self._leap_basis @ human_palm_basis(human, self._cfg.flip_normal).T
        for f in FINGERS:
            tip, dip, pip = human_tip(human, f), human_node(human, f"{f.capitalize()}/DIP"), human_node(human, f"{f.capitalize()}/IP")
            if tip is None or dip is None or pip is None:
                w = 0.0
                break
            for place, point, weight in ((f"{f}_tip", tip, 1.0), (f"{f}_pad", (dip + pip) / 2, c.pads)):
                v = rotation @ (point - thumb)
                d = float(np.linalg.norm(v))  # fingertips touch at eps, and press beyond it
                pairs.append((place, v * max(d - c.press_mm / 1000.0, 0.0) / max(d, 1e-9), np.sqrt(weight)))
        if w == 0.0:
            self._q_all = None
            return y[THUMB]
        prior = np.radians(y + self._cfg.urdf_offset_deg)
        last = prior if self._q_all is None else self._q_all
        sd = np.radians(c.prior_deg)

        def residual(q):
            at, n = self._face_at("thumb_tip", q)
            out = [(q - prior) / sd, c.smooth * (q - last) / sd]
            for place, target, weight in pairs:
                p, m = self._face_at(place, q)
                out += [weight * CM * (p - at - target), [np.sqrt(c.face / 6) * (1.0 + n @ m)]]
            return np.concatenate(out)

        self._q_all = least_squares(residual, last, *self._all, iterations=int(c.iterations))
        q = np.degrees(self._q_all) - self._cfg.urdf_offset_deg
        command[:12] += w * (q[:12] - command[:12])
        return y[THUMB] + w * (q[THUMB] - y[THUMB])
