"""The GeoRT-style map: a function of the hand only, inside the joint limits, no fixed press."""

import numpy as np
import pytest

pytest.importorskip("mujoco")

from leap_teleop.config import load_manus_leap, load_postures  # noqa: E402
from leap_teleop.kinematics import load_chain  # noqa: E402
from leap_teleop.learned.model import build, export_npz  # noqa: E402
from leap_teleop.retarget.geort_map import (INPUT_DIM, GeoRTMapRetargeter, PinchPath, compose, engagement,  # noqa: E402
                                            net_input)  # noqa: E402
from leap_teleop.sim.human_hand import GESTURES, gesture_pose  # noqa: E402
from leap_teleop.sim.scene import HANDS  # noqa: E402
from leap_teleop.sim.session import USER_PC, TeleopSession  # noqa: E402


@pytest.fixture(scope="module")
def setup(tmp_path_factory):
    torch = pytest.importorskip("torch")
    torch.manual_seed(0)
    net = build((16, 16), dmax=np.full(32, 20.0, dtype=np.float32), n_in=INPUT_DIM)
    torch.nn.init.normal_(net.out.weight, std=0.3)
    path = tmp_path_factory.mktemp("w") / "w.npz"
    export_npz(net, path, {"calibration": {"contact_mm": [3.0, 10.0, 6.0]}})
    s = TeleopSession("affine", hand="v7")
    make = lambda w: GeoRTMapRetargeter(  # noqa: E731
        load_manus_leap(USER_PC / "config/manus_leap.yaml"), s.calibration,
        load_postures(USER_PC / "config/postures.yaml")[1], load_chain(HANDS["v7"]), w)
    hands = [s._palm_hand(gesture_pose(s.human, GESTURES[g], 0.0)) for g in ("pinch_index", "fist", "open")]
    return net, make, path, hands


def test_same_hand_same_command_whatever_came_before(setup):
    _, make, path, hands = setup
    a, b = make(path), make(path)
    first = [a.affine(h) for h in hands]
    again = [b.affine(h) for h in reversed(hands)][::-1]
    np.testing.assert_allclose(first, again, atol=1e-9)


def test_commands_stay_inside_the_limits_and_without_weights_the_map_is_its_base(setup):
    _, make, path, hands = setup
    rt, bare = make(path), make(None)
    for h in hands:
        q = rt.affine(h)
        assert (q >= rt.q_lower - 1e-9).all() and (q <= rt.q_upper + 1e-9).all()
        assert np.abs(rt.last_residual).max() > 0
        np.testing.assert_allclose(bare.affine(h), bare.base(h))


def test_the_input_is_the_same_in_numpy_and_torch():
    torch = pytest.importorskip("torch")
    base, phi = np.arange(16.0), np.arange(35.0)
    np.testing.assert_allclose(net_input(base, phi), net_input(torch.tensor(base), torch.tensor(phi)).numpy())


def hand_input(gap_mm, bend_deg):
    """Network input with the thumb ``gap_mm`` (3,) off each fingertip and the fingers' MCP, PIP bent."""
    base = np.zeros(16)
    base[[1, 2, 5, 6, 9, 10]] = np.repeat(bend_deg, 2)
    phi = np.zeros(35)
    phi[20:29:3] = np.array(gap_mm) / 50.0
    phi[29:32] = (np.array(gap_mm) + 15.0) / 50.0
    phi[32:35] = np.array(gap_mm) / 50.0
    return net_input(base, phi)


def test_a_pinch_is_engaged_early_but_a_fist_on_its_way_is_not():
    far, near = hand_input([90, 90, 90], [20, 20, 20]), hand_input([5, 90, 90], [60, 10, 10])
    assert engagement(far).max() == 0.0
    np.testing.assert_allclose(engagement(near), [1] * 4 + [0] * 8 + [1] * 4)
    pinch, fist = hand_input([30, 60, 60], [60, 10, 10]), hand_input([30, 60, 60], [60, 60, 60])
    assert engagement(pinch)[0] > 0.8 and engagement(fist)[0] < 0.1


