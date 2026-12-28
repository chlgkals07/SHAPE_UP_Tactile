"""Real-glove replay: bag decoding, calibration from recordings, pinch metrics, physics loop."""

import json
import sqlite3
import struct

import numpy as np
import pytest

from leap_teleop.sim import glove_recording as R
from leap_teleop.sim import glove_replay as P
from leap_teleop.sim.human_hand import GESTURES, HandPose, HumanHandModel, gesture_pose, smoothstep
from leap_teleop.types import HUMAN_ANGLE_NAMES

HUMAN = HumanHandModel()
CHAINS = {"Thumb": ("MCP", "PIP", "DIP", "TIP"),
          **{f: ("PIP", "IP", "DIP", "TIP") for f in ("Index", "Middle", "Ring", "Pinky")}}


def nodes_of(pose):
    pts = HUMAN.points(pose)
    out = [("Hand/Invalid", (0.0,) * 6 + (1.0,))]
    for chain, joints in CHAINS.items():
        out += [(f"{chain}/{j}", (*(np.asarray(p) / 1000.0), 0.0, 0.0, 0.0, 1.0))
                for j, p in zip(joints, pts[chain.lower()])]
    return out


def scripted(names=("open", "fist", "pinch_index", "pinch_middle", "pinch_ring"), hz=50.0, move=0.6, hold=0.5):
    """[(t, pose)] of a fake operator who goes back to the open hand between gestures."""
    goals = [HandPose()]
    for name in names:
        goals += [gesture_pose(HUMAN, GESTURES[name]), HandPose()]
    out, t = [], 0.0
    for a, b in zip(goals, goals[1:]):
        for i in range(int((move + hold) * hz)):
            out.append((t, HandPose.lerp(a, b, smoothstep((i + 1) / (move * hz)))))
            t += 1.0 / hz
    return out


def recording(name="fake", meta=None, **kw):
    samples = [(int(t * 1e9), dict(zip(HUMAN_ANGLE_NAMES, p.angles())), nodes_of(p)) for t, p in scripted(**kw)]
    return R._make(name, samples, dict(meta or {}))


class Cdr:
    """Independent little-endian CDR writer (the reader's layout was also checked with `rosbags`)."""

    def __init__(self):
        self.b = b""

    def put(self, code, *values):
        size = struct.calcsize(code)
        self.b += b"\0" * (-len(self.b) % size) + struct.pack(f"<{len(values)}{code}", *values)

    def text(self, s):
        raw = s.encode() + b"\0"
        self.put("I", len(raw))
        self.b += raw


def glove_cdr(side, angles, nodes):
    w = Cdr()
    w.put("i", 7)
    w.text(side)
    w.put("i", len(nodes))
    w.put("I", len(nodes))
    for i, (name, pose) in enumerate(nodes):
        chain, joint = name.split("/")
        w.put("i", i, i - 1)
        w.text(joint)
        w.text(chain)
        w.put("d", *pose)
    w.put("i", len(angles))
    w.put("I", len(angles))
    for name, value in angles.items():
        w.text(name)
        w.put("f", value)
    w.put("d", 0.0, 0.0, 0.0, 1.0)
    w.put("i", 0)
    w.put("I", 0)
    return b"\0\1\0\0" + w.b


def write_take(folder, messages, gesture="D01"):
    (folder / "bag").mkdir(parents=True)
    (folder / "take.json").write_text(json.dumps({"gesture": gesture, "note": "n", "status": "saved"}))
    with sqlite3.connect(folder / "bag" / "bag_0.db3") as db:
        db.execute("CREATE TABLE topics(id INTEGER, name TEXT, type TEXT)")
        db.execute("CREATE TABLE messages(id INTEGER, topic_id INTEGER, timestamp INTEGER, data BLOB)")
        db.execute("INSERT INTO topics VALUES (1, '/manus_glove_0', ?)", (R.GLOVE_TYPE,))
        db.executemany("INSERT INTO messages VALUES (?, 1, ?, ?)", [(i, t, d) for i, (t, d) in enumerate(messages)])


