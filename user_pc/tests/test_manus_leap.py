from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from leap_teleop.config import (
    ManusCalibration,
    load_manus_calibration,
    load_manus_leap,
    load_postures,
)
from leap_teleop.hand.joints import ANGLE_NAMES
from leap_teleop.kinematics import load_chain
from leap_teleop.retarget.manus_leap import THUMB, THUMB_JOINTS, ManusLeapRetargeter
from leap_teleop.types import HUMAN_ANGLE_NAMES, KEYPOINT_NAMES, HumanHand, Reading

ROOT = Path(__file__).resolve().parents[1]
CHAIN = load_chain(ROOT / "assets" / "leap_hand_right.urdf")
CFG = load_manus_leap(ROOT / "config" / "manus_leap.yaml")
CAL = load_manus_calibration(ROOT / "config" / "manus_calibration.example.yaml")
FIST = load_postures(ROOT / "config" / "postures.yaml")[1]
J = ANGLE_NAMES.index


def make(thumb_mode="affine", cfg=CFG, cal=CAL):
    return ManusLeapRetargeter(cfg, cal, FIST, CHAIN, thumb_mode)


def glove(**angles):
    values = np.zeros(len(HUMAN_ANGLE_NAMES))
    for name, value in angles.items():
        values[HUMAN_ANGLE_NAMES.index(name)] = value
    return values


def leap_keypoints(thumb_q, index_q=None):
    """A 'human' hand that is exactly the LEAP hand (scale 1), for IK round trips."""
    q = dict(zip(THUMB_JOINTS, thumb_q))
    q.update(index_q or {})
    links = {
        "wrist": "palm_lower",
        "thumb_cmc": "thumb_temp_base",
        "thumb_ip": "thumb_fingertip",
        "thumb_tip": "thumb_tip_head",
        "index_mcp": "mcp_joint",
        "index_tip": "index_tip_head",
        "middle_mcp": "mcp_joint_2",
        "pinky_mcp": "mcp_joint_3",
    }
    points = np.array([CHAIN.link_position(links[name], q) for name in KEYPOINT_NAMES])
    # The LEAP palm 'along' axis is +z; make wrist -> middle_mcp point along it.
    points[KEYPOINT_NAMES.index("wrist")] = points[KEYPOINT_NAMES.index("middle_mcp")] - [0, 0, 0.1]
    return points


def test_open_glove_gives_open_hand():
    assert make().affine(HumanHand(CAL.open_angles)) == pytest.approx(np.zeros(16))


def test_closed_glove_gives_the_fist_posture():
    assert make().affine(HumanHand(CAL.closed_angles)) == pytest.approx(FIST)


def test_flexion_is_clipped_to_the_open_fist_range():
    over = make().affine(HumanHand(CAL.closed_angles * 1.5))
    assert over == pytest.approx(FIST)


def test_pinky_is_ignored():
    angles = CAL.closed_angles.copy()
    angles[HUMAN_ANGLE_NAMES.index("PinkyMCPStretch")] = 0.0
    assert make().affine(HumanHand(angles)) == pytest.approx(FIST)


def test_barely_moving_joint_borrows_its_finger_median():
    closed = CAL.closed_angles.copy()
    closed[HUMAN_ANGLE_NAMES.index("IndexDIPStretch")] = 0.0  # span 0 -> unusable
    retarget = make(cal=replace(CAL, closed_angles=closed))
    half = HumanHand(closed * 0.5)
    out = retarget.affine(half)
    assert out[J("index_dip_flex")] == pytest.approx(0.5 * FIST[J("index_dip_flex")])


def test_side_spread_is_free_when_open_and_limited_in_a_fist():
    spread = glove(IndexSpread=18.0)
    assert make().affine(HumanHand(spread))[J("index_mcp_side")] == pytest.approx(-18.0)
    fist_spread = CAL.closed_angles + spread
    limited = make().affine(HumanHand(fist_spread))[J("index_mcp_side")]
    assert limited == pytest.approx(-CFG.side_floor_deg)


