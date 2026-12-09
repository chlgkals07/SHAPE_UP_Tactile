"""Side-by-side video: thumb_face off vs on, same operator motion, physics + simulated Paxini.

Protocol (as face_replay's recording): open -> slow close to a 10 mm gap -> open a little to
18 mm -> close to 0 mm -> hold. Left: the production retargeter as tracked (thumb_face off).
Right: thumb_face on (target sensor, --weight). Close-ups follow the partner tip; taxels are
coloured by Fz. Plots: operator thumb-partner tip distance vs the two robot tip-sensor surface
gaps, n_thumb . n_partner (-1 = facing), and Fz on the thumb and partner tip sensors.

    MUJOCO_GL=egl PYTHONPATH=src python3 -m leap_teleop.sim.face_video --partner index
    MUJOCO_GL=egl PYTHONPATH=src python3 -m leap_teleop.sim.face_video --sequence
--sequence: open -> pinch index/middle -> tripod -> fist -> power -> pinch ring -> open; the
plots and close-up follow the thumb and the finger named in each phase.
Output: sim_out/face_<partner|sequence>_off_vs_<target>_w<weight>.mp4
"""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from leap_teleop.retarget.manus_leap import ManusLeapRetargeter, human_tip
from leap_teleop.sim.human_hand import GESTURES, gesture_pose
from leap_teleop.sim.run import write_video
from leap_teleop.sim.session import USER_PC, TeleopSession
from leap_teleop.sim.squeeze_video import draw_taxels, font, header, label

FPS = 50.0
PINCH = {"index": "pinch_index", "middle": "pinch_middle", "ring": "pinch_ring"}
TIP_BODY = {"index": "index_tip_head", "middle": "middle_tip_head", "ring": "ring_tip_head"}
# --sequence: (gesture, finger the plots and close-up follow). fist/power are not pinches: they
# show that the pulp guidance leaves the other grasps alone.
SEQUENCE = (("pinch_index", "index"), ("open", "index"), ("pinch_middle", "middle"),
            ("pinch_index", "index"), ("tripod", "index"), ("fist", "index"), ("power", "index"),
            ("pinch_ring", "ring"), ("open", "ring"))
OFF_RGB, ON_RGB, HUMAN_RGB = (150, 150, 150), (40, 110, 220), (20, 20, 20)


class Side:
    def __init__(self, partner: str, cfg_change, title: str, size=(560, 400)) -> None:
        import mujoco

        self.mj, self.partner, self.title = mujoco, partner, title
        self.s = TeleopSession("ik", hand="v7")
        self.cfg = cfg_change(self.s.cfg)
        self.s.retarget = ManusLeapRetargeter(self.cfg, self.s.calibration, self.s.fist_pose,
                                              self.s.chain, "ik")
        self.r = mujoco.Renderer(self.s.model, size[1], size[0])
        self.opt = mujoco.MjvOption()
        self.opt.flags[mujoco.mjtVisFlag.mjVIS_CONTACTFORCE] = True
        self.s.model.vis.map.force = 0.002
        self.s.model.vis.scale.forcewidth = 0.03
        self.g_thumb = self.s.model.geom("thumb_tip_sensor").id
        self.trace = {k: [] for k in ("t", "human", "gap", "ndot", "fz_t", "fz_p")}
        self._look = None
        self._wide_look = None
        self.set_partner(partner)

    def set_partner(self, partner: str) -> None:
        self.partner = partner
        self.g_partner = self.s.model.geom(f"{partner}_tip_sensor").id
        self.faces = {d: self.s.cfg.thumb_face.sensors[d] for d in ("thumb", partner)}

    def record(self) -> None:
        s, tr = self.s, self.trace
        human = s.human_reading()
        tip = human_tip(human, self.partner)
        tr["t"].append(s.data.time)
        tr["human"].append(float(np.linalg.norm(human.point("thumb_tip") - tip)) * 1000.0)
        tr["gap"].append(1000.0 * self.mj.mj_geomDistance(s.model, s.data, self.g_thumb,
                                                         self.g_partner, 0.05, None))
        n = {d: s.data.body(f.link).xmat.reshape(3, 3) @ f.normal for d, f in self.faces.items()}
        tr["ndot"].append(float(n["thumb"] @ n[self.partner]))
        fz = s.tactile.resultant_n
        tr["fz_t"].append(float(fz("thumb_tip")[2]))
        tr["fz_p"].append(float(fz(f"{self.partner}_tip")[2]))

    def wide(self) -> np.ndarray:
        """The whole hand, fixed camera: shows the approach path, not just the contact."""
        mj, s = self.mj, self.s
        cam = mj.MjvCamera()
        cam.type = mj.mjtCamera.mjCAMERA_FREE
        if self._wide_look is None:
            self._wide_look = s.data.body("palm_lower").xpos.copy() + np.array([0.0, 0.0, 0.03])
        cam.lookat[:] = self._wide_look
        cam.distance, cam.azimuth, cam.elevation = 0.30, 150.0, -25.0
        self.r.update_scene(s.data, cam, scene_option=self.opt)
        draw_taxels(s.tactile, self.r.scene, s.data, ("thumb_tip", f"{self.partner}_tip"))
        return label(self.r.render(), self.title, "whole hand (fixed camera)")

    def view(self) -> np.ndarray:
        mj, s = self.mj, self.s
        cam = mj.MjvCamera()
        cam.type = mj.mjtCamera.mjCAMERA_FREE
        look = 0.5 * (s.data.body(TIP_BODY[self.partner]).xpos + s.data.body("thumb_tip_head").xpos)
        self._look = look if self._look is None else 0.9 * self._look + 0.1 * look
        cam.lookat[:] = self._look
        cam.distance, cam.azimuth, cam.elevation = 0.11, 135.0, 5.0
        self.r.update_scene(s.data, cam, scene_option=self.opt)
        draw_taxels(s.tactile, self.r.scene, s.data, ("thumb_tip", f"{self.partner}_tip"))
        tr = self.trace
        sub = f"gap {tr['gap'][-1]:+.1f} mm   n·n {tr['ndot'][-1]:+.2f}   " \
              f"Fz {tr['fz_t'][-1]:.1f}/{tr['fz_p'][-1]:.1f} N"
        return label(self.r.render(), self.title, sub)


