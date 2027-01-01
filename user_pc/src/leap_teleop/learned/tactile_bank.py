"""Touch data to start train_geort.py --bank from: robot pinches and what their tip sensors read.

    PYTHONPATH=src python3 -m leap_teleop.learned.tactile_bank --out learned_out/touch_bank.npz   # ~4 min

No operator data. Random square contacts (pinch_library.candidates) are pressed along the contact
normal (tactile_model.press_along), run in physics with our motors' gains, and a tactile model is
fitted. Then, ``--rounds`` times: move the pinches up the model's gradient, run them in physics, add the
result, refit. Failed pinches stay in the data; the model needs them. The file is just (q, fz), so
rows from the real hand (command deg, four tip Fz) can be appended or replace it.
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import numpy as np

from leap_teleop.learned.pinch_library import KINDS, candidates
from leap_teleop.learned.tactile_model import Physics, TactileModel, opposition, press_along

USED = list(KINDS.values())


def engaged(kinds) -> np.ndarray:
    return np.array([[float(j in USED[k]) for j in range(3)] for k in kinds])


def weakest(fz, kinds) -> np.ndarray:
    """The least loaded of the sensors a pinch needs (N)."""
    return np.array([min(f[0], *(f[1 + j] for j in USED[k])) for f, k in zip(fz, kinds)])


def improve(model, q, kinds, lower, upper, steps: int = 80, jitter_deg: float = 2.5, copies: int = 4):
    """Move commands up the model's prediction for the weakest needed sensor, averaged over joint error,
    with the sensor faces square to each other while the pinch is open."""
    import torch

    need = torch.zeros(len(q), 4, device=q.device, dtype=torch.bool)
    need[:, 0] = True
    for k, used in enumerate(USED):
        for j in used:
            need[kinds == k, 1 + j] = True
    d = torch.zeros_like(q, requires_grad=True)
    opt = torch.optim.Adam([d], lr=0.4)
    relu = torch.nn.functional.relu
    for _ in range(steps):
        x = (q + d).clamp(lower, upper)[None] + jitter_deg * torch.randn(copies, *q.shape, device=q.device)
        y = model(x.flatten(0, 1)).reshape(copies, len(q), 4).masked_fill(~need, 9.0)
        loss = -(-0.2 * torch.logsumexp(-y / 0.2, -1)).clamp(max=2.6).mean(0) + 0.0004 * (d ** 2).sum(-1)
        pair = opposition(model.tips, q + d, 0.5 + 0.35 * torch.rand(len(q), device=q.device))[0]
        loss = loss + 3.0 * (relu(0.95 - pair).pow(2).sum(-1) * need[:, 1:]).sum(-1)
        opt.zero_grad()
        loss.sum().backward()
        opt.step()
    return (q + d).clamp(lower, upper).detach()


def main(argv=None) -> int:
    import torch

    from leap_teleop.config import ManusCalibration, load_manus_leap, load_postures
    from leap_teleop.kinematics import load_chain
    from leap_teleop.learned.train import Geometry
    from leap_teleop.retarget.geort_map import GeoRTMapRetargeter
    from leap_teleop.sim.scene import HANDS
    from leap_teleop.sim.session import USER_PC

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", type=Path, default=Path("learned_out/touch_bank.npz"))
    p.add_argument("--n", type=int, default=1024, help="random starts per kind of pinch")
    p.add_argument("--first", type=int, default=5000, help="commands run before the first model")
    p.add_argument("--per-round", type=int, default=2400)
    p.add_argument("--rounds", type=int, default=6)
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--device", default="cuda")
    a = p.parse_args(argv)
    t0 = time.time()
    torch.manual_seed(0)
    cfg = load_manus_leap(USER_PC / "config/manus_leap.yaml")
    rt = GeoRTMapRetargeter(cfg, ManusCalibration(np.zeros(20), np.full(20, 60.0), 1.5),
                            load_postures(USER_PC / "config/postures.yaml")[1], load_chain(HANDS["v7"]))
    lower, upper = (torch.tensor(v, dtype=torch.float32, device=a.device) for v in (rt.q_lower, rt.q_upper))
    geo, physics = Geometry(cfg, a.device), Physics(a.workers)
    touch, kind = candidates(cfg, rt.q_lower, rt.q_upper, a.n, a.device, press=False)
    touch = torch.tensor(touch, dtype=torch.float32, device=a.device)
    kind_t = torch.tensor(kind, device=a.device)

    def pressed(i, low_n, high_n):
        out = touch[i].clone()
        for k, used in enumerate(USED):
            m = kind_t[i] == k
            if m.any():
                out[m] = press_along(geo, touch[i][m], used, low_n + (high_n - low_n) * torch.rand(int(m.sum()), device=a.device))
        return out

    noise = lambda q, deg: (q + deg * torch.randn_like(q)).clamp(lower, upper)  # noqa: E731
    i = torch.randint(len(touch), (a.first,), device=a.device)
    q = noise(pressed(i, 0.3, 2.5), 3.0 * torch.rand(a.first, 1, device=a.device)).cpu().numpy()
    bank_q, bank_f = [q], [physics(q, engaged(kind[i.cpu()]))]
    print(f"[bank] {a.first} pressed contacts: {(weakest(bank_f[0], kind[i.cpu()]) > 0.5).mean():.0%} load every "
          f"sensor > 0.5 N  {time.time() - t0:.0f}s", flush=True)
    for r in range(a.rounds):
        model = TactileModel(geo)
        score = model.fit(np.concatenate(bank_q), np.concatenate(bank_f), 1000)
        i = torch.randint(len(touch), (a.per_round,), device=a.device)
        q = improve(model.freeze(), pressed(i, 0.6, 1.8), kind_t[i], lower, upper)
        q[1::2] = noise(q[1::2], 2.5)  # half of them with joint error
        q, k = q.cpu().numpy(), kind[i.cpu()]
        fz = physics(q, engaged(k))
        bank_q.append(q)
        bank_f.append(fz)
        ok = weakest(fz, k) > 0.5
        exact = np.arange(len(k)) % 2 == 0
        print(f"[bank] round {r + 1}, model {score}: " + ", ".join(
            f"{name} {ok[(k == j) & exact].mean():.0%} ({ok[(k == j) & ~exact].mean():.0%} with 2.5 deg error)"
            for j, name in enumerate(KINDS) if (k == j).any()) + f"  {time.time() - t0:.0f}s", flush=True)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez(a.out, q=np.concatenate(bank_q).astype(np.float32), fz=np.concatenate(bank_f).astype(np.float32))
    print(f"[bank] {sum(map(len, bank_q))} touches -> {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
