"""Close the simulated LEAP on a cup with real glove data, and see which tactile sensors touch it.

The recordings have no object, so this takes the closing part of a hand-closing take (A01: open to
fist, F02: a quick fist) and stops it where the operator's hand is ``level`` closed (0 = their
open hand, 1 = their fist): at the closing whose curl fits the object (CLOSING, from
the recorded skeletons) and up to 0.2 past it, which is a squeeze. A cylinder stands in front of the palm, clear of the hand, held by a
soft weld (another hand holding the cup) while the LEAP closes under the real command loop
(50 Hz, 120 deg/s). Then the weld lets go, the grasp settles, the sensors are read, and gravity
pulls in six directions.

    MUJOCO_GL=egl PYTHONPATH=src python3 -m leap_teleop.sim.glove_grasp ~/shapeup_manus
    ... --methods ik "ik@fist_override_deg.thumb_cmc_side=60" cik_warm --objects cup bottle

Columns (mean over the cup heights and closing levels):
  tips / pads   how many of the 4 tip and 4 pad sensors press on the object with over LOADED_N
  thumb         share of grasps where the thumb tip or pad sensor feels the object
  opposed       share where the thumb and at least one finger do, both on their sensors
  held          of 6 gravity directions, how many moved the object less than HELD_MM
  squeeze N     sum of all contact forces on the object (a paper cup is crushed by a hard grip)
  off N         the part of it on finger and thumb links beside their sensors (the palm is neither)

The object is rigid and its pose is a guess, so compare methods with it; it does not predict the
real hand. Forces depend on uncalibrated gains (scene.LEAP_KP).
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from leap_teleop.config import load_manus_leap, load_postures
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.sim.glove_recording import (MCP, PIP, GloveRecording, Operator, find_recordings,
                                             load_recording, operator_from)
from leap_teleop.sim.glove_replay import ReplaySession, pool
from leap_teleop.sim.session import RETARGET_HZ, USER_PC, method_spec

TAKES = ("A01", "F02")  # takes that close the whole hand, starting open
SQUEEZES = (0.0, 0.05, 0.10, 0.20)  # closing past the one that fits the object
HEIGHTS_MM = (-15.0, 0.0, 15.0)  # object axis along the fingers, from the middle MCP joint
LOADED_N = 0.3
HELD_MM = 30.0
GLOVE_HZ = 120.0
FILM_FPS = 12.5
OPEN_LEVEL = 0.1  # closing below this is an open hand
CLEAR_M = 0.003  # gap to the open hand at the start
APPROACH_S, HOLD_S, SETTLE_S, PULL_S = 2.5, 1.0, 0.6, 1.0
PALM_BODIES = ("palm_lower", "mcp_joint", "mcp_joint_2", "mcp_joint_3", "thumb_temp_base")
SENSORS = tuple(f"{d}_{p}" for p in ("tip", "pad") for d in ("thumb", "index", "middle", "ring"))


@dataclass(frozen=True)
class Object:
    radius_m: float
    length_m: float
    mass_kg: float


OBJECTS = {
    "cup": Object(0.0375, 0.090, 0.05),  # a paper cup, taken as a cylinder of its mean diameter
    "bottle": Object(0.0325, 0.150, 0.25),
    "cyl55": Object(0.0275, 0.075, 0.08),  # E05 of the field guide
}


def _adder(obj: Object, pos):
    """Adds the object and the weld that holds it, for build_scene(extra=...)."""

    def add(spec) -> None:
        import mujoco

        body = spec.worldbody.add_body(name="object", pos=pos)
        body.add_freejoint(name="object")
        body.add_geom(name="object", type=mujoco.mjtGeom.mjGEOM_CYLINDER, mass=obj.mass_kg,
                      size=[obj.radius_m, obj.length_m / 2, 0.0], quat=[np.sqrt(0.5), np.sqrt(0.5), 0, 0],
                      friction=[0.7, 0.005, 0.0001], rgba=[0.93, 0.62, 0.3, 0.55])
        weld = spec.add_equality(name="holder", type=mujoco.mjtEq.mjEQ_WELD, name1="world", name2="object",
                                 objtype=mujoco.mjtObj.mjOBJ_BODY)
        weld.data = np.array([0.0] * 10 + [1.0, 0.0])  # anchor at the object; pose = the initial one
        weld.solref = [0.03, 1.0]

    return add


# Closing -> radius of what the operator's hand would hold: circles through the MCP..TIP nodes of
# the 2026-12-22 closing takes (A01, A04, F02, F03; median of index, middle, ring) less 8 mm of
# finger flesh. The 8 mm is assumed, and no object was in the hand. Bench only, no retargeter uses it.
CLOSING = (0.30, 0.35, 0.40, 0.50, 0.60, 0.75)
CLOSING_RADIUS_M = (0.052, 0.044, 0.037, 0.027, 0.020, 0.015)


def fitting_level(obj: Object) -> float:
    """The operator's closing when their fingers curl around this object."""
    return float(np.interp(obj.radius_m, CLOSING_RADIUS_M[::-1], CLOSING[::-1]))