def strip(box_w, box_h, t_end, series, vmin, vmax, title, ticks):
    """One time-series panel: series = [(values, t, rgb, width, dashed)]."""
    im = Image.new("RGB", (box_w, box_h), (255, 255, 255))
    d = ImageDraw.Draw(im)
    left, top, right, bottom = 70, 26, box_w - 16, box_h - 18
    d.text((left, 4), title, fill=(30, 30, 30), font=font(15, True))
    y = lambda v: bottom - (np.clip(v, vmin, vmax) - vmin) / (vmax - vmin) * (bottom - top)  # noqa: E731
    x = lambda t: left + t / t_end * (right - left)  # noqa: E731
    for tick in ticks:
        d.line([(left, y(tick)), (right, y(tick))], fill=(225, 225, 225))
        d.text((8, y(tick) - 8), f"{tick:g}", fill=(110, 110, 110), font=font(12))
    d.rectangle([left, top, right, bottom], outline=(180, 180, 180))
    for values, t, rgb, width, dashed in series:
        pts = [(x(a), y(b)) for a, b in zip(t, values)]
        if dashed:
            for i in range(0, len(pts) - 1, 4):
                d.line(pts[i:i + 3], fill=rgb, width=width)
        elif len(pts) > 1:
            d.line(pts, fill=rgb, width=width)
    return np.asarray(im)


SIDE_RGB = ((150, 150, 150), (220, 120, 40), (40, 110, 220))


def plots(sides, t_end: float, width: int) -> np.ndarray:
    a = sides[0].trace
    names = " / ".join(f"{side.short} ({c})" for side, c in zip(sides, ("grey", "orange", "blue")))
    gap = strip(width, 190, t_end, [(a["human"], a["t"], HUMAN_RGB, 3, False)] + [
        (sd.trace["gap"], sd.trace["t"], rgb, 3, False) for sd, rgb in zip(sides, SIDE_RGB)], -5, 60,
        f"tip distance (mm, robot capped at 50): operator (black) | robot tip-sensor gap: {names}",
        (0, 20, 40, 60))
    ndot = strip(width, 150, t_end, [(sd.trace["ndot"], sd.trace["t"], rgb, 3, False)
                                     for sd, rgb in zip(sides, SIDE_RGB)], -1, 1,
                 "n_thumb · n_partner  (-1 = sensor faces opposed)", (-1, 0, 1))
    fz = strip(width, 150, t_end, [item for sd, rgb in zip(sides, SIDE_RGB) for item in (
        (sd.trace["fz_t"], sd.trace["t"], rgb, 3, False), (sd.trace["fz_p"], sd.trace["t"], rgb, 2, True))],
        0, 6, "tip sensor Fz (N): thumb solid, partner dashed", (0, 3, 6))
    return np.vstack((gap, ndot, fz))


SHORT = (("pinch_index", "index"), ("open", "index"), ("pinch_middle", "middle"), ("tripod", "index"),
         ("fist", "index"))


