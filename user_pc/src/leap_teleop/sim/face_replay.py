"""A/B replay of one Manus recording through ManusLeapRetargeter, thumb_face off vs on.

    # synthetic recording (fake hand): slow close -> open a little just before contact -> close
    PYTHONPATH=src python3 -m leap_teleop.sim.face_replay --make-recording out/rec_index.jsonl --partner index
    # replay it (or a real recording: JSON lines with the record_sink "glove" block)
    PYTHONPATH=src python3 -m leap_teleop.sim.face_replay out/rec_index.jsonl --partner index --out out/ab_index.json

Both runs see the same samples, the same retargeter filter (One Euro, inside the retargeter),
then the same LEAP bounds clip and 120 deg/s slew limit as hand/leap_v1.py command_degrees.
leap_manus has no self-collision check; this replay adds a kinematic one for measurement only
(it never changes a command): every step from the previous sent command to the next is cut into
substeps and the V7 MuJoCo model's thumb-vs-partner contacts are listed (sensor face vs housing).

Measured per tick: operator thumb-partner tip distance, robot tip-sensor centre distance and
surface distance (MuJoCo), n_thumb . n_partner, face weight, solver time.
Solver time here is the retargeter call on recorded samples (no ROS, no bus); the real
input-to-command latency has to be measured on the hand.
"""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import replace
from pathlib import Path

import numpy as np

from leap_teleop.config import load_manus_calibration
from leap_teleop.hand.leap_v1 import clip_sim_radians
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter, human_tip
from leap_teleop.sources.manus import KEYPOINT_NODES
from leap_teleop.types import HUMAN_ANGLE_NAMES, KEYPOINT_NAMES, HumanHand, Reading

SLEW_DEG_S = 120.0  # LeapHandHardwareController default max_joint_speed_degrees_per_second
SLEW_MAX_DT = 0.1  # its max_command_interval_seconds
SUBSTEPS = 6
PARTNER_BODIES = {"index": ("fingertip", "dip", "pip"), "middle": ("fingertip_2", "dip_2", "pip_2"), "ring": ("fingertip_3", "dip_3", "pip_3")}
THUMB_BODIES = ("thumb_fingertip", "thumb_dip", "thumb_pip")
PINCH = {"index": "pinch_index", "ring": "pinch_ring"}
V7_URDF = LEAP_URDF.parent / "leap_v7" / "leap_v7_right.urdf"


# ---- recordings ----------------------------------------------------------------------------
def glove_line(t: float, human: HumanHand) -> dict:
    return {"t_ns": int(round(t * 1e9)), "ergo": [float(v) for v in human.angles],
            "node_names": [n for n, _ in human.nodes],
            "nodes": [[float(v) for v in p] for _, p in human.nodes]}


def load_recording(path: Path) -> list[tuple[float, HumanHand]]:
    """JSON lines: a record_sink "glove" block per line (or whole packets with a "glove" key)."""
    out = []
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        block = json.loads(line)
        block = block.get("glove", block)
        if not block or block.get("ergo") is None:
            continue
        names = block["node_names"]
        nodes = {tuple(n.split("/")): p for n, p in zip(names, block["nodes"])}
        keypoints = None
        if all(KEYPOINT_NODES[k] in nodes for k in KEYPOINT_NAMES):
            keypoints = np.array([nodes[KEYPOINT_NODES[k]][:3] for k in KEYPOINT_NAMES])
        human = HumanHand(np.array(block["ergo"], dtype=float), keypoints,
                          tuple((n, tuple(p)) for n, p in zip(names, block["nodes"])))
        out.append((block["t_ns"] * 1e-9, human))
    return out


def make_recording(path: Path, partner: str, rate_hz: float = 60.0,
                   close_gap: float = 10.0, open_gap: float = 18.0) -> None:
    """Fake hand: open -> (3 s) gap close_gap -> hold -> (0.6 s) gap open_gap -> hold ->
    (1.5 s) gap 0 -> hold. Gaps are the fake hand's thumb-to-partner surface gaps (mm)."""
    from leap_teleop.sim.human_hand import GESTURES, HandPose, gesture_pose, smoothstep
    from leap_teleop.sim.session import TeleopSession

    s = TeleopSession(method="affine", hand="v7")
    pinch = GESTURES[PINCH[partner]]
    pose = lambda gap: gesture_pose(s.human, pinch, gap)  # noqa: E731
    open_pose = gesture_pose(s.human, GESTURES["open"])
    legs = [(open_pose, open_pose, 0.3), (open_pose, pose(close_gap), 3.0),
            (pose(close_gap), pose(close_gap), 0.4), (pose(close_gap), pose(open_gap), 0.6),
            (pose(open_gap), pose(open_gap), 0.4), (pose(open_gap), pose(0.0), 1.5),
            (pose(0.0), pose(0.0), 0.5)]
    t, lines = 0.0, []
    for a, b, seconds in legs:
        n = int(round(seconds * rate_hz))
        for i in range(n):
            t += 1.0 / rate_hz
            p = HandPose.lerp(a, b, smoothstep((i + 1) / n))
            lines.append(json.dumps(glove_line(t, s._palm_hand(p))))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("\n".join(lines) + "\n")


