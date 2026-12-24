"""The closing-synergy search: a trial sees contact, objectives rank candidates as described."""

import numpy as np
import pytest

pytest.importorskip("mujoco")

from leap_teleop.sim import closing_synergy as cs  # noqa: E402


def result(held, off, opposed, links, loaded):
    return np.array([[[held, 1.0, off, opposed, links, *loaded]]])


def test_each_objective_rewards_only_its_own_goal():
    base = result(1.0, 0.0, 0.0, 2.0, [0] * 8)
    sensors, opposed, links = result(1.0, 0.0, 0.0, 2.0, [1, 1] + [0] * 6), result(1.0, 0.0, 1.0, 2.0, [0] * 8), result(1.0, 0.0, 0.0, 6.0, [0] * 8)
    gains = lambda name: [float(cs.score(r, name)[0] - cs.score(base, name)[0]) for r in (sensors, opposed, links)]  # noqa: E731
    assert gains("hold") == [0, 0, 0]
    assert [g > 0 for g in gains("oppose")] == [False, True, False]
    assert [g > 0 for g in gains("contact")] == [False, False, True]
    assert [g > 0 for g in gains("touch")] == [g > 0 for g in gains("spread")] == [True, False, False]


def test_spread_prefers_two_sensors_shared_over_one_always():
    one = np.concatenate([result(1, 0, 0, 1, [1] + [0] * 7)] * 2)
    shared = np.concatenate([result(1, 0, 0, 1, [1] + [0] * 7), result(1, 0, 0, 1, [0, 1] + [0] * 6)])
    assert cs.score(shared, "spread") > cs.score(one, "spread")
    assert cs.score(shared, "touch") == pytest.approx(cs.score(one, "touch"))


def test_cover_wants_the_thumb_and_a_finger_on_their_sensors():
    thumb, tip = [1] + [0] * 7, [0, 1] + [0] * 6
    both, two = result(1, 0, 1, 2, [1, 1] + [0] * 6), result(1, 0, 0, 2, [0, 1, 1] + [0] * 5)
    extra = lambda r: float(cs.score(r, "cover")[0] - cs.score(r, "spread")[0])  # noqa: E731
    assert extra(both) == pytest.approx(0.5)
    assert [extra(r) for r in (two, result(1, 0, 1, 2, thumb), result(1, 0, 1, 2, tip))] == [0, 0, 0]


def test_wrap_prefers_a_middle_phalanx_to_a_fingertip():
    tip, pad = result(1, 0, 0, 1, [0, 1] + [0] * 6), result(1, 0, 0, 1, [0] * 5 + [1, 0, 0])
    assert cs.score(pad, "wrap") > cs.score(tip, "wrap")
    assert cs.score(pad, "cover") == pytest.approx(cs.score(tip, "cover"))


def test_a_trial_closes_on_the_object_and_repeats_exactly():
    c = cs.Closer(cs.TRAIN)
    q = np.array([0, 55, 60, 45] * 3 + [55, 28, 45, 50], dtype=float)
    a, b = c.trial(q), c.trial(q)
    assert a[4] + a[5] > 0.5 and np.array_equal(a[1], b[1]) and a[0] == b[0]
    nothing = c.trial(cs.START)
    assert nothing[4] == nothing[5] == 0.0
