"""thumb_face.target "pulp": bring the Paxini tip sensors' pulp (bottom) faces together.

Per finger f in thumb_face.fingers, w_f = smoothstep of the operator's thumb-tip to f-tip
distance over thumb_face.blend_mm (no memory, no selection: every finger has its own weight).
When some w_f > 0, one IK solves the thumb (4 joints) together with every such finger
(side + 3 flexion), radians, URDF frame, positions in cm:

    (1 - beta)^2 |tip(q_t) - tip*|^2 + w_ip |ip(q_t) - ip*|^2              operator's thumb
  + sum_f w_f |c_t(q_t) - c_f(q_f) - s R v_f|^2                           pulp centres
  + sum_f lambda w_f (1 + n_t(q_t) . n_f(q_f))^2                          pulp faces opposed
  + w_p |q_t - q_t,aff|^2 + w_s |q_t - q_t,prev|^2 + k_f |q_f - q_f,aff|^2
  + k_s (|q_t - q_t,prev|^2 + |(q_f - q_f,aff) - (last tick's offset)|^2)

beta = min(1, sum w_f); c, n: sensor face centre / outward normal (thumb_face.sensors);
v_f: operator thumb tip minus f tip, rotated into the LEAP palm frame and scaled (s), so the
robot pulp gap follows the operator's gap (0 when the operator touches; opening again opens
the robot), minus press_mm * w_f along the finger's normal so a touching operator gives force.
The k_s term keeps the solution on one branch between ticks (the objective is not convex).
Finger f may leave its affine command by at most finger_dev_deg * w_f, the thumb IP
(ip_joint affine) its glove value by ip_dev_deg * beta: far from a pinch both bounds are 0 and
the command is exactly the existing one.
"""

from __future__ import annotations

import numpy as np

from leap_teleop.kinematics import least_squares

CM = 100.0
THUMB_JOINTS = ("12", "13", "14", "15")
FINGER_SLICE = {"index": slice(0, 4), "middle": slice(4, 8), "ring": slice(8, 12)}
FINGER_JOINTS = {f: tuple(str(i) for i in range(s.start, s.stop)) for f, s in FINGER_SLICE.items()}


def solve(rt, human, command, thumb_q0, thumb_prior, tip_target, ip_target, weights, vectors,
          ip_fixed: float | None, finger_prev: dict) -> tuple[np.ndarray, dict]:
    """Thumb (radians) and {finger: radians} for the pulp pinch. ``rt``: ManusLeapRetargeter."""
    cfg, face = rt._cfg, rt._cfg.thumb_face
    chain, offset = rt._chain, cfg.urdf_offset_deg
    active = [f for f in face.fingers if weights.get(f, 0.0) > 0.0]
    beta = min(1.0, sum(weights[f] for f in active))
    aff = {f: np.radians(command[FINGER_SLICE[f]] + offset[FINGER_SLICE[f]]) for f in active}
    lo_t, hi_t = rt._lower.copy(), rt._upper.copy()
    if face.thumb_palm_max_deg > 0.0:  # joint 12: thumb_pip would hit the palm housing
        hi_t[0] = max(lo_t[0], min(hi_t[0], np.radians(face.thumb_palm_max_deg + offset[12])))
    if ip_fixed is not None:
        dev = np.radians(face.ip_dev_deg) * beta
        lo_t[3] = max(lo_t[3], ip_fixed - dev)
        hi_t[3] = min(hi_t[3], ip_fixed + dev)
        if lo_t[3] > hi_t[3]:
            lo_t[3] = hi_t[3] = float(np.clip(ip_fixed, rt._lower[3], rt._upper[3]))
    lows, highs, x0 = [lo_t], [hi_t], [np.clip(thumb_q0, lo_t, hi_t)]
    for f in active:
        lo_f, hi_f = chain.limits(FINGER_JOINTS[f])
        dev = np.radians(face.finger_dev_deg) * weights[f]
        lo = np.maximum(lo_f, aff[f] - dev)
        hi = np.minimum(hi_f, aff[f] + dev)
        lo, hi = np.minimum(lo, hi), np.maximum(lo, hi)
        lows.append(lo)
        highs.append(hi)
        x0.append(np.clip(aff[f] + finger_prev.get(f, 0.0), lo, hi))
    lower, upper, x0 = np.concatenate(lows), np.concatenate(highs), np.concatenate(x0)

    thumb_face = face.sensors["thumb"]
    faces = {f: face.sensors[f] for f in active}
    tip_local = rt._tip_in_distal
    w_ip, w_p, w_s = (np.sqrt(w) for w in (cfg.ip_weight, cfg.prior_weight, cfg.smooth_weight))
    k_f = np.sqrt(face.finger_prior)
    k_s = np.sqrt(face.pulp_smooth)
    dev_prev = {f: finger_prev.get(f, np.zeros(4)) for f in active}
    press = face.press_mm / 1000.0
    root_l = np.sqrt(face.weight)
    previous = thumb_q0.copy()

    cache: dict = {}

    def pose(link: str, joints: tuple, q: np.ndarray):
        # The forward-difference Jacobian moves one joint at a time: every other chain's FK
        # is reused, so a column costs one chain instead of all of them.
        key = (link, q.tobytes())
        if key not in cache:
            if len(cache) > 64:
                cache.clear()
            cache[key] = chain.link_pose(link, dict(zip(joints, q)))
        return cache[key]

    def residual(x: np.ndarray) -> np.ndarray:
        q_t = x[:4]
        rotation, ip = pose("thumb_fingertip", THUMB_JOINTS, q_t)
        tip = ip + rotation @ tip_local
        c_t = ip + rotation @ thumb_face.center_m
        n_t = rotation @ thumb_face.normal
        terms = [(1.0 - beta) * (tip - tip_target) * CM, w_ip * (ip - ip_target) * CM,
                 w_p * (q_t - thumb_prior), (w_s + k_s * beta) * (q_t - previous)]
        for k, f in enumerate(active):
            q_f = x[4 + 4 * k: 8 + 4 * k]
            r_f, p_f = pose(faces[f].link, FINGER_JOINTS[f], q_f)
            c_f = p_f + r_f @ faces[f].center_m
            n_f = r_f @ faces[f].normal
            w = weights[f]
            terms += [np.sqrt(w) * (c_t - c_f - vectors[f] + press * w * n_f) * CM,
                      [root_l * np.sqrt(w) * (1.0 + n_t @ n_f)],
                      k_f * (q_f - aff[f]),
                      k_s * w * (q_f - aff[f] - dev_prev[f])]
        return np.concatenate(terms)

    x = least_squares(residual, x0, lower, upper, iterations=10)
    return x[:4], {f: x[4 + 4 * k: 8 + 4 * k] for k, f in enumerate(active)}