def sequence_legs(s: TeleopSession, short: bool = False):
    yield "rest", None, 0.3, "index"
    for name, partner in (SHORT if short else SEQUENCE):
        yield f"{name.replace('_', ' ')} (thumb-{partner} plotted)", \
            gesture_pose(s.human, GESTURES[name], 0.0), 1.0, partner
        yield "hold", None, 0.5 if short else 0.8, partner


def legs(s: TeleopSession, partner: str):
    pinch = GESTURES[PINCH[partner]]
    pose = lambda gap: gesture_pose(s.human, pinch, gap)  # noqa: E731
    yield "rest", None, 0.3
    yield "slow close (to 10 mm)", pose(10.0), 3.0
    yield "hold", None, 0.4
    yield "open a little (18 mm)", pose(18.0), 0.6
    yield "hold", None, 0.4
    yield "close (0 mm)", pose(0.0), 1.5
    yield "hold", None, 1.0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--partner", choices=tuple(PINCH), default="index")
    p.add_argument("--weight", type=float, default=None, help="default: config/manus_leap.yaml")
    p.add_argument("--short", action="store_true", help="--sequence: 5 gestures, 0.5 s holds")
    p.add_argument("--strong", action="store_true", help="add the first (strong) pulp setting as a column")
    p.add_argument("--sequence", action="store_true",
                   help="open/pinches/tripod/fist/power sequence instead of the close-open-close pinch")
    p.add_argument("--target", choices=("tip", "sensor", "pulp", "offset"), default="pulp")
    p.add_argument("--slow", type=float, default=1.5)
    p.add_argument("--out", type=Path, default=USER_PC / "sim_out")
    args = p.parse_args(argv)

    def pulp(cfg, **changes):
        face = replace(cfg.thumb_face, enabled=True, partner=args.partner, target=args.target, **changes)
        if args.weight is not None:
            face = replace(face, weight=args.weight)
        return replace(cfg, thumb_face=face)

    columns = [("off", "thumb_face off (as tracked)", lambda cfg: cfg)]
    if args.strong:  # the first pulp setting (12/09): strong, late, large corrections
        columns.append(("strong", "pulp strong: tol 0, blend 50 mm, dev 20/30/90 deg",
                        lambda cfg: pulp(cfg, face_tol_deg=0.0, blend_mm=(15.0, 50.0), finger_dev_deg=20.0,
                                         ip_dev_deg=30.0, thumb_dev_deg=90.0)))
    columns.append(("gentle", "", lambda cfg: pulp(cfg)))
    sides = []
    for short, title, change in columns:
        side = Side(args.partner, change, title)
        side.short = short
        sides.append(side)
    f = sides[-1].cfg.thumb_face
    weight = f.weight
    if f.target == "offset":
        sides[-1].short = "offset"
        sides[-1].title = f"offset: sensor-centre pinch + DIP -{f.dip_offset_deg:g} deg x w"
    else:
        sides[-1].title = (f"pulp gentle: tol {f.face_tol_deg:g}, blend {f.blend_mm[1]:g} mm, "
                           f"dev {f.finger_dev_deg:g}/{f.ip_dev_deg:g}/{f.thumb_dev_deg:g} deg")
    if args.sequence:
        steps = list(sequence_legs(sides[0].s, args.short))
    else:
        steps = [(*leg, args.partner) for leg in legs(sides[0].s, args.partner)]
    t_end = sum(sec for _, _, sec, _ in steps)
    frames = []
    for phase, pose, seconds, partner in steps:
        for side in sides:
            side.set_partner(partner)
            if pose is not None:
                side.s.play(pose, seconds)
        for _ in range(int(round(seconds * FPS))):
            for side in sides:
                end = side.s.data.time + 1.0 / FPS
                while side.s.data.time < end:
                    side.s.step()
                side.record()
            wide = np.hstack([side.wide() for side in sides])
            close = np.hstack([side.view() for side in sides])
            what = "gesture sequence" if args.sequence else f"Thumb–{args.partner} pinch"
            top = header(wide.shape[1], f"{what}: Paxini tip-sensor faces",
                         "same fake-operator motion; physics + simulated taxels; V7 CAD sensor faces "
                         "(not yet measured on the hand). Top: whole hand. Middle: contact close-up.", phase)
            frames.append(np.vstack((top, wide, close, plots(sides, t_end, wide.shape[1]))))
    tag = "sequence" if args.sequence else args.partner
    name = f"face_{tag}_{'_'.join(sd.short for sd in sides)}_{args.target}_w{weight:g}.mp4"
    write_video(args.out / name, frames, fps=FPS / args.slow)
    (args.out / name.replace(".mp4", ".json")).write_text(
        json.dumps({**{sd.short: sd.trace for sd in sides}, "phases": [(ph, sec, pa) for ph, _, sec, pa in steps]}))
    print(f"[video] {args.out / name}  ({len(frames)} frames)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
