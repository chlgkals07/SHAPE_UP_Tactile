"""What the four tip sensors read for a command: a differentiable model learned from touch data.

    data   (command (16,) deg, Fz (4,) N of thumb, index, middle, ring), here from MuJoCo with the
           motor gains measured on our hand; the same rows can come from a robot recording
    model  a small ensemble, command + thumb-to-finger tip poses -> Fz, so that a retargeting map
           can be trained *through* it (learned/tactile_loop.py): press where the sensors feel it

``Physics`` runs retarget/geort_map.py's PinchPath from a more open hand (every digit from its own
random point on the way) and reads the simulated Paxini sensors. ~15 ms per command and core.
"""

from __future__ import annotations

import os
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context

import numpy as np

from leap_teleop.retarget.geort_map import PinchPath

DIGITS = ("thumb", "index", "middle", "ring")
CURRENT_MA = 550.0  # leap_manus default; kp 600
SCALE_N = 0.2  # Fz is learned as log(1 + Fz / SCALE_N): small forces matter as much as big ones
STEP_DEG, HOLD_TICKS = 120.0 / 50.0, 20  # hand/leap_v1.py's slew limit per 50 Hz tick; 0.4 s to settle
_S: dict = {}


def _run(args) -> np.ndarray:
    from leap_teleop.sim.scene import use_real_motors
    from leap_teleop.sim.session import TeleopSession

    commands, engaged, starts, current_ma = args
    if _S.get("ma", 0) != current_ma:
        s = TeleopSession("affine", hand="v7")
        if current_ma is not None:
            use_real_motors(s.model, s.info, current_ma)
        _S.update(s=s, ma=current_ma)
    s, out = _S["s"], []
    m, d, info = s.model, s.data, s.info
    tick = round(0.02 / m.opt.timestep)
    for q, g, begin in zip(commands, engaged, starts):
        s.mj.mj_resetData(m, d)
        path, fz, left = PinchPath(begin, STEP_DEG), [], HOLD_TICKS
        d.qpos[info.leap_qadr] = np.radians(begin + s.cfg.urdf_offset_deg)
        for _ in range(200):
            sent = path.step(q, g, np.ones(3))
            left -= np.array_equal(sent, q) or path.closed.max() >= 1.0
            d.ctrl[info.leap_act] = np.radians(sent + s.cfg.urdf_offset_deg)
            for _ in range(tick):
                s.mj.mj_step(m, d)
            if left < 5:
                s.mj.mj_forward(m, d)
                s.tactile.update(d)
                fz.append([s.tactile.resultant_n(f"{x}_tip")[2] for x in DIGITS])
            if left <= 0:
                break
        out.append(np.mean(fz, 0))
    return np.array(out, dtype=np.float32)


def approach(q: np.ndarray, rng) -> np.ndarray:
    """Where the hand comes from: each digit 0-70% of the way from the open hand (0 deg) to ``q``."""
    share = np.repeat(rng.uniform(0.0, 0.7, (len(q), 4)), 4, axis=1)
    return share * q


class Physics:
    """A pool that turns commands into tip-sensor forces. ``current_ma=None``: the bench gains."""

    def __init__(self, workers: int = 6) -> None:
        for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
            os.environ[name] = "1"
        self.workers, self.rng = workers, np.random.default_rng(0)
        self.pool = ProcessPoolExecutor(workers, mp_context=get_context("spawn"), initializer=os.nice, initargs=(10,))

    def __call__(self, q: np.ndarray, engaged: np.ndarray, current_ma: float | None = CURRENT_MA) -> np.ndarray:
        q = np.asarray(q, dtype=float)
        parts = np.array_split(np.arange(len(q)), max(1, min(len(q), 4 * self.workers)))
        start, engaged = approach(q, self.rng), np.asarray(engaged, dtype=float)
        return np.concatenate(list(self.pool.map(_run, [(q[p], engaged[p], start[p], current_ma) for p in parts])))


