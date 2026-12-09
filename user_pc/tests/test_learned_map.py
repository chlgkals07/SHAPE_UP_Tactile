"""Learned map: torch net = exported numpy net, zero residual = base, stateless map."""

import numpy as np
import pytest

from leap_teleop.learned.features import FEATURE_DIM


def _export(tmp_path, perturb: bool):
    torch = pytest.importorskip("torch")
    from leap_teleop.learned.model import build, export_npz

    torch.manual_seed(0)
    net = build()
    if perturb:
        with torch.no_grad():
            net.out.weight.normal_(0, 0.05)
    path = tmp_path / "res.npz"
    cal = {"open_angles": [0.0] * 20, "closed_angles": [-5, 45, 45, 35] + [0, 85, 95, 60] * 4,
           "contact_mm": [0.0, 0.0, 0.0], "flip_normal": False}
    export_npz(net, path, {"calibration": cal})
    return net, path


def test_numpy_export_matches_torch(tmp_path):
    torch = pytest.importorskip("torch")
    from leap_teleop.learned.model import NumpyResidual

    net, path = _export(tmp_path, perturb=True)
    phi = np.random.default_rng(0).normal(0, 1, (5, FEATURE_DIM)).astype(np.float32)
    with torch.no_grad():
        ref = net(torch.tensor(phi)).numpy()
    npy = NumpyResidual(path)
    assert np.allclose([npy(p) for p in phi], ref, atol=1e-4)


@pytest.fixture(scope="module")
def session():
    pytest.importorskip("mujoco")
    from leap_teleop.sim.session import TeleopSession

    return TeleopSession("gp_affine_nomid", hand="v7")


def test_zero_residual_is_the_base_and_the_map_is_stateless(tmp_path, session):
    from leap_teleop.retarget.learned_map import LearnedMapRetargeter
    from leap_teleop.sim.human_hand import GESTURES, gesture_pose

    _, path = _export(tmp_path, perturb=False)
    s = session
    rt = LearnedMapRetargeter(s.cfg, s.calibration, s.fist_pose, s.hand_chain, s.keyframes()[0], path)
    hands = [s._palm_hand(gesture_pose(s.human, GESTURES[g])) for g in ("open", "pinch_index", "fist")]
    gp = s.retarget
    for h in hands:
        base = np.clip(gp.affine(h) + gp.residual(h), rt.lower, rt.upper)
        assert np.allclose(rt.map(h), base, atol=1e-9)
    _, path2 = _export(tmp_path, perturb=True)
    rt2 = LearnedMapRetargeter(s.cfg, s.calibration, s.fist_pose, s.hand_chain, s.keyframes()[0], path2)
    first = [rt2.map(h) for h in hands]
    again = [rt2.map(h) for h in reversed(hands)][::-1]
    assert all(np.array_equal(a, b) for a, b in zip(first, again))
