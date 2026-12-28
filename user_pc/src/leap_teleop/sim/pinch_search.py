"""Search the pinch paths of retarget/hand_primitives.py in simulation (offline, once per hand), as
sim/closing_synergy.py does for the wrap: which path of the joints holds small objects ON THE SENSORS when the
motors are as weak as ours?

    MUJOCO_GL=egl PYTHONPATH=src python3 -m leap_teleop.sim.pinch_search --pinch index --start paths.npz --out index.npz

A path is two joint postures, at the touch and at FAR_MM of opening, and the straight line between them.
sim/pinch_paths.py gives the start (faces opposed, no physics). One trial: a random block or cylinder lies
between the faces when they are its width + 8 mm apart, a little off and tilted; the path closes to the touch;
hold; six pulls with the object's weight. The cross-entropy method moves a Gaussian over the two postures.

    score = held share + share of trials with every fingertip sensor of the pinch loaded
            - 0.02 per mm that the opening differs from the commanded one at half way and at FAR_MM
            - 0.02 per N beside the sensors
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

import numpy as np

from leap_teleop.config import load_manus_leap
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.retarget.hand_primitives import MODES, PINCHES
from leap_teleop.retarget.manus_leap import PARTNER_SLICE, THUMB
from leap_teleop.sim import grasp_bench as gb
from leap_teleop.sim.pinch_bench import AHEAD_MM, SHIFT_MM, TILT_DEG, _quat
from leap_teleop.sim.pinch_paths import FINGERS, HIGH, LOW, OPENING_MM, faces
from leap_teleop.sim.scene import build_scene, use_real_motors
from leap_teleop.sim.session import USER_PC

FAR_MM, CLOSE_MM_S, HOLD_S, PULL_S = 60.0, 60.0, 0.4, 0.4
TRAIN, TEST, TRAIN_OBJECTS = 70_000, 71_000, 96


def draw(seed: int) -> gb.Trial:
    """A random block or cylinder; the printed test objects of pinch_bench are not among them."""
    r = np.random.default_rng(seed)
    half = float(r.uniform(0.004, 0.027))
    shape = "box" if r.random() < 0.7 else "cylinder"
    size = (half, float(r.uniform(0.012, 0.025)), half if shape == "cylinder" else float(r.uniform(0.008, 0.018)))
    return gb.Trial(shape, size, float(r.uniform(0.03, 0.10)), float(r.uniform(0.5, 1.0)), 0.0,
                    *(float(v) for v in r.uniform(-SHIFT_MM, SHIFT_MM, 2)),
                    *(float(v) for v in r.uniform(-TILT_DEG, TILT_DEG, 2)), float(r.uniform(0.1, 0.3)))


class Pincher:
    def __init__(self, seed: int, name: str) -> None:
        import mujoco

        self.mj, self.object = mujoco, draw(seed)
        self.cfg, self.chain = load_manus_leap(USER_PC / "config/manus_leap.yaml"), load_chain(LEAP_URDF)
        self.fingers = [f for f, v in zip(FINGERS, MODES[PINCHES[name]]) if v]
        self.need = [gb.SENSORS.index(f"{d}_tip") for d in ("thumb", *self.fingers)]
        self.m, self.info = build_scene(hand="v7", extra=gb._adder(self.object, [0.3, 0.0, 0.1]))
        use_real_motors(self.m, self.info)
        self.d = mujoco.MjData(self.m)
        joint = self.m.joint("object")
        self.adr, self.dof = joint.qposadr[0], joint.dofadr[0]
        self.gravcomp = self.m.body_gravcomp.copy()
        limits = np.degrees(self.m.jnt_range[self.m.actuator_trnid[self.info.leap_act, 0]])
        self.low, self.high = (limits - self.cfg.urdf_offset_deg[:, None]).T

    def gap(self, q):
        """(opening mm, middle point, unit vector from finger to thumb) of a command."""
        f = faces(self.cfg, self.chain, q, (*self.fingers, "thumb"))
        a, b = np.mean([f[k][0] for k in self.fingers], axis=0), f["thumb"][0]
        # Signed: past the touch the thumb's face is behind the finger's.
        normal = np.sum([f[k][1] for k in self.fingers], axis=0)
        length = float(np.linalg.norm(b - a))
        return 1000.0 * length * np.sign((b - a) @ normal), (a + b) / 2, (b - a) / max(length, 1e-6)

    def _free(self, friction: float) -> None:
        s = slice(self.dof, self.dof + 6)
        self.m.dof_frictionloss[s] = np.array([1.0] * 3 + [0.03] * 3) * friction
        self.m.dof_damping[s] = np.array([1.0] * 3 + [1e-3] * 3) * (friction > 0)

    def trial(self, touch: np.ndarray, far: np.ndarray) -> list[float]:
        """[held share, all sensors loaded, N on, N beside, opening error mm]"""
        mj, m, d, o = self.mj, self.m, self.d, self.object
        at = lambda a: np.clip(touch + a / FAR_MM * (far - touch), self.low, self.high)  # noqa: E731
        error = (abs(self.gap(at(FAR_MM))[0] - FAR_MM) + abs(self.gap(at(FAR_MM / 2))[0] - FAR_MM / 2)) / 2
        width = 2000.0 * o.size[0] + AHEAD_MM
        openings = np.linspace(100.0, 0.0, 41)
        gaps = np.array([self.gap(at(a))[0] for a in openings])
        inside = np.flatnonzero(gaps <= width)
        if not len(inside) or inside[0] == 0:
            return [0.0, 0.0, 0.0, 0.0, error]
        a0 = float(openings[inside[0]])
        _, middle, x = self.gap(at(a0))
        y = np.cross([0.0, 0.0, 1.0], x)
        y /= max(np.linalg.norm(y), 1e-6)
        base = np.column_stack((x, y, np.cross(x, y)))
        turn = gb._rotate(np.array([0.0, 1.0, 0.0]), o.yaw_deg) @ gb._rotate(np.array([0.0, 0.0, 1.0]), o.roll_deg)
        mj.mj_resetData(m, d)
        m.opt.gravity[:], m.body_gravcomp[:] = 0.0, self.gravcomp
        d.qpos[self.info.leap_qadr] = np.radians(at(a0) + self.cfg.urdf_offset_deg)
        d.qpos[self.adr:self.adr + 3] = middle + base[:, 1:] @ (np.array([o.along_mm, o.across_mm]) / 1000)
        d.qpos[self.adr + 3:self.adr + 7] = _quat(base @ turn)
        self._free(o.table_n)
        on, off, tick = [], [], round(0.02 / m.opt.timestep)
        for k in range(round((a0 / CLOSE_MM_S + HOLD_S) / 0.02)):
            d.ctrl[self.info.leap_act] = np.radians(at(max(a0 - CLOSE_MM_S * 0.02 * k, 0.0)) + self.cfg.urdf_offset_deg)
            mj.mj_step(m, d, tick)
            force, links = gb.contact_forces(m, d)
            on.append([force[p] for p in gb.SENSORS])
            off.append(sum(links.values()))
        on = np.array(on[-10:])
        loaded = (on > gb.LOADED_N).mean(0) >= 0.8
        self._free(0.0)
        m.body_gravcomp[1:] = 1.0
        m.body_gravcomp[m.body("object").id] = 0.0
        q0, v0, held = d.qpos.copy(), d.qvel.copy(), 0
        for axis in range(3):
            for sign in (1.0, -1.0):
                d.qpos[:], d.qvel[:] = q0, v0
                m.opt.gravity[:] = 9.81 * sign * np.eye(3)[axis]
                mj.mj_step(m, d, round(PULL_S / m.opt.timestep))
                moved = 1000 * np.linalg.norm(d.qpos[self.adr:self.adr + 3] - q0[self.adr:self.adr + 3])
                held += moved < 15.0
        return [held / 6.0, float(loaded[self.need].all()), float(on.sum(1).mean()), float(np.mean(off[-10:])), error]


_CACHE: dict[tuple, Pincher] = {}


def _trials(job):
    seed, name, candidates = job
    if (seed, name) not in _CACHE:
        _CACHE[seed, name] = Pincher(seed, name)
    return [_CACHE[seed, name].trial(*c) for c in candidates]


def evaluate(pool, name, candidates, seeds) -> np.ndarray:
    """(objects, candidates, 5)"""
    return np.array(list(pool.map(_trials, [(int(s), name, candidates) for s in seeds], chunksize=2)))


def score(result: np.ndarray) -> np.ndarray:
    held, sensed, _, off, error = result.mean(0).T
    return held + sensed - 0.02 * off - 0.02 * error


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--pinch", choices=PINCHES, required=True)
    p.add_argument("--start", type=Path, required=True, help="paths of sim/pinch_paths.py")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--rounds", type=int, default=16)
    p.add_argument("--population", type=int, default=20)
    p.add_argument("--objects", type=int, default=24)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--workers", type=int, default=2)
    a = p.parse_args()
    fingers = [f for f, v in zip(FINGERS, MODES[PINCHES[a.pinch]]) if v]
    index = np.concatenate([np.arange(PARTNER_SLICE[f].start, PARTNER_SLICE[f].stop) for f in fingers] + [np.arange(12, 16)])
    low = np.concatenate([LOW["finger"]] * len(fingers) + [LOW["thumb"]])
    high = np.concatenate([HIGH["finger"]] * len(fingers) + [HIGH["thumb"]])
    with np.load(a.start) as f:
        start = np.stack([f[a.pinch][0], f[a.pinch][list(OPENING_MM).index(FAR_MM)]])

    def full(x):  # two postures x used joints -> two 16-joint postures
        q = np.zeros((2, 16))
        q[:, index] = np.clip(np.reshape(x, (2, -1)), low, high)
        if len(fingers) == 2:  # both fingers bend together
            q[:, 1:4] = q[:, 5:8] = (q[:, 1:4] + q[:, 5:8]) / 2
        return q

    r, mean = np.random.default_rng(a.seed), start[:, index].ravel()
    sd = np.full(mean.size, 9.0)
    with ProcessPoolExecutor(a.workers, mp_context=get_context("spawn")) as pool:
        test = TEST + np.arange(48)
        report = lambda q: "held {:.2f} sensed {:.2f} on {:.1f} N beside {:.1f} N opening error {:.0f} mm".format(  # noqa: E731
            *evaluate(pool, a.pinch, [full(q)], test)[:, 0].mean(0))
        print(a.pinch, "start, unseen objects:", report(mean), flush=True)
        for k in range(a.rounds):
            x = mean + sd * r.standard_normal((a.population, mean.size))
            x[0] = mean
            points = score(evaluate(pool, a.pinch, [full(v) for v in x], TRAIN + r.choice(TRAIN_OBJECTS, a.objects, replace=False)))
            best = np.argsort(-points)[:5]
            mean, sd = 0.4 * mean + 0.6 * x[best].mean(0), 0.4 * sd + 0.6 * x[best].std(0) + 0.3
            if k % 4 == 3:
                print(a.pinch, "round", k + 1, "best", points[best[0]].round(2), flush=True)
        print(a.pinch, "found, unseen objects:", report(mean), flush=True)
    touch, far = full(mean)
    print(touch[index].round().astype(int).tolist(), far[index].round().astype(int).tolist())
    np.savez(a.out, path=np.array([np.clip(touch + o / FAR_MM * (far - touch), -20, 110) for o in OPENING_MM]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