@pytest.mark.parametrize("flex_deg", [0.0, 60.0])
@pytest.mark.parametrize("finger, first", [("Index", 0), ("Middle", 4), ("Ring", 8)])
def test_a_finger_moves_sideways_the_way_the_operator_does(finger, first, flex_deg):
    """12/24 on hardware: all three fingers went outward when the operator's went inward.
    Real glove: + *Spread is toward the index side (skeletons of the 40 takes of 12/22)."""
    head = f"{finger.lower()}_tip_head"
    across = CHAIN.link_position("mcp_joint", {}) - CHAIN.link_position("mcp_joint_3", {})

    def tip(spread):
        command = make().affine(HumanHand(glove(**{f"{finger}Spread": spread})))
        command[first + 1] = flex_deg
        joints = {str(j): np.radians(command[j]) for j in range(first, first + 4)}
        return CHAIN.link_position(head, joints)

    assert (tip(10.0) - tip(0.0)) @ across > 0.0 > (tip(-10.0) - tip(0.0)) @ across


def test_ik_mode_without_keypoints_falls_back_to_affine():
    reading = Reading(timestamp=1.0, human=HumanHand(CAL.closed_angles))
    assert make("ik")(reading) == pytest.approx(FIST)


def test_repeated_reading_returns_the_same_command():
    retarget = make()
    reading = Reading(timestamp=1.0, human=HumanHand(CAL.open_angles))
    assert retarget(reading) == pytest.approx(retarget(reading))


def test_thumb_ik_reaches_a_leap_generated_thumb_tip():
    cal = replace(CAL, scale=1.0)
    truth = np.radians([40.0, 50.0, 30.0, 20.0])
    human = HumanHand(CAL.open_angles, leap_keypoints(truth))
    retarget = make(
        "ik", cfg=replace(CFG, prior_weight=0.0, smooth_weight=0.0, ip_joint="ik"), cal=cal
    )
    thumb = retarget.thumb_ik(human, retarget.affine(human))
    tip, _ = retarget.thumb_points(np.radians(thumb))
    assert np.linalg.norm(tip - human.point("thumb_tip")) < 2e-3


def test_affine_ip_joint_follows_the_glove_and_ik_solves_the_rest():
    # Thumb IP bent on the glove: joint 15 must equal the affine value, not stay straight.
    angles = CAL.open_angles.copy()
    k = HUMAN_ANGLE_NAMES.index("ThumbIPStretch")
    angles[k] = 0.5 * (CAL.open_angles[k] + CAL.closed_angles[k])
    truth = np.radians([30.0, 50.0, 40.0, 0.0])
    human = HumanHand(angles, leap_keypoints(truth))
    retarget = make("ik", cfg=replace(CFG, ip_joint="affine"), cal=replace(CAL, scale=1.0))
    affine = retarget.affine(human)
    thumb = retarget.thumb_ik(human, affine)
    assert affine[J("thumb_ip_flex")] > 10.0
    assert thumb[3] == pytest.approx(affine[J("thumb_ip_flex")], abs=1e-6)
    assert not np.allclose(thumb[:3], affine[12:15], atol=1.0)  # 12-14 still solved by IK


def test_thumb_ip_bends_back_past_open_up_to_the_limit():
    k = HUMAN_ANGLE_NAMES.index("ThumbIPStretch")
    span = CAL.closed_angles[k] - CAL.open_angles[k]
    retarget = make(cfg=replace(CFG, thumb_ip_extend_max_deg=20.0))
    angles = CAL.open_angles.copy()
    angles[k] -= 0.1 * span
    small = retarget.affine(HumanHand(angles))[J("thumb_ip_flex")]
    assert small == pytest.approx(-0.1 * FIST[J("thumb_ip_flex")])
    angles[k] = CAL.open_angles[k] - 2.0 * span
    assert retarget.affine(HumanHand(angles))[J("thumb_ip_flex")] == pytest.approx(-20.0)
    off = make(cfg=replace(CFG, thumb_ip_extend_max_deg=0.0))
    assert off.affine(HumanHand(angles))[J("thumb_ip_flex")] == 0.0


def test_ip_joint_must_be_ik_or_affine(tmp_path):
    text = (ROOT / "config" / "manus_leap.yaml").read_text().replace(
        "ip_joint: affine", "ip_joint: wrong"
    )
    (tmp_path / "m.yaml").write_text(text)
    with pytest.raises(ValueError, match="ip_joint"):
        load_manus_leap(tmp_path / "m.yaml")


