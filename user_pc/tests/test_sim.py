"""Offline simulation bench (leap_teleop.sim). MuJoCo is optional: only the last test needs it."""

import numpy as np
import pytest

from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget.manus_leap import human_palm_basis
from leap_teleop.sim.assets import leap_mjcf_from_urdf, mesh_paths
from leap_teleop.sim.human_hand import (
    GESTURES, HandPose, HumanHandModel, gesture_pose, trajectory,
)
from leap_teleop.types import HUMAN_ANGLE_NAMES

HUMAN = HumanHandModel()
CHAIN = load_chain(LEAP_URDF)


def test_open_pose_is_the_manus_template():
    pts = HUMAN.points(HandPose())
    assert np.allclose(pts["thumb"][3], [97.2, 83.6, 62.4])
    assert np.allclose(pts["index"][3], [76.4, 172.1, -1.8])
    assert np.allclose(HandPose().angles(), 0.0)


@pytest.mark.parametrize("name", [n for n, g in GESTURES.items() if g.check is not None])
def test_contact_gestures_touch_exactly(name):
    gesture = GESTURES[name]
    pose = gesture_pose(HUMAN, gesture)
    tip = HUMAN.thumb_points(pose.thumb)[3]
    assert np.linalg.norm(tip - HUMAN.contact_point(pose, gesture.check)) < 0.05  # mm


def test_gap_backs_the_thumb_off_by_that_much():
    gesture = GESTURES["pinch_index"]
    pose = gesture_pose(HUMAN, gesture, gap_mm=13.0)
    tip = HUMAN.thumb_points(pose.thumb)[3]
    assert np.linalg.norm(tip - HUMAN.contact_point(pose, gesture.check)) == pytest.approx(13.0, abs=0.1)


def test_flexion_moves_toward_the_palm_side():
    pose = HandPose()
    pose.fingers["index"] = np.array([0.0, 60.0, 60.0, 30.0])
    assert HUMAN.points(pose)["index"][3][2] > 40.0  # + z = palm side, like the glove frame


GLOVE_FRAME = np.array([[0.0, -1.0, 0.0], [0.6, 0.0, -0.8], [0.8, 0.0, 0.6]])
GLOVE_ORIGIN = np.array([0.3, -0.1, 1.2])


def test_human_hand_keypoints_follow_the_world_frame():
    pose = gesture_pose(HUMAN, GESTURES["pinch_index"])
    local = HUMAN.human_hand(pose)
    world = HUMAN.human_hand(pose, GLOVE_FRAME, GLOVE_ORIGIN)
    assert np.allclose(world.keypoints, local.keypoints @ GLOVE_FRAME.T + GLOVE_ORIGIN)
    assert len(world.angles) == len(HUMAN_ANGLE_NAMES)
    # Palm basis is frame-invariant up to the rotation itself.
    assert np.allclose(human_palm_basis(world), GLOVE_FRAME @ human_palm_basis(local))


def test_trajectory_ends_where_it_started():
    goal = gesture_pose(HUMAN, GESTURES["fist"])
    steps = trajectory(HandPose(), goal, rate_hz=50.0, move_s=0.2, hold_s=0.1)
    assert [p for p, _ in steps].count("hold") == 5
    assert np.allclose(steps[-1][1].angles(), 0.0)
    holds = [pose for phase, pose in steps if phase == "hold"]
    assert np.allclose(holds[0].angles(), goal.angles())


def test_mjcf_keeps_visual_meshes():
    xml = leap_mjcf_from_urdf()
    assert 'discardvisual="false"' in xml
    assert "meshes/visual/palm_lower.obj" in mesh_paths()


def _session(method="ik"):
    pytest.importorskip("mujoco")
    from leap_teleop.sim.assets import missing_meshes
    from leap_teleop.sim.session import TeleopSession

    if missing_meshes():
        pytest.skip("LEAP meshes not downloaded (python -m leap_teleop.sim.run fetches them)")
    return TeleopSession(method)


def test_mujoco_fk_matches_our_chain():
    session = _session()
    mujoco, model, data = session.mj, session.model, session.data
    rng = np.random.default_rng(0)
    for _ in range(5):
        q = {str(i): float(rng.uniform(-0.3, 1.2)) for i in range(16)}
        for name, value in q.items():
            data.qpos[model.joint(name).qposadr[0]] = value
        mujoco.mj_kinematics(model, data)
        for link in ("index_tip_head", "thumb_tip_head", "ring_tip_head"):
            assert np.allclose(data.body(link).xpos, CHAIN.link_position(link, q), atol=1e-9)


def test_mujoco_human_hand_matches_the_python_fk():
    from leap_teleop.sim.scene import HUMAN_TO_WORLD, HUMAN_WRIST_POS

    session = _session()
    for name in ("pinch_index", "fist", "key_pinch"):
        pose = gesture_pose(HUMAN, GESTURES[name])
        session.set_pose(pose)
        for joint, adr in session.info.human_qadr.items():
            session.data.qpos[adr] = session.data.ctrl[session.info.human_act[joint]]
        session.mj.mj_kinematics(session.model, session.data)
        ref = HUMAN.points(pose)
        world = lambda p: HUMAN_WRIST_POS + HUMAN_TO_WORLD @ p / 1000.0  # noqa: E731
        for site, point in (("thumb_tip", ref["thumb"][3]), ("thumb_ip", ref["thumb"][2]),
                            ("index_tip", ref["index"][3]), ("pinky_mcp", ref["pinky"][0])):
            assert np.allclose(session.data.site_xpos[session.info.site[site]], world(point),
                               atol=1e-9)


def test_session_drives_the_leap_hand_and_reports_contacts():
    session = _session("affine")
    session.run_for(0.2)
    session.gesture("fist", 0.5)
    session.run_for(1.2)
    q = session.leap_q_deg()
    assert q[1] > 45.0  # index MCP really bends: palm-vs-MCP contacts are excluded
    assert session.max_penetration_mm() < 2.0
    assert isinstance(session.thumb_contacts(), list)
