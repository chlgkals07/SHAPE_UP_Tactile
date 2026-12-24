"""Tests for control_hub/scripts/rosbag_record.py helpers."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sqlite3

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "rosbag_record.py"
SPEC = importlib.util.spec_from_file_location("rosbag_record", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


def test_build_hand_env_strips_zenoh_variables():
    base = {
        "PATH": "/usr/bin",
        "ROS_DOMAIN_ID": "30",
        "RMW_IMPLEMENTATION": "rmw_zenoh_cpp",
        "ZENOH_CONFIG_OVERRIDE": 'mode="client"',
    }
    env = MOD.build_hand_env(base)
    assert env["PATH"] == "/usr/bin"
    assert env["LEAP_NO_ZENOH"] == "1"
    for key in ("ROS_DOMAIN_ID", "RMW_IMPLEMENTATION", "ZENOH_CONFIG_OVERRIDE"):
        assert key not in env


def test_build_arm_env_sets_zenoh_domain_30():
    base = {"PATH": "/usr/bin", "LEAP_NO_ZENOH": "1"}
    env = MOD.build_arm_env(base, robot_ip="10.42.0.241")
    assert env["PATH"] == "/usr/bin"
    assert "LEAP_NO_ZENOH" not in env
    assert env["ROS_DOMAIN_ID"] == "30"
    assert env["RMW_IMPLEMENTATION"] == "rmw_zenoh_cpp"
    assert env["ZENOH_CONFIG_OVERRIDE"] == 'mode="client";connect/endpoints=["tcp/10.42.0.241:7447"]'


def test_build_record_cmd():
    bag_dir = Path("/tmp/bag_out")
    cmd = MOD.build_record_cmd(bag_dir, ["/a", "/b"], storage="sqlite3")
    assert cmd == ["ros2", "bag", "record", "-s", "sqlite3", "-o", "/tmp/bag_out", "/a", "/b"]


def _make_db(path: Path, topics: list[tuple[int, str]], messages: list[tuple[int, int, int]]) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE topics (id INTEGER PRIMARY KEY, name TEXT, type TEXT, "
            "serialization_format TEXT, offered_qos_profiles TEXT)"
        )
        conn.execute(
            "CREATE TABLE messages (id INTEGER PRIMARY KEY, topic_id INTEGER, timestamp INTEGER, data BLOB)"
        )
        conn.executemany(
            "INSERT INTO topics (id, name, type, serialization_format, offered_qos_profiles) "
            "VALUES (?, ?, 'std_msgs/msg/Empty', 'cdr', '')",
            topics,
        )
        conn.executemany(
            "INSERT INTO messages (id, topic_id, timestamp, data) VALUES (?, ?, ?, X'')",
            messages,
        )


def test_summarize_sqlite_bag_counts_and_span(tmp_path: Path):
    bag_dir = tmp_path / "hand"
    bag_dir.mkdir()
    (bag_dir / "metadata.yaml").write_text("rosbag2_bagfile_information: {}\n")
    _make_db(
        bag_dir / "hand_0.db3",
        [(1, "/manus_glove_0"), (2, "/leap/joint_command"), (3, "/leap/teleop_mode")],
        [
            (1, 1, 1_000_000_000),
            (2, 1, 1_500_000_000),
            (3, 2, 3_500_000_000),
        ],
    )
    summary = MOD.summarize_sqlite_bag(bag_dir)
    assert summary == {
        "has_metadata": True,
        "total_messages": 3,
        "span_s": 2.5,
        "topics": {"/leap/joint_command": 1, "/manus_glove_0": 2},
    }


def test_summarize_sqlite_bag_empty_messages(tmp_path: Path):
    bag_dir = tmp_path / "arm"
    bag_dir.mkdir()
    _make_db(bag_dir / "arm_0.db3", [(1, "/joint_states")], [])
    summary = MOD.summarize_sqlite_bag(bag_dir)
    assert summary == {
        "has_metadata": False,
        "total_messages": 0,
        "span_s": 0.0,
        "topics": {},
    }