def test_strong_prior_keeps_the_affine_thumb():
    human = HumanHand(CAL.closed_angles, leap_keypoints(np.radians([60.0, 10.0, 0.0, 90.0])))
    retarget = make("ik", cfg=replace(CFG, prior_weight=1e6))
    affine = retarget.affine(human)
    assert retarget.thumb_ik(human, affine) == pytest.approx(affine[THUMB], abs=0.5)


def test_ip_point_keeps_the_operator_thumb_posture_while_tracking():
    # The thumb moves smoothly from open to a pose, as a real hand does (IK warm-starts each
    # tick). Tip alone stays on target but the redundant posture drifts; tip + IP follows it.
    truth = np.radians([26.0, 58.0, 56.0, 23.0])
    cal = replace(CAL, scale=1.0)
    worst = {}
    for w_ip in (0.0, 0.3):
        retarget = make(
            "ik", cfg=replace(CFG, ip_weight=w_ip, prior_weight=0.0, ip_joint="ik"), cal=cal
        )
        command = retarget.affine(HumanHand(CAL.open_angles))
        errors = []
        for k in range(1, 61):
            q = truth * min(k / 40, 1.0)
            human = HumanHand(CAL.open_angles, leap_keypoints(q))
            thumb = np.radians(retarget.thumb_ik(human, command))
            errors.append(np.degrees(np.abs(thumb - q)).max())
            tip, _ = retarget.thumb_points(thumb)
        assert np.linalg.norm(tip - human.point("thumb_tip")) < 2e-3
        worst[w_ip] = max(errors)
    assert worst[0.3] < 5.0
    assert worst[0.0] > 20.0


def test_keypoint_dropout_restarts_ik_from_the_affine_thumb():
    retarget = make("ik")
    with_points = HumanHand(CAL.closed_angles, leap_keypoints(np.radians([60.0, 10.0, 0.0, 90.0])))
    retarget(Reading(timestamp=1.0, human=with_points))
    assert retarget._q_prev is not None
    retarget(Reading(timestamp=1.02, human=HumanHand(CAL.closed_angles)))
    assert retarget._q_prev is None


def test_long_input_gap_resets_the_filter():
    retarget = make()
    retarget(Reading(timestamp=1.0, human=HumanHand(CAL.open_angles)))
    after_gap = retarget(Reading(timestamp=5.0, human=HumanHand(CAL.closed_angles)))
    assert after_gap == pytest.approx(FIST)  # no smoothing toward the old open hand


def test_thumb_cmc_side_follows_the_fist_override():
    cfg = replace(CFG, fist_override_deg={"thumb_cmc_side": 40.0})
    out = make(cfg=cfg).affine(HumanHand(CAL.closed_angles))
    assert out[J("thumb_cmc_side")] == pytest.approx(40.0)


def test_thumb_mode_is_validated():
    with pytest.raises(ValueError):
        make("snap")


def _open_leap_hand(thumb_shift_m=np.zeros(3)):
    """The LEAP hand itself, open, with its thumb tip and IP points moved by thumb_shift_m."""
    points = leap_keypoints(np.zeros(4))
    for name in ("thumb_tip", "thumb_ip"):
        points[KEYPOINT_NAMES.index(name)] += thumb_shift_m
    return HumanHand(CAL.open_angles, points)


def test_open_thumb_offset_makes_a_shifted_open_glove_give_an_open_thumb():
    from leap_teleop.tools.calibrate_manus import open_thumb_offsets_mm

    cfg = replace(CFG, prior_weight=0.0, smooth_weight=0.0)
    shifted = _open_leap_hand(np.array([0.012, -0.008, 0.015]))
    plain = make("ik", cfg=cfg, cal=replace(CAL, scale=1.0))
    tip_mm, ip_mm = open_thumb_offsets_mm(plain, shifted, np.zeros(4))
    assert np.linalg.norm(tip_mm) == pytest.approx(np.linalg.norm([12.0, 8.0, 15.0]), abs=0.1)
    assert tip_mm == pytest.approx(ip_mm, abs=1e-6)
    # Without the offset the IK bends the thumb to chase the shifted target ...
    bent = plain.thumb_ik(shifted, plain.affine(shifted))
    assert np.abs(bent).max() > 5.0
    # ... with it, the open glove gives the open LEAP thumb.
    cal = replace(CAL, scale=1.0, thumb_tip_offset_mm=tip_mm, thumb_ip_offset_mm=ip_mm)
    corrected = make("ik", cfg=cfg, cal=cal)
    assert corrected.thumb_ik(shifted, corrected.affine(shifted)) == pytest.approx(
        np.zeros(4), abs=1.0)


