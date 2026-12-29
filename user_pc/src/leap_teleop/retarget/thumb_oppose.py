"""Full-16-DoF thumb opposition retargeters (simulation exploration).

Index, middle and ring stay 12-DoF joint-by-joint affine (full per-finger freedom, no synergy or
1-DoF primitive collapse). Only the 4-DoF thumb (joints 12-15) is remapped to bridge the geometric
gap between a human thumb's small excursion and LEAP V7's wide flat-at-zero thumb sweep:

  - thumb_aniso:     anisotropic workspace scaling + metacarpal j12 anchor (purely thumb-driven)
  - thumb_decoupled: anatomical cylindrical decomposition: metacarpal opposition -> j12,
                     human MCP/IP -> planar (j14, j15) open/close, smooth pinch IK (thumb-driven)
  - thumb_vframe:    active-finger opposing frame + finger-assisted j12 pre-opposition
  - thumb_hybrid:    decoupled metacarpal opposition + active-finger j12 assist + reach-preserving pinch

Key geometric discoveries verified on LEAP V7:
  1. Measure human opposition from the METACARPAL (thumb_cmc -> thumb_mcp / ThumbCMCStretch),
     NOT from thumb_tip. Curling human MCP/IP pulls thumb_tip backward toward the palm and would
     otherwise make j12 un-oppose right as the operator squeezes a cup!
  2. Unlock joint 14 down to -22 deg so an opposed LEAP thumb (j12 ~ 95-108 deg) opens wide around
     a 75-95 mm cup without colliding with the rim.
  3. Keep joint 13 (roll/twist) inside [-6, +18] deg (rest +5 deg) so the Paxini dome faces the
     grasp axis and the 4-DoF IK stays on a single smooth, branch-flip-free sheet.
  4. For fingertip pinches, unbending PIP+DIP raises the fingertip ~30 mm above the LEAP thumb's
     reachable sphere. Compensating DIP unbend (-12 deg) with a small MCP flex (+14 deg) keeps
     the fingertip inside the thumb's reach while turning both Paxini sensor faces squarely together.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from leap_teleop.kinematics import least_squares
from leap_teleop.retarget.manus_leap import (
    CM,
    MIN_SPAN_DEG,
    PARTNER_JOINTS,
    PARTNER_SLICE,
    THUMB,
    THUMB_JOINTS,
    _unit,
    human_node,
    human_palm_basis,
    human_tip,
    smoothstep_weight,
)
from leap_teleop.retarget.thumb_tactile import FINGERS, ThumbTactileConfig, ThumbTactileRetargeter
from leap_teleop.types import HumanHand, Reading

MODES = ("aniso", "decoupled", "vframe", "hybrid")


@dataclass(frozen=True)
class ThumbOpposeConfig:
    mode: str = "hybrid"
    # Unlock j14 negative so an opposed LEAP thumb can open wide around large cups.
    mcp_extend_deg: float = 22.0
    # Keep j13 (roll/twist) in the clean opposition corridor so the Paxini dome faces the grasp.
    j13_rest_deg: float = 5.0
    j13_bounds_deg: tuple[float, float] = (-6.0, 18.0)
    # Neutral anchor (deg) for open hand in LEAP thumb space (semi-opposed, not flat).
    neutral_j12_deg: float = 55.0
    # Open human thumb tip from index_mcp [normal(x), across(y), along(z)] mm (template & real Manus).
    open_thumb_mm: tuple[float, float, float] = (55.0, 45.0, 0.0)
    aniso_scale: tuple[float, float, float] = (1.6, 1.9, 1.3)
    # Metacarpal opposition azimuth (from thumb_cmc -> thumb_mcp/ip, 0=side +y, 90=front +x).
    open_az_deg: float = 26.0
    j12_min_deg: float = 30.0
    j12_max_deg: float = 108.0
    az_gain: float = 2.3  # LEAP j12 deg per human metacarpal opposition deg beyond open
    cmc_gain: float = 2.2  # direct ergonomics ThumbCMCStretch amplification (immune to IP curl)
    # Active-finger assist on j12 (vframe / hybrid): gently pre-opposes j12 as fingers curl
    # around an object, even if the operator's thumb barely sweeps across the palm.
    finger_j12_assist_deg: float = 50.0
    finger_engage_range: tuple[float, float] = (0.06, 0.35)
    # Decoupled planar open/close mapping (used by decoupled & hybrid outside tight pinches):
    # maps human MCP & IP flexion smoothly from wide cup opening (j14 < 0) to firm wrap/cup squeeze.
    j14_open_deg: float = -12.0
    j14_mcp_gain: float = 0.85
    j15_open_deg: float = 2.0
    j15_ip_gain: float = 1.65
    j15_min_deg: float = -5.0
    planar_rate_deg_s: float = 120.0
    pinch_extra_mm: float = 2.0
    # Reach-preserving pinch unbend: tilt fingertip sensor toward thumb without lifting out of reach.
    pinch_mcp_comp_deg: float = 14.0
    pinch_dip_unbend_deg: float = 12.0
    pinch_press_mm: float = 10.0
    # Per-finger outward-spread fan (continuous 16-DoF): when the operator spreads index (+spread)
    # or ring (-spread) outward (e.g. hovering over a round cup), amplify LEAP outward side angle
    # up to spread_max_deg and shift part of MCP curl into PIP so the rotated finger wraps its
    # Paxini tip sensor directly toward the cup axis. Zero effect when fingers stay parallel!
    spread_fan: bool = False
    spread_deadband_deg: float = 4.0
    spread_outward_gain: float = 3.0
    spread_max_deg: float = 54.0
    spread_mcp_to_pip: float = 0.65  # fraction of MCP curl redistributed to PIP at full outward fan
    # Objective weights (positions in cm, angles in rad).
    j12_weight: float = 4.5
    j13_weight: float = 5.0
    ip_weight: float = 3.5
    oppose_face_weight: float = 1.2
    vframe_blend: float = 0.55
    vframe_oppose_mm: float = 18.0
    smooth: float = 0.14
    prior: float = 0.05


class ThumbOpposeRetargeter(ThumbTactileRetargeter):
    def __init__(
        self,
        cfg,
        calibration,
        fist_pose,
        chain,
        options: ThumbTactileConfig | None = None,
        oppose: ThumbOpposeConfig | None = None,
    ) -> None:
        # Disable base unbend (which lifts PIP+DIP out of reach); we apply reach-preserving unbend here.
        # Keep pinch blend within 48 mm so wide cup/wrap grasps (50-80 mm) are not hijacked toward index.
        base_opt = options or ThumbTactileConfig(unbend=False, blend_mm=(10.0, 48.0))
        if options is None or options.blend_mm == (10.0, 80.0):
            from dataclasses import replace as _replace
            base_opt = _replace(base_opt, unbend=False, blend_mm=(10.0, 48.0))
        super().__init__(cfg, calibration, fist_pose, chain, base_opt)
        self._opp = opp = oppose or ThumbOpposeConfig()
        if opp.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self._tick_s = 0.02
        self._press = opp.pinch_press_mm / 1000.0
        self._lower = self._lower.copy()
        self._upper = self._upper.copy()
        j14_urdf_lo = float(chain.limits(("14",))[0][0])
        self._lower[2] = max(j14_urdf_lo, -np.radians(opp.mcp_extend_deg))
        self._lower[3] = max(self._lower[3], np.radians(opp.j15_min_deg + cfg.urdf_offset_deg[15]))
        self._upper[0] = min(self._upper[0], np.radians(opp.j12_max_deg))
        off13 = cfg.urdf_offset_deg[13]
        self._lower[1] = max(self._lower[1], np.radians(opp.j13_bounds_deg[0] + off13))
        self._upper[1] = min(self._upper[1], np.radians(opp.j13_bounds_deg[1] + off13))
        q_neut = np.radians([opp.neutral_j12_deg, opp.j13_rest_deg, 0.0, 0.0]) + np.radians(cfg.urdf_offset_deg[THUMB])
        self._neutral_centre = self.thumb_point(np.clip(q_neut, self._lower, self._upper))

    def __call__(self, reading: Reading) -> np.ndarray:
        if self._last is not None:
            self._tick_s = float(np.clip(reading.timestamp - self._last[0], 0.0, 0.05))
        return super().__call__(reading)

    def _to_leap_axes_m(self, human: HumanHand, vec_h: np.ndarray) -> np.ndarray:
        """Human keypoint-frame vector (m) -> LEAP URDF root frame [x=normal, y=across, z=along]."""
        rot = self._leap_basis @ human_palm_basis(human, self._cfg.flip_normal).T
        return rot @ vec_h

    def _finger_closings(self, human: HumanHand) -> np.ndarray:
        """Per-finger [index, middle, ring] closing ratio in [0, 1.2]."""
        delta = human.angles[list(self._cfg.sources)] - self._h_open
        out = np.zeros(3)
        for k, f in enumerate(FINGERS):
            joints = [j for j in range(PARTNER_SLICE[f].start + 1, PARTNER_SLICE[f].start + 3)
                      if abs(self._span[j]) >= MIN_SPAN_DEG]
            if joints:
                out[k] = float(np.mean([delta[j] / self._span[j] for j in joints]))
        return np.clip(out, 0.0, 1.2)

    def _thumb_ratio(self, human: HumanHand, joint: int) -> float:
        span = self._span[joint]
        if abs(span) < MIN_SPAN_DEG:
            return 0.0
        delta = human.angles[self._cfg.sources[joint]] - self._h_open[joint]
        return float(delta / span)

    def _pinch_depth_m(self, gap_mm: float) -> float:
        # Within the former deadband, keep closing along the partner normal.
        eps = self._opt.eps_mm
        squeeze = smoothstep_weight(gap_mm, 0.0, eps) if eps > 0 else 0.0
        return self._press + self._opp.pinch_extra_mm * squeeze / 1000.0

    def _metacarpal_opp_deg(self, human: HumanHand) -> float:
        """Human thumb opposition (deg beyond open) immune to MCP/IP curling.

        Combines geometric metacarpal azimuth (Thumb/CMC -> Thumb/PIP if available, else thumb_ip)
        with calibrated ThumbCMCStretch + 0.5*ThumbSpread ergonomics.
        """
        opp = self._opp
        cmc = human.point("thumb_cmc")
        # Prefer Thumb/PIP (human MCP joint, end of metacarpal bone); fallback to thumb_ip.
        dist = human_node(human, "Thumb/PIP")
        if dist is None:
            dist = human.point("thumb_ip")
        v = self._to_leap_axes_m(human, dist - cmc)
        az_geom = float(np.degrees(np.arctan2(v[0], v[1]))) - opp.open_az_deg
        # Ergonomics: index 12 is ThumbCMCStretch, index 13 is ThumbSpread in cfg.sources.
        d_cmc = float(human.angles[self._cfg.sources[12]] - self._h_open[12])
        d_spr = 40.0 * np.clip(self._thumb_ratio(human, 13), 0.0, 1.0)
        ergo_opp = d_cmc + 0.45 * max(d_spr, 0.0)
        # Take the stronger of geometric metacarpal azimuth and calibrated CMC ergonomics
        # so neither curling MCP/IP nor glove ergonomics compression kills opposition.
        return float(max(az_geom, ergo_opp)) if (az_geom >= 0.0 or ergo_opp >= 0.0) else float(min(az_geom, ergo_opp))

    def _active_finger_frame(self, human: HumanHand, command: np.ndarray, closings: np.ndarray):
        """(engage 0..1, human_vf_m, robot_vf_m, robot_vf_normal) weighted by active fingers."""
        lo, hi = self._opp.finger_engage_range
        peak = float(np.max(closings))
        mean_c = float(np.mean(closings))
        engage = 1.0 - smoothstep_weight(0.40 * peak + 0.60 * mean_c, lo, hi)
        w = np.maximum(closings, 0.05)
        tips_h, centres_r, normals_r, used_w = [], [], [], []
        offset = self._cfg.urdf_offset_deg
        for k, f in enumerate(FINGERS):
            th = human_tip(human, f)
            if th is None:
                continue
            q = np.radians(command[PARTNER_SLICE[f]] + offset[PARTNER_SLICE[f]])
            c_r, n_r = self.sensor_face(f, dict(zip(PARTNER_JOINTS[f], q)))
            tips_h.append(th)
            centres_r.append(c_r)
            normals_r.append(n_r)
            used_w.append(w[k])
        if not used_w:
            return 0.0, None, None, None
        uw = np.asarray(used_w)
        uw /= uw.sum()
        vf_h = np.sum(np.asarray(tips_h) * uw[:, None], axis=0)
        vf_r = np.sum(np.asarray(centres_r) * uw[:, None], axis=0)
        vn_r = _unit(np.sum(np.asarray(normals_r) * uw[:, None], axis=0))
        return engage, vf_h, vf_r, vn_r

    def _aniso_target(self, human: HumanHand) -> np.ndarray:
        """Anisotropic workspace-warped thumb target in LEAP root frame (m)."""
        opp = self._opp
        p_h = self._to_leap_axes_m(human, human.point("thumb_tip") - human.point("index_mcp"))
        p_open = np.asarray(opp.open_thumb_mm, dtype=np.float64) / 1000.0
        scale = np.asarray(opp.aniso_scale, dtype=np.float64)
        return self._neutral_centre + scale * (p_h - p_open)

    def _desired_j12_rad(self, meta_opp_deg: float, engage: float) -> float:
        """Smooth amplified j12 opposition angle (rad) from metacarpal opposition (+ optional assist)."""
        opp = self._opp
        if meta_opp_deg >= 0.0:
            span = opp.j12_max_deg - opp.neutral_j12_deg
            j12_deg = opp.neutral_j12_deg + span * float(np.tanh(opp.az_gain * meta_opp_deg / max(span, 1.0)))
        else:
            j12_deg = opp.neutral_j12_deg + meta_opp_deg
        if opp.mode in ("vframe", "hybrid"):
            assist_target = min(opp.j12_max_deg, opp.neutral_j12_deg + opp.finger_j12_assist_deg)
            if j12_deg < assist_target:
                j12_deg = j12_deg + engage * (assist_target - j12_deg)
        j12_deg = float(np.clip(j12_deg, opp.j12_min_deg, opp.j12_max_deg))
        return float(np.radians(j12_deg + self._cfg.urdf_offset_deg[12]))

    def _decoupled_thumb_q(self, human: HumanHand, j12_star: float, j13_star: float, engage: float) -> np.ndarray:
        """Anatomical 4-DoF decoupled thumb pose (rad) directly reflecting operator's 4 thumb DoFs.

        - j12: amplified metacarpal opposition (stays opposed when squeezing!)
        - j13: clean opposition roll (+5 deg + tiny spread modulation)
        - j14: planar opening/closing (opens negative when thumb is extended/abducted over a cup,
               curls positive with human MCP flexion)
        - j15: fingertip inward curl (tracks human IP + partial MCP flexion so the Paxini dome
               turns squarely onto the cup/object)
        """
        opp, offset = self._opp, self._cfg.urdf_offset_deg
        d_spr = 40.0 * np.clip(self._thumb_ratio(human, 13), 0.0, 1.0)
        d_mcp = float(human.angles[self._cfg.sources[14]] - self._h_open[14])
        d_ip = 40.0 * np.clip(self._thumb_ratio(human, 15), -0.10, 1.2)
        # Abducting the thumb (d_spr > 0) opens j14 wider around a cup; flexing MCP closes j14.
        j14_deg = opp.j14_open_deg * (0.4 + 0.6 * engage) - 0.25 * d_spr + opp.j14_mcp_gain * d_mcp
        j15_deg = opp.j15_open_deg + opp.j15_ip_gain * (0.72 * d_ip + 0.28 * max(d_mcp, 0.0))
        q = np.array([
            j12_star,
            j13_star,
            np.radians(j14_deg + offset[14]),
            np.radians(j15_deg + offset[15]),
        ], dtype=np.float64)
        return np.clip(q, self._lower, self._upper)

    def _apply_spread_fan(self, human: HumanHand, command: np.ndarray) -> None:
        """Amplify outward index/ring spread and shift MCP curl -> PIP so sensors wrap a round object.

        LEAP's MCP puts j1/j9 (MCP flex) BEFORE j0/j8 (side rotation) and j2/j10 (PIP flex) AFTER.
        When a finger fans outward (index j0 < 0, ring j8 > 0), shifting part of its curl from MCP
        into PIP bends the fingertip inside the rotated plane so its Paxini sensor faces inward
        toward the cup axis — while staying 100% continuous and zero-effect for parallel grasps.
        """
        opp = self._opp
        if not opp.spread_fan:
            return
        delta = human.angles[list(self._cfg.sources)] - self._h_open
        # (side_joint, flex_base_joint, outward_sign_in_human_spread, outward_sign_in_leap_side)
        # Human IndexSpread > 0 is outward (toward thumb) -> LEAP j0 < 0.
        # Human RingSpread  < 0 is outward (away from middle) -> LEAP j8 > 0.
        for side_j, mcp_j, h_out_sign, l_out_sign in ((0, 1, +1.0, -1.0), (8, 9, -1.0, +1.0)):
            out_h = float(h_out_sign * delta[side_j])
            if out_h <= opp.spread_deadband_deg:
                continue
            eff = out_h - opp.spread_deadband_deg
            target_mag = min(opp.spread_max_deg, eff * opp.spread_outward_gain)
            command[side_j] = l_out_sign * target_mag
            fan = target_mag / max(opp.spread_max_deg, 1.0)
            # Redistribute part of MCP flexion into PIP (and mildly relax DIP) in the rotated plane.
            mcp = max(0.0, float(command[mcp_j]))
            shift = opp.spread_mcp_to_pip * fan * mcp
            command[mcp_j] = max(0.0, mcp - shift)
            command[mcp_j + 1] = min(102.0, float(command[mcp_j + 1]) + 1.05 * shift)
            command[mcp_j + 2] = max(0.0, float(command[mcp_j + 2]) * (1.0 - 0.45 * fan))

    def thumb_ik(self, human: HumanHand, command: np.ndarray) -> np.ndarray:
        opp, opt, offset = self._opp, self._opt, self._cfg.urdf_offset_deg
        self._apply_spread_fan(human, command)
        rotation = self._leap_basis @ human_palm_basis(human, self._cfg.flip_normal).T
        scale = self.human_scale(human)
        tip_h = human.point("thumb_tip")

        closings = self._finger_closings(human)
        meta_opp_deg = self._metacarpal_opp_deg(human)
        engage, vf_h, vf_r, _ = self._active_finger_frame(human, command, closings)

        j12_star = self._desired_j12_rad(meta_opp_deg, engage)
        j13_star = float(np.radians(opp.j13_rest_deg + offset[13]))
        q_dec = self._decoupled_thumb_q(human, j12_star, j13_star, engage)

        # 1. Reach-preserving pinch detection & sensor target.
        weights, vectors = self.finger_weights(human)
        self.last_finger_weights = weights
        blend = min(1.0, sum(weights.values()))
        far = self._blend[1]

        # Apply reach-preserving unbend: mild DIP extension + slight MCP flexion keeps the fingertip
        # inside the LEAP thumb's reachable sphere while turning its sensor face toward the thumb!
        for f, w in weights.items():
            first = PARTNER_SLICE[f].start
            command[first + 1] = min(command[first + 1] + w * opp.pinch_mcp_comp_deg, 115.0)
            command[first + 3] = max(command[first + 3] - w * opp.pinch_dip_unbend_deg, min(command[first + 3], 0.0))

        # 2. Construct continuous target according to mode:
        #    - aniso:     anisotropic 3D workspace target
        #    - decoupled: FK sensor position of the anatomical decoupled pose (zero j12 pull-back!)
        #    - vframe:    active-finger opposing frame blended with decoupled pose
        #    - hybrid:    decoupled anatomical opposition + active-finger assist + smooth pinch IK
        if opp.mode == "aniso":
            target = self._aniso_target(human)
        elif opp.mode in ("decoupled", "hybrid"):
            target = self.thumb_point(q_dec)
        else:  # vframe
            target_base = self.thumb_point(q_dec)
            if vf_h is not None and engage > 0.0:
                rel_r = rotation @ (tip_h - vf_h)
                # Preserve operator's relative aperture while keeping thumb cleanly in front of vf_r.
                rel_scaled = np.array([1.25 * rel_r[0], 1.15 * rel_r[1], 1.10 * rel_r[2]])
                bias = np.array([0.0, -opp.vframe_oppose_mm / 1000.0 * engage, 0.0])
                target_vf = vf_r + rel_scaled + bias
                v_blend = opp.vframe_blend * engage
                target = (1.0 - v_blend) * target_base + v_blend * target_vf
            else:
                target = target_base

        # 3. Blend smoothly onto pinching finger's sensor face when near a fingertip.
        shift, pinch_normal = np.zeros(3), np.zeros(3)
        for f, w in weights.items():
            q = np.radians(command[PARTNER_SLICE[f]] + offset[PARTNER_SLICE[f]])
            centre, n = self.sensor_face(f, dict(zip(PARTNER_JOINTS[f], q)))
            d = 1000.0 * float(np.linalg.norm(vectors[f]))
            length = max(0.0, d - opt.eps_mm) * far / (far - opt.eps_mm) / 1000.0
            shift += w * (centre + scale * length * rotation @ _unit(vectors[f])
                          - self._pinch_depth_m(d) * n - target)
            pinch_normal += w * n
        target = target + shift

        # 4. Weights: strong opposition & IP preservation outside tight pinches; fade smoothly so
        #    exact sensor-to-sensor pinch contact wins without fighting j12 or j15.
        pinch_fade = (1.0 - blend) ** 2
        j12_scale = 0.65 if opp.mode == "aniso" else 1.0
        w_j12 = float(np.sqrt(opp.j12_weight * j12_scale * (0.04 + 0.96 * pinch_fade)))
        w_j13 = float(np.sqrt(opp.j13_weight))
        w_ip = float(np.sqrt(opp.ip_weight * (0.05 + 0.95 * pinch_fade)))
        w_mcp = float(np.sqrt(1.8 * pinch_fade)) if opp.mode in ("decoupled", "hybrid") else 0.0

        w_face = float(np.sqrt(opt.face * blend)) if blend > 0.0 else 0.0
        pinch_normal = _unit(pinch_normal) if blend > 0.0 else pinch_normal

        # Gentle singularity-free grasp-center normal alignment outside pinches.
        opp_active = float(np.clip(meta_opp_deg / 25.0, 0.0, 1.0))
        inward_w = max(engage, opp_active) * pinch_fade
        if vf_r is not None and inward_w > 0.0:
            palm_front = np.array([0.075, vf_r[1], 0.075])
            grasp_center = 0.55 * palm_front + 0.45 * vf_r
            vec_in = grasp_center - target
            dist_in = float(np.linalg.norm(vec_in))
            dist_gate = float(np.clip((dist_in - 0.025) / 0.035, 0.0, 1.0))
            w_inward = float(np.sqrt(opp.oppose_face_weight * inward_w * dist_gate))
            toward_grasp = vec_in / max(dist_in, 1e-6)
        else:
            w_inward, toward_grasp = 0.0, np.zeros(3)

        previous = q_dec if self._q_prev is None else self._q_prev
        w_p = float(np.sqrt(opp.prior))
        w_s = float(np.sqrt(opp.smooth))

        def residual(q: np.ndarray) -> np.ndarray:
            rot, ip = self._chain.link_pose("thumb_fingertip", dict(zip(THUMB_JOINTS, q)))
            point = ip + rot @ self._point
            n_t = rot @ self._normal
            return np.concatenate((
                (point - target) * CM,
                [
                    w_j12 * (q[0] - j12_star),
                    w_j13 * (q[1] - j13_star),
                    w_mcp * (q[2] - q_dec[2]),
                    w_ip * (q[3] - q_dec[3]),
                ],
                [w_face * (1.0 + n_t @ pinch_normal)],
                [w_inward * (1.0 - n_t @ toward_grasp)],
                w_p * (q - q_dec),
                w_s * (q - previous),
            ))

        # Constrain the solve itself so the warm start cannot jump between elbow branches.
        lower, upper = self._lower.copy(), self._upper.copy()
        if self._q_prev is not None:
            step = np.radians(opp.planar_rate_deg_s * self._tick_s)
            lower[2:] = np.maximum(lower[2:], previous[2:] - step)
            upper[2:] = np.minimum(upper[2:], previous[2:] + step)
        solved = least_squares(residual, previous, lower, upper, iterations=12)
        self._q_prev = solved
        self.last_target = target
        self.last_error_mm = 1000.0 * float(np.linalg.norm(self.thumb_point(solved) - target))
        y = command.copy()
        y[THUMB] = np.degrees(solved) - offset[THUMB]
        if self._presses:
            y = self.pressed(human, y)
            command[:12] = y[:12]
        return y[THUMB]