# ---- replay ---------------------------------------------------------------------------------
class Collider:
    """Kinematic thumb-vs-partner contact check on the V7 MuJoCo model."""

    def __init__(self, partner: str) -> None:
        import mujoco

        from leap_teleop.sim.scene import build_scene

        self.mj = mujoco
        self.model, self.info = build_scene(hand="v7")
        self.data = mujoco.MjData(self.model)
        m = self.model
        thumb = {m.body(b).id for b in THUMB_BODIES}
        other = {m.body(b).id for b in PARTNER_BODIES[partner]}
        self.side = {**{b: "thumb" for b in thumb}, **{b: "partner" for b in other}}
        self.tip_sensors = {m.geom("thumb_tip_sensor").id, m.geom(f"{partner}_tip_sensor").id}
        self.partner = partner

    def contacts(self, q_deg: np.ndarray, offset: np.ndarray) -> list[dict]:
        mj, m, d = self.mj, self.model, self.data
        d.qpos[self.info.leap_qadr] = np.radians(q_deg + offset)
        mj.mj_kinematics(m, d)
        mj.mj_collision(m, d)
        out = []
        for i in range(d.ncon):
            c = d.contact[i]
            s1 = self.side.get(int(m.geom_bodyid[c.geom1]))
            s2 = self.side.get(int(m.geom_bodyid[c.geom2]))
            if s1 is None or s2 is None or s1 == s2:
                continue
            names = (m.geom(c.geom1).name, m.geom(c.geom2).name)
            tip_tip = {c.geom1, c.geom2} == self.tip_sensors
            sensing = all(n.endswith("_sensor") for n in names)
            out.append({"geoms": names, "depth_mm": -1000.0 * c.dist,
                        "kind": "tip-tip" if tip_tip else ("sensor" if sensing else "housing")})
        return out

    def surface_gap_mm(self, partner_geom: str = None) -> float:
        """Distance between the two tip sensors at the last posed q (negative = overlap)."""
        mj, m, d = self.mj, self.model, self.data
        g1, g2 = sorted(self.tip_sensors)
        return 1000.0 * mj.mj_geomDistance(m, d, g1, g2, 0.05, None)


def replay(recording, cfg, calibration, fist_pose, partner: str, face_on: bool,
           collider: Collider) -> dict:
    chain, v7 = load_chain(LEAP_URDF), load_chain(V7_URDF)
    face = replace(cfg.thumb_face, enabled=face_on, partner=partner)
    rt = ManusLeapRetargeter(replace(cfg, thumb_face=face), calibration, fist_pose, chain, "ik")
    probe = ManusLeapRetargeter(replace(cfg, thumb_face=replace(face, enabled=True)),
                                calibration, fist_pose, v7, "ik")  # FK of the faces on the V7
    offset = cfg.urdf_offset_deg
    sent = prev_t = None
    rows, path_hits = [], []
    for t, human in recording:
        t0 = time.perf_counter()
        cmd = rt(Reading(timestamp=t, human=human))
        solve_ms = 1000.0 * (time.perf_counter() - t0)
        target = np.degrees(clip_sim_radians(np.radians(cmd)))
        if sent is None:
            new = target
        else:
            step = SLEW_DEG_S * min(t - prev_t, SLEW_MAX_DT)
            new = np.clip(target, sent - step, sent + step)
        if sent is not None:  # the approach from the previous command to this one
            for k in range(1, SUBSTEPS + 1):
                found = collider.contacts(sent + (new - sent) * k / SUBSTEPS, offset)
                # Housing touching while neither tip sensor does: the thumb ran into the finger
                # body on the way, not a sensor-first contact that is then pressed further.
                if any(c["kind"] == "housing" for c in found) and not any(
                        c["kind"] != "housing" for c in found):
                    path_hits.extend({"t": t, **c} for c in found)
        contacts = collider.contacts(new, offset)
        surface = collider.surface_gap_mm()
        q = np.radians(new + offset)
        joints = {str(i): q[i] for i in range(16)}
        ct, nt = probe.sensor_face("thumb", joints)
        cp, npn = probe.sensor_face(partner, joints)
        tip = human_tip(human, partner)
        rows.append({
            "t": t, "solve_ms": solve_ms, "cmd": cmd.tolist(), "sent": new.tolist(),
            "human_gap_mm": (float(np.linalg.norm(human.point("thumb_tip") - tip)) * 1000.0
                             if tip is not None and human.keypoints is not None else None),
            "centre_gap_mm": float(np.linalg.norm(ct - cp)) * 1000.0,
            "surface_gap_mm": surface, "n_dot": float(nt @ npn),
            "face_w": rt.last_face_weight, "contacts": contacts,
        })
        sent, prev_t = new, t
    return {"rows": rows, "path_housing_hits": path_hits}