def test_engagement_and_blend_are_the_same_in_numpy_and_torch():
    torch = pytest.importorskip("torch")
    x = np.stack([hand_input([5, 25, 90], [60, 40, 10]), hand_input([20, 30, 40], [50, 50, 50])])
    out, middle = np.random.default_rng(0).normal(size=(2, 32)), np.arange(16.0)
    np.testing.assert_allclose(compose(x, out, middle),
                               compose(*(torch.tensor(v) for v in (x, out, middle))).numpy(), atol=1e-9)


def test_a_pinch_takes_its_shape_open_then_closes_and_opens_again():
    target, on = np.zeros(16), np.array([1.0, 0.0, 0.0])
    target[[1, 2, 12, 14]] = 70.0, 50.0, 90.0, 30.0
    path, closed, sent = PinchPath(np.zeros(16), 2.4), [], [np.zeros(16)]
    for _ in range(100):
        sent.append(path.step(target, on, np.ones(3)))
        closed.append(path.closed[0])
    start = next(i for i, c in enumerate(closed) if c > 0)
    assert np.abs(sent[start] - path_open(target)).max() < PinchPath.SHAPE_TOL_DEG + 2.4
    np.testing.assert_allclose(sent[-1], target)
    assert np.abs(np.diff(sent, axis=0)).max() <= 2.4 + 1e-9
    for _ in range(100):
        last = path.step(target, on, np.zeros(3))
    np.testing.assert_allclose(last, path_open(target))


def path_open(target):
    q = target.copy()
    q[1] -= PinchPath.FINGER_DEG
    q[14] -= PinchPath.THUMB_DEG
    return q


def test_the_force_grows_with_the_operator():
    torch = pytest.importorskip("torch")
    from leap_teleop.learned.train_geort import force_target, press_target

    gap = torch.tensor([30.0, 20.0, 8.0, 5.0, 2.0])
    f = force_target(gap).numpy()
    assert (np.diff(f)[2:] > 0).all() and f[-1] <= 1.8
    assert press_target(gap)[1:].abs().max() == 0.0 and press_target(torch.tensor([50.0]))[0] == 50.0


def test_the_fast_fingertip_kinematics_match_the_full_ones():
    torch = pytest.importorskip("torch")
    from leap_teleop.learned import geometry
    from leap_teleop.learned.tactile_model import DIGITS, TipFK

    if not geometry.SPHERES_JSON.is_file():
        pytest.skip("no collision_spheres.json (learned/geometry.py build_collision)")
    from leap_teleop.learned.train import Geometry

    geo = Geometry(load_manus_leap(USER_PC / "config/manus_leap.yaml"), "cpu")
    q = geo.lower + (geo.upper - geo.lower) * torch.rand(8, 16, generator=torch.Generator().manual_seed(0))
    centres, poses = TipFK(geo)(q)[1], geo.poses(q)
    for k, d in enumerate(DIGITS):
        np.testing.assert_allclose(centres[:, k], geo.face(poses, d)[0], atol=3e-4)


def test_measured_motors_hold_less_and_the_current_limit_scales_the_torque():
    from leap_teleop.sim.scene import REAL_EFFORT, build_scene, use_real_motors

    model, info = build_scene(hand="v7")
    use_real_motors(model, info, 700.0)
    np.testing.assert_allclose(model.actuator_forcerange[info.leap_act, 1], 2 * REAL_EFFORT)


def test_the_base_stays_the_one_the_weights_were_trained_on(setup):
    """Changed on purpose? Then retrain: the network corrects exactly this base."""
    _, make, _, hands = setup
    np.testing.assert_allclose(np.array([make(None).base(h)[12:] for h in hands]), BASE_THUMB, atol=0.05)


BASE_THUMB = [[105.0, 5.0, -3.44, 36.63], [105.91, 5.0, 26.25, 64.37], [55.0, 5.0, -4.8, 2.0]]
