"""Whole-hand grasps with the measured motors: does a retargeter bring tactile sensors to the object?

Differences from glove_grasp.py (kept for its older numbers): motor stiffness, torque limit and delay
are the ones of our hand (scene.use_real_motors), and the object is not held still while the hand
closes. It lies in front of the palm like on a table: dry friction resists it, the hand can push and
centre it. Shape, size, tilt, place, weight and friction are drawn per trial (``draw``) from a seed, and
every method gets the same trials.

One trial: the operator's recorded closing; if the grasp does not press with ``squeeze_n`` yet, the same
hand keeps closing (``close_more``), and it stops as soon as it does -> hold 0.8 s -> lift-off (table friction off) -> pull with
the object's weight along +-x, y, z, 0.6 s each, from the same state. Measured at the end of the hold:

  tips, pads   sensors that press the object with more than LOADED_N in at least 80 % of the last 0.2 s
  both         fingers (thumb included) whose tip AND pad press
  fingers      fingers that press with any sensor
  opposed      a thumb sensor and a finger sensor press together
  on_n, off_n  contact force on the sensors / on finger and thumb links beside them (palm: palm_n)
  held         pull directions in which the object moved < HELD_MM and turned < HELD_DEG

A recorded hand stops at the size of the object it was recorded with, so without the closing on, small
objects are missed by every method; and stopping at a given force compares methods at the same effort
(motor limits and touch-driven motion still move it, so on_n + off_n + palm_n is reported). That is all
the operator reacts to: they do not turn the wrist or try again. The object is rigid.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np

from leap_teleop.hand.leap_v1 import clip_sim_radians
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget.manus_leap import human_palm_basis
from leap_teleop.sim.glove_replay import ReplaySession
from leap_teleop.sim.scene import use_real_motors
from leap_teleop.sim.session import RETARGET_HZ
from leap_teleop.sources.manus import KEYPOINT_NODES
from leap_teleop.types import HUMAN_ANGLE_NAMES, KEYPOINT_NAMES, HumanHand, Reading

DIGITS = ("thumb", "index", "middle", "ring")
SENSORS = tuple(f"{d}_{p}" for p in ("tip", "pad") for d in DIGITS)
PALM_BODIES = ("palm_lower", "mcp_joint", "mcp_joint_2", "mcp_joint_3", "thumb_temp_base")
LOADED_N = 0.2  # twice the board's 0.1 N step
HELD_MM, HELD_DEG = 25.0, 45.0
HOLD_S, WINDOW_S, LIFT_S, PULL_S = 0.8, 0.2, 0.3, 0.6
DELAY_TICKS = 1  # command to motor, from the log
CLEAR_M = 0.003
REFERENCE = "ik_tactile_unbend"  # the object goes in front of THIS method's first pose, for every method
SQUEEZE_N = 4.0  # total normal force on the object at which the operator stops closing
MORE_DPS, MORE_MAX = 40.0, 50.0  # closing on after the recording: PIP speed and limit, deg


@dataclass(frozen=True)
class Trial:
    shape: str  # cylinder, box, ellipsoid, cone (a tapered cup)
    size: tuple[float, float, float]  # m: half depth (x, off the palm), half length (y), half height (z)
    mass_kg: float
    friction: float
    gap_mm: float  # to the nearest link of the open hand
    along_mm: float  # object centre along the fingers, from the middle knuckle
    across_mm: float  # ... and across the palm, from the middle finger
    yaw_deg: float  # about the palm normal
    roll_deg: float  # about the object's own long axis
    table_n: float  # dry friction against sliding
    quat: tuple[float, float, float, float] | None = None  # given: instead of yaw and roll (pinch_bench)


def draw(seed: int, shapes=("cylinder", "box", "ellipsoid", "cone")) -> Trial:
    r = np.random.default_rng(seed)
    shape = shapes[int(r.integers(len(shapes)))]
    half = r.uniform(0.020, 0.040)
    size = (half, r.uniform(0.045, 0.075), half if shape != "box" else r.uniform(0.018, 0.036))
    if shape == "ellipsoid":
        size = (half, r.uniform(0.030, 0.045), half)
    return Trial(shape, tuple(round(float(v), 4) for v in size), float(r.uniform(0.05, 0.20)), float(r.uniform(0.5, 1.0)),
                 float(r.uniform(0.0, 15.0)), float(r.uniform(-10.0, 25.0)), float(r.uniform(-12.0, 12.0)),
                 float(r.uniform(-15.0, 15.0)), float(r.uniform(0.0, 45.0)) if shape == "box" else 0.0,
                 float(r.uniform(0.2, 0.6)))


V2 = Path(__file__).resolve().parents[3] / "assets/grasp_v2/Include"
# Held-out shapes: our printed V2 objects (outer hull) and two solids no search or tuning has seen.
# value: which object axis points off the palm (x), along the hand's width (y) and along the fingers (z).
V2_AXES = {"Cup_D90_D60_H135": (0, 2, 1), "Box_120x60x90": (1, 0, 2), "Eraser_150x65x45": (2, 0, 1),
           "Cylinder_D55_H75": (0, 2, 1)}
UNSEEN = (*V2_AXES, "capsule", "hexagon")


def _hull(shape: str) -> tuple[np.ndarray, tuple[float, float, float]]:
    """Centred vertices of a V2 object in grasp axes, and its half sizes."""
    points = [np.array(m.get("vertex").split(), dtype=float).reshape(-1, 3)
              for m in ET.parse(V2 / f"{shape}.xml").iter("mesh")]
    v = np.vstack(points)[:, list(V2_AXES[shape])]
    v = v - (v.max(0) + v.min(0)) / 2
    return v, tuple(v.max(0))


def draw_unseen(seed: int) -> Trial:
    """Like ``draw``, over UNSEEN. Real sizes for the V2 objects."""
    r = np.random.default_rng(seed)
    shape = UNSEEN[int(r.integers(len(UNSEEN)))]
    like = draw(seed, ("cylinder",))
    size = _hull(shape)[1] if shape in V2_AXES else like.size
    return replace(like, shape=shape, size=tuple(round(float(v), 4) for v in size))


def _cone_vertices(size, taper=0.72, n=28) -> np.ndarray:
    a = np.linspace(0, 2 * np.pi, n, endpoint=False)
    ring = lambda k, y: np.column_stack((k * size[0] * np.cos(a), np.full(n, y), k * size[2] * np.sin(a)))
    return np.vstack((ring(2 * taper / (1 + taper), -size[1]), ring(2 / (1 + taper), size[1])))


def _adder(trial: Trial, pos):
    def add(spec) -> None:
        import mujoco

        g = mujoco.mjtGeom
        yaw, roll = np.radians([trial.yaw_deg, trial.roll_deg]) / 2
        quat = np.zeros(4)
        mujoco.mju_mulQuat(quat, np.array([np.cos(yaw), np.sin(yaw), 0, 0]), np.array([np.cos(roll), 0, np.sin(roll), 0]))
        body = spec.worldbody.add_body(name="object", pos=pos, quat=quat if trial.quat is None else trial.quat)
        body.add_freejoint(name="object")
        x, y, z = trial.size
        common = dict(name="object", mass=trial.mass_kg, friction=[trial.friction, 0.005, 0.0001],
                      rgba=[0.93, 0.62, 0.3, 0.55], solref=[0.01, 1.0], condim=4)
        if trial.shape == "box":
            body.add_geom(type=g.mjGEOM_BOX, size=[x, y, z], **common)
        elif trial.shape == "ellipsoid":
            body.add_geom(type=g.mjGEOM_ELLIPSOID, size=[x, y, z], **common)
        elif trial.shape == "cone":
            spec.add_mesh(name="cone", uservert=_cone_vertices(trial.size).ravel())
            body.add_geom(type=g.mjGEOM_MESH, meshname="cone", **common)
        elif trial.shape in V2_AXES or trial.shape == "hexagon":
            vertices = _hull(trial.shape)[0] if trial.shape in V2_AXES else _cone_vertices(trial.size, 1.0, 6)
            spec.add_mesh(name="hull", uservert=vertices.ravel())
            body.add_geom(type=g.mjGEOM_MESH, meshname="hull", **common)
        elif trial.shape == "capsule":
            body.add_geom(type=g.mjGEOM_CAPSULE, size=[x, y, 0.0], quat=[np.sqrt(0.5), np.sqrt(0.5), 0, 0], **common)
        else:
            body.add_geom(type=g.mjGEOM_CYLINDER, size=[x, y, 0.0], quat=[np.sqrt(0.5), np.sqrt(0.5), 0, 0], **common)

    return add


def _rotate(axis: np.ndarray, deg: float) -> np.ndarray:
    a, (x, y, z) = np.radians(deg), axis / max(float(np.linalg.norm(axis)), 1e-9)
    k = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    return np.eye(3) + np.sin(a) * k + (1 - np.cos(a)) * (k @ k)


def close_more(hand: HumanHand, deg: float) -> HumanHand:
    """The same hand closed further: every finger flexes MCP 0.6, PIP 1, DIP 0.4 x ``deg`` about its own
    curl axis, the thumb turns about its CMC joint toward the mean fingertip by 0.5 x ``deg``."""
    if deg <= 0.0 or hand.nodes is None:
        return hand
    nodes = {n: np.array(p[:3], dtype=float) for n, p in hand.nodes}
    angles = hand.angles.copy()
    for f in ("Index", "Middle", "Ring", "Pinky"):
        chain = [f"{f}/{j}" for j in ("PIP", "IP", "DIP", "TIP")]  # MCP, PIP, DIP joints and the tip
        p = [nodes[n] for n in chain]
        axis = np.cross(p[1] - p[0], p[2] - p[1]) + np.cross(p[2] - p[1], p[3] - p[2])
        for k, (share, name) in enumerate(((0.6, "MCP"), (1.0, "PIP"), (0.4, "DIP"))):
            turn = _rotate(axis, share * deg)
            p[k + 1:] = [p[k] + turn @ (x - p[k]) for x in p[k + 1:]]
            angles[HUMAN_ANGLE_NAMES.index(f"{f}{name}Stretch")] += share * deg
        nodes.update(zip(chain, p))
    base, tip = nodes["Thumb/MCP"], nodes["Thumb/TIP"]
    goal = np.mean([nodes[f"{f}/TIP"] for f in ("Index", "Middle", "Ring")], axis=0)
    a, b = tip - base, goal - base
    apart = np.degrees(np.arccos(np.clip(a @ b / np.linalg.norm(a) / np.linalg.norm(b), -1, 1)))
    amount = min(0.5 * deg, max(apart - 10.0, 0.0))
    turn = _rotate(np.cross(a, b), amount)
    for n in ("Thumb/PIP", "Thumb/DIP", "Thumb/TIP"):
        nodes[n] = base + turn @ (nodes[n] - base)
    angles[HUMAN_ANGLE_NAMES.index("ThumbCMCStretch")] += 0.5 * amount
    out = tuple((n, tuple(nodes[n]) + tuple(p[3:])) for n, p in hand.nodes)
    return HumanHand(angles, np.array([nodes["/".join(KEYPOINT_NODES[k])] for k in KEYPOINT_NAMES]), out)


def from_open(rec, open_hand: HumanHand, seconds: float = 0.6):
    """``rec`` with the hand first opened: ``open_hand`` moved into the palm frame of the first sample and
    blended into it. Recorded closings start from hands of any opening, and an object in front of a half
    closed hand is only pushed away."""
    first, n = rec.hands[0], round(seconds * RETARGET_HZ)
    a, b = human_palm_basis(open_hand), human_palm_basis(first)
    wrist_a, wrist_b = open_hand.point("wrist"), first.point("wrist")
    move = lambda p: wrist_b + b @ (a.T @ (np.asarray(p, dtype=float) - wrist_a))  # noqa: E731
    opened = {name: move(p[:3]) for name, p in open_hand.nodes}
    hands = []
    for w in np.linspace(0.0, 1.0, n, endpoint=False):
        w = w * w * (3.0 - 2.0 * w)
        nodes = {name: (1.0 - w) * opened[name] + w * np.array(p[:3], dtype=float) for name, p in first.nodes}
        hands.append(HumanHand((1.0 - w) * open_hand.angles + w * first.angles,
                               np.array([nodes["/".join(KEYPOINT_NODES[k])] for k in KEYPOINT_NAMES]),
                               tuple((name, tuple(nodes[name]) + tuple(p[3:])) for name, p in first.nodes)))
    t = np.concatenate((np.arange(n) / RETARGET_HZ, np.asarray(rec.t) - rec.t[0] + n / RETARGET_HZ))
    return replace(rec, t=t, hands=hands + list(rec.hands))


class BenchSession(ReplaySession):
    """ReplaySession with the measured motors, one tick of delay and an operator who stops at a force.
    ``at`` is where the operator is on the recorded closing (s), ``more`` how far beyond it (deg)."""

    at, more = 0.0, 0.0

    def __init__(self, rec, operator, method, config=None, extra=None, motor: float = 1.0) -> None:
        super().__init__(rec, operator, method, config, extra=extra)
        use_real_motors(self.model, self.info)
        act = self.info.leap_act
        self.model.actuator_gainprm[act, 0] *= motor
        self.model.actuator_biasprm[act, 1] *= motor
        self.model.actuator_forcerange[act] *= motor
        self._queue = [self.sent.copy()] * DELAY_TICKS

    def _target(self, t: float) -> np.ndarray:
        if hasattr(self.retarget, "feel_current") and hasattr(self, "_queue"):
            at, dof = self.info.leap_qadr, self.model.jnt_dofadr[self.model.actuator_trnid[self.info.leap_act, 0]]
            self.retarget.feel_current(self.sent + self.cfg.urdf_offset_deg - np.degrees(self.data.qpos[at]),
                                       np.degrees(self.data.qvel[dof]))
        self._sample = max(0, int(np.searchsorted(self.rec.t, self.at + 1e-9, side="right")) - 1)
        if hasattr(self.retarget, "feel"):
            self.retarget.feel({p: float(self.tactile.resultant_n(p)[2]) for p in self.tactile.sensors})
        hand = close_more(self.rec.hands[self._sample], self.more)
        self.command = self.retarget(Reading(timestamp=1.0 + t, human=hand))
        return np.degrees(clip_sim_radians(np.radians(self.command)))

    def _apply(self) -> None:
        queue = getattr(self, "_queue", None)
        if queue is None:
            return super()._apply()
        queue.append(self.sent.copy())
        self.data.ctrl[self.info.leap_act] = np.radians(queue.pop(0) + self.cfg.urdf_offset_deg)


def _place(trial: Trial, factory, chain):
    """In front of the hand's first pose, ``gap_mm`` off its nearest link."""
    import mujoco

    mcp = chain.link_position("mcp_joint_2", {})
    pos = np.array([mcp[0] + trial.size[0], mcp[1] + trial.across_mm / 1000, mcp[2] + trial.along_mm / 1000])
    s = factory(pos + [0.25, 0.0, 0.0])
    m, d, geom = s.model, s.data, s.model.geom("object").id
    adr = m.joint("object").qposadr[0]
    hand = [i for i in range(m.ngeom) if i != geom and m.geom_contype[i]]
    for _ in range(60):
        d.qpos[adr:adr + 3] = pos
        mujoco.mj_kinematics(m, d)
        near = min(mujoco.mj_geomDistance(m, d, geom, i, 0.08, None) for i in hand)
        if near >= CLEAR_M + trial.gap_mm / 1000:
            return pos
        pos[0] += CLEAR_M + trial.gap_mm / 1000 - near + 1e-4
    raise RuntimeError("no free place for the object")


