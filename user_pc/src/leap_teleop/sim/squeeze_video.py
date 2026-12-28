"""Squeeze-protocol video with the tactile detail: does the LEAP contact follow the operator?

Same protocol as squeeze.py (touch as calibrated -> squeeze +2/+4/+6 mm -> relax to touch), on
our V7 hand with the simulated Paxini taxels. Each frame:

  top     glove (fake human hand) | thumb-finger close-up (taxels coloured by Fz, contact
          force arrows) | the whole LEAP hand
  bottom  the 8 Paxini sensors as the recorder draws them | time series: Fz on the thumb and
          finger tip sensors (N), the operator's squeeze and the robot's press command (mm)

  --compare puts two methods side by side (close-up + taxels of the two tip sensors + plot).

    MUJOCO_GL=egl python3 -m leap_teleop.sim.squeeze_video --gesture pinch_index \\
        --methods precontact                       # one detailed video
    MUJOCO_GL=egl python3 -m leap_teleop.sim.squeeze_video --gesture pinch_index \\
        --methods precontact gp_affine_nomid --compare
Output: sim_out/squeeze_<gesture>_<method(s)>.mp4, played at --slow x slow motion.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from leap_teleop.retarget.precontact import PreContactRetargeter
from leap_teleop.sim.human_hand import GESTURES, gesture_pose
from leap_teleop.sim.run import USER_PC, write_video
from leap_teleop.sim.session import METHODS, TeleopSession
from leap_teleop.sim.tactile import panel_image

FINGER = {"pinch_index": "index", "pinch_middle": "middle", "pinch_ring": "ring", "tripod": "index"}
ANCHOR = {"pinch_index": ("index",), "pinch_middle": ("middle",), "pinch_ring": ("ring",),
          "tripod": ("index", "middle")}
TIP_BODY = {"index": "index_tip_head", "middle": "middle_tip_head", "ring": "ring_tip_head"}
FPS = 50.0
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_B = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
C_THUMB, C_FINGER = (214, 69, 65), (52, 120, 200)
C_SQUEEZE, C_PRESS = (40, 40, 40), (46, 160, 90)


def font(size: int, bold: bool = False):
    try:
        return ImageFont.truetype(FONT_B if bold else FONT, size)
    except OSError:
        return ImageFont.load_default()


@dataclass
class Trace:
    t: list = field(default_factory=list)
    phase: list = field(default_factory=list)
    fz_thumb: list = field(default_factory=list)
    fz_finger: list = field(default_factory=list)
    squeeze: list = field(default_factory=list)  # operator, mm past the calibrated touch
    press: list = field(default_factory=list)    # robot press command, mm (precontact only)
    engaged: list = field(default_factory=list)


class Recorder:
    """Runs one method through the protocol and renders the panels each frame."""

    def __init__(self, gesture: str, method: str, max_mm: float, size=(640, 480)) -> None:
        import mujoco

        self.mj = mujoco
        self.gesture, self.method = gesture, method
        self.finger = FINGER[gesture]
        self.s = TeleopSession(method, hand="v7")
        self.r = mujoco.Renderer(self.s.model, size[1], size[0])
        self.opt = mujoco.MjvOption()
        self.opt.flags[mujoco.mjtVisFlag.mjVIS_CONTACTFORCE] = True
        self.s.model.vis.map.force = 0.002  # arrow length per N (x meansize)
        self.s.model.vis.scale.forcewidth = 0.03
        self.max_mm = max_mm
        touch = gesture_pose(self.s.human, GESTURES[gesture], 0.0)
        self.s_touch = PreContactRetargeter.separation_mm(self.s._palm_hand(touch), ANCHOR[gesture])[0]
        self.trace = Trace()
        self._look = None
        self._human_look = None
        self.frames: list[dict] = []

    # ---- protocol --------------------------------------------------------------------------
    def schedule(self):
        g = GESTURES[self.gesture]
        yield "rest", None, 0.3
        yield "approach -> touch", gesture_pose(self.s.human, g, 0.0), 1.5
        for sq in np.linspace(0.0, self.max_mm, 4)[1:]:
            yield f"squeeze step {int(round(sq / self.max_mm * 3))}", gesture_pose(self.s.human, g, -sq), 1.0
        yield "relax -> touch", gesture_pose(self.s.human, g, 0.0), 1.5

    def run(self, render) -> None:
        for phase, pose, seconds in self.schedule():
            if pose is not None:
                self.s.play(pose, min(1.0, seconds))
            self.s.run_for(seconds, lambda s, phase=phase: self._frame(phase, render), fps=FPS)

    def _frame(self, phase: str, render) -> None:
        s, tr = self.s, self.trace
        fz = s.tactile.resultant_n
        sep = PreContactRetargeter.separation_mm(s.human_reading(), ANCHOR[self.gesture])[0]
        rt = s.retarget
        tr.t.append(s.data.time)
        tr.phase.append(phase)
        tr.fz_thumb.append(float(fz("thumb_tip")[2]))
        tr.fz_finger.append(float(fz(f"{self.finger}_tip")[2]))
        tr.squeeze.append(max(0.0, self.s_touch - sep))
        tr.press.append(float(sum(getattr(rt, "last_press", {}).values())))
        tr.engaged.append(bool(getattr(rt, "engaged", set())))
        self.frames.append(render(self))

    # ---- views -----------------------------------------------------------------------------
    def view(self, which: str) -> np.ndarray:
        mj, s = self.mj, self.s
        if which == "leap":
            self.r.update_scene(s.data, "leap_palm", scene_option=self.opt)
            s.tactile.draw(self.r.scene, s.data)
            return self.r.render()
        cam = mj.MjvCamera()
        cam.type = mj.mjtCamera.mjCAMERA_FREE
        if which == "human":  # the glove's pinch, from the thumb side
            cam.lookat[:] = s.data.site_xpos[s.info.site["thumb_tip"]] if self._human_look is None \
                else self._human_look
            self._human_look = cam.lookat.copy()
            cam.distance, cam.azimuth, cam.elevation = 0.20, 135.0, -30.0
            self.r.update_scene(s.data, cam)
            return self.r.render()
        # looking across the pinch from the thumb's outer side; follows the finger tip only,
        # so a thumb that slides away stays in view
        look = s.data.body(TIP_BODY[self.finger]).xpos + np.array([0.0, 0.0, -0.01])
        self._look = look if self._look is None else 0.9 * self._look + 0.1 * look
        cam.lookat[:] = self._look
        cam.distance, cam.azimuth, cam.elevation = 0.10, 135.0, 5.0
        self.r.update_scene(s.data, cam, scene_option=self.opt)
        draw_taxels(s.tactile, self.r.scene, s.data,
                    ("thumb_tip", "thumb_pad", f"{self.finger}_tip", f"{self.finger}_pad"))
        return self.r.render()


def draw_taxels(sim, scn, data, places, scale: float = 0.7) -> None:
    """tactile.TactileSim.draw for the given sensors only, smaller spheres (close-up)."""
    import mujoco

    from leap_teleop.sim import tactile as T

    for place in places:
        fz = sim.counts[place][:, 2]
        for pos, counts in zip(sim.taxels_world(data, place, T.DRAW_LIFT_M), fz):
            if scn.ngeom >= scn.maxgeom:
                return
            if counts <= 0:
                rgb = T.REST
            else:
                rgb = T.RAMP_LOW + (T.RAMP_HIGH - T.RAMP_LOW) * min(1.0, counts / T.FULL_SCALE_COUNTS)
            radius = scale * T.DRAW_SCALE * (0.4 + min(1.5, max(0.0, counts * 0.05))) / 1000.0
            mujoco.mjv_initGeom(scn.geoms[scn.ngeom], mujoco.mjtGeom.mjGEOM_SPHERE,
                                np.array([radius, 0, 0]), np.asarray(pos, dtype=np.float64),
                                np.eye(3).ravel(), np.array([*rgb, 1.0], dtype=np.float32))
            scn.ngeom += 1


# ---- 2D drawing ----------------------------------------------------------------------------
def label(img: np.ndarray, text: str, sub: str = "") -> np.ndarray:
    im = Image.fromarray(img)
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, im.width, 30], fill=(255, 255, 255))
    d.text((10, 5), text, fill=(20, 20, 20), font=font(18, True))
    if sub:
        d.text((10 + d.textlength(text, font=font(18, True)) + 12, 8), sub, fill=(90, 90, 90),
               font=font(15))
    return np.asarray(im)


def plot(trace: Trace, t_end: float, size=(960, 420), fz_max=6.0, mm_max=16.0) -> np.ndarray:
    w, h = size
    im = Image.new("RGB", size, (255, 255, 255))
    d = ImageDraw.Draw(im)
    left, right, gap = 70, 70, 26
    boxes = ((40, h // 2 - gap // 2), (h // 2 + gap // 2 + 6, h - 34))
    t0 = trace.t[0] if trace.t else 0.0
    span = max(t_end - t0, 1e-6)
    x = lambda t: left + (w - left - right) * (t - t0) / span  # noqa: E731
    # phase bands
    shades = {"rest": (248, 248, 248), "approach": (240, 245, 252), "squeeze": (252, 243, 233),
              "relax": (240, 248, 240)}
    if trace.t:
        start = 0
        for i in range(1, len(trace.t) + 1):
            if i == len(trace.t) or trace.phase[i] != trace.phase[start]:
                key = trace.phase[start].split()[0]
                for top, bot in boxes:
                    d.rectangle([x(trace.t[start]), top, x(trace.t[i - 1]), bot],
                                fill=shades.get(key, (250, 250, 250)))
                d.text((x(trace.t[start]) + 3, boxes[1][1] + 6), trace.phase[start],
                       fill=(110, 110, 110), font=font(12))
                start = i
    for (top, bot), vmax, unit, ticks in ((boxes[0], fz_max, "Fz [N]", (0, 2, 4, 6)),
                                          (boxes[1], mm_max, "[mm]", (0, 4, 8, 12, 16))):
        d.rectangle([left, top, w - right, bot], outline=(150, 150, 150))
        for v in ticks:
            yy = bot - (bot - top) * v / vmax
            d.line([left, yy, w - right, yy], fill=(225, 225, 225))
            d.text((left - 18, yy - 7), f"{v:g}", fill=(90, 90, 90), font=font(12))
        d.text((left - 58, top - 4), unit, fill=(60, 60, 60), font=font(13, True))

    def line(values, box, vmax, color, width=3):
        top, bot = box
        pts = [(x(t), bot - (bot - top) * min(max(v, 0.0), vmax) / vmax)
               for t, v in zip(trace.t, values)]
        if len(pts) > 1:
            d.line(pts, fill=color, width=width)
        if pts:
            d.ellipse([pts[-1][0] - 5, pts[-1][1] - 5, pts[-1][0] + 5, pts[-1][1] + 5], fill=color)
            return values[-1], pts[-1][1]
        return None

    used: list[float] = []
    for values, box, vmax, color, name, fmt in (
            (trace.fz_thumb, boxes[0], fz_max, C_THUMB, "thumb tip", "{:.1f} N"),
            (trace.fz_finger, boxes[0], fz_max, C_FINGER, "finger tip", "{:.1f} N"),
            (trace.squeeze, boxes[1], mm_max, C_SQUEEZE, "operator squeeze", "{:.1f}"),
            (trace.press, boxes[1], mm_max, C_PRESS, "robot press cmd", "{:.1f}")):
        end = line(values, box, vmax, color)
        if end is not None:
            y = end[1] - 8
            while any(abs(y - u) < 15 for u in used):
                y += 15
            used.append(y)
            d.text((w - right + 6, y), fmt.format(end[0]), fill=color, font=font(13, True))
    # legends
    lx = left + 8
    for color, name, top in ((C_THUMB, "thumb tip sensor", boxes[0][0]),
                             (C_FINGER, "finger tip sensor", boxes[0][0]),
                             (C_SQUEEZE, "operator squeeze (glove)", boxes[1][0]),
                             (C_PRESS, "robot press command", boxes[1][0])):
        if top != getattr(plot, "_last_top", None):
            lx, plot._last_top = left + 8, top
        d.line([lx, top + 12, lx + 22, top + 12], fill=color, width=4)
        d.text((lx + 28, top + 4), name, fill=(40, 40, 40), font=font(13))
        lx += 40 + d.textlength(name, font=font(13))
    plot._last_top = None
    if trace.engaged and trace.engaged[-1]:
        d.text((w - right - 150, boxes[1][0] + 4), "contact latched", fill=C_PRESS, font=font(13, True))
    return np.asarray(im)


def header(width: int, title: str, sub: str, phase: str) -> np.ndarray:
    im = Image.new("RGB", (width, 64), (32, 36, 44))
    d = ImageDraw.Draw(im)
    d.text((16, 8), title, fill=(255, 255, 255), font=font(22, True))
    d.text((16, 38), sub, fill=(190, 196, 206), font=font(14))
    pw = d.textlength(phase, font=font(22, True))
    d.text((width - pw - 20, 14), phase, fill=(255, 205, 90), font=font(22, True))
    return np.asarray(im)


def tips_panel(rec: Recorder, size=(960, 230)) -> np.ndarray:
    """The thumb and finger tip sensors only, large."""
    full = panel_image(rec.s.tactile, cell_w=size[0] // 2, cell_h=size[1])
    cols = {"index": 1, "middle": 2, "ring": 3}[rec.finger]
    cw = size[0] // 2
    return np.concatenate([full[:size[1], :cw], full[:size[1], cols * cw:(cols + 1) * cw]], 1)


TITLES = {"precontact": "precontact: GP to touch + press from the operator's squeeze",
          "gp_affine_nomid": "gp_affine_nomid: GP labels only (pressed label)"}


def detail_frame(rec: Recorder, t_end: float) -> np.ndarray:
    tr = rec.trace
    phase = tr.phase[-1] if tr.phase else ""
    top = np.concatenate([
        label(rec.view("human"), "glove (fake hand)", "what the operator does"),
        label(rec.view("close"), "thumb - finger contact", "taxels by Fz, arrows = contact force"),
        label(rec.view("leap"), "LEAP V7 + Paxini")], 1)
    panel = panel_image(rec.s.tactile, cell_w=240, cell_h=210)  # tips top, pads bottom
    bottom = np.concatenate([panel, plot(tr, t_end)], 1)
    head = header(top.shape[1], f"{rec.gesture} - {TITLES.get(rec.method, rec.method)}",
                  "protocol: touch as calibrated -> squeeze harder in 3 steps -> relax "
                  "(V7, simulated Paxini, MuJoCo)", phase)
    return np.concatenate([head, top, bottom], 0)


def compare_frame(recs: list[Recorder], t_end: float) -> np.ndarray:
    cols = []
    for rec in recs:
        close = label(rec.view("close"), TITLES.get(rec.method, rec.method))
        cols.append(np.concatenate([close, tips_panel(rec), plot(rec.trace, t_end, (960, 360))], 0))
    body = np.concatenate(cols, 1)
    phase = recs[0].trace.phase[-1] if recs[0].trace.phase else ""
    head = header(body.shape[1], f"{recs[0].gesture}: same operator squeeze, two retargeters",
                  "left: force follows the squeeze, both sensors stay loaded | right: the thumb "
                  "slides off the finger sensor", phase)
    return np.concatenate([head, body], 0)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--gesture", default="pinch_index", choices=list(FINGER))
    p.add_argument("--methods", nargs="+", default=["precontact"], choices=METHODS)
    p.add_argument("--compare", action="store_true")
    p.add_argument("--max-mm", type=float, default=6.0)
    p.add_argument("--slow", type=float, default=2.0, help="slow motion factor")
    p.add_argument("--out", type=Path, default=USER_PC / "sim_out")
    args = p.parse_args(argv)
    t_end = 0.3 + 1.5 + 3 * 1.0 + 1.5
    if args.compare:
        size = (960, 540)
        recs = [Recorder(args.gesture, m, args.max_mm, size) for m in args.methods]
        # step the sessions in lockstep: render the comparison when the last one records
        gens = [list(r.schedule()) for r in recs]
        frames = []
        for steps in zip(*gens):
            for rec, (phase, pose, seconds) in zip(recs, steps):
                if pose is not None:
                    rec.s.play(pose, min(1.0, seconds))
            n = int(round(seconds * FPS))
            for _ in range(n):
                for rec, (phase, _, _) in zip(recs, steps):
                    end = rec.s.data.time + 1.0 / FPS
                    while rec.s.data.time < end:
                        rec.s.step()
                    rec._frame(phase, lambda r: None)
                frames.append(compare_frame(recs, t_end))
        name = f"squeeze_{args.gesture}_{'_vs_'.join(args.methods)}.mp4"
    else:
        rec = Recorder(args.gesture, args.methods[0], args.max_mm)
        rec.run(lambda r: detail_frame(r, t_end))
        frames = rec.frames
        name = f"squeeze_{args.gesture}_{args.methods[0]}.mp4"
    write_video(args.out / name, frames, fps=FPS / args.slow)
    print(f"[video] {args.out / name}  ({len(frames)} frames)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