def closing(rec: GloveRecording, operator: Operator) -> np.ndarray:
    """How closed the operator's hand is at each sample: 0 = calibrated open hand, 1 = fist."""
    joints, cal = MCP + PIP, operator.calibration
    span = cal.closed_angles[joints] - cal.open_angles[joints]
    return ((rec.angles()[:, joints] - cal.open_angles[joints]) / span).mean(1)


def closing_clip(rec: GloveRecording, operator: Operator, level: float) -> GloveRecording | None:
    """The approach up to the first time the hand is ``level`` closed, then that hand held still.
    The held samples keep their own times, so filters and low-passes settle as they would live."""
    c = closing(rec, operator)
    opened = np.flatnonzero(c < OPEN_LEVEL)  # start open: the cup then stands in the same place for every method
    reached = np.flatnonzero(c >= level)
    reached = reached[reached > opened[0]] if len(opened) else reached[:0]
    if not len(reached):
        return None
    stop = int(reached[0])
    first = min(int(np.searchsorted(rec.t, rec.t[stop] - APPROACH_S)), int(opened[opened < stop][-1]))
    first = max(first, int(opened[0]))
    hold = np.arange(1, round(HOLD_S * GLOVE_HZ) + 1) / GLOVE_HZ
    t = np.concatenate((rec.t[first:stop + 1], rec.t[stop] + hold)) - rec.t[first]
    return GloveRecording(rec.name, t, rec.hands[first:stop + 1] + [rec.hands[stop]] * len(hold), rec.meta)


def _place(chain, obj: Object, height_mm: float, session_factory):
    """Object position: axis across the palm, as near the palm as the starting hand allows."""
    import mujoco

    mcp = chain.link_position("mcp_joint_2", {})
    pos = np.array([mcp[0] + obj.radius_m, mcp[1], mcp[2] + height_mm / 1000.0])
    s = session_factory(pos + [0.2, 0.0, 0.0])  # out of reach: the hand settles in its first pose
    m, d, geom = s.model, s.data, s.model.geom("object").id
    adr = m.joint("object").qposadr[0]
    hand = [g for g in range(m.ngeom) if g != geom and m.geom_contype[g]]
    for _ in range(40):
        d.qpos[adr:adr + 3] = pos
        mujoco.mj_kinematics(m, d)
        near = min(mujoco.mj_geomDistance(m, d, geom, g, 0.05, None) for g in hand)
        if near >= CLEAR_M:
            return session_factory(pos)
        pos[0] += CLEAR_M - near + 1e-4
    raise RuntimeError("no free place for the object in front of the hand")


def object_forces(m, d) -> tuple[dict[str, float], dict[str, float], float]:
    """Contact forces on the object now: (N per sensor, N per other link, deepest overlap mm)."""
    import mujoco

    force, links, depth = dict.fromkeys(SENSORS, 0.0), {}, 0.0  # the object only: thumb on index is no grasp
    geom, wrench = m.geom("object").id, np.zeros(6)
    sensor_geoms = {m.geom(f"{p}_sensor").id: p for p in SENSORS}
    for i in range(d.ncon):
        c = d.contact[i]
        if geom not in (c.geom1, c.geom2):
            continue
        mujoco.mj_contactForce(m, d, i, wrench)
        depth = max(depth, -1000.0 * c.dist)
        other = int(c.geom2 if c.geom1 == geom else c.geom1)
        if other in sensor_geoms:
            force[sensor_geoms[other]] += abs(wrench[0])
        else:
            link = m.body(m.geom_bodyid[other]).name
            links[link] = links.get(link, 0.0) + abs(wrench[0])
    return force, links, depth


