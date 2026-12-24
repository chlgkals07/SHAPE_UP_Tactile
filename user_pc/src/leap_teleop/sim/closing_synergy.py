"""Search the closing synergy of retarget/tactile_map.py in simulation (offline, once per hand).

    MUJOCO_GL=egl PYTHONPATH=src python3 -m leap_teleop.sim.closing_synergy --objective spread --out prior.npz

One closing direction m* for all objects: q(s) = m0 + s (m* - m0). A trial draws a random object
(sim/grasp_bench.draw), ramps s until the hand presses with a drawn force (3-8 N, or s = S_MAX), holds,
then pulls the object along +-x, y, z with its own weight. The cross-entropy method moves a Gaussian over
m* toward the candidates with the best mean score over fresh objects each round.

Objectives (all stop at the same forces):
  hold    held directions / 6                                   the ordinary-synergy control
  oppose  hold + 0.5 x share of grasps with the thumb and a finger loaded, on a sensor or beside it (control)
  contact hold + mean loaded digit links / 12 x 1.5, wherever on the link the object is (control: contact as
          such, not at the sensors)
  touch   hold + mean loaded sensors / 8 x 1.5
  spread  hold + mean over the 8 sensors of sqrt(share of objects that load it) x 1.5
          the root makes a sensor that never touches worth more than one that nearly always does
  cover   spread + 0.5 x share of grasps with a thumb sensor and a finger sensor loaded (the method)
  wrap    cover with the four middle-phalanx sensors worth three times a fingertip
minus 0.02 per N on finger links beside the sensors.

Afterwards the score is sampled around m* and a quadratic is fitted per joint: a joint whose motion costs
no score gets a wide standard deviation (the operator may have it), a critical one a narrow one.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

import numpy as np

from leap_teleop.config import load_manus_leap
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.sim import grasp_bench as gb
from leap_teleop.sim.scene import build_scene, use_real_motors
from leap_teleop.sim.session import USER_PC

OBJECTIVES = ("hold", "oppose", "contact", "touch", "spread", "cover", "wrap")
PAD_WEIGHT = np.array([0.5] * 4 + [1.5] * 4)  # of "wrap", mean 1
DIGIT_LINKS = 12  # three per digit
START = np.array([0.0] * 12 + [30.0, 0.0, 0.0, 0.0])  # m0: open hand, thumb half opposed
LOW = np.array([-15, 0, 0, 0] * 3 + [20, -20, 0, 0], dtype=float)
HIGH = np.array([15, 95, 95, 85] * 3 + [100, 80, 60, 80], dtype=float)
CURL = [1, 2, 5, 6, 9, 10]
S_MAX, CLOSE_S, HOLD_S, PULL_S = 1.3, 0.9, 0.4, 0.4
FORCES_N = (3.0, 8.0)
HELD_MM = 15.0
TRAIN, TEST, TRAIN_OBJECTS = 60_000, 61_000, 120  # object seeds; disjoint from the retargeting bench's
SD_DEG = (2.0, 15.0)


class Closer:
    """One object in front of the open hand; ``trial(q)`` closes toward q and scores the grasp."""

    def __init__(self, seed: int) -> None:
        import mujoco

        self.mj, self.object = mujoco, gb.draw(seed)
        self.stop_n = float(np.random.default_rng(seed).uniform(*FORCES_N))
        self.offset = load_manus_leap(USER_PC / "config/manus_leap.yaml").urdf_offset_deg
        size, mcp = self.object.size, load_chain(LEAP_URDF).link_position("mcp_joint_2", {})
        pos = np.array([mcp[0] + size[0], mcp[1] + self.object.across_mm / 1000, mcp[2] + self.object.along_mm / 1000])
        self.m, self.info = build_scene(hand="v7", extra=gb._adder(self.object, pos))
        use_real_motors(self.m, self.info)
        m, self.d = self.m, mujoco.MjData(self.m)
        limits = np.degrees(m.jnt_range[m.actuator_trnid[self.info.leap_act, 0]]) - self.offset[:, None]
        self.low, self.high = limits.T
        joint, geom = m.joint("object"), m.geom("object").id
        self.adr, self.dof = joint.qposadr[0], joint.dofadr[0]
        hand = [i for i in range(m.ngeom) if i != geom and m.geom_contype[i]]
        d, want = self.d, gb.CLEAR_M + self.object.gap_mm / 1000
        d.qpos[self.info.leap_qadr] = np.radians(START + self.offset)
        for _ in range(60):
            d.qpos[self.adr:self.adr + 3] = pos
            mujoco.mj_kinematics(m, d)
            near = min(mujoco.mj_geomDistance(m, d, geom, i, 0.08, None) for i in hand)
            if near >= want:
                break
            pos[0] += want - near + 1e-4
        self.start, self.gravcomp = d.qpos.copy(), m.body_gravcomp.copy()

    def _free(self, friction: float) -> None:
        m, s = self.m, slice(self.dof, self.dof + 6)
        m.dof_frictionloss[s] = np.array([1.0] * 3 + [0.03] * 3) * friction
        m.dof_damping[s] = np.array([1.0] * 3 + [1e-3] * 3) * (friction > 0)

    def trial(self, q: np.ndarray) -> tuple:
        """(share of held pulls, which of the 8 sensors are loaded, thumb opposed, loaded digit links,
        N on the sensors, N beside them)."""
        mj, m, d = self.mj, self.m, self.d
        mj.mj_resetData(m, d)
        d.qpos[:], m.opt.gravity[:], m.body_gravcomp[:] = self.start, 0.0, self.gravcomp
        self._free(self.object.table_n)
        s, since, on, off, bodies, tick = 0.0, None, [], [], [], round(0.02 / m.opt.timestep)
        while since is None or since < HOLD_S:
            goal = START + s * (q - START)
            d.ctrl[self.info.leap_act] = np.radians(np.clip(goal, self.low, self.high) + self.offset)
            mj.mj_step(m, d, tick)
            force, links = gb.contact_forces(m, d)
            on.append([force[p] for p in gb.SENSORS])
            off.append(sum(v for b, v in links.items() if b not in gb.PALM_BODIES))
            on_link = {b: v for b, v in links.items() if b not in gb.PALM_BODIES}
            for place, v in force.items():
                body = m.body(m.geom_bodyid[m.geom(f"{place}_sensor").id]).name
                on_link[body] = on_link.get(body, 0.0) + v
            bodies.append(on_link)
            if since is None:
                s += 0.02 / CLOSE_S
                if sum(on[-1]) + sum(links.values()) >= self.stop_n or s >= S_MAX:
                    since = 0.0
            else:
                since += 0.02
        on = np.array(on[-10:])
        loaded, held = (on > gb.LOADED_N).mean(0) >= 0.8, 0
        self._free(0.0)
        m.body_gravcomp[1:] = 1.0
        m.body_gravcomp[m.body("object").id] = 0.0
        q0, v0 = d.qpos.copy(), d.qvel.copy()
        for axis in range(3):
            for sign in (1.0, -1.0):
                d.qpos[:], d.qvel[:] = q0, v0
                m.opt.gravity[:] = 9.81 * sign * np.eye(3)[axis]
                mj.mj_step(m, d, round(PULL_S / m.opt.timestep))
                held += 1000 * np.linalg.norm(d.qpos[self.adr:self.adr + 3] - q0[self.adr:self.adr + 3]) < HELD_MM
        mean = {b: np.mean([x.get(b, 0.0) for x in bodies[-10:]]) for x in bodies[-10:] for b in x}
        links = [b for b, v in mean.items() if v > gb.LOADED_N]
        opposed = any(b.startswith("thumb") for b in links) and any(not b.startswith("thumb") for b in links)
        return held / 6.0, loaded, opposed, len(links), float(on.sum(1).mean()), float(np.mean(off[-10:]))


_CLOSERS: dict[int, Closer] = {}


def _trials(job) -> list:
    seed, candidates = job
    if seed not in _CLOSERS:
        _CLOSERS[seed] = Closer(seed)
    return [np.concatenate(([h, on, off, opp, links], loaded)) for h, loaded, opp, links, on, off in map(_CLOSERS[seed].trial, candidates)]


def evaluate(pool, candidates, seeds) -> np.ndarray:
    """(objects, candidates, [held, on N, off N, opposed, links, 8 x loaded])."""
    return np.array(list(pool.map(_trials, [(int(s), np.asarray(candidates)) for s in seeds], chunksize=2)))


def score(result: np.ndarray, objective: str) -> np.ndarray:
    """One score per candidate."""
    mean = result.mean(0)
    out = mean[:, 0] - 0.02 * mean[:, 2]
    if objective == "touch":
        out = out + 1.5 * mean[:, 5:].mean(1)
    elif objective == "oppose":
        out = out + 0.5 * mean[:, 3]
    elif objective == "contact":
        out = out + 1.5 * mean[:, 4] / DIGIT_LINKS
    elif objective in ("spread", "cover", "wrap"):
        out = out + 1.5 * (np.sqrt(mean[:, 5:]) * (PAD_WEIGHT if objective == "wrap" else 1.0)).mean(1)
        if objective != "spread":
            on = result[:, :, 5:].reshape(*result.shape[:2], 2, 4).any(2)  # by digit, thumb first
            out = out + 0.5 * (on[:, :, 0] & on[:, :, 1:].any(2)).mean(0)
    return out


def search(pool, objective: str, rounds: int = 25, population: int = 24, objects: int = 32, seed: int = 0,
           start: np.ndarray | None = None, log=print) -> np.ndarray:
    r = np.random.default_rng(seed)
    mean = np.array([0, 50, 55, 40] * 3 + [60, 25, 35, 45], dtype=float) if start is None else np.array(start)
    sd = np.array([6, 18, 18, 18] * 3 + [18] * 4, dtype=float) * (1.0 if start is None else 0.4)
    for k in range(rounds):
        q = np.clip(mean + sd * r.standard_normal((population, 16)), LOW, HIGH)
        q[0] = mean
        result = evaluate(pool, q, TRAIN + r.choice(TRAIN_OBJECTS, objects, replace=False))
        points = score(result, objective)
        best = np.argsort(-points)[:max(5, population // 4)]
        mean, sd = 0.4 * mean + 0.6 * q[best].mean(0), 0.4 * sd + 0.6 * q[best].std(0) + 0.5
        if k % 5 == 4:
            log(f"{objective} round {k + 1}: score {points[best[0]]:.2f}, sensors {result[:, best[0], 5:].sum(1).mean():.2f}")
    return mean


def tolerance(pool, objective: str, full: np.ndarray, samples: int = 72, objects: int = 24, step_deg: float = 10.0,
              seed: int = 1) -> np.ndarray:
    """Per joint, the deviation (deg) that costs 0.1 of the score, from a quadratic fit around ``full``."""
    r = np.random.default_rng(seed)
    move = r.uniform(-step_deg, step_deg, (samples, 16))
    points = score(evaluate(pool, np.clip(full + move, LOW, HIGH), TRAIN + r.choice(TRAIN_OBJECTS, objects, replace=False)), objective)
    x = np.column_stack((np.ones(samples), move / step_deg, (move / step_deg) ** 2))
    ridge = np.diag([0.0] + [0.5] * 32)
    curve = np.linalg.solve(x.T @ x + ridge, x.T @ points)[17:]
    return np.clip(step_deg * np.sqrt(0.1 / np.maximum(-curve, 1e-3)), *SD_DEG)


def summary(result: np.ndarray) -> str:
    v = result[:, 0].mean(0)
    return (f"held {6 * v[0]:.2f}/6, sensors {v[5:].sum():.2f} (tips {v[5:9].sum():.2f}, pads {v[9:].sum():.2f}), "
            f"opposed {v[3]:.2f}, links {v[4]:.2f}, on {v[1]:.1f} N, beside {v[2]:.1f} N | " + " ".join(f"{n} {x:.2f}" for n, x in zip(gb.SENSORS, v[5:])))


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--objective", choices=OBJECTIVES, default="spread")
    p.add_argument("--rounds", type=int, default=25)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    with ProcessPoolExecutor(a.workers, mp_context=get_context("spawn")) as pool:
        full = search(pool, a.objective, a.rounds, seed=a.seed, log=lambda x: print(x, flush=True))
        sd = tolerance(pool, a.objective, full)
        print("unseen objects:", summary(evaluate(pool, [full], TEST + np.arange(48))))
    a.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez(a.out, full=full, open=START, cov=np.diag(sd**2), objective=a.objective)
    print("m*", full.round().astype(int).tolist(), "\nsd", sd.round().astype(int).tolist())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