def press_along(geo, q_touch, used, force_n):
    """Commands that press the thumb against fingers ``used`` from where they touch: the motors are
    springs, so a force f (N) at the contact needs the joint offset K^-1 J^T f (J^T n = d gap / dq)."""
    from leap_teleop.learned.train import pinch_terms
    from leap_teleop.sim.scene import REAL_KP, REAL_SIDE_SCALE, SIDE_JOINTS

    torch = geo.torch
    k = torch.full((16,), REAL_KP, device=q_touch.device)
    k[list(SIDE_JOINTS)] *= REAL_SIDE_SCALE
    out = q_touch.clone()
    for j in used:
        q = q_touch.clone().requires_grad_(True)
        gap = pinch_terms(geo, q)[0][:, j]  # mm, per degree
        g = torch.autograd.grad(gap.sum(), q)[0] * 1e-3 * 180.0 / np.pi  # m / rad = N m per N
        out = out - torch.rad2deg(force_n[:, None] * g / k)
    return out


class TipFK:
    """Poses of the four fingertips only, the four chains side by side (several times faster than
    ``geo.poses``, which the training loop would call for every touch sample)."""

    def __init__(self, geo) -> None:
        torch, fk = geo.torch, geo.fk
        self.torch, self.offset = torch, geo.offset
        at = {c: i for i, c in enumerate(fk.child)}
        chains = []
        for d in DIGITS:
            link, chain = geo.faces[d][0], []
            while link != fk.root:
                chain.append(at[link])
                link = fk.parent[link]
            chains.append(chain[::-1])
        eye, zero = torch.eye(3, device=geo.offset.device), torch.zeros(3, device=geo.offset.device)
        self.levels = []
        for n in range(max(map(len, chains))):
            row = [c[n] if n < len(c) else None for c in chains]
            axis = [zero if j is None or fk.axis[j] is None else fk.axis[j] for j in row]
            skew = torch.stack([torch.linalg.cross(eye, a.expand(3, 3)).neg().T for a in axis])
            self.levels.append((
                torch.stack([eye if j is None else fk.origin_R[j] for j in row]),
                torch.stack([zero if j is None else fk.origin_p[j] for j in row]),
                skew, [0 if j is None or fk.index[j] is None else fk.index[j] for j in row]))
        self.centre = torch.stack([geo.faces[d][1] for d in DIGITS])
        self.normal = torch.stack([geo.faces[d][2] for d in DIGITS])

    def __call__(self, q_deg):
        """(B, 4, 3, 3) rotations and (B, 4, 3) sensor centres (m): thumb, index, middle, ring."""
        torch = self.torch
        q = torch.deg2rad(q_deg + self.offset)
        eye = torch.eye(3, device=q.device)
        R, p = eye.expand(len(q), 4, 3, 3), torch.zeros(len(q), 4, 3, device=q.device)
        for R0, p0, K, idx in self.levels:
            p = p + (R @ p0[..., None])[..., 0]
            a = q[:, idx][..., None, None]
            R = R @ R0 @ (eye + torch.sin(a) * K + (1.0 - torch.cos(a)) * (K @ K))
        return R, p + (R @ self.centre[..., None])[..., 0]


def opposition(tips: TipFK, q, opened):
    """(B, 3, 2) cosines, thumb and finger: how squarely each sensor face looks at the other one with
    the pinch held open by ``opened`` (B,) in 0-1 (PinchPath). Two contacts hold an object when the
    line between them is inside both friction cones (antipodal grasp), so both should be near 1.
    Also (B, 3): the tripod's thumb against the middle of index and middle."""
    torch = tips.torch
    away = torch.zeros(16, device=q.device)
    away[[1, 5, 9]], away[14] = PinchPath.FINGER_DEG, PinchPath.THUMB_DEG
    R, c = tips(q - opened[:, None] * away)
    n = (R @ tips.normal[..., None])[..., 0]
    unit = torch.nn.functional.normalize
    line = unit(c[:, 1:] - c[:, :1], dim=-1)
    pair = torch.stack(((n[:, :1] * line).sum(-1), -(n[:, 1:] * line).sum(-1)), -1)
    axis = unit(0.5 * (c[:, 1] + c[:, 2]) - c[:, 0], dim=-1)
    tripod = torch.stack(((n[:, 0] * axis).sum(-1), -(n[:, 1] * axis).sum(-1), -(n[:, 2] * axis).sum(-1)), -1)
    return pair, tripod


