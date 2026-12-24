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


def test_closing_on_keeps_the_bones_and_brings_the_tips_to_the_palm():
    from test_power_guide import GRASP, hand

    h = hand(GRASP)
    more = gb.close_more(h, 20.0)
    a, b = (dict((n, np.array(p[:3])) for n, p in x.nodes) for x in (h, more))
    for f in ("Index", "Middle", "Ring", "Pinky"):
        for j, k in (("PIP", "IP"), ("IP", "DIP"), ("DIP", "TIP")):
            assert np.linalg.norm(b[f"{f}/{j}"] - b[f"{f}/{k}"]) == pytest.approx(np.linalg.norm(a[f"{f}/{j}"] - a[f"{f}/{k}"]))
    near = lambda n: np.linalg.norm(n["Middle/TIP"] - n["Middle/PIP"])  # noqa: E731
    gap = lambda n: np.linalg.norm(n["Thumb/TIP"] - (n["Index/TIP"] + n["Middle/TIP"] + n["Ring/TIP"]) / 3)  # noqa: E731
    assert near(b) < near(a) and gap(b) < gap(a) + 0.002
    assert more.angles[6] == pytest.approx(h.angles[6] + 20.0)
    assert more.point("thumb_tip") == pytest.approx(b["Thumb/TIP"])
    assert gb.close_more(h, 0.0) is h


def test_unseen_shapes_are_not_the_ones_searched_on_and_compile():
    trials = {t.shape: t for t in map(gb.draw_unseen, range(60))}
    assert set(trials) == set(gb.UNSEEN) and not set(gb.UNSEEN) & {gb.draw(i).shape for i in range(40)}
    assert trials["Box_120x60x90"].size == pytest.approx((0.03, 0.06, 0.045), abs=1e-3)
    assert trials["Cup_D90_D60_H135"].size == pytest.approx((0.045, 0.0675, 0.045), abs=1e-3)
    for trial in trials.values():
        model, _ = build_scene(hand="v7", extra=gb._adder(trial, np.array([0.2, 0.0, 0.1])))
        assert model.body("object").mass[0] == pytest.approx(trial.mass_kg)


def test_every_method_gets_the_object_at_the_same_place():
    """2026-12-24: it was placed in front of each method's own first pose, up to 107 mm apart."""
    from leap_teleop.sim.glove_recording import GloveRecording, Operator
    from test_power_guide import CAL, GRASP, hand

    rec = GloveRecording("half closed", np.array([0.0, 0.1]), [hand(GRASP)] * 2)  # the modes differ here
    trial = gb.draw(1)
    a, b = (gb.run(rec, Operator(CAL, {}, {}, {}), m, trial, squeeze_n=0.0) for m in ("power_guide", "synergy"))
    assert a["place"] == b["place"]


def test_from_open_starts_open_and_ends_in_the_recording():
    from leap_teleop.sim.glove_recording import GloveRecording
    from test_power_guide import GRASP, OPEN, hand

    turn = gb._rotate(np.array([1.0, 2.0, 3.0]), 70.0)  # the wrist turned in between
    from leap_teleop.types import HumanHand

    g = hand(GRASP)
    g = HumanHand(g.angles, g.keypoints @ turn.T, tuple((n, tuple(turn @ np.array(p[:3])) + tuple(p[3:])) for n, p in g.nodes))
    rec = GloveRecording("x", np.array([5.0, 5.02]), [g, g])
    out = gb.from_open(rec, hand(OPEN))
    assert np.all(np.diff(out.t) > 0) and out.t[0] == 0.0 and len(out.t) == len(out.hands)
    assert out.hands[-1] is g
    assert out.hands[0].angles == pytest.approx(hand(OPEN).angles)
    d = lambda h: np.linalg.norm(h.point("thumb_tip") - h.point("index_tip"))  # noqa: E731
    assert d(out.hands[0]) == pytest.approx(d(hand(OPEN)))
    assert np.linalg.norm(out.hands[29].keypoints - g.keypoints, axis=1).max() < 0.002  # no jump
