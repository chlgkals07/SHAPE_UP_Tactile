"""Fit the mode reader of retarget/hand_primitives.py: which common motion is this hand making?

    PYTHONPATH=src python3 -m leap_teleop.sim.hand_modes ~/shapeup_manus --paths P.npz --out primitives.npz

``recordings`` are takes of control_hub/manus/capture.py; the take id says which fingers take part (LABELS).
A .jsonl recording may name the motion itself (meta gesture "IMR") and its own calibration file (meta).
Frames in which those fingers are closed (and, in a pinch, the thumb is there) are used, each AUGMENT times
with a fixed glove error per joint (``distort``: 5 deg on every finger joint, 2.5 deg on the thumb's base) and
at a random point of the way from the operator's open hand (half way .. there), because the motion has to be
known before the hand arrives; and a softmax regression is fitted. Every take counts the same within its motion, every motion the same.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

import numpy as np

from leap_teleop.config import load_manus_calibration, load_manus_leap, load_postures
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget.hand_primitives import MODES, HandPrimitivesRetargeter, mode_features
from leap_teleop.sim.glove_recording import GloveRecording, find_recordings, load_recording, operator_from
from leap_teleop.sim.grasp_bench import _rotate, from_open
from leap_teleop.sim.session import USER_PC
from leap_teleop.sources.manus import KEYPOINT_NODES
from leap_teleop.types import HUMAN_ANGLE_NAMES, KEYPOINT_NAMES, HumanHand

LABELS = {"D01": "I", "D02": "I", "D03": "M", "D06": "M", "D04": "R", "D07": "R", "D05": "IM", "D09": "IMR",
          "A01": "IMR", "A04": "IMR", "A05": "IMR", "A07": "MR"}
CLOSED, PINCH_MM, ERROR_DEG, AUGMENT = 0.4, 25.0, 5.0, 16


def distort(hand: HumanHand, error: np.ndarray) -> HumanHand:
    """``hand`` as a glove with this error would show it. ``error``: 9 joint offsets (deg; index, middle, ring
    x MCP, PIP, DIP) and two angles that turn the thumb about its base."""
    nodes = {n: np.array(p[:3], dtype=float) for n, p in hand.nodes}
    angles = hand.angles.copy()
    for i, f in enumerate(("Index", "Middle", "Ring")):
        names = [f"{f}/{j}" for j in ("PIP", "IP", "DIP", "TIP")]  # MCP, PIP, DIP joints and the tip
        p = [nodes[n] for n in names]
        axis = np.cross(p[1] - p[0], p[2] - p[1]) + np.cross(p[2] - p[1], p[3] - p[2])
        for k, joint in enumerate(("MCP", "PIP", "DIP")):
            turn = _rotate(axis, error[3 * i + k])
            p[k + 1:] = [p[k] + turn @ (x - p[k]) for x in p[k + 1:]]
            angles[HUMAN_ANGLE_NAMES.index(f"{f}{joint}Stretch")] += error[3 * i + k]
        nodes.update(zip(names, p))
    base = nodes["Thumb/MCP"]
    along = nodes["Thumb/TIP"] - base
    first = np.cross(along, [0.0, 0.0, 1.0])
    turn = _rotate(first, error[9]) @ _rotate(np.cross(along, first), error[10])
    for n in ("Thumb/PIP", "Thumb/DIP", "Thumb/TIP"):
        nodes[n] = base + turn @ (nodes[n] - base)
    return HumanHand(angles, np.array([nodes["/".join(KEYPOINT_NODES[k])] for k in KEYPOINT_NAMES]),
                     tuple((n, tuple(nodes[n]) + tuple(p[3:])) for n, p in hand.nodes))


def labelled_frames(rec, mode: str, retarget: HandPrimitivesRetargeter, step: int = 6) -> list[HumanHand]:
    on, out = np.array(MODES[mode], dtype=bool), []
    for hand in rec.hands[::step]:
        closing, distance = retarget.fingers(hand)
        if closing[on].min() > CLOSED and (on.all() or mode == "MR" or distance[on].min() < PINCH_MM):
            out.append(hand)
    return out


def on_the_way(hand: HumanHand, open_hand: HumanHand, r) -> HumanHand:
    """``hand`` between half and fully reached from ``open_hand``; half of the draws are fully there."""
    if r.random() < 0.5:
        return hand
    steps = from_open(GloveRecording("", np.zeros(1), [hand]), open_hand, 0.8).hands
    return steps[int(r.integers(len(steps) // 2, len(steps)))]


def fit(features: np.ndarray, label: np.ndarray, group: np.ndarray, ridge: float = 3e-4) -> np.ndarray:
    """Softmax regression by gradient descent with momentum; (features, modes)."""
    weight = np.array([1.0 / (group == g).sum() for g in group])
    weight /= np.array([len(set(group[label == k])) for k in range(len(MODES))])[label]
    weight /= weight.sum()
    scale = np.maximum(np.abs(features).max(0), 1e-9)
    x, target = features / scale, np.eye(len(MODES))[label]
    w, step = np.zeros((x.shape[1], len(MODES))), np.zeros((x.shape[1], len(MODES)))
    for _ in range(4000):
        p = np.exp(x @ w - (x @ w).max(1, keepdims=True))
        p /= p.sum(1, keepdims=True)
        step = 0.95 * step - 0.5 * (x.T @ (weight[:, None] * (p - target)) + ridge * w / scale[:, None] ** 2)
        w += step
    return w / scale[:, None]


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("recordings", nargs="+", type=Path)
    p.add_argument("--paths", type=Path, required=True, help="pinch paths to put into the same file")
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args(argv)
    cfg, chain = load_manus_leap(USER_PC / "config/manus_leap.yaml"), load_chain(LEAP_URDF)
    fist = load_postures(USER_PC / "config/postures.yaml")[1]
    labels = {**LABELS, **{m: m for m in MODES}}
    recs = [r for r in map(load_recording, find_recordings(a.recordings)) if r.gesture in labels]
    takes = operator_from([r for r in recs if r.gesture in LABELS], cfg, fist, chain).calibration
    open_hand = min((h for rec in recs if rec.gesture == "A01" for h in rec.hands),
                    key=lambda h: float(np.abs(h.angles[:16] - takes.open_angles[:16]).sum()))
    r, x, y, g = np.random.default_rng(0), [], [], []
    for rec in recs:
        own = rec.meta.get("calibration") if rec.gesture in MODES else None
        retarget = HandPrimitivesRetargeter(cfg, load_manus_calibration(Path(own)) if own else takes, fist, chain)
        for hand in labelled_frames(rec, labels[rec.gesture], retarget, 6 if rec.gesture in LABELS else 3):
            for k in range(AUGMENT):
                error = np.concatenate((r.normal(0, ERROR_DEG, 9), r.normal(0, ERROR_DEG / 2, 2))) * (k > 0)
                x.append(mode_features(*retarget.fingers(distort(on_the_way(hand, open_hand, r) if k else hand, error))))
                y.append(list(MODES).index(labels[rec.gesture]))
                g.append(rec.name)
    x, y, g = np.array(x), np.array(y), np.array(g)
    w = fit(x, y, g)
    print("right on its own data:", {str(k): round(float(((x @ w).argmax(1) == y)[g == k].mean()), 2) for k in dict.fromkeys(g)})
    with np.load(a.paths) as f:
        np.savez(a.out, mode_weights=w, **{k: f[k] for k in f.files if k != "mode_weights"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