def test_tip_bias_moves_only_the_tip_target_along_the_palm_axes():
    human = _open_leap_hand()
    cal = replace(CAL, scale=1.0)
    base = make("ik", cal=cal)
    biased = make("ik", cfg=replace(CFG, thumb_tip_bias_mm=np.array([0.0, -5.0, 2.0])), cal=cal)
    (tip0, ip0), (tip1, ip1) = base.thumb_targets(human), biased.thumb_targets(human)
    assert biased.palm_mm(tip1 - tip0) == pytest.approx([0.0, -5.0, 2.0], abs=1e-6)
    assert ip1 == pytest.approx(ip0)


def test_thumb_bias_must_be_three_numbers(tmp_path):
    text = (ROOT / "config" / "manus_leap.yaml").read_text().replace(
        "thumb_tip_bias_mm: [0.0, 0.0, 0.0]", "thumb_tip_bias_mm: [1.0, 2.0]"
    )
    (tmp_path / "m.yaml").write_text(text)
    with pytest.raises(ValueError, match="thumb_tip_bias_mm"):
        load_manus_leap(tmp_path / "m.yaml")


def test_large_open_thumb_offset_is_not_used():
    from leap_teleop.tools.calibrate_manus import offsets_usable

    assert offsets_usable(np.array([10.0, -20.0, 5.0]), np.zeros(3))
    assert not offsets_usable(np.array([-20.7, 128.4, -17.2]), np.array([6.8, 101.8, 7.2]))



def test_pinch_blend_puts_a_touching_thumb_on_the_leap_index_tip():
    from leap_teleop.retarget.manus_leap import INDEX, INDEX_JOINTS

    hand = _open_leap_hand()
    points = hand.keypoints.copy()
    points[KEYPOINT_NAMES.index("thumb_tip")] = points[KEYPOINT_NAMES.index("index_tip")]
    pinch = HumanHand(hand.angles, points)
    r = make("ik", cfg=replace(CFG, pinch_blend_mm=(20.0, 60.0)), cal=replace(CAL, scale=1.0))
    command = r.affine(pinch)
    q = dict(zip(INDEX_JOINTS, np.radians(command[INDEX] + CFG.urdf_offset_deg[INDEX])))
    tip, _ = r.thumb_targets(pinch, command)
    assert tip == pytest.approx(CHAIN.link_position("index_tip_head", q), abs=1e-9)
    # far from a pinch nothing changes
    assert r.pinch_weight(hand) == 0.0
    off = make("ik", cfg=replace(CFG, pinch_blend_mm=(0.0, 0.0)), cal=replace(CAL, scale=1.0))
    assert off.thumb_targets(pinch, command)[0] == pytest.approx(off.thumb_targets(pinch)[0])


# ---- thumb_face: Paxini tip-face alignment term ------------------------------------------------
from leap_teleop.config import ThumbFaceConfig  # noqa: E402
from leap_teleop.retarget.manus_leap import smoothstep_weight  # noqa: E402

PINCH_THUMB = np.radians([40.0, 55.0, 40.0, 30.0])
PINCH_INDEX = {"0": 0.0, "1": np.radians(50.0), "2": np.radians(55.0), "3": np.radians(30.0)}


def face_cfg(**changes):
    face = replace(CFG.thumb_face, **{"enabled": True, "partner": "index", "weight": 2.0, "target": "tip", **changes})
    return replace(CFG, thumb_face=face, prior_weight=0.0, smooth_weight=0.0, ip_joint="ik")


def pinch_human():
    return HumanHand(CAL.open_angles, leap_keypoints(PINCH_THUMB, PINCH_INDEX))


def test_thumb_face_is_off_in_the_tracked_config_and_off_equals_no_block():
    assert not CFG.thumb_face.enabled
    a = make("ik", cfg=CFG)
    b = make("ik", cfg=replace(CFG, thumb_face=ThumbFaceConfig()))
    for t, human in enumerate((pinch_human(), HumanHand(CAL.open_angles, leap_keypoints(PINCH_THUMB)))):
        reading = Reading(timestamp=1.0 + 0.02 * t, human=human)
        assert np.array_equal(a(reading), b(reading))


