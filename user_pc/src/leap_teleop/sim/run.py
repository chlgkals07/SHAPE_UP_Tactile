"""Batch: every gesture x method through the MuJoCo session, with videos and a metric table.

    MUJOCO_GL=egl python3 -m leap_teleop.sim.run                       # all gestures, all methods
    MUJOCO_GL=egl python3 -m leap_teleop.sim.run --gestures pinch_index --methods ik --gap-mm 13
    MUJOCO_GL=egl python3 -m leap_teleop.sim.run --no-video            # metrics only, faster

Same loop as the interactive viewer (session.TeleopSession): human hand at true size,
real ManusLeapRetargeter at 50 Hz, LEAP Hand under position actuators with collisions.
Each gesture: 0.3 s open, 1.0 s to the gesture, 1.0 s hold (measured at the end), 1.0 s back.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from leap_teleop.sim.human_hand import GESTURES, HandPose
from leap_teleop.sim.session import METHODS, USER_PC, TeleopSession

CHECK_DIGIT = {"pinch_index": "index", "pinch_middle": "middle", "pinch_ring": "ring",
               "tripod": "index", "key_pinch": "index"}
VIDEO_CAMERAS = ("front", "leap_palm")


@dataclass
class Result:
    gesture: str
    method: str
    gap_mm: float  # glove-like gap put into the human pinch
    tip_gap_mm: float | None  # LEAP thumb tip <-> that digit's tip, actual pose
    contact: bool  # LEAP thumb distal links touch that digit's distal links
    contact_force_n: float
    pad_angle_deg: float | None  # 0 = thumb pushes straight into the digit's pad
    max_penetration_mm: float
    blocked_deg: float  # max |command - actual| over LEAP joints (collisions, force limit)
    thumb_cmd_deg: list[float]
    thumb_actual_deg: list[float]
    max_jump_deg: float  # largest per-tick change of the command
    tactile_fz_n: dict | None = None  # --hand v7: {place: Fz N} of the loaded Paxini sensors


def measure(session: TeleopSession, gesture: str, gap_mm: float, max_jump: float) -> Result:
    digit = CHECK_DIGIT.get(gesture)
    contacts = [c for c in session.thumb_contacts() if digit and c.digit == digit]
    best = max(contacts, key=lambda c: c.force_n, default=None)
    q = session.leap_q_deg()
    return Result(
        gesture, session.method, gap_mm,
        round(session.tip_gap_mm(digit), 1) if digit else None,
        bool(contacts), round(sum(c.force_n for c in contacts), 3),
        round(best.pad_angle_deg, 1) if best else None,
        round(session.max_penetration_mm(), 2),
        round(float(np.abs(session.command - q).max()), 1),
        [round(float(v), 1) for v in session.command[12:16]],
        [round(float(v), 1) for v in q[12:16]],
        round(max_jump, 1),
        ({p: round(v, 2) for p, v in session.tactile.loaded().items()}
         if session.tactile is not None else None),
    )


def run_one(gesture: str, method: str, gap_mm: float, renderer=None,
            hand: str = "dex") -> tuple[Result, list]:
    session = TeleopSession(method, gap_mm=gap_mm, hand=hand)
    frames: list[np.ndarray] = []
    last = {"cmd": session.command.copy(), "jump": 0.0}

    def on_frame(s: TeleopSession) -> None:
        last["jump"] = max(last["jump"], float(np.abs(s.command - last["cmd"]).max()))
        last["cmd"] = s.command.copy()
        if renderer is not None:
            frame = np.concatenate([render(renderer, s, cam) for cam in VIDEO_CAMERAS], 1)
            if s.tactile is not None:  # recorder-style taxel panel under the 3D views
                from leap_teleop.sim.tactile import panel_image

                panel = panel_image(s.tactile, cell_w=frame.shape[1] // 4, cell_h=200)
                frame = np.concatenate([frame, panel[:, :frame.shape[1]]], 0)
            frames.append(frame)

    session.run_for(0.3, on_frame)
    session.gesture(gesture, 1.0)
    session.run_for(2.0, on_frame)
    result = measure(session, gesture, gap_mm, last["jump"])
    session.play(HandPose(), 1.0)
    session.run_for(1.0, on_frame)
    return result, frames


def render(renderer, session: TeleopSession, camera: str) -> np.ndarray:
    import mujoco

    renderer.update_scene(session.data, camera)
    if session.targets is not None:
        scn = renderer.scene
        for pos, radius, rgba in ((session.targets[0], 0.008, (1.0, 0.85, 0.0, 0.9)),
                                  (session.targets[1], 0.006, (1.0, 0.5, 0.0, 0.9))):
            if scn.ngeom < scn.maxgeom:
                mujoco.mjv_initGeom(scn.geoms[scn.ngeom], mujoco.mjtGeom.mjGEOM_SPHERE,
                                    np.array([radius, 0, 0]), np.asarray(pos, dtype=np.float64),
                                    np.eye(3).ravel(), np.asarray(rgba, dtype=np.float32))
                scn.ngeom += 1
    return renderer.render()


def write_video(path: Path, images: list[np.ndarray], fps: float = 50.0) -> None:
    import imageio.v2 as imageio

    path.parent.mkdir(parents=True, exist_ok=True)
    with imageio.get_writer(path, fps=fps, codec="libx264", quality=7, macro_block_size=8,
                            ffmpeg_params=["-movflags", "+faststart"]) as w:
        for im in images:
            w.append_data(im)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gestures", nargs="+", default=list(GESTURES), choices=list(GESTURES))
    parser.add_argument("--methods", nargs="+", default=list(METHODS), choices=METHODS)
    parser.add_argument("--gap-mm", type=float, default=0.0,
                        help="glove-like thumb gap at contact (Manus reports 10-35 mm)")
    parser.add_argument("--out", type=Path, default=USER_PC / "sim_out")
    parser.add_argument("--no-video", action="store_true")
    parser.add_argument("--hand", default="dex", choices=("dex", "v7"))
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    renderer = None
    if not args.no_video:
        import mujoco

        from leap_teleop.sim.scene import build_scene

        renderer = mujoco.Renderer(build_scene(hand=args.hand)[0], 480, 640)
    results = []
    for gesture in args.gestures:
        for method in args.methods:
            result, frames = run_one(gesture, method, args.gap_mm, renderer, args.hand)
            results.append(result)
            print(f"[sim] {gesture:13s} {method:10s} gap {fmt(result.tip_gap_mm)} mm  "
                  f"contact {'Y' if result.contact else '-'} {result.contact_force_n:5.2f} N "
                  f"pad {fmt(result.pad_angle_deg)}°  blocked {result.blocked_deg:5.1f}°  "
                  f"pen {result.max_penetration_mm:4.1f} mm  thumb {result.thumb_actual_deg}"
                  + (f"  tactile {result.tactile_fz_n}" if result.tactile_fz_n is not None else ""),
                  flush=True)
            if frames:
                write_video(args.out / f"{args.hand}__{gesture}__{method}__gap{args.gap_mm:g}.mp4", frames)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"metrics_{args.hand}_gap{args.gap_mm:g}.json").write_text(
        json.dumps([asdict(r) for r in results], indent=1, ensure_ascii=False), encoding="utf-8")
    return 0


def fmt(v: float | None) -> str:
    return "  -  " if v is None else f"{v:5.1f}"


if __name__ == "__main__":
    raise SystemExit(main())
