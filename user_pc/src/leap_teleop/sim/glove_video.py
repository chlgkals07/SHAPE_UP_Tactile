"""Side-by-side video of glove_replay: the recorded glove skeleton, then every method on the V7 LEAP
(whole hand, and a close-up of the finger nearest the operator's thumb), with time plots below.

Renders the states glove_replay already simulated, so it cannot disagree with the metrics.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

import numpy as np

from leap_teleop.retarget.manus_leap import human_palm_basis
from leap_teleop.sim.glove_recording import FINGERS, GloveRecording, Operator, tip_distances

FPS = 12.5  # ten views per frame; a machine without GPU rendering needs ~0.1 s for each
VIEW = (400, 340)  # one view, w x h
CHUNK = 40  # frames per render job
RGB = ((214, 90, 40), (40, 110, 220), (30, 150, 90), (150, 80, 190), (170, 140, 20), (90, 90, 90))
SKIN, TIP = (0.93, 0.74, 0.6, 1.0), (0.85, 0.3, 0.3, 1.0)


def _capsule(mujoco, scn, a, b, radius, rgba) -> None:
    g = scn.geoms[scn.ngeom]
    mujoco.mjv_initGeom(g, mujoco.mjtGeom.mjGEOM_CAPSULE, np.zeros(3), np.zeros(3), np.eye(3).ravel(),
                        np.array(rgba, dtype=np.float32))
    mujoco.mjv_connector(g, mujoco.mjtGeom.mjGEOM_CAPSULE, radius, np.asarray(a, float), np.asarray(b, float))
    scn.ngeom += 1


def _draw_glove(mujoco, scn, hand, flip: bool) -> None:
    """The recorded skeleton in the LEAP's palm axes, wrist at the origin."""
    from leap_teleop.sim.scene import HUMAN_TO_WORLD

    to_world = HUMAN_TO_WORLD @ human_palm_basis(hand, flip).T
    wrist = hand.point("wrist")
    chains: dict[str, list] = {}
    for name, pose in hand.nodes:
        chain, _ = name.split("/")
        if chain != "Hand":
            chains.setdefault(chain, [np.zeros(3)]).append(to_world @ (np.array(pose[:3]) - wrist))
    for chain, points in chains.items():
        for k, (a, b) in enumerate(zip(points, points[1:])):
            end = k == len(points) - 2 and chain != "Pinky"
            _capsule(mujoco, scn, a, b, 0.0065 if k else 0.004, TIP if end else SKIN)


def _camera(mujoco, look, distance, azimuth, elevation):
    cam = mujoco.MjvCamera()
    cam.type = mujoco.mjtCamera.mjCAMERA_FREE
    cam.lookat[:], cam.distance, cam.azimuth, cam.elevation = look, distance, azimuth, elevation
    return cam


def _plots(width, t_end, rec, operator, methods, traces, finger):
    from leap_teleop.sim.face_video import strip

    base = traces[0]
    hand_gap = tip_distances(rec.hands)[0][base.sample]
    near = np.arange(len(finger)), finger
    contact = np.array([operator.contact_mm[f] for f in FINGERS])
    names = ", ".join(methods)
    series = lambda value, thick=2: [(value(tr), base.t, rgb, thick, False)  # noqa: E731
                                     for tr, rgb in zip(traces, RGB)]
    from leap_teleop.sim.glove_replay import SPEED_WINDOW, speeds

    pad = lambda v: np.concatenate((np.zeros(SPEED_WINDOW), v))  # noqa: E731
    return np.vstack((
        strip(width, 152, t_end, [((hand_gap - contact)[near], base.t, (20, 20, 20), 3, False),
                                  *series(lambda tr: tr.gap[near])], -5, 60,
              f"nearest finger, mm: operator minus calibrated touch (black) | robot sensor gap: {names}", (0, 20, 40, 60)),
        strip(width, 120, t_end, series(lambda tr: np.minimum(tr.fz[:, 0], tr.fz[near[0], 1 + finger])), 0, 5,
              "pinch force, N: the smaller of the two tip sensors", (0, 2.5, 5)),
        strip(width, 120, t_end, series(lambda tr: pad(speeds(tr.command[:, 12:16]))), 0, 800,
              "thumb command speed, deg/s (hand limit 120)", (0, 120, 400, 800))))


