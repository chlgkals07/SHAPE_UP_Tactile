"""Touch-driven recruiting: pad on the object -> the tip wraps, bounded, and only in a grasp."""

from types import SimpleNamespace

import numpy as np
import pytest

from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget.touch_recruit import TouchRecruitConfig, TouchRecruitRetargeter
from leap_teleop.types import HUMAN_ANGLE_NAMES, HumanHand, Reading

CHAIN = load_chain(LEAP_URDF)
HAND = HumanHand(np.zeros(len(HUMAN_ANGLE_NAMES)))
HELD = np.array([0, 45, 40, 20] * 3 + [60, 20, 30, 10], dtype=float)


class Base:
    """A held hand: the operator does not move."""

    _cfg = SimpleNamespace(urdf_offset_deg=np.zeros(16))

    def __init__(self, weight=1.0):
        self.last_grasp_weight = weight

    def __call__(self, reading):
        return HELD.copy()


def run(touch, ticks=60, weight=1.0, rt=None, start=0.0, **options):
    rt = rt or TouchRecruitRetargeter(Base(weight), CHAIN, TouchRecruitConfig(**options))
    for k in range(ticks):
        rt.feel(touch)
        out = rt(Reading(timestamp=1.0 + start + 0.02 * k, human=HAND))
    return rt, out


def advance_mm(rt, place, digit, out):
    q0, q1 = (rt._joints(digit, np.radians(q)) for q in (HELD, out))
    (a, normal), (b, _) = rt._pose(place, q0), rt._pose(place, q1)
    return 1000.0 * (b - a) @ normal


@pytest.mark.parametrize("finger", ["index", "middle", "ring"])
def test_a_touching_pad_wraps_the_tip_and_stays_pressed(finger):
    rt, out = run({f"{finger}_pad": 2.0}, ticks=20, thumb=False)  # 0.4 s: about 12 mm asked
    assert advance_mm(rt, f"{finger}_tip", finger, out) > 6.0
    assert abs(advance_mm(rt, f"{finger}_pad", finger, out)) < 2.0
    others = [j for j in range(16) if HELD[j] != out[j]]
    assert set(others) <= set(range(4 * ("index", "middle", "ring").index(finger) + 1,
                                    4 * ("index", "middle", "ring").index(finger) + 4))


def test_the_operator_command_passes_without_touch_or_without_a_grasp():
    assert np.array_equal(run({})[1], HELD)
    assert np.array_equal(run({"index_pad": 5.0, "middle_tip": 5.0}, weight=0.0)[1], HELD)


def test_a_touching_tip_does_not_push_the_pad_by_default():
    assert np.array_equal(run({"index_tip": 2.0}, thumb=False)[1], HELD)
    assert not np.array_equal(run({"index_tip": 2.0}, thumb=False, seek_pad=True)[1], HELD)


def test_the_thumb_closes_until_it_touches_and_every_change_is_bounded():
    rt, first = run({"index_pad": 2.0}, ticks=20)
    assert np.abs(first[12:] - HELD[12:]).max() > 1.0
    reach = rt._reach
    run({"index_pad": 2.0, "thumb_tip": 1.0}, rt=rt, start=1.0)
    assert rt._reach == reach  # it holds there
    limit = TouchRecruitConfig()
    rt, out = run({"index_pad": 2.0}, ticks=500)
    assert rt._reach <= limit.thumb_max_mm and np.abs(out - HELD).max() <= limit.joint_max_deg + 1e-6


def test_it_returns_to_the_operator_when_the_object_is_gone():
    rt, _ = run({"index_pad": 2.0})
    _, out = run({}, ticks=150, rt=rt, start=5.0)
    assert np.allclose(out, HELD)
