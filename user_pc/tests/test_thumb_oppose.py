"""Tests for full-16-DoF thumb opposition retargeters (retarget/thumb_oppose.py)."""

from __future__ import annotations

import numpy as np
import pytest

from leap_teleop.config import ManusCalibration, load_manus_leap, load_postures
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget.thumb_oppose import MODES
from leap_teleop.sim.human_hand import FINGERS, GESTURES, HandPose, HumanHandModel, gesture_pose
from leap_teleop.sim.session import USER_PC, make_retargeter
from leap_teleop.tools.calibrate_manus import hand_scale
from leap_teleop.types import Reading


@pytest.fixture(scope="module")
def setup():
    chain = load_chain(LEAP_URDF)
    cfg = load_manus_leap(USER_PC / "config/manus_leap.yaml")
    _, fist = load_postures(USER_PC / "config/postures.yaml")
    hand = HumanHandModel()
    open_h = hand.human_hand(gesture_pose(hand, GESTURES["open"]))
    fist_h = hand.human_hand(gesture_pose(hand, GESTURES["fist"]))
    cal = ManusCalibration(
        open_angles=open_h.angles,
        closed_angles=fist_h.angles,
        scale=hand_scale(chain, open_h),
        thumb_tip_offset_mm=np.zeros(3),
        thumb_ip_offset_mm=np.zeros(3),
    )
    return hand, cfg, cal, fist, chain


def _settle(ret, hand, pose, t0=0.0):
    h = hand.human_hand(pose)
    cmd = None
    for k in range(15):
        cmd = ret(Reading(timestamp=t0 + (k + 1) * 0.02, human=h))
    return cmd, t0 + 0.30


@pytest.mark.parametrize("mode", MODES)
def test_bounds_and_independent_fingers(setup, mode):
    hand, cfg, cal, fist, chain = setup
    ret = make_retargeter(f"thumb_{mode}", cfg, cal, fist, chain)

    q_open, t = _settle(ret, hand, gesture_pose(hand, GESTURES["open"]), 0.0)
    # Curl ONLY index; middle and ring must stay at their open affine positions.
    idx_only = HandPose(
        fingers={"index": np.array([0.0, 70.0, 80.0, 40.0]),
                 "middle": np.zeros(4), "ring": np.zeros(4), "pinky": np.zeros(4)},
        thumb=np.array([20.0, 5.0, 10.0, 10.0]),
    )
    q_idx, t = _settle(ret, hand, idx_only, t)
    assert np.all(np.isfinite(q_idx))
    assert np.max(np.abs(q_idx[4:12] - q_open[4:12])) < 1.0

    # Check safe thumb bounds across all standard gestures.
    for g in ("power", "pinch_index", "pinch_middle", "tripod", "fist"):
        q, t = _settle(ret, hand, gesture_pose(hand, GESTURES[g]), t)
        assert np.all(np.isfinite(q))
        assert q[12] <= 108.5
        assert -6.5 <= q[13] <= 18.5
        assert q[14] >= -22.5


@pytest.mark.parametrize("mode", ("decoupled", "hybrid"))
def test_mild_cup_opposition_reaches_front_and_opens_wide(setup, mode):
    hand, cfg, cal, fist, chain = setup
    ret = make_retargeter(f"thumb_{mode}", cfg, cal, fist, chain)

    # Realistic mild human cup-ready pose: thumb only opposes 15 deg, MCP/IP extended.
    cup_ready = HandPose(
        fingers={
            "index": np.array([18.0, 25.0, 35.0, 15.0]),
            "middle": np.array([0.0, 25.0, 35.0, 15.0]),
            "ring": np.array([-18.0, 25.0, 35.0, 15.0]),
            "pinky": np.array([-18.0, 25.0, 35.0, 15.0]),
        },
        thumb=np.array([15.0, 12.0, 0.0, 0.0]),
    )
    q_ready, t = _settle(ret, hand, cup_ready, 0.0)
    # Even with only 15 deg human opposition, LEAP j12 swings strongly in front of the palm
    # and j14 opens negative to clear a 75 mm cup rim.
    assert q_ready[12] >= 90.0
    assert q_ready[14] < 0.0

    # Closing the thumb MCP/IP must curl j15 inward while keeping j12 opposed (> 80 deg).
    cup_close = HandPose(
        fingers={f: np.array([0.0, 65.0, 80.0, 45.0]) for f in FINGERS},
        thumb=np.array([25.0, 2.0, 38.0, 32.0]),
    )
    q_close, _ = _settle(ret, hand, cup_close, t)
    assert q_close[12] >= 80.0
    assert q_close[15] > q_ready[15] + 25.0