def film(rec: GloveRecording, operator: Operator, method: str, obj: Object, height_mm: float, level: float,
         config: Path | None = None) -> list[dict]:
    """One grasp as video frames: closing, holding still, holder gone, then gravity along the cup's
    axis (the cup standing upright, thumb on top of the fist)."""
    import mujoco

    clip = closing_clip(rec, operator, level)
    if clip is None:
        raise ValueError(f"{rec.name}: the hand never closes to {level:.2f} from an open start")
    s = _place(load_chain(LEAP_URDF), obj, height_mm, lambda pos: ReplaySession(clip, operator, method, config, extra=_adder(obj, pos)))
    m, d = s.model, s.data
    c, frames, every = closing(clip, operator), [], round(RETARGET_HZ / FILM_FPS)

    def shoot(t: float, phase: str) -> None:
        mujoco.mj_forward(m, d)
        frames.append({"t": t, "phase": phase, "qpos": d.qpos.copy(), "force_n": object_forces(m, d)[0],
                       "hand": clip.hands[s._sample], "closing": float(c[s._sample])})

    still = clip.t[-1] - HOLD_S
    for k, t in enumerate(np.arange(0.0, clip.t[-1], 1 / RETARGET_HZ)):
        s.tick(float(t))
        if k % every == 0:
            shoot(float(t), "closing" if t <= still else "holding still")
    d.eq_active[m.equality("holder").id] = 0
    t = float(clip.t[-1])
    for phase, seconds, gravity in (("cup released", SETTLE_S, 0.0), ("gravity on", 1.6, -9.81)):
        m.opt.gravity[:] = [0.0, gravity, 0.0]
        for _ in range(round(seconds * FILM_FPS)):
            for _ in range(round(1.0 / FILM_FPS / m.opt.timestep)):
                mujoco.mj_step(m, d)
            t += 1.0 / FILM_FPS
            shoot(t, phase)
    return frames


def grasp(rec: GloveRecording, operator: Operator, method: str, obj: Object, height_mm: float, level: float,
          config: Path | None = None) -> dict | None:
    import mujoco

    clip = closing_clip(rec, operator, level)
    if clip is None:
        return None
    s = _place(load_chain(LEAP_URDF), obj, height_mm, lambda pos: ReplaySession(clip, operator, method, config, extra=_adder(obj, pos)))
    m, d = s.model, s.data
    for t in np.arange(0.0, clip.t[-1], 1 / RETARGET_HZ):
        s.tick(float(t))
    d.eq_active[m.equality("holder").id] = 0

    def run(seconds: float) -> None:
        for _ in range(int(seconds / m.opt.timestep)):
            mujoco.mj_step(m, d)

    run(SETTLE_S)
    mujoco.mj_forward(m, d)
    adr = m.joint("object").qposadr[0]
    moved = (1000.0 * (d.qpos[adr:adr + 3] - m.body("object").pos)).round(1).tolist()  # while settling
    force, links, depth = object_forces(m, d)
    off = sum(v for link, v in links.items() if link not in PALM_BODIES)
    total = sum(force.values()) + sum(links.values())
    settled = d.qpos.copy(), d.qvel.copy()
    held = []
    for axis in range(3):
        for sign in (1.0, -1.0):
            d.qpos[:], d.qvel[:] = settled
            m.opt.gravity[:] = 9.81 * sign * np.eye(3)[axis]
            run(PULL_S)
            held.append(bool(np.linalg.norm(d.qpos[adr:adr + 3] - settled[0][adr:adr + 3]) < HELD_MM / 1000))
    return {"take": rec.gesture, "method": method, "height_mm": height_mm, "level": level, "force_n": force, "other_links_n": links,
            "squeeze_n": total, "off_n": off, "depth_mm": depth, "held": held,
            "moved_mm": moved,
            "qpos": settled[0].tolist(), "command": s.sent.tolist()}


