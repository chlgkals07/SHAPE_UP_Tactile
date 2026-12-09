"""Print the configured Paxini sensor faces (thumb_face.sensors) through FK.

    python3 -m leap_teleop.tools.check_sensor_faces                     # all joints 0 (open)
    python3 -m leap_teleop.tools.check_sensor_faces --deg 12=30 13=60 14=40 15=30 --v7

For each sensor: the face centre (mm) and outward normal in the URDF root frame and along the
LEAP palm axes (across = toward the index side, along = toward the fingertips, normal = out of
the palm), plus the thumb-to-partner centre distance and n_thumb . n_partner (-1 = facing).

Checking the values on the real hand (what source: measured needs)
1. Sign: with all joints 0 the CAD values print the finger normals as palm axes ~[0, 0, +1]
   (out of the palm side) and the thumb's as ~[0, +1, 0] (toward the fingertips). Check on the
   hand at the same pose that each sensing face really points that way.
2. Tilt: lay a straight edge flat on each tip's sensing face and measure its angle to the
   distal link's long axis (side view) and across it (front view). Put the normal that has
   those angles into config/manus_leap.yaml and set source: measured.
3. Centre: mm from the fingertip end to the middle of the sensing area, along the link, and
   the sideways offset from the finger's centre line.
4. Pose the hand in a pinch with --deg (the joint angles the hand reports) and compare the
   printed centre distance with a caliper measurement between the two sensing faces.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

from leap_teleop.config import load_manus_leap
from leap_teleop.hand.joints import ANGLE_NAMES
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget.manus_leap import _palm_basis

V7_URDF = LEAP_URDF.parent / "leap_v7" / "leap_v7_right.urdf"


def faces(cfg_path: Path, urdf: Path, joints_deg: dict[str, float]) -> dict:
    cfg = load_manus_leap(cfg_path)
    chain = load_chain(urdf)
    offset = dict(zip((str(i) for i in range(16)), cfg.urdf_offset_deg))
    q = {name: np.radians(value + offset[name]) for name, value in joints_deg.items()}
    basis = _palm_basis(chain.link_position("mcp_joint", {}) - chain.link_position("mcp_joint_3", {}),
                        np.array([0.0, 0.0, 1.0]))
    out = {}
    for digit, face in cfg.thumb_face.sensors.items():
        rotation, position = chain.link_pose(face.link, q)
        centre, normal = position + rotation @ face.center_m, rotation @ face.normal
        out[digit] = {"source": face.source, "centre_mm": centre * 1000.0, "normal": normal,
                      "normal_palm": basis.T @ normal}
    return out


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--config", type=Path, default=Path("config/manus_leap.yaml"))
    parser.add_argument("--v7", action="store_true", help="use the V7 URDF (+4 mm distal links)")
    parser.add_argument("--deg", nargs="*", default=[], metavar="JOINT=DEG",
                        help="joint angles in our degrees (URDF joint names 0..15)")
    args = parser.parse_args(argv)
    joints = {}
    for item in args.deg:
        name, _, value = item.partition("=")
        if name not in {str(i) for i in range(16)}:
            raise SystemExit(f"unknown joint {name!r}; use 0..15 ({', '.join(ANGLE_NAMES)})")
        joints[name] = float(value)
    result = faces(args.config, V7_URDF if args.v7 else LEAP_URDF, joints)
    np.set_printoptions(precision=3, suppress=True)
    for digit, r in result.items():
        print(f"{digit:6s} [{r['source']}] centre {r['centre_mm']} mm  normal {r['normal']}  "
              f"palm axes (across, along, normal) {r['normal_palm']}")
    if "thumb" in result:
        for digit in ("index", "ring"):
            if digit in result:
                gap = np.linalg.norm(result["thumb"]["centre_mm"] - result[digit]["centre_mm"])
                dot = result["thumb"]["normal"] @ result[digit]["normal"]
                print(f"thumb-{digit}: centre distance {gap:.1f} mm, n_thumb . n_{digit} = {dot:+.3f}")


if __name__ == "__main__":
    main()
