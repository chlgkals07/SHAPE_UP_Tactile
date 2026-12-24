"""MAP retargeting: the operator's command without the gate, the prior's coupling with it, touch on top."""

import numpy as np
import pytest

from leap_teleop.retarget.tactile_map import TactileMapConfig, TactileMapRetargeter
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


def test_touch_moves_idle_sensors_out_and_keeps_the_loaded_one(prior):
    off, before = run(GRASP, prior, touch=True)
    assert np.array_equal(before, run(GRASP, prior)[1])  # nothing felt: no change
    rt, after = run(GRASP, prior, feel={"index_pad": 1.0}, touch=True)
    moved = rt._rows(before) @ (after - before)
    i = rt._places.index("index_pad")
    assert abs(moved[i]) < 2.0
    assert np.delete(moved, i).mean() > 4.0
    turned = before + 3.0  # the analytic rows against finite differences
    step = np.zeros(16)
    step[13] = 1e-3
    c0, n0, _ = rt._faces(turned)
    c1, _, _ = rt._faces(turned + step)
    assert rt._rows(turned)[:, 13] == pytest.approx(1000.0 * np.sum((c1 - c0) * n0, axis=1) / 1e-3, abs=1e-3)
    assert np.abs(after - before).max() <= rt._map.joint_max_deg + 1e-6