def summarize(rows: list[dict]) -> dict:
    force = np.array([[r["force_n"][p] for p in SENSORS] for r in rows]) > LOADED_N
    thumb = force[:, 0] | force[:, 4]
    finger = force[:, 1:4].any(1) | force[:, 5:].any(1)
    return {"grasps": len(rows), "tips": force[:, :4].sum(1).mean(), "pads": force[:, 4:].sum(1).mean(),
            "thumb": thumb.mean(), "opposed": (thumb & finger).mean(),
            "held": np.mean([sum(r["held"]) for r in rows]), "squeeze_n": np.median([r["squeeze_n"] for r in rows]),
            "off_n": np.median([r["off_n"] for r in rows]), "depth_mm": max(r["depth_mm"] for r in rows),
            "each": dict(zip(SENSORS, force.mean(0).round(2).tolist()))}


def _film_model(name: str):
    """The scene seen with the object upright: LEAP y (toward the thumb) is up in the picture."""
    import mujoco

    from leap_teleop.sim.scene import _look_at, build_scene

    def extra(spec) -> None:
        _adder(OBJECTS[name], [0.0, 0.0, 0.0])(spec)
        look, up = np.array([0.045, 0.04, 0.11]), np.array([0.0, 1.0, 0.0])
        for camera, away in (("front", [0.36, 0.10, 0.02]), ("tips", [0.17, 0.13, 0.30])):
            spec.worldbody.add_camera(name=f"film_{camera}", pos=look + away, fovy=50.0,
                                      quat=_look_at(look + away, look, up))

    model, _ = build_scene(hand="v7", extra=extra)
    model.vis.quality.shadowsize = 0
    for i in range(model.ngeom):
        if model.body(model.geom_bodyid[i]).name.startswith("human/") or model.geom(i).name == "floor":
            model.geom_rgba[i, 3] = 0.0
    model.geom("floor").matid = [-1]
    model.site_rgba[:, 3] = 0.0
    return model, mujoco.MjData(model)


def _film_chunk(args) -> list[np.ndarray]:
    """Frames: the glove, then each method; two views each, the closing curve below."""
    import mujoco

    from leap_teleop.sim.face_video import strip
    from leap_teleop.sim.glove_video import _draw_glove
    from leap_teleop.sim.squeeze_video import label

    name, methods, films, ticks, title, fit = args
    model, data = _film_model(name)
    colour = {p: (model.geom(f"{p}_sensor").id) for p in SENSORS}
    for geom in colour.values():
        model.geom_group[geom], model.geom_matid[geom] = 1, -1
    renderer = mujoco.Renderer(model, 300, 360)
    base = films[0]
    t = [f["t"] for f in base]
    out = []
    for k in ticks:
        columns = []
        mujoco.mj_forward(model, data)
        views = []
        for camera in ("film_front", "film_tips"):
            renderer.update_scene(data, camera)
            renderer.scene.ngeom = 0
            _draw_glove(mujoco, renderer.scene, base[k]["hand"], False)
            views.append(renderer.render().copy())
        columns.append(np.vstack((label(views[0], "glove input", title),
                                  label(views[1], f"closed {100 * base[k]['closing']:.0f}%", base[k]["phase"]))))
        for method, frames in zip(methods, films):
            f = frames[k]
            for place, geom in colour.items():
                model.geom_rgba[geom] = [0.05, 0.35, 0.95, 1] if f["force_n"][place] > LOADED_N else [0.95, 0.85, 0.2, 1]
            data.qpos[:] = f["qpos"]
            mujoco.mj_forward(model, data)
            views = []
            for camera in ("film_front", "film_tips"):
                renderer.update_scene(data, camera)
                views.append(renderer.render().copy())
            felt = " ".join(p for p in SENSORS if f["force_n"][p] > LOADED_N) or "no sensor touches"
            columns.append(np.vstack((label(views[0], method[:30], f["phase"]), label(views[1], "", felt))))
        width = 360 * len(columns)
        curve = strip(width, 112, t[-1], [([100 * f["closing"] for f in base], t, (20, 20, 20), 3, False),
                                          ([100 * fit] * 2, [0, t[-1]], (220, 120, 40), 2, False)], 0, 100,
                      f"operator's hand closing, % of fist (orange: fits the {name})", (0, 50, 100)).copy()
        x = int(70 + base[k]["t"] / t[-1] * (width - 86))
        curve[26:92, x - 1:x + 1] = (200, 30, 30)
        out.append(np.vstack((np.hstack(columns), curve)))
    return out


