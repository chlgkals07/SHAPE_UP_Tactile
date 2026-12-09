"""Experimental sim retargeters: DexPilot port and keyframe interpolation (no MuJoCo needed)."""

import numpy as np

from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget import dexpilot
from leap_teleop.retarget.keyframe import KeyframeRetargeter, features
from leap_teleop.types import HumanHand

CHAIN = load_chain(LEAP_URDF)


def test_position_jacobian_matches_finite_differences():
    names = [str(i) for i in range(16)]
    x = np.random.default_rng(0).uniform(-0.3, 1.0, 16)
    for link in ("thumb_tip_head", "middle_tip_head"):
        p, jac = CHAIN.position_jacobian(link, dict(zip(names, x)), names)
        for k in range(16):
            x2 = x.copy()
            x2[k] += 1e-6
            num = (CHAIN.link_position(link, dict(zip(names, x2))) - p) / 1e-6
            assert np.allclose(jac[:, k], num, atol=1e-6)


def test_dexpilot_link_indices_match_dex_retargeting():
    # DexPilotOptimizer.generate_link_indices(4) docstring
    assert dexpilot.ORIGIN.tolist() == [2, 3, 4, 3, 4, 4, 0, 0, 0, 0]
    assert dexpilot.TASK.tolist() == [1, 1, 1, 2, 2, 3, 1, 2, 3, 4]


def test_dexpilot_huber_matches_smooth_l1():
    r = np.array([0.0, 0.01, 0.03, 0.08])
    value, slope = dexpilot._huber(r)
    beta = dexpilot.HUBER_DELTA
    expect = np.where(r < beta, 0.5 * r ** 2 / beta, r - 0.5 * beta)
    assert np.allclose(value, expect) and np.allclose(slope, np.minimum(r / beta, 1.0))


def _hand(thumb, fingers):
    return HumanHand(np.concatenate([thumb, np.tile([0.0, fingers, fingers, fingers], 4)]))


def test_keyframe_idw_is_exact_at_keyframes_and_a_convex_mix_between():
    kf = KeyframeRetargeter.__new__(KeyframeRetargeter)
    a, b = _hand([0, 0, 0, 0], 0.0), _hand([20, 30, 20, 20], 40.0)
    kf.f = np.array([features(a), features(b)])
    kf.kernel, kf.power, kf.sigma = "idw", 1.5, 20.0
    assert np.allclose(kf.weights(a), [1, 0]) and np.allclose(kf.weights(b), [0, 1])
    mid = kf.weights(_hand([10, 15, 10, 10], 20.0))
    assert np.isclose(mid.sum(), 1.0) and np.allclose(mid, [0.5, 0.5])
    path = [kf.weights(_hand(np.array([20, 30, 20, 20]) * t, 40.0 * t))[1]
            for t in np.linspace(0, 1, 11)]
    assert np.all(np.diff(path) >= 0)  # monotone along the path: no back-and-forth


def test_dexpilot_needs_the_skeleton_tips():
    assert dexpilot.human_tips(_hand([0, 0, 0, 0], 0.0)) is None


def test_residual_gp_fits_its_labels_and_falls_back_to_zero_far_away():
    from leap_teleop.retarget.residual_gp import GP

    x = np.array([[0.0, 0, 0, 0], [20, 30, 20, 20], [40, 10, 30, 50]])
    y = np.array([[0.0, 0, 0, 0], [50, 10, -20, 5], [80, -5, 10, 30]])
    gp = GP(x, y)
    for xi, yi in zip(x, y):
        assert np.abs(gp(xi) - yi).max() < 5.0
    assert np.abs(gp(np.array([400.0, 400, 400, 400]))).max() < 1e-6  # -> the base retargeter
