"""Common motions with one number each: chosen by the hand, blended, and out of the way otherwise."""

import numpy as np
import pytest

from leap_teleop.retarget.hand_primitives import MODES, HandPrimitivesRetargeter, PrimitivesConfig
from leap_teleop.retarget.manus_leap import PARTNER_SLICE, THUMB
from leap_teleop.retarget.tactile_synergy import SynergyConfig
from leap_teleop.sim.hand_modes import distort, fit
from leap_teleop.sim.human_hand import GESTURES, HandPose, gesture_pose
from leap_teleop.types import Reading
from test_power_guide import CAL, CFG, CHAIN, FIST, GRASP, HUMAN, OPEN, hand
from test_tactile_synergy import base

PINCH = gesture_pose(HUMAN, GESTURES["pinch_index"], 0.0)


def make(**prim):
    return HandPrimitivesRetargeter(CFG, CAL, FIST, CHAIN, primitives=PrimitivesConfig(**prim))


def run(pose, ticks=60, rt=None, t0=1.0, **prim):
    rt = rt or make(**prim)
    for k in range(ticks):
        out = rt(Reading(timestamp=t0 + 0.02 * k, human=hand(pose)))
    return rt, out


def test_an_open_hand_gets_the_operators_command():
    rt, out = run(OPEN)
    assert rt.last_guide_weight == 0.0
    assert np.array_equal(out, base(OPEN))


@pytest.mark.parametrize("closing, distance, mode", [
    ((0.65, 0.17, 0.15), (8, 90, 95), "I"), ((0.2, 0.7, 0.35), (80, 5, 45), "M"),
    ((0.7, 0.68, 0.4), (5, 14, 40), "IM"), ((0.55, 0.5, 0.52), (20, 28, 33), "IMR"),
    ((0.05, 0.62, 0.7), (95, 22, 26), "MR")])
def test_the_motion_is_read_from_closing_and_thumb_distance(closing, distance, mode):
    weights = dict(zip(MODES, make().modes(np.array(closing), np.array(distance, dtype=float))))
    assert sum(weights.values()) == pytest.approx(1.0)
    assert weights[mode] > 0.8


def test_an_index_pinch_is_on_the_path_and_leaves_idle_fingers_alone():
    rt, out = run(PINCH, press_n=0.0)
    assert rt.last_modes["I"] > 0.95 and rt.last_guide_weight > 0.9
    touch = rt._paths["I"][0]
    assert out[PARTNER_SLICE["index"]] == pytest.approx(touch[PARTNER_SLICE["index"]], abs=6.0)
    assert out[THUMB] == pytest.approx(touch[THUMB], abs=6.0)


def test_idle_fingers_follow_only_a_clear_motion():
    rt = make(press_n=0.0)
    index = PARTNER_SLICE["index"]
    human = hand(PINCH)

    def idle_command(closing):  # middle and ring closed this far during an index pinch
        rt.fingers = lambda _: (np.array([0.7, closing, closing]), np.array([8.0, 90.0, 95.0]))
        rt.modes = lambda *_: np.array([1.0, 0, 0, 0, 0, 0])
        command = np.zeros(16)
        command[[5, 6, 7, 9, 10, 11]] = 30.0
        rt.thumb_ik(human, command)
        return command

    assert idle_command(0.2)[4:12] == pytest.approx(np.zeros(8))
    assert idle_command(0.7)[[5, 6, 7, 9, 10, 11]] == pytest.approx([30.0] * 6)
    assert idle_command(0.2)[index] == pytest.approx(rt._paths["I"][0][index])


def test_a_wrap_is_the_synergy_with_one_number():
    rt, out = run(GRASP)
    assert rt.last_modes["IMR"] > 0.8
    y = np.zeros(16)
    y[[1, 5, 9]], y[[2, 6, 10]] = (30.0, 40.0, 50.0), (45.0, 50.0, 55.0)
    even = y.copy()
    even[[1, 5, 9]], even[[2, 6, 10]] = 40.0, 50.0
    assert rt.synergy(y) == pytest.approx(rt.synergy(even))  # disagreement between the fingers is dropped
    kept = HandPrimitivesRetargeter(CFG, CAL, FIST, CHAIN, synergy=SynergyConfig(finger_free=0.5))
    assert np.ptp((kept.synergy(y) - kept.synergy(even))[[1, 5, 9]]) == pytest.approx(10.0)


