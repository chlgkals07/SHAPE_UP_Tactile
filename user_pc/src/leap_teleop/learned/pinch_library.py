"""Robot pinches whose two tip sensors are really loaded in physics (for learned/train_geort.py).

    PYTHONPATH=src python3 -m leap_teleop.learned.pinch_library --out learned_out/pinches.npz

A kinematic contact proxy says where the sensor domes meet but not whether pressing loads them
(docs/simulation/learned_retarget_design.md, 10). So: random thumb + finger poses are moved on the
GPU until the domes touch squarely, pressed a few mm, and then *executed* in MuJoCo; only commands
that end with both sensors over LOADED_N, also with every joint off by ~3 deg, are kept. The result is a wide set, not one pose per
finger; the same file can be filled from real tactile recordings (command, both Fz).
"""

from __future__ import annotations

import argparse
import os
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

import numpy as np

from leap_teleop.learned.features import FINGERS

LOADED_N = 0.5
KINDS = {"index": [0], "middle": [1], "ring": [2], "tripod": [0, 1]}  # fingers on the thumb
PRESS_MM = 7.0
JITTER_DEG, TRIES, MIN_HELD = 3.0, 4, 3  # keep pinches that survive the map's own error
_S: dict = {}


def candidates(cfg, lower, upper, n: int, device: str, seed: int = 0, press: bool = True):
    """(q (m, 16) deg, finger (m,)): commands pressed PRESS_MM into a square dome contact
    (``press`` False: where the domes just touch)."""
    import torch

    from leap_teleop.learned import train as T

    torch.manual_seed(seed)
    geo = T.Geometry(cfg, device)
    lo, hi = (torch.tensor(v, dtype=torch.float32, device=device) for v in (lower, upper))
    relu = torch.nn.functional.relu
    qs, fs = [], []
    for kind, (name, used) in enumerate(KINDS.items()):
        rand = lambda a, b: a + (b - a) * torch.rand(n, device=device)  # noqa: E731
        q = torch.zeros(n, 16, device=device)
        for j in range(3):  # the other fingers: anything from open to half closed
            q[:, 4 * j + 1], q[:, 4 * j + 2], q[:, 4 * j + 3] = rand(0, 50), rand(0, 60), rand(0, 30)
        for k in used:
            q[:, 4 * k], q[:, 4 * k + 1] = rand(-15, 15), rand(20, 85)
            q[:, 4 * k + 2], q[:, 4 * k + 3] = rand(5, 85), rand(-10, 40)
        q[:, 12], q[:, 13], q[:, 14], q[:, 15] = rand(60, 108), rand(-5, 25), rand(-15, 40), rand(-5, 60)
        start, free = q.clone(), torch.zeros(16, device=device)
        for k in used:
            free[4 * k:4 * k + 4] = 1.0
        free[12:] = 1.0
        d = torch.zeros_like(q, requires_grad=True)
        opt = torch.optim.Adam([d], lr=1.5)
        for step in range(260 if press else 200):
            q = (start + free * d).clamp(lo, hi)
            gap, off, _, poses, cos = T.pinch_terms(geo, q, with_cos=True)
            pressing = step >= 200
            loss = ((gap[:, used] - (-PRESS_MM if pressing else T.TOUCH_MM)) ** 2).clamp(max=900.0).sum(-1)
            if not pressing:
                margin = T.first_contact(geo, poses, gap)[:, used]
                loss = loss + 60.0 * relu(0.75 - cos[:, used]).pow(2).sum((-1, -2)) \
                    + (relu(off[:, used] - 2.5) ** 2).sum(-1) \
                    + (relu(1.5 - margin).clamp(max=8.0) ** 2).sum(-1) + 0.002 * (d ** 2).sum(-1)
            else:
                loss = loss + 0.05 * ((q - touch) ** 2).sum(-1)  # noqa: F821  press with little motion
            opt.zero_grad()
            loss.sum().backward()
            opt.step()
            if step == 199:
                touch = (start + free * d).clamp(lo, hi).detach()
                good = ((gap[:, used] - T.TOUCH_MM).abs().amax(-1) < 1.0) & (margin.amin(-1) > 0.5) \
                    & (cos[:, used].amin((-1, -2)) > (0.6 if len(used) == 1 else 0.5))
        q = ((start + free * d).clamp(lo, hi).detach() if press else touch)[good]
        qs.append(q.cpu().numpy())
        fs.append(np.full(len(q), kind))
        print(f"[pinches] {name}: {len(q)} of {n} touch squarely", flush=True)
    return np.concatenate(qs), np.concatenate(fs)