NEAR_MM = 25.0  # "near a pinch" for the n_dot statistic (operator tip distance, mm)


def summarize(run: dict) -> dict:
    rows = run["rows"]
    t = np.array([r["t"] for r in rows])
    sent = np.array([r["sent"] for r in rows])
    cmd = np.array([r["cmd"] for r in rows])
    dt = np.diff(t)[:, None]
    hg = np.array([r["human_gap_mm"] if r["human_gap_mm"] is not None else np.nan for r in rows])
    sg = np.array([r["surface_gap_mm"] for r in rows])
    first = next((r for r in rows if r["contacts"]), None)
    # The "open a little" leg: human gap local max after its first local min.
    i_min = int(np.nanargmin(np.where(t < t[-1] * 0.6, hg, np.inf)))
    i_max = i_min + int(np.nanargmax(hg[i_min:i_min + int(1.2 / np.median(dt))]))
    near = hg < NEAR_MM
    return {
        "thumb_max_speed_cmd_deg_s": float(np.max(np.abs(np.diff(cmd[:, 12:16], axis=0)) / dt)),
        "thumb_max_speed_sent_deg_s": float(np.max(np.abs(np.diff(sent[:, 12:16], axis=0)) / dt)),
        "solve_ms_p50": float(np.percentile([r["solve_ms"] for r in rows], 50)),
        "solve_ms_p99": float(np.percentile([r["solve_ms"] for r in rows], 99)),
        "solve_ms_max": float(max(r["solve_ms"] for r in rows)),
        "reopen_human_mm": float(hg[i_max] - hg[i_min]),
        "reopen_robot_surface_mm": float(np.max(sg[i_min:i_max + 15]) - sg[i_min]),
        "reopen_robot_lag_s": float(t[i_min + int(np.argmax(sg[i_min:i_max + 15]))] - t[i_max]),
        "surface_gap_at_close_mm": float(sg[i_min]),
        "n_dot_near_mean": float(np.mean([r["n_dot"] for r, k in zip(rows, near) if k]))
        if near.any() else None,
        "n_dot_final": rows[-1]["n_dot"],
        "first_contact": None if first is None else {
            "t": first["t"], "kinds": sorted({c["kind"] for c in first["contacts"]}),
            "geoms": [c["geoms"] for c in first["contacts"]]},
        "final_contacts": sorted({c["kind"] for c in rows[-1]["contacts"]}),
        "path_housing_hits": len({h["t"] for h in run["path_housing_hits"]}),  # ticks
        "path_housing_max_depth_mm": max([h["depth_mm"] for h in run["path_housing_hits"]] or [0.0]),
    }


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("recording", type=Path, nargs="?")
    parser.add_argument("--partner", choices=("index", "ring"), default="index")
    parser.add_argument("--make-recording", type=Path, help="write a fake-hand recording and exit")
    parser.add_argument("--config", type=Path, default=Path("config/manus_leap.yaml"))
    parser.add_argument("--calibration", type=Path,
                        help="operator calibration (default: the fake hand's, as in sim)")
    parser.add_argument("--weights", type=float, nargs="*",
                        help="run 'on' once per thumb_face.weight (default: the config's)")
    parser.add_argument("--target", choices=("tip", "sensor", "pulp", "offset"), help="override thumb_face.target")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.make_recording:
        make_recording(args.make_recording, args.partner)
        print(f"[face_replay] wrote {args.make_recording}")
        return
    from leap_teleop.sim.session import TeleopSession

    s = TeleopSession(method="affine", hand="v7", config=args.config)
    cfg = s.cfg if args.target is None else replace(
        s.cfg, thumb_face=replace(s.cfg.thumb_face, target=args.target))
    calibration = load_manus_calibration(args.calibration) if args.calibration else s.calibration
    recording = load_recording(args.recording)
    collider = Collider(args.partner)
    result = {}
    weights = args.weights or [cfg.thumb_face.weight]
    runs = [("off", False, cfg)] + [
        (f"on_w{w:g}", True, replace(cfg, thumb_face=replace(cfg.thumb_face, weight=w)))
        for w in weights]
    for label, on, run_cfg in runs:
        run = replay(recording, run_cfg, calibration, s.fist_pose, args.partner, on, collider)
        result[label] = {"summary": summarize(run), "run": run}
        print(f"[face_replay] {args.partner} {label}: "
              + json.dumps(result[label]["summary"], default=float))
    off = np.array([r["sent"] for r in result["off"]["run"]["rows"]])
    for label in list(result)[1:]:
        on = np.array([r["sent"] for r in result[label]["run"]["rows"]])
        print(f"[face_replay] {label} max |on - off| sent: "
              f"{np.abs(on - off).max(axis=0).round(1).tolist()}")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, default=float))


if __name__ == "__main__":
    main()
