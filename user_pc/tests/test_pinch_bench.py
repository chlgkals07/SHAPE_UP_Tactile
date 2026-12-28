"""Pinch paths, their search and the fingertip bench."""

import numpy as np
import pytest

pytest.importorskip("mujoco")

from leap_teleop.config import load_manus_leap  # noqa: E402
from leap_teleop.kinematics import LEAP_URDF, load_chain  # noqa: E402
from leap_teleop.retarget.hand_primitives import DATA, PINCHES  # noqa: E402
from leap_teleop.sim import pinch_bench as pb, pinch_paths as pp, pinch_search as ps  # noqa: E402
from leap_teleop.sim.session import USER_PC  # noqa: E402

FINGERS_OF = {"index": ("index",), "middle": ("middle",), "tripod": ("index", "middle")}


@pytest.mark.parametrize("name", PINCHES)
def test_the_shipped_paths_open_as_asked(name):
    cfg, chain = load_manus_leap(USER_PC / "config/manus_leap.yaml"), load_chain(LEAP_URDF)
    with np.load(DATA) as f:
        path, opening = f[name], f["opening_mm"]
    for a in (30.0, 60.0):
        q = path[list(opening).index(a)]
        f = pp.faces(cfg, chain, q, (*FINGERS_OF[name], "thumb"))
        middle = np.mean([f[k][0] for k in FINGERS_OF[name]], axis=0)
        assert 1000 * np.linalg.norm(f["thumb"][0] - middle) == pytest.approx(a, abs=8.0)


def test_the_same_draw_for_every_method_and_within_the_limits():
    a, b = pb.draw(3, "block30"), pb.draw(3, "block30")
    assert a == b and a.size[0] == 0.015
    assert abs(a.along_mm) <= pb.SHIFT_MM and abs(a.yaw_deg) <= pb.TILT_DEG


@pytest.mark.parametrize("name", ["index", "tripod"])
def test_a_found_path_puts_every_fingertip_sensor_on_a_block(name, monkeypatch):
    monkeypatch.setattr(ps, "draw", lambda seed: pb.draw(seed, "block30"))
    with np.load(DATA) as f:
        touch, far = f[name][0], f[name][list(f["opening_mm"]).index(ps.FAR_MM)]
    held, sensed, on, beside, error = ps.Pincher(0, name).trial(touch, far)
    assert sensed == 1.0 and held >= 0.5 and on > 1.0