def _execute(args):
    """Close from 25 deg open to the command as the 50 Hz loop would; mean Fz of the thumb
    and of the (weakest) finger."""
    from leap_teleop.sim.session import TeleopSession

    if not _S:
        _S["s"] = TeleopSession("affine", hand="v7")
    s, out = _S["s"], []
    m, d, info = s.model, s.data, s.info
    dt = m.opt.timestep
    for q, k in zip(*args):
        away = q.copy()
        used = list(KINDS.values())[k]
        for j in used:
            away[4 * j + 1] -= 25.0
        away[14] -= 20.0
        s.mj.mj_resetData(m, d)
        d.qpos[info.leap_qadr] = d.ctrl[info.leap_act] = np.radians(away + s.cfg.urdf_offset_deg)
        n, fz = int(0.6 / dt), []
        for i in range(n):
            a = min(1.0, i / (0.55 * n))
            d.ctrl[info.leap_act] = np.radians(away + a * (q - away) + s.cfg.urdf_offset_deg)
            s.mj.mj_step(m, d)
            if i > 0.85 * n and i % 5 == 0:
                s.mj.mj_forward(m, d)
                s.tactile.update(d)
                fz.append([s.tactile.resultant_n("thumb_tip")[2],
                           min(s.tactile.resultant_n(f"{FINGERS[j]}_tip")[2] for j in used)])
        out.append(np.mean(fz, 0))
    return np.array(out)


def main(argv=None) -> int:
    from leap_teleop.config import load_manus_leap, load_postures
    from leap_teleop.kinematics import load_chain
    from leap_teleop.retarget.geort_map import GeoRTMapRetargeter
    from leap_teleop.sim.scene import HANDS
    from leap_teleop.sim.session import USER_PC

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", type=Path, default=Path("learned_out/pinches.npz"))
    p.add_argument("--n", type=int, default=2048, help="random starts per finger")
    p.add_argument("--max-run", type=int, default=1500, help="commands executed in physics per finger")
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--device", default="cuda")
    a = p.parse_args(argv)
    from leap_teleop.config import ManusCalibration

    cfg = load_manus_leap(USER_PC / "config/manus_leap.yaml")
    limits = GeoRTMapRetargeter(cfg, ManusCalibration(np.zeros(20), np.full(20, 60.0), 1.5),
                                load_postures(USER_PC / "config/postures.yaml")[1], load_chain(HANDS["v7"]))
    q, f = candidates(cfg, limits.q_lower, limits.q_upper, a.n, a.device)
    keep = np.concatenate([np.flatnonzero(f == k)[:a.max_run] for k in range(len(KINDS))])
    q, f = q[keep], f[keep]
    os.environ["OMP_NUM_THREADS"] = "1"
    rng = np.random.default_rng(0)
    with ProcessPoolExecutor(a.workers, mp_context=get_context("spawn")) as ex:
        def run(q, f):
            fz, parts = np.zeros((len(q), 2)), np.array_split(rng.permutation(len(q)), a.workers * 4)
            for idx, r in zip(parts, ex.map(_execute, [(q[i], f[i]) for i in parts])):
                fz[idx] = r
            return fz

        fz = run(q, f)
        good = (fz > LOADED_N).all(1)
        print(f"[pinches] {good.sum()} of {len(q)} load both sensors as commanded", flush=True)
        q, f, fz = q[good], f[good], fz[good]
        tries = np.repeat(q, TRIES, 0) + rng.normal(0.0, JITTER_DEG, (len(q) * TRIES, 16))
        held = (run(tries, np.repeat(f, TRIES)) > LOADED_N).all(1).reshape(-1, TRIES)
    print(f"[pinches] with {JITTER_DEG:g} deg of joint error {held.mean():.0%} still do", flush=True)
    good = held.sum(1) >= MIN_HELD
    for k, name in enumerate(KINDS):
        g = good & (f == k)
        print(f"[pinches] {name}: {g.sum()} of {(f == k).sum()} are robust, median Fz "
              f"{np.median(fz[g], 0).round(1) if g.any() else '-'} N", flush=True)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez(a.out, q=q[good].astype(np.float32), finger=f[good], fz=fz[good].astype(np.float32))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