def test_spread_fan_activates_only_on_outward_spread(setup):
    hand, cfg, cal, fist, chain = setup
    ret = make_retargeter("thumb_hybrid_fan", cfg, cal, fist, chain)

    # Parallel fingers (no spread): zero outward fan, normal affine fingers.
    parallel = HandPose(
        fingers={f: np.array([0.0, 50.0, 60.0, 25.0]) for f in FINGERS},
        thumb=np.array([20.0, 5.0, 15.0, 15.0]),
    )
    q_par, t = _settle(ret, hand, parallel, 0.0)
    assert abs(q_par[0]) < 2.0 and abs(q_par[8]) < 2.0

    # Outward spread (index +18, ring -18): fans index/ring past 35 deg and shifts MCP -> PIP.
    spread = HandPose(
        fingers={
            "index": np.array([18.0, 50.0, 60.0, 25.0]),
            "middle": np.array([0.0, 50.0, 60.0, 25.0]),
            "ring": np.array([-18.0, 50.0, 60.0, 25.0]),
            "pinky": np.array([-18.0, 50.0, 60.0, 25.0]),
        },
        thumb=np.array([20.0, 5.0, 15.0, 15.0]),
    )
    q_spr, _ = _settle(ret, hand, spread, t)
    assert q_spr[0] <= -35.0
    assert q_spr[8] >= 35.0
    assert q_spr[1] < q_par[1] - 10.0  # MCP curl redistributed
    assert q_spr[2] > q_par[2] + 10.0  # into PIP in the rotated plane



@pytest.mark.parametrize("mode", ["decoupled", "hybrid", "decoupled_fan", "hybrid_fan"])
def test_planar_ik_continuity_and_squeeze(setup, mode):
    hand, cfg, cal, fist, chain = setup
    ret = make_retargeter(f"thumb_{mode}", cfg, cal, fist, chain)
    # Extra travel is reversible and depends on aperture even below the old 10 mm cutoff.
    assert [ret._pinch_depth_m(d) for d in (15, 10, 5, 0, 5, 10)] == pytest.approx(
        [0.010, 0.010, 0.011, 0.012, 0.011, 0.010]
    )
    previous = None
    for i, name in enumerate(["open", "pinch_index", "fist", "tripod", "open"]):
        human = hand.human_hand(gesture_pose(hand, GESTURES[name]))
        q = ret(Reading(timestamp=i * 0.02, human=human))
        assert q[15] >= -5.0 - 1e-8
        if previous is not None:
            assert np.max(np.abs(np.degrees(ret._q_prev[2:] - previous))) <= 2.4 + 1e-8
        previous = ret._q_prev[2:].copy()


def test_large_negative_ip_does_not_pin_decoupled_thumb(setup):
    from dataclasses import replace

    hand, cfg, cal, fist, chain = setup
    ret = make_retargeter("thumb_hybrid", cfg, cal, fist, chain)
    human = hand.human_hand(gesture_pose(hand, GESTURES["open"]))
    angles = human.angles.copy()
    angles[cfg.sources[15]] -= 50.0
    angles[cfg.sources[13]] += 65.0
    q = ret._decoupled_thumb_q(replace(human, angles=angles), 1.0, 0.0, 1.0)
    assert np.degrees(q[3]) - cfg.urdf_offset_deg[15] > -5.0