def test_the_thumb_turns_in_front_of_the_fingers_before_it_closes():
    y = np.zeros(16)
    y[[1, 5, 9, 2, 6, 10]] = 27.0  # half closed
    new, old = make(), make(wrap_thumb=False)
    a, b = new.synergy(y), old.synergy(y)
    assert 0.35 < new.last_closing < 0.65
    assert a[:12] == pytest.approx(b[:12])
    assert a[12] > 85.0 and a[12] > b[12] + 25.0
    assert np.abs(np.diff(new._wrap_thumb, axis=0)).max() < 12.0  # deg per 0.05 of closing


def test_a_free_index_finger_stays_the_operators():
    rt = make()
    human = hand(GRASP)
    rt.fingers = lambda _: (np.array([0.05, 0.6, 0.7]), np.array([95.0, 22.0, 26.0]))
    rt.modes = lambda *_: np.array([0, 0, 0, 0, 1.0, 0])
    command = np.zeros(16)
    command[[1, 2]], command[[5, 6, 9, 10]] = 3.0, 50.0
    rt.thumb_ik(human, command)
    assert np.abs(command[:4]).max() < 5.0 and command[[5, 6, 9, 10]].min() > 20.0


def test_a_motion_under_way_is_kept_between_two_motions():
    rt = make(settle_s=0.0)
    between = [(np.array([0.6, 0.55, c]), np.array([15.0, 22.0, 45.0])) for c in np.linspace(0.2, 0.6, 41)]
    fresh = [int(np.argmax(rt.modes(*x))) for x in between]
    rt.last_guide_weight = 1.0
    up = [int(np.argmax(rt.modes(*x))) for x in between]
    down = [int(np.argmax(rt.modes(*x))) for x in reversed(between)][::-1]
    tripod = list(MODES).index("IM")
    assert fresh[0] == up[0] == tripod and fresh[-1] == up[-1]
    assert up.count(tripod) > fresh.count(tripod) > down.count(tripod)


def test_the_command_does_not_jump_on_the_way_into_a_pinch_and_out():
    rt, last, step = make(), None, 0.0
    for k, w in enumerate(np.concatenate((np.linspace(0, 1, 60), np.linspace(1, 0, 60)))):
        out = rt(Reading(timestamp=1.0 + 0.02 * k, human=hand(HandPose.lerp(OPEN, PINCH, w))))
        step = max(step, 0.0 if last is None else float(np.abs(out - last).max()))
        last = out
    assert step < 10.0  # 500 deg/s, before the 120 deg/s limit of the driver


def test_distort_turns_the_joints_by_the_given_error():
    human, error = hand(PINCH), np.zeros(11)
    assert distort(human, error).keypoints == pytest.approx(human.keypoints)
    error[1] = 10.0  # index PIP
    moved = distort(human, error)
    assert np.abs(moved.angles - human.angles).max() == pytest.approx(10.0)
    assert np.linalg.norm(moved.point("index_tip") - human.point("index_tip")) > 0.005
    assert moved.point("thumb_tip") == pytest.approx(human.point("thumb_tip"))


def test_fit_separates_labelled_motions():
    r = np.random.default_rng(0)
    label = np.repeat(np.arange(6), 30)
    x = np.column_stack((np.eye(6)[label] + r.normal(0, 0.05, (180, 6)), np.ones(180)))
    w = fit(x, label, np.array([f"take{v}" for v in label]))
    assert ((x @ w).argmax(1) == label).all()


def scripted_claw(k):
    pose = HandPose()
    for f, side in (("index", 8), ("middle", 0), ("ring", -8), ("pinky", -14)):
        pose.fingers[f] = np.array([side, 65 * k, 70 * k, 35 * k])
    return pose


