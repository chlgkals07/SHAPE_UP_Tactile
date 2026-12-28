"""Search the top grasp of retarget/hand_primitives.py in simulation (offline, once per hand).

    MUJOCO_GL=egl PYTHONPATH=src python3 -m leap_teleop.sim.top_grasp_search --minutes 10 --out top.npz

The palm looks down on a standing object (a cup), the fingers and the thumb stand around it in a circle and
close together. One way for all objects, with one number s:

    open hand (s = 0) -> ready: a wide claw to come down over the object with (READY_S) -> closed (s = 1)

A trial draws an object that stands under the palm (``draw``: round, tapered both ways, square or hexagonal,
50-95 mm wide), puts the ready hand over it with an error of the operator's arm, closes until the hand presses
with a drawn force, holds, takes the table away and carries the object: straight, and pushed to each side with
SWAY of its weight. Where the hand should be over the object is searched along with the postures.

    score = carried share + 1.5 x mean over the sensors of sqrt(share of objects that load it), tips x 3
            + 0.5 x thumb sensor and at least two finger sensors loaded - 0.02 per N beside the sensors
            - 0.8 x how far index and ring turn their sensors away from the object's axis (1 = 60 deg), 0.2 x the others
            - share of objects the ready hand cannot come down over, and by how many cm
"""

from __future__ import annotations

import argparse
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path

import numpy as np

from leap_teleop.config import load_manus_leap
from leap_teleop.sim import grasp_bench as gb
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.sim.closing_synergy import START
from leap_teleop.sim.pinch_paths import faces
from leap_teleop.sim.scene import build_scene, use_real_motors
from leap_teleop.sim.session import USER_PC

READY_S, S_MAX = 0.5, 1.3  # closed further, the fingertips of an empty hand pass each other and hit the thumb
GRID = np.linspace(0.0, S_MAX, 27)
SIDE_MAX = 58.0  # deg; the joint ends at 60
CLOSE_S, HOLD_S, CARRY_S, SWAY = 0.9, 0.4, 0.4, 0.4
FORCES_N, HELD_MM, HELD_DEG = (7.0, 12.0), 15.0, 25.0
TIP_WEIGHT = np.array([1.5] * 4 + [0.5] * 4)  # mean 1; the side of a cup meets the fingertips first
TRAIN, TEST, OBJECTS = 70_000, 71_000, 60  # object seeds
SHAPES = ("cylinder", "cone", "cone_down", "box", "hexagon")
# Numbers searched: ready = spread of index, middle, ring, then MCP, PIP, DIP of all three, thumb x 4; closed = the
# 16 joints; the object's rim off the palm (mm), its axis along and across the hand (mm). Each finger is on its
# own because the thumb does not stand opposite the middle finger: the circle is not symmetric about it.
# Index and ring spread out, stay flat in the first joint and bend in the middle one, as a human hand does around
# something round: inverse kinematics puts them 60 deg around the cup from the middle finger, facing its axis within
# 5 deg. Turned inward instead they also touch, but next to the middle finger and with their sensors past the cup.
FIRST = np.array([-47, 0, 45, 3, 38, 20, 91, 7, -22, 3,  -54, 15, 96, 15, -1, 42, 23, 45, 54, 15, 96, 15, 108, 5, -10, 38,
                  80, 95, 5], dtype=float)
SPREAD = np.array([8, 6, 8, 10, 12, 12, 12, 10, 12, 12,  *[10, 12, 14, 14] * 3, 10, 12, 14, 14,  7, 8, 8], dtype=float)
LOW = np.array([-58, -25, -58, 0, 0, 0, 20, -20, -40, -30,  *[-58, -15, 0, -10] * 3, 20, -20, -40, -30,  60, 90, -15], dtype=float)
HIGH = np.array([58, 25, 58, 95, 95, 85, 110, 80, 60, 80,  *[58, 100, 105, 85] * 3, 110, 80, 80, 80,  100, 150, 40], dtype=float)


RING = np.zeros(29)  # second stage: the ring finger, which comes last, and the hand's place
RING[[2, 18, 19, 20, 21, 27, 28]] = 10, 16, 16, 18, 18, 6, 8


@dataclass(frozen=True)
class Standing:
    shape: str
    half_mm: float  # half width at mid height
    height_mm: float
    mass_kg: float
    friction: float
    yaw_deg: float  # about its own axis
    error_mm: tuple[float, float, float]  # the arm: depth, along, across
    stop_n: float