def _render(job) -> Path:
    """One chunk of frames -> a silent .mp4 segment."""
    import mujoco
    from PIL import Image, ImageDraw

    from leap_teleop.config import load_manus_leap
    from leap_teleop.sim.run import write_video
    from leap_teleop.sim.scene import build_scene
    from leap_teleop.sim.session import DIGIT_BODIES, USER_PC
    from leap_teleop.sim.squeeze_video import draw_taxels, font, label
    from leap_teleop.sim.tactile import TactileSim

    path, rec, operator, methods, traces, finger, ticks, plots, t_end = job
    model, _ = build_scene(hand="v7")
    model.vis.quality.shadowsize = 0  # 80% of the time in software rendering
    model.vis.quality.offsamples = 0
    for i in range(model.ngeom):  # the scripted hand is not part of a replay
        if model.body(model.geom_bodyid[i]).name.startswith("human/"):
            model.geom_rgba[i, 3] = 0.0
    model.site_rgba[:, 3] = 0.0
    data, tactile = mujoco.MjData(model), TactileSim(model)
    renderer = mujoco.Renderer(model, VIEW[1], VIEW[0])
    flip = load_manus_leap(USER_PC / "config/manus_leap.yaml").flip_normal
    tips = [f"{x}_tip" for x in ("thumb", *FINGERS)]
    palm = np.array([0.03, 0.02, 0.09])
    frames = []
    for k in ticks:
        hand, f = rec.hands[traces[0].sample[k]], int(finger[k])
        columns = []
        mujoco.mj_forward(model, data)
        for look, distance in ((np.array([0.03, 0.02, 0.10]), 0.42), (None, 0.20)):
            if look is None:
                from leap_teleop.sim.scene import HUMAN_TO_WORLD
                look = HUMAN_TO_WORLD @ human_palm_basis(hand, flip).T @ (hand.point("thumb_tip") - hand.point("wrist"))
            renderer.update_scene(data, _camera(mujoco, look, distance, 150.0, -20.0))
            renderer.scene.ngeom = 0  # only the glove
            _draw_glove(mujoco, renderer.scene, hand, flip)
            columns.append(renderer.render().copy())
        columns = [np.vstack((label(columns[0], "glove", f"t {traces[0].t[k]:5.1f} s"),
                              label(columns[1], f"thumb + {FINGERS[f]}")))]
        for method, trace in zip(methods, traces):
            data.qpos[:] = trace.qpos[k]
            mujoco.mj_forward(model, data)
            for place, counts in zip(tips, trace.counts[k]):
                tactile.counts[place][:, 2] = counts
            mid = 0.5 * (data.body(DIGIT_BODIES["thumb"][0]).xpos + data.body(DIGIT_BODIES[FINGERS[f]][0]).xpos)
            views = []
            for look, distance in ((palm, 0.36), (mid + [0.0, 0.0, 0.02], 0.20)):
                renderer.update_scene(data, _camera(mujoco, look, distance, 150.0, -20.0))
                draw_taxels(tactile, renderer.scene, data, tips)
                views.append(renderer.render().copy())
            fz = trace.fz[k]
            columns.append(np.vstack((label(views[0], method), label(
                views[1], f"thumb + {FINGERS[f]}", f"gap {trace.gap[k, f]:+.0f} mm  Fz {fz[0]:.1f} / {fz[1 + f]:.1f} N"))))
        frame = Image.fromarray(np.vstack((np.hstack(columns), plots)))
        draw = ImageDraw.Draw(frame)
        x = 70 + trace.t[k] / t_end * (frame.width - 86)  # strip()'s axes
        draw.line([(x, 2 * VIEW[1]), (x, frame.height)], fill=(200, 30, 30), width=2)
        for i, (method, rgb) in enumerate(zip(methods, RGB)):
            draw.rectangle([VIEW[0] * (i + 1), 2 * VIEW[1] - 6, VIEW[0] * (i + 2) - 4, 2 * VIEW[1] - 1], fill=rgb)
        frames.append(np.asarray(frame))
    write_video(path, frames, FPS)
    return path


def write_videos(recs: Sequence[GloveRecording], operator: Operator, methods: Sequence[str], traces: dict,
                 out: Path, workers: int, span=None) -> list[Path]:
    from leap_teleop.sim.glove_replay import RETARGET_HZ, pool

    os.environ.setdefault("MUJOCO_GL", "egl")
    methods = list(methods)[:len(RGB)]
    contact = np.array([operator.contact_mm[f] for f in FINGERS])
    jobs, parts = [], {}
    for rec in recs:
        trs = [traces[rec.name, m] for m in methods]
        t = trs[0].t
        lo, hi = span or (0.0, t[-1])
        ticks = np.flatnonzero((t >= lo) & (t <= hi))[::round(RETARGET_HZ / FPS)]
        if not len(ticks):
            continue
        finger = (tip_distances(rec.hands)[0][trs[0].sample] - contact).argmin(1)
        plots = _plots(VIEW[0] * (len(methods) + 1), t[-1], rec, operator, methods, trs, finger)
        path = out / f"{rec.name}.mp4"
        parts[path] = []
        for i in range(0, len(ticks), CHUNK):
            part = out / f".{rec.name}.{i:06d}.mp4"
            parts[path].append(part)
            jobs.append((part, rec, operator, methods, trs, finger, ticks[i:i + CHUNK], plots, t[-1]))
    if jobs:
        with pool(min(workers, len(jobs))) as ex:
            list(ex.map(_render, jobs))
    for path, segments in parts.items():
        _concat(segments, path)
    return list(parts)


def _concat(segments: list[Path], path: Path) -> None:
    import imageio_ffmpeg

    listing = path.with_name(f".{path.stem}.txt")
    listing.write_text("".join(f"file '{s.name}'\n" for s in segments), encoding="utf-8")
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                    "-i", str(listing), "-c", "copy", "-movflags", "+faststart", str(path)], check=True)
    for p in (listing, *segments):
        p.unlink()