def test_take_folder_is_decoded_and_bad_samples_are_dropped(tmp_path):
    poses = scripted(names=("pinch_index",))[:20]
    good = [(10**18 + int(t * 1e9), glove_cdr("Right", dict(zip(HUMAN_ANGLE_NAMES, p.angles())), nodes_of(p)))
            for t, p in poses]
    angles = dict(zip(HUMAN_ANGLE_NAMES, poses[0][1].angles()))
    other = [(5, glove_cdr("Left", angles, nodes_of(poses[0][1]))),
             (10**18 + 10**10, glove_cdr("Right", {**angles, "ThumbSpread": float("nan")}, nodes_of(poses[0][1])))]
    write_take(tmp_path / "take", good + other)
    assert R.find_recordings([tmp_path]) == [tmp_path / "take"]
    rec = R.load_recording(tmp_path / "take")
    assert (rec.gesture, len(rec.t), rec.meta["dropped"]) == ("D01", 20, 1)
    assert np.allclose(rec.t, [t for t, _ in poses])
    assert np.allclose(rec.angles(), [p.angles() for _, p in poses], atol=1e-4)
    assert np.allclose(rec.hands[-1].nodes[4][1], nodes_of(poses[-1][1])[4][1])


def test_wrong_side_and_mcap_say_so(tmp_path):
    pose = HandPose()
    msg = glove_cdr("Left", dict(zip(HUMAN_ANGLE_NAMES, pose.angles())), nodes_of(pose))
    write_take(tmp_path / "take", [(1, msg), (2, msg)])
    with pytest.raises(ValueError, match="Left"):
        R.load_recording(tmp_path / "take")
    (tmp_path / "bag").mkdir()
    (tmp_path / "bag" / "x.mcap").touch()
    with pytest.raises(ValueError, match="sqlite3"):
        R.load_recording(tmp_path / "bag")


def test_jsonl_round_trip_also_loads_in_face_replay(tmp_path):
    from leap_teleop.sim.face_replay import load_recording as old_loader

    rec = recording(names=("fist",), meta={"gesture": "A01"})
    path = tmp_path / "a.jsonl"
    R.save_jsonl(rec, path)
    back = R.load_recording(path)
    assert (back.name, back.gesture) == ("fake", "A01")
    assert np.allclose(back.angles(), rec.angles()) and np.allclose(back.t, rec.t)
    assert np.allclose(old_loader(path)[-1][1].keypoints, rec.hands[-1].keypoints)


def operator(recs, calibration=None):
    from leap_teleop.config import load_manus_leap, load_postures
    from leap_teleop.kinematics import LEAP_URDF, load_chain

    cfg = load_manus_leap(P.USER_PC / "config/manus_leap.yaml")
    return R.operator_from(recs, cfg, load_postures(P.USER_PC / "config/postures.yaml")[1],
                           load_chain(LEAP_URDF), calibration)


def test_operator_keyframes_are_the_scripted_poses():
    op = operator([recording()])
    assert set(op.keyframes) == {"open", "fist", "pinch_index", "pinch_middle", "pinch_ring"}  # no tripod shown
    for name, (hand, _) in op.keyframes.items():
        # the fist only has to be a closed hand: _pick takes a typical one, not the extreme
        tol = 5.0 if name in ("open", "fist") else 12.0
        assert np.abs(hand.angles - gesture_pose(HUMAN, GESTURES[name]).angles()).max() < tol, name
    assert max(op.contact_mm.values()) < 4.0


def test_tagged_takes_win_over_a_closer_pinch_elsewhere():
    tagged = recording("tagged", {"gesture": "D01"}, names=("pinch_index",))
    free = recording("free")
    assert operator([free, tagged]).picked["pinch_index"].startswith("tagged @")


def test_a_hook_is_not_taken_for_a_fist():
    hook = HandPose()
    for f in ("index", "middle", "ring", "pinky"):
        hook.fingers[f] = np.array([0.0, 15.0, 128.0, 90.0])
    rec = recording(names=("fist",))
    samples = [(int(20e9) + i, dict(zip(HUMAN_ANGLE_NAMES, hook.angles())), nodes_of(hook)) for i in range(40)]
    hooks = R._make("hook", samples, {})
    op = operator([recording(), hooks, rec])
    assert np.allclose(op.calibration.closed_angles[R.MCP], 85.0, atol=5.0) and op.warnings() == []
    a = op.calibration.open_angles.copy()
    a[R.MCP] += 20.0
    small = R.Operator(R.ManusCalibration(op.calibration.open_angles, a, 1.5), {}, {}, {})
    assert len(small.warnings()) == 3