def draw(seed: int) -> Standing:
    r = np.random.default_rng(seed)
    shape = SHAPES[int(r.integers(len(SHAPES)))]
    half = r.uniform(25.0, 47.5) if shape != "box" else r.uniform(23.0, 36.0)
    return Standing(shape, float(half), float(r.uniform(75.0, 140.0)), float(r.uniform(0.05, 0.25)),
                    float(r.uniform(0.5, 1.0)), float(r.uniform(-45.0, 45.0)),
                    tuple(float(v) for v in r.uniform(-1, 1, 3) * (8.0, 10.0, 10.0)), float(r.uniform(*FORCES_N)))


def adder(o: Standing, pos=(0.3, 0.0, 0.12)):
    """The object with its axis along the palm normal (x), the rim toward the palm."""
    def add(spec) -> None:
        body = spec.worldbody.add_body(name="object", pos=pos)
        body.add_freejoint(name="object")
        common = dict(name="object", mass=o.mass_kg, friction=[o.friction, 0.005, 0.0001],
                      rgba=[0.93, 0.62, 0.3, 0.55], solref=[0.01, 1.0], condim=4)
        import mujoco

        n = {"box": 4, "hexagon": 6}.get(o.shape, 36)
        a = np.arange(n) * 2 * np.pi / n + np.radians(o.yaw_deg)
        r = o.half_mm / 1000 / (np.cos(np.pi / n) if n < 36 else 1.0)
        lean = {"cone": 0.12, "cone_down": -0.08}.get(o.shape, 0.0)  # cone: the rim is wider, as a cup
        ring = lambda x, k: np.column_stack((np.full(n, x), k * r * np.cos(a), k * r * np.sin(a)))  # noqa: E731
        h = o.height_mm / 2000
        spec.add_mesh(name="standing", uservert=np.vstack((ring(-h, 1 + lean), ring(h, 1 - lean))).ravel())
        body.add_geom(type=mujoco.mjtGeom.mjGEOM_MESH, meshname="standing", **common)

    return add


