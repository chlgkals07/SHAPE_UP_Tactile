"""MAP retargeting: the operator's command without the gate, the prior's coupling with it, touch on top."""

import numpy as np
import pytest

from leap_teleop.retarget.tactile_map import TactileMapConfig, TactileMapRetargeter, fit_prior
from leap_teleop.retarget.thumb_tactile import ThumbTactileConfig, ThumbTactileRetargeter
from leap_teleop.types import Reading
from test_power_guide import CAL, CFG, CHAIN, FIST, GRASP, OPEN, hand


@pytest.fixture
def prior(tmp_path):
    r = np.random.default_rng(0)
    z = r.standard_normal(400)
    q = r.standard_normal((400, 16)) * 5.0 + 40.0
    q[:, [1, 5, 9, 12]] += 20.0 * z[:, None]  # MCPs close together and the thumb opposes with them
    mean, cov = fit_prior(q)
    np.savez(tmp_path / "p.npz", mean=mean, cov=cov)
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


def test_strength_goes_from_the_operator_to_the_prior(prior):
    y = base(GRASP)
    assert run(GRASP, prior, strength=1e-9)[1] == pytest.approx(y, abs=2.0)  # the base unbends 1 deg here
    near, far = (np.abs(run(GRASP, prior, strength=k)[1] - y).mean() for k in (0.1, 10.0))
    assert near < far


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
