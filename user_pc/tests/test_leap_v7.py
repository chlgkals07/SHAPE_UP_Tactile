"""The generated LEAP V7 model (assets/leap_v7, from LEAP_V7_COMPLETE.step via sim.build_leap_v7)."""

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pytest

from leap_teleop.kinematics import LEAP_URDF, load_chain

V7 = LEAP_URDF.parent / "leap_v7"
URDF = V7 / "leap_v7_right.urdf"
pytestmark = pytest.mark.skipif(not URDF.is_file(), reason="assets/leap_v7 not generated")


def test_only_the_distal_joints_are_4_mm_longer():
    dex, v7 = load_chain(LEAP_URDF), load_chain(URDF)
    for dip, tip in (("dip", "fingertip"), ("dip_2", "fingertip_2"), ("dip_3", "fingertip_3")):
        length = lambda c: np.linalg.norm(c.link_position(tip, {}) - c.link_position(dip, {}))  # noqa: E731
        assert length(v7) - length(dex) == pytest.approx(0.004, abs=1e-6)
    for link in ("pip", "dip", "thumb_dip", "thumb_fingertip"):
        assert np.allclose(v7.link_position(link, {}), dex.link_position(link, {}))
    assert np.allclose(v7.limits([str(i) for i in range(16)]), dex.limits([str(i) for i in range(16)]))


def test_every_mesh_exists_and_sensors_have_named_collision():
    root = ET.parse(URDF).getroot()
    for mesh in root.iter("mesh"):
        assert (V7 / mesh.get("filename")).is_file(), mesh.get("filename")
    names = {c.get("name") for c in root.iter("collision")}
    for digit in ("thumb", "index", "middle", "ring"):
        assert f"{digit}_tip_sensor" in names
        assert f"{digit}_pad_sensor" in names


def test_sensors_json_matches_the_rig_places():
    sensors = {s["place"]: s for s in json.loads((V7 / "sensors.json").read_text())["sensors"]}
    rig_places = {f"{d}_{s}" for d in ("thumb", "index", "middle", "ring") for s in ("tip", "pad")}
    assert set(sensors) == rig_places
    for place, s in sensors.items():
        assert s["points"] == (52 if place.endswith("tip") else 25)
        assert len(s["taxels_m"]) == s["points"]
        rot = np.array(s["frame_rot"])
        assert np.allclose(rot.T @ rot, np.eye(3), atol=1e-6)
        assert s["taxel_to_cad_surface_mm"]["median"] < 2.0  # taxels sit on the CAD sensor


def test_mujoco_loads_v7():
    mujoco = pytest.importorskip("mujoco")
    text = URDF.read_text().replace(
        '<robot name="leap_v7_right">',
        f'<robot name="leap_v7_right"><mujoco><compiler meshdir="{V7.resolve()}" '
        'discardvisual="false" fusestatic="false" strippath="false"/></mujoco>', 1)
    model = mujoco.MjModel.from_xml_string(text)
    assert model.njnt == 16
    assert Path(URDF).stat().st_size > 0


def test_tactile_sim_feels_a_press_on_the_right_sensor():
    pytest.importorskip("mujoco")
    from leap_teleop.sim.session import TeleopSession

    session = TeleopSession("affine", hand="v7")
    session.run_for(0.2)
    assert session.tactile.loaded() == {}  # open hand: nothing touches a sensor
    session.gesture("fist", 0.8)
    session.run_for(1.2)
    loaded = session.tactile.loaded()
    assert {"index_tip", "middle_tip", "ring_tip"} <= set(loaded)  # tips pressed into the palm
    for place, fz in loaded.items():
        counts = session.tactile.counts[place]
        assert counts[:, 2].min() >= 0 and counts[:, 2].max() <= 255
        assert fz == pytest.approx(session.tactile.resultant_n(place)[2])
        assert fz > 0.5


def _contact_run(gesture, method="contact"):
    pytest.importorskip("mujoco")
    from leap_teleop.sim.session import TeleopSession

    session = TeleopSession(method, hand="v7")
    session.run_for(0.3)
    session.gesture(gesture, 1.0)
    session.run_for(1.6)
    return session


def test_contact_method_pinches_on_both_tip_sensors():
    loaded = _contact_run("pinch_index").tactile.loaded()
    assert loaded.get("thumb_tip", 0.0) > 0.5 and loaded.get("index_tip", 0.0) > 0.5


def test_contact_method_leaves_the_fist_to_affine():
    from leap_teleop.retarget.contact_ik import ContactRetargeter  # noqa: F401

    session = _contact_run("fist")
    affine = session.retarget.affine(session.human_reading())
    assert np.abs(session.command - affine).max() < 1.0  # gate off: r = d / reach ~ 0.9


def test_keyframe_method_pinches_index_and_middle_on_tip_sensors():
    for gesture, tip in (("pinch_index", "index_tip"), ("pinch_middle", "middle_tip")):
        session = _contact_run(gesture, method="keyframe")
        loaded = session.tactile.loaded()
        assert loaded.get("thumb_tip", 0.0) > 0.5 and loaded.get(tip, 0.0) > 0.5, (gesture, loaded)


def test_precontact_force_follows_the_operators_squeeze():
    """Touch as calibrated, then squeeze 4 mm harder: both tip sensors stay loaded and the
    thumb sensor's force goes up (the press comes from the operator, not from a label)."""
    pytest.importorskip("mujoco")
    from leap_teleop.sim.human_hand import GESTURES, gesture_pose
    from leap_teleop.sim.session import TeleopSession

    session = TeleopSession("precontact", hand="v7")
    session.run_for(0.3)
    session.play(gesture_pose(session.human, GESTURES["pinch_index"], 0.0), 1.0)
    session.run_for(1.5)
    touch = session.tactile.loaded()
    session.play(gesture_pose(session.human, GESTURES["pinch_index"], -4.0), 1.0)
    session.run_for(1.5)
    squeezed = session.tactile.loaded()
    assert touch.get("thumb_tip", 0.0) > 0.5 and touch.get("index_tip", 0.0) > 0.5
    assert squeezed.get("index_tip", 0.0) > 0.5
    assert squeezed.get("thumb_tip", 0.0) > touch["thumb_tip"] + 0.5


def test_precontact_does_not_latch_a_pinch_in_a_power_grasp():
    session = _contact_run("power", "precontact")
    assert not session.retarget.engaged and not session.retarget.last_press
