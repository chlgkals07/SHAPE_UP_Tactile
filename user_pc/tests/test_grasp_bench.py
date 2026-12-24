"""The whole-hand grasp bench: seeded trials, measured motors, forces on the right bodies."""

import numpy as np
import pytest

mujoco = pytest.importorskip("mujoco")

from leap_teleop.sim import grasp_bench as gb  # noqa: E402
from leap_teleop.sim.scene import REAL_EFFORT, REAL_KP, REAL_SIDE_SCALE, build_scene, use_real_motors  # noqa: E402


def test_the_same_seed_gives_the_same_trial_and_all_shapes_occur():
    assert gb.draw(3) == gb.draw(3)
    assert {gb.draw(i).shape for i in range(40)} == {"cylinder", "box", "ellipsoid", "cone"}


def test_real_motors_hold_with_the_measured_stiffness_and_limit():
    model, info = build_scene(hand="v7")
    use_real_motors(model, info)
    data = mujoco.MjData(model)
    data.ctrl[info.leap_act[1]] = 0.1
    data.ctrl[info.leap_act[0]] = 0.1
    mujoco.mj_forward(model, data)
    assert data.actuator_force[info.leap_act[1]] == pytest.approx(0.1 * REAL_KP, rel=1e-3)
    assert data.actuator_force[info.leap_act[0]] == pytest.approx(0.1 * REAL_KP * REAL_SIDE_SCALE, rel=1e-3)
    data.ctrl[info.leap_act[1]] = 1.5
    mujoco.mj_forward(model, data)
    assert data.actuator_force[info.leap_act[1]] == pytest.approx(REAL_EFFORT)


@pytest.mark.parametrize("seed", [0, 1, 2, 3])
def test_every_shape_compiles_with_its_mass(seed):
    trial = next(t for t in map(gb.draw, range(seed * 10, 200)) if t.shape == ("cylinder", "box", "ellipsoid", "cone")[seed])
    model, _ = build_scene(hand="v7", extra=gb._adder(trial, np.array([0.2, 0.0, 0.1])))
    assert model.body("object").mass[0] == pytest.approx(trial.mass_kg)
