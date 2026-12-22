"""Real Manus recordings for the simulator: one loader for every format we record, a converter,
and the operator calibration (open, fist, pinches) read from the recordings themselves.

Formats (load_recording picks by what is there):
  - a take folder of control_hub/manus/capture.py (take.json + bag/), a rosbag2 folder, or a .db3
    (sqlite3 storage). Decoded here without ROS: _parse_glove reads the ManusGlove CDR layout.
  - a recorder episode (ep_XXXX/ or its glove.npz; node names come from episode.json)
  - JSON lines, one glove block per line (sim/face_replay.py reads the same files)

    PYTHONPATH=src python3 -m leap_teleop.sim.glove_recording ~/shapeup_manus            # check
    PYTHONPATH=src python3 -m leap_teleop.sim.glove_recording TAKE... --out sim_out/rec  # -> .jsonl

Times are receive times. The glove has no clock of its own in the message, and it says nothing
about real contact: a "pinch" here is the operator's thumb and finger tips being close.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from leap_teleop.config import ManusCalibration, load_manus_calibration
from leap_teleop.sources.manus import human_from_glove
from leap_teleop.types import HUMAN_ANGLE_NAMES, HumanHand

GLOVE_TYPE = "manus_ros2_msgs/msg/ManusGlove"
FINGERS = ("index", "middle", "ring")
FLEX = [i for i, n in enumerate(HUMAN_ANGLE_NAMES) if n.endswith("Stretch") and "Thumb" not in n
        and "Pinky" not in n]
MCP, PIP = [5, 9, 13], [6, 10, 14]  # index, middle, ring flexion in HUMAN_ANGLE_NAMES
MIN_FIST_MCP_DEG = 30.0  # a smaller open-to-fist MCP span stretches small bends to a closed hand
# capture.py take ids whose content is a known pose; other takes are only searched as a fallback.
TAKE_POSE = {"open": ("A01",), "fist": ("A01",), "pinch_index": ("D01",), "pinch_middle": ("D03",),
             "pinch_ring": ("D04",), "tripod": ("D05",)}
GATE_MM = 5.0  # thumb this much closer to the fingertip than to its DIP joint: a tip pinch, not a fist
MAX_PINCH_MM = 40.0  # Manus shows a touching pinch at 10-35 mm; farther is no pinch at all


@dataclass
class GloveRecording:
    name: str
    t: np.ndarray  # (n,) s from the first sample
    hands: list[HumanHand]
    meta: dict = field(default_factory=dict)  # source, gesture, dropped, calibration

    @property
    def gesture(self) -> str:
        return str(self.meta.get("gesture", ""))

    def angles(self) -> np.ndarray:
        return np.array([h.angles for h in self.hands])


# ---- ROS 2 bag without ROS -----------------------------------------------------------------------
class _Cdr:
    """Little reader for the CDR bytes in a bag. Alignment counts from after the 4-byte header."""

    def __init__(self, data: bytes) -> None:
        if len(data) < 4 or data[0] != 0 or data[1] not in (0, 1):
            raise ValueError("not a plain CDR message")
        self.buf, self.pos, self.end = memoryview(data)[4:], 0, "<" if data[1] == 1 else ">"

    def num(self, code: str, count: int = 1):
        size = struct.calcsize(code)
        self.pos += -self.pos % size
        out = struct.unpack_from(f"{self.end}{count}{code}", self.buf, self.pos)
        self.pos += size * count
        return out if count > 1 else out[0]

    def string(self) -> str:
        n = self.num("I")
        raw = bytes(self.buf[self.pos:self.pos + n])
        if len(raw) != n:
            raise ValueError("string runs past the end of the message")
        self.pos += n
        return raw.rstrip(b"\0").decode("utf-8")


def _parse_glove(data: bytes) -> tuple[str, dict[str, float], list[tuple[str, tuple]]]:
    """ManusGlove.msg up to the ergonomics -> (side, angles, [("Chain/Joint", xyz + quat)])."""
    r = _Cdr(data)
    r.num("i")  # glove_id
    side = r.string()
    r.num("i")  # raw_node_count
    nodes = []
    for _ in range(r.num("I")):
        r.num("i", 2)  # node_id, parent_node_id
        joint, chain = r.string(), r.string()
        nodes.append((f"{chain}/{joint}", r.num("d", 7)))
    r.num("i")  # ergonomics_count
    ergonomics = {}
    for _ in range(r.num("I")):
        key = r.string()
        ergonomics[key] = r.num("f")
    return side, ergonomics, nodes


def _bag_messages(folder: Path):
    """(t_ns, cdr bytes) of the ManusGlove topic over every .db3 of the bag, in time order."""
    files = [folder] if folder.is_file() else sorted(folder.glob("*.db3"))
    if not files:
        hint = " (mcap bags: record with -s sqlite3)" if list(folder.glob("*.mcap")) else ""
        raise ValueError(f"{folder}: no .db3 file{hint}")
    out = []
    for path in files:
        with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as db:
            topics = db.execute("SELECT id, name FROM topics WHERE type = ?", (GLOVE_TYPE,)).fetchall()
            if len(topics) > 1:
                raise ValueError(f"{path}: several glove topics {[n for _, n in topics]}")
            for topic, _ in topics:
                out += db.execute("SELECT timestamp, data FROM messages WHERE topic_id = ?", (topic,))
    if not out:
        raise ValueError(f"{folder}: no {GLOVE_TYPE} messages")
    return sorted(out, key=lambda row: row[0])


def _make(name: str, samples, meta: dict) -> GloveRecording:
    """samples: (t_ns, angles by name, [(node name, pose)]); bad ones are dropped and counted."""
    t, hands, dropped = [], [], 0
    for t_ns, ergonomics, nodes in samples:
        points = {tuple(n.split("/")): p[:3] for n, p in nodes}
        hand = human_from_glove(ergonomics, points, tuple((n, tuple(p)) for n, p in nodes))
        if hand is None or hand.keypoints is None or (t and t_ns <= t[-1]):
            dropped += 1
            continue
        t.append(t_ns)
        hands.append(hand)
    if len(t) < 2:
        raise ValueError(f"{name}: no usable glove samples ({dropped} dropped)")
    return GloveRecording(name, (np.array(t) - t[0]) * 1e-9, hands, {**meta, "dropped": dropped})


def _load_bag(folder: Path, name: str, meta: dict, side: str) -> GloveRecording:
    parsed = [(t, *_parse_glove(data)) for t, data in _bag_messages(folder)]
    samples = [(t, e, n) for t, s, e, n in parsed if s == side]
    if not samples:
        raise ValueError(f"{folder}: no {side} glove (sides: {sorted({p[1] for p in parsed})})")
    return _make(name, samples, meta)


def _load_npz(path: Path, name: str, meta: dict) -> GloveRecording:
    episode = json.loads((path.parent / "episode.json").read_text(encoding="utf-8"))
    names = episode["streams"]["glove"]["meta"]["node_names"]
    with np.load(path) as d:
        t_ns, ergo, nodes, count = d["t_recv_ns"], d["ergo"], d["nodes"], d["n_nodes"]
    samples = ((int(t), dict(zip(HUMAN_ANGLE_NAMES, e.tolist())),
                [(n, tuple(p)) for n, p in zip(names[:k], x.tolist())])
               for t, e, x, k in zip(t_ns, ergo, nodes, count))
    return _make(name, samples, meta)


def _load_jsonl(path: Path) -> GloveRecording:
    meta, samples = {}, []
    for line in path.read_text(encoding="utf-8").splitlines():
        block = json.loads(line) if line.strip() else {}
        meta.update(block.get("meta") or {})
        block = block.get("glove", block)
        if block and block.get("ergo") is not None:
            samples.append((block["t_ns"], dict(zip(HUMAN_ANGLE_NAMES, block["ergo"])),
                            list(zip(block["node_names"], map(tuple, block["nodes"])))))
    return _make(meta.pop("name", path.stem), samples, {"source": str(path), **meta})


def load_recording(path: Path | str, side: str = "Right") -> GloveRecording:
    path = Path(path).expanduser()
    meta = {"source": str(path)}
    if (path / "take.json").is_file():
        take = json.loads((path / "take.json").read_text(encoding="utf-8"))
        meta.update({k: take[k] for k in ("gesture", "note", "status") if k in take})
        if (path / "manus_calibration.yaml").is_file():
            meta["calibration"] = str(path / "manus_calibration.yaml")
        return _load_bag(path / "bag", path.name, meta, side)
    if path.suffix == ".jsonl":
        return _load_jsonl(path)
    if (path / "glove.npz").is_file():
        path = path / "glove.npz"
    if path.suffix == ".npz":  # session/ep_XXXX/glove.npz
        return _load_npz(path, f"{path.parent.parent.name}_{path.parent.name}", meta)
    return _load_bag(path, path.stem if path.is_file() else path.name, meta, side)


def find_recordings(paths: Sequence[Path | str]) -> list[Path]:
    """Expand folders of recordings (~/shapeup_manus, a sample tree) to the single recordings."""
    out = []
    for path in map(lambda p: Path(p).expanduser(), paths):
        if not path.exists():
            raise FileNotFoundError(path)
        if path.is_file() or any((path / f).is_file() for f in ("take.json", "glove.npz")) \
                or any(path.glob("*.db3")):
            found = [path]
        else:
            found = sorted({p.parent for pattern in ("take.json", "glove.npz") for p in path.rglob(pattern)}
                           | set(path.glob("*.jsonl")))
        if not found:
            raise FileNotFoundError(f"{path}: no glove recordings in it")
        out += [p for p in found if p not in out]
    return out


def save_jsonl(rec: GloveRecording, path: Path) -> None:
    from leap_teleop.sim.face_replay import glove_line

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        f.write(json.dumps({"meta": {"name": rec.name, **rec.meta}}, ensure_ascii=False) + "\n")
        for t, hand in zip(rec.t, rec.hands):
            f.write(json.dumps(glove_line(float(t), hand)) + "\n")


# ---- what the operator did -----------------------------------------------------------------------
def tip_distances(hands: Sequence[HumanHand]) -> tuple[np.ndarray, np.ndarray]:
    """(gap, gate), each (n, 3) mm for index/middle/ring. gap = |thumb tip - f tip|;
    gate = |thumb tip - f DIP| - gap: positive when the thumb is at the tip of the finger."""
    names = [n for n, _ in hands[0].nodes]
    cols = [names.index(f"{f.capitalize()}/{j}") for j in ("TIP", "DIP") for f in FINGERS]
    thumb = names.index("Thumb/TIP")
    x = np.array([[h.nodes[k][1][:3] for k in (thumb, *cols)] for h in hands]) * 1000.0
    d = np.linalg.norm(x[:, 1:] - x[:, :1], axis=2)
    return d[:, :3], d[:, 3:] - d[:, :3]


def quality(rec: GloveRecording) -> dict:
    a, dt = rec.angles(), np.diff(rec.t)
    moved = np.flatnonzero(np.any(np.diff(a, axis=0) != 0.0, axis=1)) + 1
    marks = np.concatenate(([0.0], rec.t[moved], rec.t[-1:]))
    gap, gate = tip_distances(rec.hands)
    gap = np.where(gate > GATE_MM, gap, np.inf).min(0)
    return {"name": rec.name, "gesture": rec.gesture, "seconds": round(float(rec.t[-1]), 1),
            "samples": len(rec.t), "hz": round(float(len(dt) / rec.t[-1]), 1),
            "max_gap_ms": round(1000 * float(dt.max())),
            "longest_frozen_s": round(float(np.diff(marks).max()), 2), "dropped": rec.meta["dropped"],
            "thumb_ip_range_deg": round(float(np.ptp(np.percentile(a[:, 3], [1, 99]))), 1),
            "closest_pinch_mm": {f: round(float(g), 1) if np.isfinite(g) else None
                                 for f, g in zip(FINGERS, gap)}}


# ---- operator calibration from recordings --------------------------------------------------------
@dataclass
class Operator:
    calibration: ManusCalibration
    keyframes: dict[str, tuple[HumanHand, str | None]]  # as session.KEYFRAMES
    contact_mm: dict[str, float]  # the glove's thumb-to-tip distance at each pinch keyframe
    picked: dict[str, str]  # keyframe -> "recording @ time", for the report

    def warnings(self) -> list[str]:
        span = (self.calibration.closed_angles - self.calibration.open_angles)[MCP]
        return [f"fist MCP span of the {f} is only {v:.0f} deg: not a full fist, so finger commands are "
                "exaggerated (record A01, or pass --calibration)"
                for f, v in zip(FINGERS, span) if v < MIN_FIST_MCP_DEG]


def _pick(cost: np.ndarray, tol: float) -> int:
    """The median one of the frames within ``tol`` of the smallest cost: a typical held frame,
    not the single most extreme one. Always a real frame, so angles and nodes agree."""
    near = np.flatnonzero(cost <= cost.min() + tol)
    return int(near[np.argsort(cost[near], kind="stable")[len(near) // 2]])


def operator_from(recs: Sequence[GloveRecording], cfg, fist_pose, chain,
                  calibration: Path | None = None) -> Operator:
    """Open, fist, pinch and tripod keyframes from the recordings; the open/fist angles and scale
    from ``calibration`` (config/manus_calibration.yaml format) when given, else also from them."""
    from leap_teleop.retarget.manus_leap import ManusLeapRetargeter
    from leap_teleop.tools.calibrate_manus import hand_scale, offsets_usable, open_thumb_offsets_mm

    data = []
    joined = np.concatenate([r.angles() for r in recs])
    full = [max(float(np.percentile(joined[:, j].mean(1), 99)), 1.0) for j in (MCP, PIP)]
    for rec in recs:
        gap, gate = tip_distances(rec.hands)
        gated = np.where((gate > GATE_MM) & (gap <= MAX_PINCH_MM), gap, np.inf)
        a = rec.angles()
        # A fist bends MCP and PIP together; the largest total bend can be a hook (MCP 20, PIP 128).
        closed = np.minimum(a[:, MCP].mean(1) / full[0], a[:, PIP].mean(1) / full[1])
        data.append({"open": a[:, FLEX].sum(1), "fist": -100.0 * closed, "tripod": gated[:, :2].max(1),
                     **{f"pinch_{f}": gated[:, j] for j, f in enumerate(FINGERS)}})
    frames, picked = {}, {}
    for pose, takes in TAKE_POSE.items():
        ids = [i for i, r in enumerate(recs) if r.gesture in takes] or range(len(recs))
        ids = [i for i in ids if np.isfinite(data[i][pose]).any()]
        if not ids:
            if pose != "tripod":
                raise ValueError(f"no {pose} in the recordings (thumb never within {MAX_PINCH_MM:g} mm "
                                 "of that fingertip); add one with --calib-from")
            continue
        cost = np.concatenate([data[i][pose] for i in ids])
        where = [(i, k) for i in ids for k in range(len(recs[i].hands))]
        i, k = where[_pick(cost, {"open": 10.0}.get(pose, 3.0))]
        frames[pose] = recs[i].hands[k]
        picked[pose] = f"{recs[i].name} @ {recs[i].t[k]:.1f} s"
    if calibration is not None:
        cal = load_manus_calibration(calibration)
    else:
        cal = ManusCalibration(frames["open"].angles, frames["fist"].angles,
                               hand_scale(chain, frames["open"]))
        probe = ManusLeapRetargeter(cfg, cal, fist_pose, chain, "ik")
        tip, ip = open_thumb_offsets_mm(probe, frames["open"], cfg.urdf_offset_deg[12:16])
        if offsets_usable(tip, ip):  # same rule as tools/calibrate_manus.py
            cal = ManusCalibration(cal.open_angles, cal.closed_angles, cal.scale, tip, ip)
    target: Mapping[str, str | None] = {"open": None, "fist": "dexpilot", "tripod": "index",
                                        **{f"pinch_{f}": f for f in FINGERS}}
    contact = {f: float(tip_distances([frames[f"pinch_{f}"]])[0][0, j]) for j, f in enumerate(FINGERS)}
    return Operator(cal, {n: (h, target[n]) for n, h in frames.items()}, contact, picked)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("recordings", nargs="+", type=Path)
    p.add_argument("--side", default="Right")
    p.add_argument("--out", type=Path, help="also write <name>.jsonl files here")
    args = p.parse_args(argv)
    bad = 0
    for path in find_recordings(args.recordings):
        try:
            rec = load_recording(path, args.side)
        except (ValueError, KeyError, OSError, struct.error, sqlite3.Error) as error:
            bad += 1
            print(f"[rec] BAD {path}: {error}")
            continue
        print("[rec] " + json.dumps(quality(rec), ensure_ascii=False))
        if args.out:
            save_jsonl(rec, args.out / f"{rec.name}.jsonl")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
