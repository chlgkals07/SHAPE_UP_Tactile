"""MAP retargeting: the operator's command without the gate, the prior's coupling with it, touch on top."""

import numpy as np
import pytest

from leap_teleop.retarget.tactile_map import TactileMapConfig, TactileMapRetargeter, touch_from_current
from leap_teleop.retarget.thumb_tactile import ThumbTactileConfig, ThumbTactileRetargeter
from leap_teleop.types import Reading
from test_power_guide import CAL, CFG, CHAIN, FIST, GRASP, OPEN, hand


FULL = np.array([0, 60, 55, 40] * 3 + [55, 30, 45, 50.0])
START = np.array([0.0] * 12 + [30.0, 0, 0, 0])


@pytest.fixture
def prior(tmp_path):
    np.savez(tmp_path / "p.npz", full=FULL, open=START, cov=25.0 * np.eye(16))
    return str(tmp_path / "p.npz")


def run(pose, prior, ticks=60, feel=None, **kw):
    rt = TactileMapRetargeter(CFG, CAL, FIST, CHAIN, prior=TactileMapConfig(prior=prior, **kw))
    for k in range(ticks):
        if feel:
            rt.feel(feel)
        out = rt(Reading(timestamp=1.0 + 0.02 * k, human=hand(pose)))
    return rt, out


def base(pose, ticks=60):
    rt = ThumbTactileRetargeter(CFG, CAL, FIST, CHAIN, ThumbTactileConfig(unbend=True))
    for k in range(ticks):
        out = rt(Reading(timestamp=1.0 + 0.02 * k, human=hand(pose)))
    return out


def test_an_open_hand_gets_the_operators_command(prior):
    rt, out = run(OPEN, prior)
    assert rt.last_guide_weight == 0.0
    assert np.array_equal(out, base(OPEN))


def test_closing_follows_the_operator_along_the_synergy(prior):
    rt = run(OPEN, prior, ticks=1)[0]
    y = START + 0.5 * (FULL - START)
    assert rt.synergy(y) == pytest.approx(y)
    assert rt.last_closing == pytest.approx(0.5)
    assert rt.synergy(START) == pytest.approx(START)


def test_a_finger_keeps_part_of_its_own_motion(prior):
    y = START + 0.5 * (FULL - START)
    more = y.copy()
    more[[1, 2]] += 20.0
    low, high = (run(OPEN, prior, ticks=1, spread=k)[0] for k in (1e-6, 1e6))
    alone = low.synergy(more) - low.synergy(y)  # all three close together
    assert alone[1] == pytest.approx(alone[5], abs=0.01) and alone[1] > 0
    free = high.synergy(more) - high.synergy(y)
    assert free[1] == pytest.approx(20.0, rel=0.1)
    assert abs(free[5]) < 2.0


def test_touch_stops_the_digit_that_holds_and_brings_the_others_on(prior):
    rt = run(OPEN, prior, ticks=1, touch=True, wrap_mm=0.0)[0]
    y = lambda s: START + s * (FULL - START)  # noqa: E731
    rt._dt = 0.02
    plain = rt.synergy(y(0.5))
    assert plain == pytest.approx(y(0.5))  # nothing felt
    rt.feel({"middle_pad": 1.0})
    for s in np.linspace(0.5, 0.7, 21)[1:]:
        q = rt.synergy(y(s))
    assert q[4:8] == pytest.approx(y(0.5)[4:8], abs=1e-6)  # it holds, stays
    assert np.all(q[[1, 2, 9, 10, 12]] > y(0.7)[[1, 2, 9, 10, 12]] + 1.0)  # the others are ahead
    assert rt.synergy(y(0.0))[[1, 5, 9]] == pytest.approx(START[[1, 5, 9]], abs=1e-6)  # opening wins


def test_wrapping_brings_the_idle_sensor_in_and_leaves_the_loaded_one(prior):
    rt = run(OPEN, prior, ticks=1, touch=True, wrap_mm=6.0, ahead=0.0, hold=0.0)[0]
    y, first = START + 0.7 * (FULL - START), 4
    rt._dt = 0.02
    plain = rt.synergy(y)
    rt.feel({"middle_tip": 1.0})
    for _ in range(40):
        q = rt.synergy(y)

    def depth(place, command):  # along the sensor's normal in the plain pose
        link, point, normal = rt._patch[place]
        at = lambda c: rt._chain.link_pose(link, {str(j): np.radians(c[j] + CFG.urdf_offset_deg[j]) for j in range(16)})  # noqa: E731
        (r0, p0), (r1, p1) = at(plain), at(command)
        return 1000.0 * float((r0 @ normal) @ (p1 + r1 @ point - p0 - r0 @ point))

    assert depth("middle_pad", q) > 3.0
    assert abs(depth("middle_tip", q)) < 2.0
    assert np.delete(q - plain, [first + k for k in (1, 2, 3)]) == pytest.approx(np.zeros(13))


def test_touch_from_current_tells_tip_from_pad():
    error, still = np.zeros(16), np.zeros(16)
    error[[1, 2, 3]] = 6.0  # the last joint is bent back too: tip
    error[[5, 6]] = 6.0  # only the joints before the middle phalanx: pad
    felt = touch_from_current(error, still, 80.0)
    assert [k for k, v in felt.items() if v] == ["index_tip", "middle_pad"]
    assert not any(touch_from_current(np.full(16, 3.0), np.full(16, 100.0), 80.0).values())  # only lagging
