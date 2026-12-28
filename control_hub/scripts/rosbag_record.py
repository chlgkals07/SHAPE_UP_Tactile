#!/usr/bin/env python3
"""Record Manus/LEAP (local DDS) and/or OMY arm (zenoh domain 30) ROS 2 topics to sqlite3 bags."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
USER_PC_CONFIG = REPO_ROOT / "user_pc" / "config"

HAND_TOPICS = [
    "/manus_glove_0",
    "/leap/joint_command",
    "/leap/joint_states",
    "/leap/human_hand",
    "/leap/human_keypoints",
    "/leap/teleop_mode",
]

ARM_TOPICS = [
    "/leader/joint_trajectory",
    "/joint_states",
    "/leader/joint_states",
    "/arm_controller/joint_trajectory",
]

DEFAULT_ROBOT_IP = "10.42.0.241"
DEFAULT_OUT_DIR = Path.home() / "shapeup_rosbags"


def build_hand_env(base_env: Mapping[str, str]) -> dict[str, str]:
    """Environment for local DDS hand/glove topics (no zenoh)."""
    env = dict(base_env)
    for key in ("ROS_DOMAIN_ID", "RMW_IMPLEMENTATION", "ZENOH_CONFIG_OVERRIDE"):
        env.pop(key, None)
    env["LEAP_NO_ZENOH"] = "1"
    return env


def build_arm_env(
    base_env: Mapping[str, str], robot_ip: str = DEFAULT_ROBOT_IP
) -> dict[str, str]:
    """Environment for OMY arm topics over rmw_zenoh_cpp on ROS_DOMAIN_ID=30."""
    env = dict(base_env)
    env.pop("LEAP_NO_ZENOH", None)
    env["ROS_DOMAIN_ID"] = "30"
    env["RMW_IMPLEMENTATION"] = "rmw_zenoh_cpp"
    env["ZENOH_CONFIG_OVERRIDE"] = (
        f'mode="client";connect/endpoints=["tcp/{robot_ip}:7447"]'
    )
    return env


def build_record_cmd(
    bag_dir: Path, topics: Sequence[str], storage: str = "sqlite3"
) -> list[str]:
    """Build the ``ros2 bag record`` command line."""
    return ["ros2", "bag", "record", "-s", storage, "-o", str(bag_dir), *topics]


def summarize_sqlite_bag(bag_dir: Path) -> dict:
    """Summarize message counts and time span across all ``*.db3`` files in a bag directory."""
    has_metadata = (bag_dir / "metadata.yaml").is_file()
    counts: dict[str, int] = {}
    min_ts: int | None = None
    max_ts: int | None = None

    for db_path in sorted(bag_dir.glob("*.db3")):
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as conn:
            for name, count in conn.execute(
                "SELECT topics.name, COUNT(messages.id) "
                "FROM topics LEFT JOIN messages ON topics.id = messages.topic_id "
                "GROUP BY topics.id, topics.name"
            ):
                if count > 0:
                    counts[name] = counts.get(name, 0) + int(count)
            row = conn.execute(
                "SELECT MIN(timestamp), MAX(timestamp) FROM messages"
            ).fetchone()
            if row and row[0] is not None and row[1] is not None:
                lo, hi = int(row[0]), int(row[1])
                min_ts = lo if min_ts is None else min(min_ts, lo)
                max_ts = hi if max_ts is None else max(max_ts, hi)

    total = sum(counts.values())
    span_s = round((max_ts - min_ts) / 1e9, 3) if min_ts is not None and max_ts is not None else 0.0
    return {
        "has_metadata": has_metadata,
        "total_messages": total,
        "span_s": span_s,
        "topics": dict(sorted(counts.items())),
    }


def _tail_text(path: Path, max_lines: int = 20) -> str:
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-max_lines:])


def _stop_child(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGINT)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=12)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=2)


def _stop_all(children: Sequence[dict]) -> None:
    for child in children:
        _stop_child(child["proc"])
    for child in children:
        log_fp = child.get("log_fp")
        if log_fp is not None and not log_fp.closed:
            log_fp.close()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode", choices=("all", "hand", "arm"), default="all",
        help="which topic group(s) to record",
    )
    parser.add_argument(
        "--out-dir", type=Path, default=DEFAULT_OUT_DIR,
        help="base directory for recorded rosbag sessions",
    )
    parser.add_argument(
        "--storage", default="sqlite3",
        help="rosbag2 storage plugin (default: sqlite3 for glove_replay.py compatibility)",
    )
    parser.add_argument(
        "--robot-ip", default=os.environ.get("OMY_ROBOT_IP", DEFAULT_ROBOT_IP),
        help="Robot PC IP for rmw_zenoh_cpp arm recording",
    )
    parser.add_argument(
        "--tag", default="",
        help="optional alphanumeric/_/- suffix appended to the session directory name",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.tag and not re.fullmatch(r"[A-Za-z0-9_-]+", args.tag):
        print(f"[rosbag] ERROR: invalid --tag {args.tag!r} (use letters, digits, _, -)", file=sys.stderr, flush=True)
        return 2

    started_dt = datetime.now()
    folder_name = f"{started_dt.strftime('%Y%m%d_%H%M%S')}_{args.mode}"
    if args.tag:
        folder_name = f"{folder_name}_{args.tag}"
    session_dir = args.out_dir.expanduser() / folder_name
    session_dir.mkdir(parents=True, exist_ok=False)

    specs: list[dict] = []
    if args.mode in ("hand", "all"):
        for cfg_name in ("manus_calibration.yaml", "manus_leap.yaml"):
            src = USER_PC_CONFIG / cfg_name
            if src.is_file():
                shutil.copy2(src, session_dir / cfg_name)
        specs.append({
            "name": "hand",
            "topics": HAND_TOPICS,
            "env": build_hand_env(os.environ),
            "bag_dir": session_dir / "hand",
            "log_path": session_dir / "hand.log",
        })
    if args.mode in ("arm", "all"):
        specs.append({
            "name": "arm",
            "topics": ARM_TOPICS,
            "env": build_arm_env(os.environ, robot_ip=args.robot_ip),
            "bag_dir": session_dir / "arm",
            "log_path": session_dir / "arm.log",
        })

    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGHUP, _on_signal)  # a closed terminal: the children would live on

    children: list[dict] = []
    for spec in specs:
        cmd = build_record_cmd(spec["bag_dir"], spec["topics"], storage=args.storage)
        try:
            log_fp = spec["log_path"].open("wb")
            proc = subprocess.Popen(
                cmd,
                env=spec["env"],
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            _stop_all(children)  # the first recorder must not go on alone
            print(f"[rosbag] ERROR: {spec['name']} recorder did not start: {exc}",
                  file=sys.stderr, flush=True)
            return 1
        children.append({**spec, "cmd": cmd, "proc": proc, "log_fp": log_fp})

    # Wait up to 12 s for each child's sqlite3 .db3 file to appear.
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline and not stop_event.is_set():
        all_ready = True
        for child in children:
            rc = child["proc"].poll()
            if rc is not None:
                _stop_all(children)
                tail = _tail_text(child["log_path"])
                print(
                    f"[rosbag] ERROR: {child['name']} recorder exited early (code={rc})\n{tail}",
                    file=sys.stderr,
                    flush=True,
                )
                return 1
            if args.storage == "sqlite3" and not list(child["bag_dir"].glob("*.db3")):
                all_ready = False
            elif args.storage != "sqlite3" and not (child["bag_dir"] / "metadata.yaml").exists() and not child["bag_dir"].exists():
                all_ready = False
        if all_ready:
            break
        time.sleep(0.1)
    else:
        if not stop_event.is_set():
            _stop_all(children)
            for child in children:
                if args.storage == "sqlite3" and not list(child["bag_dir"].glob("*.db3")):
                    tail = _tail_text(child["log_path"])
                    print(
                        f"[rosbag] ERROR: {child['name']} bag did not create .db3 within 12 s\n{tail}",
                        file=sys.stderr,
                        flush=True,
                    )
            return 1

    if not stop_event.is_set():
        print(f"[rosbag] READY: recording {args.mode} -> {session_dir}", flush=True)

    started_mono = time.monotonic()
    last_status = started_mono
    unexpected_error = False
    while not stop_event.is_set():
        for child in children:
            rc = child["proc"].poll()
            if rc is not None:
                unexpected_error = True
                tail = _tail_text(child["log_path"])
                print(
                    f"[rosbag] ERROR: {child['name']} recorder stopped unexpectedly (code={rc})\n{tail}",
                    file=sys.stderr,
                    flush=True,
                )
                stop_event.set()
                break
        if stop_event.is_set():
            break
        now = time.monotonic()
        if now - last_status >= 10.0:
            last_status = now
            print(f"[rosbag] recording... {now - started_mono:.0f} s elapsed", flush=True)
        stop_event.wait(0.25)

    print("[rosbag] Stopping and flushing bag(s)...", flush=True)
    _stop_all(children)
    ended_dt = datetime.now()

    summaries: dict[str, dict] = {}
    for child in children:
        name = child["name"]
        try:
            summary = summarize_sqlite_bag(child["bag_dir"]) if args.storage == "sqlite3" else {
                "has_metadata": (child["bag_dir"] / "metadata.yaml").is_file(),
                "total_messages": -1,
                "span_s": 0.0,
                "topics": {},
            }
        except (OSError, sqlite3.Error) as exc:
            summary = {
                "has_metadata": (child["bag_dir"] / "metadata.yaml").is_file(),
                "total_messages": 0,
                "span_s": 0.0,
                "topics": {},
                "error": str(exc),
            }
        summaries[name] = summary
        if summary["topics"]:
            counts_txt = ", ".join(f"{t}={c}" for t, c in summary["topics"].items())
        else:
            counts_txt = "no messages"
        print(
            f"[rosbag] {name}: total={summary['total_messages']} msgs, "
            f"span={summary['span_s']} s, metadata={summary['has_metadata']} ({counts_txt})",
            flush=True,
        )

    meta = {
        "mode": args.mode,
        "storage": args.storage,
        "robot_ip": args.robot_ip,
        "started_at": started_dt.isoformat(timespec="seconds"),
        "ended_at": ended_dt.isoformat(timespec="seconds"),
        "duration_s": round(time.monotonic() - started_mono, 3),
        "topics": {child["name"]: child["topics"] for child in children},
        "summary": summaries,
    }
    (session_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")

    if unexpected_error:
        print(f"[rosbag] FAILED (partial bag may exist): {session_dir}", file=sys.stderr, flush=True)
        return 1
    print(f"[rosbag] SAVED: {session_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