def test_missing_pinch_is_an_error():
    with pytest.raises(ValueError, match="pinch_ring"):
        operator([recording(names=("fist", "pinch_index", "pinch_middle"))])


def test_pinches_need_the_tip_and_have_hysteresis():
    excess = np.array([50.0] * 5 + [3.0] * 15 + [9.0] * 5 + [3.0] * 5 + [20.0] * 5 + [3.0] * 5 + [50.0] * 5)
    gate = np.full(len(excess), 20.0)
    assert P.find_pinches(excess, gate) == [(5, 30)]  # 9 mm does not end it; the 0.1 s one is too short
    assert P.find_pinches(excess, np.full(len(excess), -5.0)) == []  # thumb along the finger: a fist


def test_outcomes():
    on, off, yes, no = np.full(10, 2.0), np.zeros(10), np.ones(10, bool), np.zeros(10, bool)
    assert [P.outcome(on, on, yes), P.outcome(on, off, yes), P.outcome(off, off, yes), P.outcome(off, off, no)] \
        == list(P.OUTCOMES)


def test_repeatability_sees_path_dependence():
    angles, gaps = np.zeros((400, 16)), np.full((400, 3), 50.0)
    same = np.zeros((400, 16))
    changed = same.copy()
    changed[200:, 13] = 25.0
    assert P.repeatability(angles, gaps, same)[:2] == (0.0, 0.0)
    assert P.repeatability(angles, gaps, changed)[1] == 25.0


def _physics():
    pytest.importorskip("mujoco")
    from leap_teleop.sim.assets import missing_meshes

    if missing_meshes():
        pytest.skip("LEAP meshes not downloaded (run leap_teleop.sim.run once)")


def test_replay_commands_match_the_retargeter_and_slew_is_limited():
    _physics()
    rec = recording(names=("fist", "pinch_index", "pinch_middle", "pinch_ring"), move=0.2, hold=0.1)
    op = operator([rec])
    free = P.simulate(rec, op, "affine", slew_dps=None)
    s = P.ReplaySession(rec, op, "affine")
    from leap_teleop.types import Reading

    s.set_method("affine")  # a fresh filter
    direct = [s.retarget(Reading(timestamp=1.0 + t, human=h)) for t, h in zip(rec.t, rec.hands)]
    assert np.allclose(free.command, np.array(direct)[free.sample])
    s = P.ReplaySession(rec, op, "affine")
    sent = [s.sent.copy()]
    limited = []
    for t in np.arange(0.0, rec.t[-1], 0.02):
        limited.append(s.tick(t))
        sent.append(s.sent.copy())
    assert any(limited) and np.abs(np.diff(sent, axis=0)).max() <= 120.0 / 50.0 + 1e-9


def test_a_pressed_pinch_loads_both_sensors():
    """The physics path end to end: a GP label for the scripted index pinch touches sensor to sensor."""
    _physics()
    rec = recording(names=("pinch_index",), move=1.0, hold=0.8)
    trace = P.simulate(rec, operator([recording()]), "gp_affine_nomid")
    held = (trace.t > 1.6) & (trace.t < 1.8)  # open -> pinch -> hold
    assert trace.touch[held, 0].all() and (trace.gap[held, 0] < 1.0).all()
    assert (trace.fz[held][:, :2] > P.LOADED_N).all()