def postures(p: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(ready, closed) commands (16, deg) and the place of the object (3, mm)."""
    ready = np.concatenate([[side, *p[3:6]] for side in p[:3]] + [p[6:10]])
    return ready, p[10:26], p[26:29]


def way(ready: np.ndarray, closed: np.ndarray, s: float) -> np.ndarray:
    if s <= READY_S:
        start = np.concatenate((START[:12], ready[12:]))  # thumb turned and fingers spread from the beginning
        start[[0, 4, 8]] = ready[[0, 4, 8]]
        return start + s / READY_S * (ready - start)
    q = ready + (s - READY_S) / (1.0 - READY_S) * (closed - ready)
    q[[0, 8]] = np.clip(q[[0, 8]], -SIDE_MAX, SIDE_MAX)
    return q


class TopCloser:
    def __init__(self, o: Standing) -> None:
        import mujoco

        self.mj, self.o = mujoco, o
        self.cfg, self.chain = load_manus_leap(USER_PC / "config/manus_leap.yaml"), load_chain(LEAP_URDF)
        self.offset = self.cfg.urdf_offset_deg
        self.m, self.info = build_scene(hand="v7", extra=adder(o))
        use_real_motors(self.m, self.info)
        m, self.d = self.m, mujoco.MjData(self.m)
        limits = np.degrees(m.jnt_range[m.actuator_trnid[self.info.leap_act, 0]]) - self.offset[:, None]
        self.low, self.high = limits.T
        joint, self.geom = m.joint("object"), m.geom("object").id
        self.adr, self.dof = joint.qposadr[0], joint.dofadr[0]
        root = lambda g: m.body(m.body_rootid[m.geom_bodyid[g]]).name  # noqa: E731
        self.hand = [g for g in range(m.ngeom) if g != self.geom and m.geom_contype[g] and not root(g).startswith("human")]
        self.gravcomp = m.body_gravcomp.copy()
        self.centre = m.geom_pos[self.geom].copy()  # MuJoCo moves a mesh to its centre of mass

    def _table(self, on: bool) -> None:
        m, w = self.m, self.o.mass_kg * 9.81
        s = slice(self.dof, self.dof + 6)
        tip = w * self.o.half_mm / 1000  # what it takes to tip a standing object over
        m.dof_frictionloss[s] = np.array([20.0, 0.4 * w, 0.4 * w, 0.3 * tip, tip, tip]) * on
        m.dof_damping[s] = np.array([1.0] * 3 + [1e-3] * 3) * on

    def put(self, ready: np.ndarray, place_mm: np.ndarray) -> float:
        """The ready hand over the object; returns the room between them (m, negative: it does not fit)."""
        mj, m, d = self.mj, self.m, self.d
        mj.mj_resetData(m, d)
        depth, along, across = (place_mm + self.o.error_mm) / 1000
        d.qpos[self.info.leap_qadr] = np.radians(np.clip(ready, self.low, self.high) + self.offset)
        d.qpos[self.adr:self.adr + 3] = depth + self.o.height_mm / 2000, across, along
        mj.mj_forward(m, d)
        return min(mj.mj_geomDistance(m, d, self.geom, g, 0.05, None) for g in self.hand)

    def turned_away(self) -> np.ndarray:
        """Angle (deg) between each fingertip sensor and the way to the object's axis, seen along the axis."""
        q = np.degrees(self.d.qpos[self.info.leap_qadr]) - self.offset
        axis, out = self.d.geom_xpos[self.geom][1:], []
        for centre, normal in faces(self.cfg, self.chain, q, gb.DIGITS).values():
            a, b = axis - centre[1:], normal[1:]
            out.append(np.degrees(np.arccos(np.clip(a @ b / max(np.linalg.norm(a) * np.linalg.norm(b), 1e-9), -1, 1))))
        return np.array(out)

    def trial(self, command, place_mm, s0: float = READY_S, frames: list | None = None) -> dict:
        """``command(s)``: the hand (deg) at closing ``s``."""
        mj, m, d = self.mj, self.m, self.d
        room = self.put(command(s0), place_mm)
        out = {"room_mm": 1000 * room, "carried": 0.0, "loaded": np.zeros(8, bool), "beside_n": 0.0, "on_n": 0.0, "s": s0,
               "away": np.full(4, 90.0)}
        if room < 0.0:
            return out
        m.opt.gravity[:], m.body_gravcomp[:] = 0.0, self.gravcomp
        self._table(True)
        s, since, on, beside, tick = s0, None, [], [], round(0.02 / m.opt.timestep)

        def film(phase):
            if frames is not None:
                frames.append((phase, d.qpos.copy(), gb.contact_forces(m, d)[0]))

        while since is None or since < HOLD_S:
            d.ctrl[self.info.leap_act] = np.radians(np.clip(command(s), self.low, self.high) + self.offset)
            mj.mj_step(m, d, tick)
            force, links = gb.contact_forces(m, d)
            on.append([force[p] for p in gb.SENSORS])
            beside.append(sum(links.values()))
            film("close" if since is None else "hold")
            if since is None:
                s += 0.02 / CLOSE_S
                if sum(on[-1]) + beside[-1] >= self.o.stop_n or s >= S_MAX:
                    since = 0.0
            else:
                since += 0.02
        last, out["away"] = np.array(on[-10:]), self.turned_away()
        self._table(False)
        m.body_gravcomp[1:] = 1.0
        m.body_gravcomp[m.body("object").id] = 0.0
        at = slice(self.adr, self.adr + 3)
        q0, v0, held = d.qpos.copy(), d.qvel.copy(), []
        for side in (np.zeros(3), *(SWAY * sign * np.eye(3)[k] for k in (1, 2) for sign in (1, -1))):
            d.qpos[:], d.qvel[:] = q0, v0
            m.opt.gravity[:] = 9.81 * (np.array([1.0, 0.0, 0.0]) + side)
            for _ in range(round(CARRY_S / 0.02)):
                mj.mj_step(m, d, tick)
                film("carry")
            a, b = q0[self.adr + 3:self.adr + 7], d.qpos[self.adr + 3:self.adr + 7]
            turned = np.degrees(2 * np.arccos(np.clip(abs(a @ b), 0, 1)))
            held.append(1000 * np.linalg.norm(d.qpos[at] - q0[at]) < HELD_MM and turned < HELD_DEG)
        out.update(carried=float(np.mean(held)), lifted=bool(held[0]), loaded=(last > gb.LOADED_N).mean(0) >= 0.8,
                   beside_n=float(np.mean(beside[-10:])), on_n=float(last.sum(1).mean()), s=s)
        return out


_CLOSERS: dict[int, TopCloser] = {}


def _trials(job) -> list:
    seed, candidates = job
    if seed not in _CLOSERS:
        _CLOSERS[seed] = TopCloser(draw(seed))
    out = []
    for p in candidates:
        ready, closed, place = postures(p)
        r = _CLOSERS[seed].trial(lambda s: way(ready, closed, s), place)  # noqa: B023
        out.append(np.concatenate(([r["carried"], min(max(-r["room_mm"], 0.0) / 10.0, 2.0) + (r["room_mm"] < 0), r["beside_n"], r["on_n"], r["s"]], r["loaded"], r["away"])))
    return out


def evaluate(pool, candidates, seeds) -> np.ndarray:
    """(objects, candidates, [carried, does not fit (0; 1 + cm too tight), N beside, N on, s, 8 x loaded, 4 x deg turned away])."""
    return np.array(list(pool.map(_trials, [(int(s), np.asarray(candidates)) for s in seeds])))


def score(result: np.ndarray) -> np.ndarray:
    mean, on = result.mean(0), result[:, :, 5:13].reshape(*result.shape[:2], 2, 4).any(2)  # digits, thumb first
    return (mean[:, 0] + 1.5 * (np.sqrt(mean[:, 5:13]) * TIP_WEIGHT).mean(1)
            + 0.5 * (on[:, :, 0] & (on[:, :, 1:].sum(2) >= 2)).mean(0) - 0.02 * mean[:, 2] - mean[:, 1]
            - (mean[:, 13:] @ np.array([0.1, 0.4, 0.1, 0.4])) / 60.0)


def search(pool, minutes: float, seed: int = 0, population: int = 24, objects: int = 20, first=FIRST, spread=SPREAD,
           log=print) -> np.ndarray:
    """Cross-entropy method; numbers with ``spread`` 0 stay as they are."""
    r, mean, sd, start, k = np.random.default_rng(seed), first.copy(), spread.copy(), time.monotonic(), 0
    while time.monotonic() - start < 60.0 * minutes:
        q = np.clip(mean + sd * r.standard_normal((population, len(mean))), LOW, HIGH)
        q[0] = mean
        result = evaluate(pool, q, TRAIN + r.choice(OBJECTS, objects, replace=False))
        points = score(result)
        best = np.argsort(-points)[:6]
        mean, sd, k = 0.4 * mean + 0.6 * q[best].mean(0), 0.4 * sd + 0.6 * q[best].std(0) + 0.4 * (spread > 0), k + 1
        if k % 5 == 1:
            log(f"{time.monotonic() - start:4.0f} s, round {k}: score {points[0]:.2f} (mean), {points[best[0]]:.2f} (best) | {summary(result[:, :1])}")
    return mean


def summary(result: np.ndarray) -> str:
    v, on = result[:, 0].mean(0), result[:, 0, 5:13].reshape(-1, 2, 4).any(1)
    return (f"carried {v[0]:.0%}, does not fit {(result[:, 0, 1] > 0).mean():.0%}, sensors {v[5:13].sum():.2f}, thumb + 2 fingers "
            f"{(on[:, 0] & (on[:, 1:].sum(1) >= 2)).mean():.0%}, on {v[3]:.1f} N, beside {v[2]:.1f} N, s {v[4]:.2f} | "
            + " ".join(f"{n} {x:.2f}" for n, x in zip(gb.SENSORS, v[5:13]))
            + f" | turned away {v[13:].round().astype(int).tolist()} deg")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--minutes", type=float, default=10.0)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--workers", type=int, default=5)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    with ProcessPoolExecutor(a.workers, mp_context=get_context("spawn")) as pool:
        log = lambda x: print(x, flush=True)  # noqa: E731
        best = search(pool, 0.7 * a.minutes, a.seed, log=log)
        best = search(pool, 0.3 * a.minutes, a.seed, first=best, spread=RING, log=log)
        print("unseen objects:", summary(evaluate(pool, [best], TEST + np.arange(60))))
    ready, closed, place = postures(best)
    np.savez(a.out, numbers=best, top_s=GRID, top=np.array([way(ready, closed, s) for s in GRID]), top_place_mm=place,
             top_ready_s=READY_S)
    print("ready", ready.round().astype(int).tolist(), "\nclosed", closed.round().astype(int).tolist(), "\nplace", place.round(1).tolist())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