def test_face_weight_is_one_curve_without_memory():
    assert smoothstep_weight(10.0, 15.0, 50.0) == 1.0
    assert smoothstep_weight(60.0, 15.0, 50.0) == 0.0
    assert smoothstep_weight(32.5, 15.0, 50.0) == pytest.approx(0.5)
    retarget = make("ik", cfg=face_cfg(blend_mm=(5.0, 200.0)), cal=replace(CAL, scale=1.0))
    near, far = pinch_human(), HumanHand(CAL.open_angles, leap_keypoints(np.zeros(4)))
    weights = []
    for human in (near, far, near):  # closing, opening, closing again: same distance, same w
        retarget.face_target(human, retarget.affine(human))
        weights.append(retarget.last_face_weight)
    assert weights[0] == weights[2] and weights[1] < weights[0]


def test_face_term_turns_the_thumb_face_toward_the_partner_face():
    cal = replace(CAL, scale=1.0)
    human = pinch_human()
    off = make("ik", cfg=replace(face_cfg(), thumb_face=replace(face_cfg().thumb_face, enabled=False)), cal=cal)
    on = make("ik", cfg=face_cfg(weight=8.0, blend_mm=(5.0, 200.0)), cal=cal)
    command = on.affine(human)
    _, n_index = on.sensor_face("index", {k: np.radians(v) for k, v in zip(
        ("0", "1", "2", "3"), command[0:4])})
    facing = [1.0 + on.thumb_face_normal(np.radians(r.thumb_ik(human, command))) @ n_index
              for r in (off, on)]
    assert on.last_face_weight > 0.9
    assert facing[1] < facing[0]


def test_ring_partner_without_a_ring_node_leaves_the_thumb_unchanged():
    cal = replace(CAL, scale=1.0)
    human = pinch_human()  # keypoints only, no raw Manus nodes
    off = make("ik", cfg=replace(CFG, ip_joint="ik"), cal=cal)
    on = make("ik", cfg=replace(face_cfg(partner="ring"), prior_weight=CFG.prior_weight,
                                smooth_weight=CFG.smooth_weight), cal=cal)
    reading = Reading(timestamp=1.0, human=human)
    assert np.allclose(off(reading), on(reading), atol=1e-6)  # one-FK residual: rounding only
    assert on.last_face_weight == 0.0


@pytest.mark.parametrize("old, new, match", [
    ("  partner: index", "  partner: middle", "partner"),
    ("normal: [-0.9998, -0.018, 0.012]", "normal: [-0.5, 0.0, 0.0]", "unit vector"),
    ("    thumb: {link", "    thumbx: {link", "unknown digit"),
])
def test_thumb_face_config_is_validated(tmp_path, old, new, match):
    text = (ROOT / "config" / "manus_leap.yaml").read_text()
    assert old in text
    (tmp_path / "m.yaml").write_text(text.replace(old, new))
    with pytest.raises(ValueError, match=match):
        load_manus_leap(tmp_path / "m.yaml")


def test_enabled_face_needs_both_sensors(tmp_path):
    text = (ROOT / "config" / "manus_leap.yaml").read_text().replace("  enabled: false", "  enabled: true")
    text = "\n".join(line for line in text.splitlines() if not line.startswith("    index: {link"))
    (tmp_path / "m.yaml").write_text(text)
    with pytest.raises(ValueError, match="needs sensors"):
        load_manus_leap(tmp_path / "m.yaml")


def test_sensor_target_puts_the_thumb_face_centre_on_the_partner_face_centre():
    cal = replace(CAL, scale=1.0)
    human = pinch_human()  # the LEAP itself as the operator: thumb tip on index tip at d_h ~ 0
    cfg = replace(face_cfg(weight=0.0, target="sensor"), pinch_blend_mm=(500.0, 1000.0))
    retarget = make("ik", cfg=cfg, cal=cal)
    command = retarget.affine(human)
    vector = human.point("thumb_tip") - human.point("index_tip")
    thumb = np.radians(retarget.thumb_ik(human, command))
    centre_t, _ = retarget.sensor_face("thumb", dict(zip(THUMB_JOINTS, thumb)))
    centre_i, _ = retarget.sensor_face("index", {k: np.radians(v) for k, v in zip(
        ("0", "1", "2", "3"), command[0:4])})
    assert np.linalg.norm(centre_t - (centre_i + vector)) < np.linalg.norm(
        retarget.thumb_points(thumb)[0] - (centre_i + vector))