# ---- per-method settings, cup bench ----
def test_method_settings_change_only_the_named_fields():
    from leap_teleop.config import load_manus_leap
    from leap_teleop.sim.session import USER_PC, method_spec, with_changes

    cfg = load_manus_leap(USER_PC / "config/manus_leap.yaml")
    new = with_changes(cfg, ["pinch_blend_mm=10:80", "thumb_face.enabled=true", "ip_joint=ik",
                             "fist_override_deg.thumb_cmc_side=60"])
    assert new.pinch_blend_mm == (10.0, 80.0) and new.thumb_face.enabled and new.ip_joint == "ik"
    assert new.fist_override_deg["thumb_cmc_side"] == 60.0
    assert cfg.fist_override_deg["thumb_cmc_side"] == 0.0 and not cfg.thumb_face.enabled
    assert new.ip_weight == cfg.ip_weight
    for bad in ("nope=1", "pinch_blend_mm=10", "thumb_face.enabled=1", "ip_weight"):
        with pytest.raises(ValueError):
            with_changes(cfg, [bad])
    assert method_spec("ik@ip_weight=1") == "ik@ip_weight=1"
    with pytest.raises(Exception):
        method_spec("nope@ip_weight=1")


def test_every_taxel_field_faces_out_of_its_sensor():
    """thumb_pad was stored inside out: pressing it read 0 N."""
    import mujoco

    from leap_teleop.sim.scene import build_scene
    from leap_teleop.sim.tactile import TactileSim

    model, _ = build_scene(hand="v7")
    data = mujoco.MjData(model)
    mujoco.mj_forward(model, data)
    for place, s in TactileSim(model).sensors.items():
        body = data.xmat[s.body_id].reshape(3, 3)
        rest = [g for g in range(model.ngeom) if model.geom_bodyid[g] == s.body_id
                and not model.geom(g).name.endswith("_sensor") and model.geom_contype[g]]
        out = body.T @ (data.geom_xpos[s.geom_id] - data.geom_xpos[rest].mean(0))
        assert out @ s.rot[:, 2] > 0.003, place


def test_cup_bench_runs_and_counts_only_object_contacts():
    from leap_teleop.config import load_manus_leap, load_postures
    from leap_teleop.kinematics import LEAP_URDF, load_chain
    from leap_teleop.sim import glove_grasp as Q
    from leap_teleop.sim.session import USER_PC

    cfg = load_manus_leap(USER_PC / "config/manus_leap.yaml")
    rec = recording(names=("fist", "pinch_index", "pinch_middle", "pinch_ring"))
    op = R.operator_from([rec], cfg, load_postures(USER_PC / "config/postures.yaml")[1], load_chain(LEAP_URDF))
    level = Q.fitting_level(Q.OBJECTS["cup"])
    clip = Q.closing_clip(rec, op, level)
    assert Q.closing(clip, op)[-1] >= level and np.all(np.diff(clip.t) > 0)
    assert Q.closing_clip(rec, op, 5.0) is None
    row = Q.grasp(rec, op, "ik", Q.OBJECTS["cup"], 0.0, level + 0.1)
    assert len(row["held"]) == 6 and set(row["force_n"]) == set(Q.SENSORS)
    assert sum(row["force_n"].values()) <= row["squeeze_n"] + 1e-6


@pytest.mark.parametrize("method", ["ik_tactile", "whirl"])
def test_thumb_only_ik_keeps_affine_fingers_and_a_reachable_thumb(method):
    from leap_teleop.config import load_manus_leap, load_postures
    from leap_teleop.kinematics import LEAP_URDF, load_chain
    from leap_teleop.sim.session import USER_PC, make_retargeter
    from leap_teleop.types import Reading

    rec = recording(names=("fist", "pinch_index"))
    cfg = load_manus_leap(USER_PC / "config/manus_leap.yaml")
    fist = load_postures(USER_PC / "config/postures.yaml")[1]
    chain = load_chain(LEAP_URDF)
    calibration = operator([recording()]).calibration
    rt = make_retargeter(method, cfg, calibration, fist, chain)
    affine = make_retargeter("affine", cfg, calibration, fist, chain)
    errors, last = [], None
    for t, hand in zip(rec.t, rec.hands):
        reading = Reading(timestamp=1.0 + float(t), human=hand)
        out = rt(reading)
        assert np.allclose(out[:12], affine(reading)[:12])
        assert out[14] > -1.0 and out[15] > -cfg.thumb_ip_extend_max_deg - 1.0  # no backward bend
        assert last is None or np.abs(out[12:] - last).max() < 25.0  # one IK branch: no jump
        errors.append(rt.last_error_mm)
        last = out[12:]
    assert np.median(errors) < 15.0  # the production target is ~50 mm out of the thumb's reach