def contact_forces(m, d):
    """Object contacts now: (N per sensor, N per other body)."""
    import mujoco

    force, links, wrench = dict.fromkeys(SENSORS, 0.0), {}, np.zeros(6)
    geom, sensors = m.geom("object").id, {m.geom(f"{p}_sensor").id: p for p in SENSORS}
    for i in range(d.ncon):
        c = d.contact[i]
        if geom not in (c.geom1, c.geom2):
            continue
        mujoco.mj_contactForce(m, d, i, wrench)
        other = int(c.geom2 if c.geom1 == geom else c.geom1)
        if other in sensors:
            force[sensors[other]] += abs(wrench[0])
        else:
            name = m.body(m.geom_bodyid[other]).name
            links[name] = links.get(name, 0.0) + abs(wrench[0])
    return force, links


def run(rec, operator, method: str, trial: Trial, placement=None, frames: list | None = None,
        squeeze_n: float = SQUEEZE_N, motor: float = 1.0, more_max: float = MORE_MAX) -> dict:
    """One trial. ``placement``: object position (else in front of REFERENCE's first pose, so it is
    the same for every method). Give recordings that start open (``from_open``).
    ``motor`` scales stiffness and torque limit (how wrong may the measured motor be?).
    ``more_max``: how far the hand closes on after the recording, deg (a tiny value: not at all).
    ``frames``: collects (t, phase, qpos, sensor N) for a video."""
    import mujoco

    chain = load_chain(LEAP_URDF)
    factory = lambda pos: BenchSession(rec, operator, method, extra=_adder(trial, pos), motor=motor)
    if placement is None:
        placement = _place(trial, lambda p: BenchSession(rec, operator, REFERENCE, extra=_adder(trial, p)), chain)
    pos = np.array(placement)
    s = factory(pos)
    m, d = s.model, s.data
    joint = m.joint("object")
    adr, dof = joint.qposadr[0], joint.dofadr[0]
    m.dof_frictionloss[dof:dof + 3] = trial.table_n
    m.dof_frictionloss[dof + 3:dof + 6] = trial.table_n * 0.03
    m.dof_damping[dof:dof + 3], m.dof_damping[dof + 3:dof + 6] = 1.0, 1e-3
    seen, t, stopped, dt, window = [], 0.0, None, 1 / RETARGET_HZ, round(WINDOW_S * RETARGET_HZ)
    while stopped is None or t < stopped + HOLD_S:
        s.tick(t)
        seen.append(contact_forces(m, d))
        if frames is not None and round(t * RETARGET_HZ) % 4 == 0:
            frames.append((t, "close" if stopped is None else "hold", d.qpos.copy(), seen[-1][0]))
        if stopped is None:
            pressed = np.mean([sum(f.values()) + sum(l.values()) for f, l in seen[-5:]])
            if pressed >= squeeze_n or s.more >= more_max:
                stopped = t
            elif s.at < rec.t[-1]:
                s.at += dt
            else:
                s.more += MORE_DPS * dt
        t += dt
    end, seen = t, seen[-window:]
    n = np.array([[f[p] for p in SENSORS] for f, _ in seen])
    on = (n > LOADED_N).mean(0) >= 0.8
    links = {b: float(np.mean([l.get(b, 0.0) for _, l in seen])) for b in {b for _, l in seen for b in l}}
    error = s.sent - (np.degrees(d.qpos[s.info.leap_qadr]) - s.cfg.urdf_offset_deg)
    # Lift-off: only the hand holds it. Commands stay at the held pose, touch-driven ones keep running.
    m.dof_frictionloss[dof:dof + 6] = 0.0
    m.dof_damping[dof:dof + 6] = 0.0

    def pull(seconds, axis=None, sign=1.0, phase="pull"):
        m.opt.gravity[:] = 0.0 if axis is None else 9.81 * sign * np.eye(3)[axis]
        m.body_gravcomp[1:] = 1.0  # the pull acts on the object only
        m.body_gravcomp[m.body("object").id] = 0.0
        for k in range(round(seconds * RETARGET_HZ)):
            for _ in range(round(1 / RETARGET_HZ / m.opt.timestep)):
                mujoco.mj_step(m, d)
            if frames is not None and k % 4 == 0:
                mujoco.mj_forward(m, d)
                frames.append((end, phase, d.qpos.copy(), contact_forces(m, d)[0]))

    pull(LIFT_S, phase="lift")
    start = d.qpos.copy(), d.qvel.copy(), d.act.copy() if m.na else None
    held = []
    for axis in range(3):
        for sign in (1.0, -1.0):
            d.qpos[:], d.qvel[:] = start[0], start[1]
            pull(PULL_S, axis, sign, "pull " + "xyz"[axis] + "+-"[sign < 0])
            moved = 1000 * np.linalg.norm(d.qpos[adr:adr + 3] - start[0][adr:adr + 3])
            turned = np.degrees(2 * np.arccos(np.clip(abs(d.qpos[adr + 3:adr + 7] @ start[0][adr + 3:adr + 7]), 0, 1)))
            held.append(bool(moved < HELD_MM and turned < HELD_DEG))
    tip, pad = on[:4], on[4:]
    return {"method": method, "clip": rec.name, "trial": asdict(trial), "place": pos.tolist(),
            "tips": int(tip.sum()), "pads": int(pad.sum()), "both": int((tip & pad).sum()),
            "fingers": int((tip | pad).sum()), "opposed": bool((tip[0] | pad[0]) and (tip[1:].any() or pad[1:].any())),
            "on": on.tolist(), "force": n.mean(0).round(3).tolist(), "on_n": float(n.mean(0).sum()),
            "off_n": sum(v for b, v in links.items() if b not in PALM_BODIES),
            "palm_n": sum(v for b, v in links.items() if b in PALM_BODIES), "links": links, "held": sum(held),
            "qpos": start[0].tolist(), "command": s.sent.tolist(),
            "more_deg": s.more, "at_s": s.at, "error_deg": error.round(2).tolist()}


def table(rows: list[dict], by=lambda r: r["method"]) -> str:
    out = [f"{'':44s}   n  sens  tips  pads  both  fing  oppo  held | on N off N palm | "
           + " ".join(p.replace("_", ".")[:2] + p[-3:] for p in SENSORS)]
    for key in dict.fromkeys(by(r) for r in rows):
        g = [r for r in rows if by(r) == key]
        mean = lambda k: float(np.mean([r[k] for r in g]))
        out.append(f"{key[:44]:44s} {len(g):3d}  {mean('tips') + mean('pads'):.2f}  {mean('tips'):.2f}  {mean('pads'):.2f}  "
                   f"{mean('both'):.2f}  {mean('fingers'):.2f}  {mean('opposed'):.2f}  {mean('held'):.2f} | {mean('on_n'):4.1f} "
                   f"{mean('off_n'):4.1f} {mean('palm_n'):4.1f} | " + " ".join(f"{v:5.2f}" for v in np.mean([r["on"] for r in g], 0)))
    return "\n".join(out)