def write_film(rec, operator, methods, name: str, squeeze: float, path: Path, workers: int, config=None) -> list[list[dict]]:
    """Side-by-side video of one grasp (middle height) with the glove recording that drove it."""
    from leap_teleop.sim.run import write_video

    os.environ.setdefault("MUJOCO_GL", "egl")
    fit = fitting_level(OBJECTS[name])
    with pool(workers) as ex:
        jobs = [ex.submit(film, rec, operator, m, OBJECTS[name], 0.0, fit + squeeze, config) for m in methods]
        films = [j.result() for j in jobs]
        ticks = np.array_split(np.arange(len(films[0])), workers)
        parts = ex.map(_film_chunk, [(name, methods, films, x, f"take {rec.gesture}", fit) for x in ticks if len(x)])
        write_video(path, [im for part in parts for im in part], FILM_FPS)
    return films


def _picture(row: dict) -> np.ndarray:
    """One settled grasp from two sides, its loaded tactile sensors in blue."""
    import mujoco

    from leap_teleop.sim.glove_video import _camera
    from leap_teleop.sim.scene import build_scene
    from leap_teleop.sim.squeeze_video import label

    model, _ = build_scene(hand="v7", extra=_adder(OBJECTS[row["object"]], [0.0, 0.0, 0.0]))
    model.vis.quality.shadowsize = 0
    for i in range(model.ngeom):
        if model.body(model.geom_bodyid[i]).name.startswith("human/"):
            model.geom_rgba[i, 3] = 0.0
    model.site_rgba[:, 3] = 0.0
    for place in SENSORS:  # the visual sensor meshes carry the colour, the collision ones are hidden
        geom = model.geom(f"{place}_sensor")
        geom.group, geom.matid = [1], [-1]
        geom.rgba = [0.05, 0.35, 0.95, 1.0] if row["force_n"][place] > LOADED_N else [0.95, 0.85, 0.2, 1.0]
    data = mujoco.MjData(model)
    data.qpos[:] = row["qpos"]
    mujoco.mj_forward(model, data)
    renderer = mujoco.Renderer(model, 400, 480)
    option = mujoco.MjvOption()
    views = []
    for azimuth, elevation in ((150.0, -15.0), (215.0, -10.0)):
        renderer.update_scene(data, _camera(mujoco, np.array([0.04, 0.02, 0.10]), 0.36, azimuth, elevation), option)
        views.append(renderer.render().copy())
    felt = ", ".join(p for p in SENSORS if row["force_n"][p] > LOADED_N) or "no sensor"
    return np.vstack((label(views[0], row["method"][:38], f"held {sum(row['held'])}/6"), label(views[1], "", felt)))


def write_picture(results: list[dict], path: Path, workers: int) -> None:
    """Per object (rows) and method (columns): the first take at the middle height, slight squeeze."""
    from PIL import Image

    rows = []
    for name in dict.fromkeys(r["object"] for r in results):
        same = [r for r in results if r["object"] == name and r["height_mm"] == 0.0]
        level = sorted({r["level"] for r in same})[min(1, len({r["level"] for r in same}) - 1)]
        first = {}
        for r in same:
            if r["level"] == level:
                first.setdefault(r["method"], r)
        rows.append(list(first.values()))
    with pool(min(workers, sum(map(len, rows)))) as ex:
        images = iter(list(ex.map(_picture, [r for row in rows for r in row])))
    Image.fromarray(np.vstack([np.hstack([next(images) for _ in row]) for row in rows])).save(path)


def _job(args) -> dict | None:
    rec, operator, method, name, height, level, config = args
    out = grasp(rec, operator, method, OBJECTS[name], height, level, config)
    return out and {"object": name, **out}