def test_the_top_grasp_is_one_number_and_an_open_hand_is_already_spread():
    out = run(OPEN, top=True)[1]
    assert out[0] < -35.0 and out[8] > 35.0 and out[12] > 80.0  # index and ring outward, thumb opposed
    assert np.abs(out[[1, 2, 5, 6, 9, 10]]).max() < 1.0
    rt, out = run(scripted_claw(0.7), top=True)
    assert rt.last_guide_weight == 1.0
    assert out == pytest.approx(rt.top_grasp(rt.closing(hand(scripted_claw(0.7)))), abs=1e-6)
    thumb_away = scripted_claw(0.7)
    thumb_away.thumb = np.array([0.0, 0, 0, 0])  # the operator's thumb is not asked for anything
    assert run(thumb_away, top=True)[1] == pytest.approx(out, abs=1e-6)


def test_the_top_grasp_goes_from_ready_to_closed_without_jumps():
    rt = make(top=True)
    ready, closed = rt._prim.top_closing
    way = np.array([rt.top_grasp(c) for c in np.linspace(0.0, 1.0, 201)])
    assert np.abs(np.diff(way, axis=0)).max() < 3.0
    assert (way >= rt._low() - 1e-9).all() and (way <= rt._high() + 1e-9).all()
    rt.top_grasp(ready)
    assert rt.last_closing == pytest.approx(rt._top_ready)
    rt.top_grasp(closed)
    assert rt.last_closing == pytest.approx(1.0)


def pinch_at(mm):
    return gesture_pose(HUMAN, GESTURES["pinch_index"], mm)


@pytest.mark.parametrize("cls", ["guide", "ik"])
def test_a_pinch_presses_thumb_and_finger_with_opposite_forces(cls):
    from leap_teleop.retarget.thumb_tactile import KP_NM_PER_DEG, ThumbTactileConfig, ThumbTactileRetargeter
    from leap_teleop.retarget.manus_leap import PARTNER_JOINTS, THUMB_JOINTS

    make_one = HandPrimitivesRetargeter if cls == "guide" else ThumbTactileRetargeter
    rt = make_one(CFG, CAL, FIST, CHAIN, ThumbTactileConfig(unbend=True, press_n=1.0),
                  **({"primitives": PrimitivesConfig(press_n=1.0)} if cls == "guide" else {}))
    human, index = hand(pinch_at(5.0)), PARTNER_SLICE["index"]
    q = np.zeros(16)
    q[index], q[THUMB] = [0, 80, 25, 0], [84, 4, 24, 0]
    dq = rt.pressed(human, q) - q
    assert rt.last_press_weight == pytest.approx(1.0)
    assert not dq[4:12].any()  # only the pinch
    force = []
    for digit, joints, link, point in ((index, PARTNER_JOINTS["index"], CFG.thumb_face.sensors["index"].link,
                                        CFG.thumb_face.sensors["index"].center_m),
                                       (THUMB, THUMB_JOINTS, "thumb_fingertip", rt._centre)):
        jac = CHAIN.position_jacobian(link, dict(zip(joints, np.radians(q[digit]))), joints, point)[1]
        force.append(np.linalg.lstsq(jac.T, dq[digit] * KP_NM_PER_DEG, rcond=None)[0])
    assert np.linalg.norm(force[0]) == pytest.approx(1.0, abs=0.05)
    assert force[0] == pytest.approx(-force[1], abs=0.05)


def test_the_press_is_gone_for_a_far_thumb_and_off_by_default():
    from leap_teleop.retarget.thumb_tactile import ThumbTactileConfig

    q = np.full(16, 20.0)
    rt = HandPrimitivesRetargeter(CFG, CAL, FIST, CHAIN, ThumbTactileConfig(unbend=True))
    assert np.array_equal(rt.pressed(hand(OPEN), q), q)
    assert ThumbTactileConfig().press_n == 0.0


def test_the_top_grasp_does_not_close_past_the_end_of_its_way():
    """Deeper, an empty hand's fingertips pass each other and hit the thumb (up to 21 N in simulation)."""
    rt = make(top=True)
    assert rt._top_s[-1] == pytest.approx(1.3)
    assert rt.top_grasp(1.2) == pytest.approx(rt.top_grasp(0.8))
