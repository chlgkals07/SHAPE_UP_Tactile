"""Whole-hand grasps with the measured motors: does a retargeter bring tactile sensors to the object?

Differences from glove_grasp.py (kept for its older numbers): motor stiffness, torque limit and delay
are the ones of our hand (scene.use_real_motors), and the object is not held still while the hand
closes. It lies in front of the palm like on a table: dry friction resists it, the hand can push and
centre it. Shape, size, tilt, place, weight and friction are drawn per trial (``draw``) from a seed, and
every method gets the same trials.

One trial: the operator's recorded closing -> hold 0.8 s -> lift-off (table friction off) -> pull with
the object's weight along +-x, y, z, 0.6 s each, from the same state. Measured at the end of the hold:

  tips, pads   sensors that press the object with more than LOADED_N in at least 80 % of the last 0.2 s
  both         fingers (thumb included) whose tip AND pad press
  fingers      fingers that press with any sensor
  opposed      a thumb sensor and a finger sensor press together
  on_n, off_n  contact force on the sensors / on finger and thumb links beside them (palm: palm_n)
  held         pull directions in which the object moved < HELD_MM and turned < HELD_DEG

The object is rigid; the operator is a recording and does not react to it.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np

from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.sim.glove_replay import ReplaySession
from leap_teleop.sim.scene import use_real_motors
from leap_teleop.sim.session import RETARGET_HZ

DIGITS = ("thumb", "index", "middle", "ring")
SENSORS = tuple(f"{d}_{p}" for p in ("tip", "pad") for d in DIGITS)
PALM_BODIES = ("palm_lower", "mcp_joint", "mcp_joint_2", "mcp_joint_3", "thumb_temp_base")
LOADED_N = 0.2  # twice the board's 0.1 N step
HELD_MM, HELD_DEG = 25.0, 45.0
HOLD_S, WINDOW_S, LIFT_S, PULL_S = 0.8, 0.2, 0.3, 0.6
DELAY_TICKS = 1  # command to motor, from the log
CLEAR_M = 0.003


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
        body = spec.worldbody.add_body(name="object", pos=pos, quat=quat)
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
        else:
            body.add_geom(type=g.mjGEOM_CYLINDER, size=[x, y, 0.0], quat=[np.sqrt(0.5), np.sqrt(0.5), 0, 0], **common)

    return add


class BenchSession(ReplaySession):
    """ReplaySession with the measured motors and one tick of delay."""

    def __init__(self, rec, operator, method, config=None, extra=None) -> None:
        super().__init__(rec, operator, method, config, extra=extra)
        use_real_motors(self.model, self.info)
        self._queue = [self.sent.copy()] * DELAY_TICKS

    def _apply(self) -> None:
        queue = getattr(self, "_queue", None)
        if queue is None:
            return super()._apply()
        queue.append(self.sent.copy())
        self.data.ctrl[self.info.leap_act] = np.radians(queue.pop(0) + self.cfg.urdf_offset_deg)


def _place(trial: Trial, factory, chain):
    """In front of the open hand of this method, ``gap_mm`` off its nearest link."""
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


def run(rec, operator, method: str, trial: Trial, placement=None, frames: list | None = None) -> dict:
    """One trial. ``placement``: object position shared by all methods (else from this one's open hand).
    ``frames``: collects (t, phase, qpos, sensor N) for a video."""
    import mujoco

    chain = load_chain(LEAP_URDF)
    factory = lambda pos: BenchSession(rec, operator, method, extra=_adder(trial, pos))
    pos = _place(trial, factory, chain) if placement is None else np.array(placement)
    s = factory(pos)
    m, d = s.model, s.data
    joint = m.joint("object")
    adr, dof = joint.qposadr[0], joint.dofadr[0]
    m.dof_frictionloss[dof:dof + 3] = trial.table_n
    m.dof_frictionloss[dof + 3:dof + 6] = trial.table_n * 0.03
    m.dof_damping[dof:dof + 3], m.dof_damping[dof + 3:dof + 6] = 1.0, 1e-3
    end = float(rec.t[-1]) + HOLD_S
    seen, last = [], None
    for k, t in enumerate(np.arange(0.0, end, 1 / RETARGET_HZ)):
        s.tick(float(t))
        if t > end - WINDOW_S or frames is not None:
            last = contact_forces(m, d)
            if t > end - WINDOW_S:
                seen.append(last)
            if frames is not None and k % 4 == 0:
                frames.append((float(t), "close" if t <= rec.t[-1] else "hold", d.qpos.copy(), last[0]))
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
            "error_deg": error.round(2).tolist()}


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