def encode(tips: TipFK, q):
    """(B, 16) deg -> (B, 43): the joints, and the thumb tip's pose in each fingertip's frame."""
    torch = tips.torch
    R, c = tips(q)
    Rf = R[:, 1:].transpose(-1, -2)
    at = (Rf @ (c[:, :1] - c[:, 1:])[..., None])[..., 0] * 50.0  # 20 mm = 1
    rel = (Rf @ R[:, :1])[..., :2]
    return torch.cat((q / 60.0, 2.0 * torch.tanh(at / 2.0).flatten(1), rel.flatten(1)), 1)


class TactileModel:
    def __init__(self, geo, members: int = 3, hidden: int = 384) -> None:
        torch = geo.torch
        nn = torch.nn
        self.geo, self.torch, self.tips = geo, torch, TipFK(geo)
        self.nets = [nn.Sequential(nn.Linear(43, hidden), nn.SiLU(), nn.Linear(hidden, hidden), nn.SiLU(),
                                   nn.Linear(hidden, hidden), nn.SiLU(), nn.Linear(hidden, 4)).to(geo.offset.device)
                     for _ in range(members)]

    def fit(self, q, fz, steps: int = 2500, batch: int = 4096) -> dict:
        """Returns how well a 5% held-back share is predicted (last rows first: the newest round)."""
        torch = self.torch
        dev = self.geo.offset.device
        q = torch.as_tensor(np.asarray(q), dtype=torch.float32, device=dev)
        y = torch.log1p(torch.as_tensor(np.asarray(fz), dtype=torch.float32, device=dev) / SCALE_N)
        with torch.no_grad():
            x = torch.cat([encode(self.tips, c) for c in q.split(8192)])
        order = torch.randperm(len(x), device=dev)
        test, train = order[:len(x) // 20], order[len(x) // 20:]
        both = ((y[:, 0] > 0.9) & (y[:, 1:].amax(1) > 0.9)).nonzero()[:, 0]  # rare: oversampled
        both = both[torch.isin(both, train)]
        opt = torch.optim.AdamW([p for n in self.nets for p in n.parameters()], lr=2e-3, weight_decay=1e-3)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, steps)
        for _ in range(steps):
            loss = 0.0
            for net in self.nets:
                i = train[torch.randint(len(train), (batch,), device=dev)]
                if len(both):
                    i[:batch // 4] = both[torch.randint(len(both), (batch // 4,), device=dev)]
                loss = loss + torch.nn.functional.smooth_l1_loss(net(x[i]), y[i], beta=0.3)
            opt.zero_grad()
            loss.backward()
            opt.step()
            sched.step()
        with torch.no_grad():
            p = torch.stack([n(x[test]) for n in self.nets]).mean(0)
            real = (y[test, :1] > 1.25) & (y[test, 1:] > 1.25)  # 0.5 N on both
            said = (p[:, :1] > 1.25) & (p[:, 1:] > 1.25)
            hit = float((real & said).sum())
        return {"precision": round(hit / max(1.0, float(said.sum())), 2),
                "recall": round(hit / max(1.0, float(real.sum())), 2)}

    def freeze(self):
        for n in self.nets:
            n.requires_grad_(False)
        return self

    def __call__(self, q):
        """(B, 4) log(1 + Fz / SCALE_N), pessimistic: the ensemble's mean minus its spread."""
        x = encode(self.tips, q)
        p = self.torch.stack([n(x) for n in self.nets])
        return p.mean(0) - p.std(0)