def test_sensor_target_is_validated(tmp_path):
    text = (ROOT / "config" / "manus_leap.yaml").read_text().replace("  target: pulp", "  target: pad")
    (tmp_path / "m.yaml").write_text(text)
    with pytest.raises(ValueError, match="target"):
        load_manus_leap(tmp_path / "m.yaml")


def pulp_cfg(**changes):
    return face_cfg(**{"target": "pulp", "weight": 8.0, "fingers": ("index",), "blend_mm": (5.0, 200.0),
                       "max_rate_dps": 0.0, **changes})


def test_pulp_far_from_every_finger_is_the_existing_command():
    cal = replace(CAL, scale=1.0)
    far = HumanHand(CAL.open_angles, leap_keypoints(np.zeros(4)))
    off = make("ik", cfg=replace(CFG, ip_joint="ik", prior_weight=0.0, smooth_weight=0.0), cal=cal)
    on = make("ik", cfg=pulp_cfg(blend_mm=(5.0, 10.0)), cal=cal)
    reading = Reading(timestamp=1.0, human=far)
    assert np.array_equal(off(reading), on(reading))
    assert on.last_finger_weights == {}


def test_pulp_opposes_the_tip_sensor_faces_and_bounds_the_finger():
    cal = replace(CAL, scale=1.0)
    human = pinch_human()
    off = make("ik", cfg=replace(pulp_cfg(), thumb_face=replace(pulp_cfg().thumb_face, enabled=False)), cal=cal)
    on = make("ik", cfg=pulp_cfg(), cal=cal)
    facing = []
    for r in (off, on):
        for k in range(30):  # hold the pose: warm-started solver and filter settle
            command = r(Reading(timestamp=1.0 + 0.02 * k, human=human))
        q = np.radians(command + CFG.urdf_offset_deg)
        _, n_t = r.sensor_face("thumb", dict(zip(THUMB_JOINTS, q[12:16])))
        _, n_i = r.sensor_face("index", {str(i): q[i] for i in range(4)})
        facing.append(float(n_t @ n_i))
    assert facing[1] < facing[0] - 0.1
    affine = on.affine(human)[0:4]
    assert np.all(np.abs(on(Reading(timestamp=2.0, human=human))[0:4] - affine)
                  <= on._cfg.thumb_face.finger_dev_deg + 1e-6)


def test_pulp_correction_is_rate_limited_and_bounded():
    cal = replace(CAL, scale=1.0)
    on = make("ik", cfg=pulp_cfg(max_rate_dps=100.0, thumb_dev_deg=5.0), cal=cal)
    far = HumanHand(CAL.open_angles, leap_keypoints(np.zeros(4)))
    on(Reading(timestamp=1.0, human=far))
    assert on._thumb_corr is None  # far: the existing command
    on(Reading(timestamp=1.02, human=pinch_human()))
    assert np.abs(on._thumb_corr).max() <= np.radians(100.0 * 0.02) + 1e-9
    for k in range(50):
        on(Reading(timestamp=1.04 + 0.02 * k, human=pinch_human()))
    assert np.abs(on._thumb_corr[:3]).max() <= np.radians(5.0) + 1e-9


def test_tip_gate_is_one_at_the_fingertip_and_zero_along_the_finger():
    from leap_teleop.retarget.manus_leap import tip_gate

    tip, dip = np.array([0.0, 0.0, 0.0]), np.array([0.0, 0.025, 0.0])
    keypoints = np.zeros((len(KEYPOINT_NAMES), 3))

    def hand(thumb):
        k = keypoints.copy()
        k[KEYPOINT_NAMES.index("thumb_tip")] = thumb
        return HumanHand(CAL.open_angles, k, nodes=(("Index/DIP", (*dip, 0, 0, 0, 1)),))

    assert tip_gate(hand(np.array([0.0, -0.005, 0.0])), "index", tip, (0.0, 10.0)) == 1.0  # pinch
    assert tip_gate(hand(np.array([0.0, 0.02, 0.01])), "index", tip, (0.0, 10.0)) == 0.0  # along
    assert tip_gate(HumanHand(CAL.open_angles, keypoints), "index", tip, (0.0, 10.0)) == 1.0  # no node
