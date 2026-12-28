"""Interactive MuJoCo viewer: pose the human hand, watch the retargeter drive the LEAP Hand.

    python3 -m leap_teleop.sim.viewer                 # needs a display (your PC, not a headless box)
    python3 -m leap_teleop.sim.viewer --method affine --gap-mm 13

Pose the human hand with the right panel's Control sliders named human/* (the leap/* sliders
are overwritten by the retargeter every 20 ms). Keys:
  1..8   gestures: open, fist, pinch_index, pinch_middle, pinch_ring, tripod, key_pinch, power
  M      next method (all, or --cycle ik ik_pulp ik_pulp_strong)
  G      glove-like pinch gap on/off (0 <-> 13 mm)
With --hand v7 a recorder-style panel of the 8 Paxini sensors sits in the lower right corner
(grey at rest, blue with Fz; --taxels-on-hand also draws them on the hand) and the status
lists the loaded sensors.
Yellow sphere = thumb-tip IK target, orange = IP target (IK methods only).
"""

from __future__ import annotations

import argparse
import time
from collections.abc import Sequence

import numpy as np

from leap_teleop.sim.session import METHODS, TeleopSession

GESTURE_KEYS = ("open", "fist", "pinch_index", "pinch_middle", "pinch_ring", "tripod",
                "key_pinch", "power")


def draw_targets(scn, targets, mujoco) -> None:
    scn.ngeom = 0
    if targets is None:
        return
    for pos, radius, rgba in ((targets[0], 0.008, (1.0, 0.85, 0.0, 0.9)),
                              (targets[1], 0.006, (1.0, 0.5, 0.0, 0.9))):
        g = scn.geoms[scn.ngeom]
        mujoco.mjv_initGeom(g, mujoco.mjtGeom.mjGEOM_SPHERE, np.array([radius, 0, 0]),
                            np.asarray(pos, dtype=np.float64), np.eye(3).ravel(),
                            np.asarray(rgba, dtype=np.float32))
        scn.ngeom += 1


def show_panel(viewer, session: TeleopSession, mujoco) -> None:
    """The recorder-style taxel panel in the lower right corner of the viewer window."""
    from leap_teleop.sim.tactile import panel_image

    image = panel_image(session.tactile)
    window = viewer.viewport
    if window is None or window.width < image.shape[1] or window.height < image.shape[0]:
        return
    rect = mujoco.MjrRect(window.width - image.shape[1], 0, image.shape[1], image.shape[0])
    try:
        viewer.set_images((rect, image))
    except Exception:  # noqa: BLE001 - viewers without image overlays
        pass


def tactile_line(session: TeleopSession) -> str:
    if session.tactile is None:
        return ""
    loaded = session.tactile.loaded()
    text = ", ".join(f"{p} {fz:.1f} N" for p, fz in sorted(loaded.items())) or "none"
    return f"Paxini Fz: {text}\n"


def status_text(session: TeleopSession) -> str:
    by_digit: dict[str, list] = {}
    for c in session.thumb_contacts():
        by_digit.setdefault(c.digit, []).append(c)
    touch = ", ".join(
        f"{d} {sum(c.force_n for c in cs):.2f} N, pad {np.mean([c.pad_angle_deg for c in cs]):.0f}°"
        for d, cs in by_digit.items()) or "none"
    return (f"method {session.method}   glove gap {session.gap_mm:g} mm\n"
            f"thumb-index tip gap {session.tip_gap_mm('index'):.1f} mm\n"
            f"thumb contacts: {touch}\n"
            f"{tactile_line(session)}"
            f"thumb cmd {np.round(session.command[12:16]).astype(int).tolist()}"
            f"  actual {np.round(session.leap_q_deg()[12:16]).astype(int).tolist()}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--method", default="ik", choices=METHODS)
    parser.add_argument("--cycle", nargs="+", choices=METHODS, default=None,
                        help="methods the M key cycles through (default: all)")
    parser.add_argument("--gap-mm", type=float, default=0.0)
    parser.add_argument("--gravity", action="store_true")
    parser.add_argument("--taxels-on-hand", action="store_true",
                        help="also draw the taxels on the hand (v7); the panel is always shown")
    parser.add_argument("--hand", default="dex", choices=("dex", "v7"),
                        help="dex = dex-urdf LEAP, v7 = our hand from the STEP (Paxini, +4 mm)")
    args = parser.parse_args(argv)

    import mujoco
    import mujoco.viewer

    session = TeleopSession(args.method, gap_mm=args.gap_mm, gravity=args.gravity,
                             hand=args.hand)
    pending: list[str] = []

    def on_key(keycode: int) -> None:
        key = chr(keycode) if 32 <= keycode < 127 else ""
        if key.isdigit() and 1 <= int(key) <= len(GESTURE_KEYS):
            pending.append(f"gesture:{GESTURE_KEYS[int(key) - 1]}")
        elif key.upper() == "M":
            pending.append("method")
        elif key.upper() == "G":
            pending.append("gap")

    with mujoco.viewer.launch_passive(session.model, session.data, key_callback=on_key) as viewer:
        viewer.cam.lookat[:] = (0.0, -0.08, 0.09)  # both hands; drag to orbit
        viewer.cam.distance, viewer.cam.azimuth, viewer.cam.elevation = 0.6, 180.0, -20.0
        while viewer.is_running():
            tick = time.monotonic()
            with viewer.lock():
                while pending:
                    action = pending.pop(0)
                    if action.startswith("gesture:"):
                        session.gesture(action.split(":", 1)[1])
                    elif action == "method":
                        cycle = args.cycle or METHODS
                        nxt = cycle[(cycle.index(session.method) + 1) % len(cycle)] \
                            if session.method in cycle else cycle[0]
                        session.set_method(nxt)
                    elif action == "gap":
                        session.gap_mm = 0.0 if session.gap_mm else 13.0
                for _ in range(10):  # 20 ms of physics per frame
                    session.step()
                draw_targets(viewer.user_scn, session.targets, mujoco)
                if session.tactile is not None:
                    if args.taxels_on_hand:
                        session.tactile.draw(viewer.user_scn, session.data)
                    show_panel(viewer, session, mujoco)
                try:
                    viewer.set_texts((mujoco.mjtFontScale.mjFONTSCALE_150,
                                      mujoco.mjtGridPos.mjGRID_TOPLEFT, status_text(session), ""))
                except Exception:  # noqa: BLE001 - older viewers have no text overlay
                    pass
            viewer.sync()
            time.sleep(max(0.0, 0.02 - (time.monotonic() - tick)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
