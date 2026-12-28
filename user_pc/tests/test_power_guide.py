"""Power-grasp guide: off for an open hand, couples the fingers, centres and closes the thumb."""

import numpy as np
import pytest

from leap_teleop.config import ManusCalibration, load_manus_leap, load_postures
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget.manus_leap import PARTNER_JOINTS, PARTNER_SLICE, THUMB, THUMB_JOINTS
from leap_teleop.retarget.power_guide import PowerGuideConfig, PowerGuideRetargeter
from leap_teleop.retarget.thumb_tactile import FINGERS, ThumbTactileConfig, ThumbTactileRetargeter
from leap_teleop.sim.human_hand import GESTURES, HandPose, HumanHandModel, gesture_pose
from leap_teleop.sim.session import USER_PC
from leap_teleop.sources.manus import human_from_glove
from leap_teleop.types import HUMAN_ANGLE_NAMES, Reading
from test_glove_replay import nodes_of

HUMAN = HumanHandModel()
CHAIN = load_chain(LEAP_URDF)
CFG = load_manus_leap(USER_PC / "config/manus_leap.yaml")
FIST = load_postures(USER_PC / "config/postures.yaml")[1]


def hand(pose):
    nodes = nodes_of(pose)
    return human_from_glove(dict(zip(HUMAN_ANGLE_NAMES, pose.angles())),
                            {tuple(n.split("/")): p[:3] for n, p in nodes}, tuple(nodes))


OPEN, CLOSED = HandPose(), gesture_pose(HUMAN, GESTURES["fist"])
CAL = ManusCalibration(hand(OPEN).angles, hand(CLOSED).angles, 1.5)
GRASP = HandPose.lerp(OPEN, gesture_pose(HUMAN, GESTURES["power"]), 0.65)  # the thumb faces several fingers


def run(pose, cls=PowerGuideRetargeter, ticks=40, **guide):
    rt = (cls(CFG, CAL, FIST, CHAIN, guide=PowerGuideConfig(**guide)) if cls is PowerGuideRetargeter
          else cls(CFG, CAL, FIST, CHAIN, ThumbTactileConfig(unbend=True)))
    human = hand(pose)
    for k in range(ticks):
        out = rt(Reading(timestamp=1.0 + 0.02 * k, human=human))
    return rt, out


def test_an_open_hand_gets_the_normal_command():
    rt, out = run(OPEN)
    assert rt.last_guide_weight == 0.0
    assert np.array_equal(out, run(OPEN, ThumbTactileRetargeter)[1])


def test_fingers_move_together_but_keep_some_of_their_own_motion():
    rt, _ = run(OPEN, ticks=1)
    command = np.zeros(16)
    command[[1, 5, 9]] = 20.0, 50.0, 80.0
    command[[2, 6, 10]] = 40.0
    command[[0, 4, 8]] = 10.0
    rt.shape_fingers(command)
    g = rt._guide
    assert command[[1, 5, 9]] == pytest.approx([50 - 30 * g.finger_free, 50, 50 + 30 * g.finger_free])
    assert command[[3, 7, 11]] == pytest.approx([(1 - g.dip_free) * g.dip_ratio * 40.0] * 3)
    assert command[[0, 4, 8]] == pytest.approx([10.0 * g.side_free] * 3)


def across_mm(rt, out):
    """Thumb sensor beside the middle of the three fingertip sensors, across the palm."""
    q = np.radians(out + CFG.urdf_offset_deg)
    thumb = rt.sensor_face("thumb", dict(zip(THUMB_JOINTS, q[THUMB])))[0]
    tips = np.mean([rt.sensor_face(f, dict(zip(PARTNER_JOINTS[f], q[PARTNER_SLICE[f]])))[0] for f in FINGERS], axis=0)
    return 1000.0 * float(rt._leap_basis[:, 0] @ (thumb - tips))


def test_the_thumb_is_brought_in_front_of_the_fingers_and_stays_in_limits():
    normal, base = run(GRASP, ThumbTactileRetargeter)
    rt, out = run(GRASP)
    assert rt.last_guide_weight > 0.9
    assert abs(across_mm(rt, out)) < 0.7 * abs(across_mm(normal, base))
    q = np.radians(out[THUMB] + CFG.urdf_offset_deg[THUMB])
    assert np.all(q >= rt._lower - 1e-6) and np.all(q <= rt._upper + 1e-6)


def test_the_hand_opens_back_to_the_normal_command():
    rt, _ = run(GRASP)
    human = hand(OPEN)
    for k in range(150):
        out = rt(Reading(timestamp=10.0 + 0.02 * k, human=human))
    assert np.allclose(out, run(OPEN, ticks=150)[1], atol=0.5)


@pytest.mark.parametrize("gesture, pinch", [("pinch_index", 1.0), ("pinch_middle", 1.0), ("open", 0.0)])
def test_a_pinch_gets_the_normal_command_in_power_mode(gesture, pinch):
    pose = gesture_pose(HUMAN, GESTURES[gesture])
    rt, out = run(pose)
    assert rt.pinch_alone(hand(pose)) == pytest.approx(pinch, abs=0.05)
    if pinch:
        assert rt.last_guide_weight < 0.05
        assert out == pytest.approx(run(pose, ThumbTactileRetargeter)[1], abs=1.0)
