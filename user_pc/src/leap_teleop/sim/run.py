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
from dataclasses import asdict, dataclass, replace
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
    # Smoothness over the whole run (approach, hold, release), from the 50 Hz command:
    thumb_peak_dps: float = 0.0  # fastest LEAP thumb joint command, deg/s
    human_thumb_peak_dps: float = 0.0  # fastest human thumb angle, deg/s (the input's own pace)
    thumb_travel_deg: float = 0.0  # sum over thumb joints of |command change|
    human_thumb_travel_deg: float = 0.0


def measure(session: TeleopSession, gesture: str, gap_mm: float, max_jump: float,
            motion: dict | None = None) -> Result:
    digit = CHECK_DIGIT.get(gesture)
    contacts = [c for c in session.thumb_contacts() if digit and c.digit == digit]
    best = max(contacts, key=lambda c: c.force_n, default=None)
    q = session.leap_q_deg()
    motion = motion or {}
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
        *(round(float(motion.get(k, 0.0)), 1)
          for k in ("peak", "human_peak", "travel", "human_travel")),
    )


class Motion:
    """Per-frame command/human thumb changes (the first frame only sets the baseline)."""

    def __init__(self, fps: float) -> None:
        self.fps = fps
        self.last: tuple[np.ndarray, np.ndarray] | None = None
        self.jump = 0.0
        self.stats = {"peak": 0.0, "human_peak": 0.0, "travel": 0.0, "human_travel": 0.0}

    def add(self, s: TeleopSession) -> None:
        cmd, human = s.command.copy(), s.current_pose().thumb.copy()
        if self.last is not None:
            d_cmd, d_human = np.abs(cmd - self.last[0]), np.abs(human - self.last[1])
            self.jump = max(self.jump, float(d_cmd.max()))
            st = self.stats
            st["peak"] = max(st["peak"], float(d_cmd[12:16].max()) * self.fps)
            st["human_peak"] = max(st["human_peak"], float(d_human.max()) * self.fps)
            st["travel"] += float(d_cmd[12:16].sum())
            st["human_travel"] += float(d_human.sum())
        self.last = (cmd, human)


def run_one(gesture: str, method: str, gap_mm: float, renderer=None,
            hand: str = "dex", squeeze_mm: float = 0.0) -> tuple[Result, list]:
    session = TeleopSession(method, gap_mm=gap_mm, hand=hand, squeeze_mm=squeeze_mm)
    frames: list[np.ndarray] = []
    motion = Motion(fps=50.0)

    def on_frame(s: TeleopSession) -> None:
        motion.add(s)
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
    session.play(HandPose(), 1.0)
    held = measure(session, gesture, gap_mm, 0.0)  # state at the end of the hold
    session.run_for(1.0, on_frame)
    result = replace(held, max_jump_deg=round(motion.jump, 1),
                     **{f: round(motion.stats[k], 1) for f, k in (
                         ("thumb_peak_dps", "peak"), ("human_thumb_peak_dps", "human_peak"),
                         ("thumb_travel_deg", "travel"), ("human_thumb_travel_deg", "human_travel"))})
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
    parser.add_argument("--squeeze-mm", type=float, default=0.0,
                        help="operator pinches this much harder than at calibration "
                             "(glove thumb tip goes this far past the finger tip)")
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
            result, frames = run_one(gesture, method, args.gap_mm, renderer, args.hand, args.squeeze_mm)
            results.append(result)
            print(f"[sim] {gesture:13s} {method:10s} gap {fmt(result.tip_gap_mm)} mm  "
                  f"contact {'Y' if result.contact else '-'} {result.contact_force_n:5.2f} N "
                  f"pad {fmt(result.pad_angle_deg)}°  blocked {result.blocked_deg:5.1f}°  "
                  f"pen {result.max_penetration_mm:4.1f} mm  thumb {result.thumb_actual_deg}  "
                  f"speed {result.thumb_peak_dps:4.0f}/{result.human_thumb_peak_dps:3.0f} deg/s"
                  + (f"  tactile {result.tactile_fz_n}" if result.tactile_fz_n is not None else ""),
                  flush=True)
            if frames:
                write_video(args.out / f"{args.hand}__{gesture}__{method}__gap{args.gap_mm:g}_sq{args.squeeze_mm:g}.mp4", frames)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"metrics_{args.hand}_gap{args.gap_mm:g}_sq{args.squeeze_mm:g}.json").write_text(
        json.dumps([asdict(r) for r in results], indent=1, ensure_ascii=False), encoding="utf-8")
    return 0


def fmt(v: float | None) -> str:
    return "  -  " if v is None else f"{v:5.1f}"


if __name__ == "__main__":
    raise SystemExit(main())