def table(results: list[dict]) -> str:
    lines = []
    for name in dict.fromkeys(r["object"] for r in results):
        lines += [f"## {name}", "", "| method | tips /4 | pads /4 | thumb | opposed | held /6 | squeeze N | off N |",
                  "|---|---|---|---|---|---|---|---|"]
        rows = [r for r in results if r["object"] == name]
        sums = {m: summarize([r for r in rows if r["method"] == m]) for m in dict.fromkeys(r["method"] for r in rows)}
        for m, s in sums.items():
            lines.append(f"| `{m}` | {s['tips']:.1f} | {s['pads']:.1f} | {100 * s['thumb']:.0f}% | {100 * s['opposed']:.0f}% "
                         f"| {s['held']:.1f} | {s['squeeze_n']:.1f} | {s['off_n']:.1f} |")
        lines += ["", "Share of grasps where each sensor feels the object:", "",
                  "| method | " + " | ".join(SENSORS) + " |", "|---" * (len(SENSORS) + 1) + "|"]
        lines += [f"| `{m}` | " + " | ".join(f"{100 * v:.0f}%" for v in s["each"].values()) + " |" for m, s in sums.items()]
        lines += [""]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("recordings", nargs="+", type=Path)
    p.add_argument("--methods", nargs="+", type=method_spec, default=["ik", "ik_tactile_unbend"],
                   metavar="METHOD[@field=value]")
    p.add_argument("--objects", nargs="+", choices=sorted(OBJECTS), default=["cup"])
    p.add_argument("--takes", nargs="+", default=list(TAKES), help="take ids that close the hand")
    p.add_argument("--squeezes", nargs="+", type=float, default=list(SQUEEZES),
                   help="closing past the one that fits the object")
    p.add_argument("--calibration", type=Path)
    p.add_argument("--no-picture", action="store_true")
    p.add_argument("--film", action="store_true", help="only write a video per take and object, no table")
    p.add_argument("--config", type=Path)
    p.add_argument("--workers", type=int, default=min(12, max(1, (os.cpu_count() or 2) // 2)))
    p.add_argument("--out", type=Path, default=USER_PC / "sim_out/grasp")
    args = p.parse_args(argv)

    recs = [load_recording(f) for f in find_recordings(args.recordings)]
    cfg = load_manus_leap(args.config or USER_PC / "config/manus_leap.yaml")
    operator = operator_from(recs, cfg, load_postures(USER_PC / "config/postures.yaml")[1],
                             load_chain(LEAP_URDF), args.calibration)
    takes = [r for r in recs if r.gesture in args.takes]
    if not takes:
        p.error(f"no take {args.takes} in the recordings (they need take.json gesture ids)")
    if args.film:
        for r in takes:
            for o in args.objects:
                path = args.out / f"{o}_{r.gesture}.mp4"
                films = write_film(r, operator, args.methods, o, 0.05, path, args.workers, args.config)
                for m, frames in zip(args.methods, films):
                    adr, end, before = -7, frames[-1], next(f for f in reversed(frames) if f["phase"] == "cup released")
                    fell = 1000 * np.linalg.norm(end["qpos"][adr:adr + 3] - before["qpos"][adr:adr + 3])
                    felt = [q for q in SENSORS if before["force_n"][q] > LOADED_N]
                    print(f"[grasp] {path.name} {m}: sensors {felt}, cup moved {fell:.0f} mm under gravity")
        return 0
    jobs = [(r, operator, m, o, h, lv, args.config) for m in args.methods for o in args.objects for r in takes
            for lv in (fitting_level(OBJECTS[o]) + q for q in args.squeezes) for h in HEIGHTS_MM]
    with pool(min(args.workers, len(jobs))) as ex:
        results = [r for r in ex.map(_job, jobs) if r]
    text = table(results)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "grasp.md").write_text(text + "\n", encoding="utf-8")
    (args.out / "grasp.json").write_text(json.dumps(results), encoding="utf-8")
    print(text)
    if not args.no_picture:
        os.environ.setdefault("MUJOCO_GL", "egl")
        write_picture(results, args.out / "grasp.png", args.workers)
        print(f"[grasp] wrote {args.out / 'grasp.png'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
