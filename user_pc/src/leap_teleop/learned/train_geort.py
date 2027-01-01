"""Train the map of retarget/geort_map.py on real Manus recordings, through what the sensors feel.

    PYTHONPATH=src python3 -m leap_teleop.learned.tactile_bank --out learned_out/touch_bank.npz
    PYTHONPATH=src python3 -m leap_teleop.learned.train_geort TAKES... --bank learned_out/touch_bank.npz \
        --out learned_out/geort.npz        # ~10-20 min; --hold-out D06 D07 to test on takes left out

No labels. The loop, ``--rounds`` times: the map's own pinches are run in physics, their tip-sensor
readings join the touch data, the tactile model (tactile_model.py) is refitted, and the map trains on:
  touch    thumb and finger sensor both feel ``force_target``, which grows as the operator closes
  oppose   the two sensor faces look at each other while an object may be between them
  reach, library   the sensors meet; the joints go to the nearest pinch known to load both sensors
  motion   GeoRT's motion preservation, on the thumb-to-fingertip vectors (not the wrist frame, so
           the operator's and the LEAP's palm need not line up)
  speed    commands over the driver's slew limit (120 deg/s) along the recorded motion
  enclose  away from a pinch, a closing hand's four sensors face the middle of the grasp
  + collision, flatness and joint limits from learned/train.py
Without ``--bank``: the first version (pinch_library.py's poses, no tactile model).
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import numpy as np

from leap_teleop.learned import features as F
from leap_teleop.learned import train as T
from leap_teleop.learned.features import FINGERS, FeatureCalibration, features
from leap_teleop.learned.pinch_library import KINDS
from leap_teleop.learned.tactile_model import SCALE_N, Physics, TactileModel, opposition
from leap_teleop.learned.model import build, export_npz
from leap_teleop.retarget.geort_map import INPUT_DIM, GeoRTMapRetargeter, compose, engagement, net_input

HZ, WINDOW = 50.0, 25
# deg; fingers [MCP flex, side, PIP, DIP], thumb 12-15
DMAX_DEG = np.array([20, 12, 30, 30] * 3 + [45, 20, 45, 45], dtype=np.float32)
WEIGHTS = {**T.LOSS_WEIGHTS, "traj": 0.0, "base": 0.3, "motion": 1.0, "speed": 0.2, "enclose": 0.2, "first": 0.0, "library": 8.0, "touch": 0.0, "reach": 0.0, "oppose": 0.0,
           "gap": 1.0, "cos": 0.0, "slide": 0.0}
SLEW_DEG_S = 120.0
LIBRARY_JOINTS = [[4 * j + i for j in used for i in range(4)] + [12, 13, 14, 15] for used in KINDS.values()]


def press_target(gap):
    """Operator gap (mm over their pinch-keyframe distance) -> robot sensor gap of the pinch pose:
    1:1 from 36 mm, touching from 20 mm. (PinchPath holds the pinch open until the operator closes.)"""
    return (gap + (1.25 * (gap - 36.0)).clamp(max=0.0)).clamp(min=0.0)


def limited(net, lower, upper):
    """The residual after the run-time joint limits (retarget/geort_map.py clips base + residual)."""
    def run(x):
        base = x[..., :16] * 60.0
        return (base + compose(x, net(x), 0.5 * (lower + upper))).clamp(lower, upper) - base
    run.lipschitz_bound = net.lipschitz_bound
    return run


def build_data(recs, operator, cfg, fist, chain) -> dict:
    cal = operator.calibration
    fcal = FeatureCalibration(cal.open_angles, cal.closed_angles,
                              np.array([operator.contact_mm[f] for f in FINGERS]), cfg.flip_normal)
    rt = GeoRTMapRetargeter(cfg, cal, fist, chain)
    out = {k: [] for k in ("phi", "base", "gap", "w", "take")}
    for i, rec in enumerate(recs):
        for k in np.unique(np.searchsorted(rec.t, np.arange(0.0, rec.t[-1], 1.0 / HZ))):
            f = features(rec.hands[k], fcal)
            if f is None:
                continue
            for name, v in zip(out, (f[0], rt.base(rec.hands[k]), f[1].gap_mm, f[1].weight, i)):
                out[name].append(v)
    d = {k: np.array(v, dtype=np.int64 if k == "take" else np.float32) for k, v in out.items()}
    d["calibration"], d["leap_basis"] = fcal.to_dict(), rt._leap_basis
    d["limits"] = np.array([rt.q_lower, rt.q_upper])
    return d


def augment(phi, base, gap, w, contact, shift_mm: float, synth: float):
    """Recorded hands made general (one operator's pinches are a few poses, and a map trained on
    them alone misses pinches it has not seen): the base command jittered, the thumb tip moved by
    a few mm, and for a ``synth`` share of the batch the thumb put 0-40 mm from a random fingertip.
    Distances, gaps and pinch weights follow features.py's definitions (DIP distance: first order)."""
    import torch

    n, dev = len(phi), phi.device
    unit = torch.nn.functional.normalize
    v = phi[:, 20:29].reshape(-1, 3, 3) * F.UNIT_MM
    d = torch.randn(n, 1, 3, device=dev) * shift_mm * torch.rand(n, 1, 1, device=dev)
    made = torch.rand(n, device=dev) < synth
    k = torch.randint(3, (n,), device=dev)
    row = torch.arange(n, device=dev)
    bend = phi[:, :20].reshape(-1, 5, 4)[row, k + 1, 1:3].mean(1)  # that finger's MCP, PIP closing
    made = made & (bend > 0.1) & (bend < 0.8)  # a straight finger or a fist cannot be pinched
    away = unit(unit(v[row, k], dim=-1) + 0.6 * torch.randn(n, 3, device=dev), dim=-1)
    # a third of the made-up index / middle pinches are tripods: the thumb between the two tips
    tri = (k < 2) & (torch.rand(n, device=dev) < 0.33)
    to = away * (contact[k] + 40.0 * torch.rand(n, device=dev) ** 1.5)[:, None] - v[row, k]
    both = -0.5 * (v[:, 0] + v[:, 1]) + 6.0 * torch.randn(n, 3, device=dev)
    pair = unit(v[:, 0] - v[:, 1], dim=-1) * (v[:, 0] - v[:, 1]).norm(dim=-1, keepdim=True).clamp(max=18.0)
    to = torch.where(tri[:, None], both, to)
    d = torch.where(made[:, None, None], to[:, None], d)
    moved = v + d
    closed = made & tri  # and the two fingertips next to each other, as in a real tripod
    mid = 0.5 * (moved[:, 0] + moved[:, 1])
    moved = torch.stack((torch.where(closed[:, None], mid + 0.5 * pair, moved[:, 0]),
                         torch.where(closed[:, None], mid - 0.5 * pair, moved[:, 1]), moved[:, 2]), 1)
    new = moved.norm(dim=-1)
    dip = phi[:, 29:32] * F.UNIT_MM + (unit(v, dim=-1) * d).sum(-1)
    dip = torch.where(made[:, None], new + 5.0 + 15.0 * torch.rand(n, 1, device=dev), dip)
    gap2 = new - contact
    gate = ((dip - new - F.GATE_MM[0]) / (F.GATE_MM[1] - F.GATE_MM[0])).clamp(0, 1)
    w2 = ((F.PINCH_FAR_MM - gap2) / (F.PINCH_FAR_MM - F.PINCH_NEAR_MM)).clamp(0, 1) * gate
    base2 = base + 12.0 * torch.rand(n, 1, device=dev) * torch.randn_like(base)
    phi2 = torch.cat((phi[:, :20], (moved / F.UNIT_MM).flatten(1), dip / F.UNIT_MM, gap2 / F.UNIT_MM), 1)
    return phi2, base2, gap2, w2


def pinch_error(net, geo, flat) -> list:
    """Per finger, median robot sensor gap (mm) where the operator pinches (gap < 4 mm)."""
    torch = geo.torch
    out = []
    with torch.no_grad():
        for k in range(3):
            i = torch.nonzero((flat[2][:, k] < 4.0) & (flat[3][:, k] > 0.8))[:, 0]
            i = i[torch.randperm(len(i), device=i.device)[:512]]
            out.append(None if len(i) == 0 else round(float(
                T.pinch_terms(geo, flat[1][i] + net(net_input(flat[1][i], flat[0][i])))[0][:, k].median()), 1))
    return out


def library_loss(q, gap, w, library):
    """Near a pinch, the thumb and finger joints go to the nearest pinch that loads both sensors in
    physics (pinch_library.py), fading in from 22 to 14 mm of operator gap."""
    import torch

    total, weight = 0.0, 0.0
    near_f = pinching(gap, w)
    both = torch.minimum(near_f[:, 0], near_f[:, 1])  # one thumb pose for both fingers
    share = torch.stack((near_f[:, 0] - both, near_f[:, 1] - both, near_f[:, 2],
                         both if len(library[3]) else 0 * both), 1)
    for k, (lib, joints) in enumerate(zip(library, LIBRARY_JOINTS)):
        g = share[:, k]
        i = torch.nonzero(g > 0.02)[:, 0]
        if len(i) == 0:
            continue
        mine = q[i][:, joints]
        near = lib[torch.cdist(mine.detach(), lib).argmin(1)]
        miss = (((mine - near) / 5.0) ** 2).mean(1)
        total = total + (g[i] * 2.0 * (torch.sqrt(1.0 + miss) - 1.0)).sum()
        weight = weight + g[i].sum()
    return total / weight if len(library) and not isinstance(weight, float) else q.sum() * 0.0


def force_target(gap):
    """Operator gap (mm over their pinch keyframe) -> the force (N) both sensors should feel in the
    closed pinch: 0.6 N at 8 mm, 0.2 N more per mm they close, up to 1.8 N (about what the motors
    hold at 550 mA without the domes slipping off each other). The operator sets the force."""
    return (0.6 + 0.2 * (8.0 - gap)).clamp(0.6, 1.8)


def pinching(gap, w):
    return w * ((22.0 - gap) / 8.0).clamp(0, 1)


def tripod(g):
    """(B, 3): how much index and middle pinch together. Bare, one thumb sensor cannot load on both
    fingers' (34 of 3000 tried in physics), so a tripod is trained for the object between them."""
    both = (g[:, :1] * g[:, 1:2]).clamp(min=0.0)
    return both * both.new_tensor([1.0, 1.0, 0.0])


def oppose_loss(tips, q, gap, w):
    """The sensor faces look at each other wherever an object may stop the closing (0 to ~40 mm apart: 50-85%
    open, the command itself is well inside the contact)."""
    import torch

    g = pinching(gap, w)
    i = torch.nonzero(g.amax(1) > 0.05)[:, 0]
    if len(i) == 0:
        return q.sum() * 0.0
    t = tripod(g)[i]
    pair, three = opposition(tips, q[i], 0.5 + 0.35 * torch.rand(len(i), device=q.device))
    miss = lambda c, ok: torch.nn.functional.relu(ok - c) ** 2  # noqa: E731
    loss = (g[i] * (1 - t) * miss(pair, 0.95).sum(-1)).sum() + (t[:, 0] * miss(three, 0.9).sum(-1)).sum()
    return loss / g[i].sum()


def touch_loss(model, q, gap, w, jitter_deg: float = 2.0):
    """Near a pinch, the thumb's and that finger's sensor should read ``force_target``, also with the
    joints a little off (tactile_model.py). Too much force costs little."""
    import torch

    want = torch.log1p(force_target(gap) / SCALE_N)
    g = pinching(gap, w)
    g = g * (1.0 - tripod(g))
    i = torch.nonzero(g.amax(1) > 0.05)[:, 0]
    if len(i) == 0:
        return q.sum() * 0.0
    y = model(q[i] + jitter_deg * torch.randn_like(q[i]))
    relu = torch.nn.functional.relu
    short = relu(want[i] - y[:, :1]) ** 2 + relu(want[i] - y[:, 1:]) ** 2
    over = relu(torch.maximum(y[:, :1], y[:, 1:]) - want[i] - 0.7) ** 2
    return (g[i] * (short + 0.1 * over)).sum() / g[i].sum()


def reach_loss(geo, q, gap, w):
    """The sensors as far apart as ``press_target`` asks; once they touch only "too far" counts (how
    deep to press is touch_loss's)."""
    import torch

    want = torch.maximum(press_target(gap), 3.0 * tripod(pinching(gap, w)))
    err = T.pinch_terms(geo, q)[0] - want
    err = torch.where((want <= 0.0) & (err < 0.0), 0.0 * err, err)
    miss = 2.0 * (torch.sqrt(1.0 + torch.where(err > 0, err / T.GAP_FAR_MM, err / T.GAP_SCALE_MM) ** 2) - 1.0)
    return (w * miss).sum() / w.sum().clamp(min=1.0)


def bank_library(model, bank, device, lower, upper):
    """The commands of a touch bank that load the sensors, faces square to each other, and by the model still do 2.5 deg off."""
    import torch

    q = torch.tensor(bank["q"], dtype=torch.float32, device=device)
    fz = torch.tensor(bank["fz"], dtype=torch.float32, device=device)
    out = []
    half = torch.full((len(q),), 0.65, device=device)
    with torch.no_grad():
        square = torch.cat([opposition(model.tips, a, b)[0].amin(-1) for a, b in zip(q.split(8192), half.split(8192))])
    for used, joints in zip(KINDS.values(), LIBRARY_JOINTS):
        need = [0] + [1 + j for j in used]
        good = q[(fz[:, need].amin(1) > 0.7) & (fz.sum(1) < 12.0) & (square[:, used].amin(1) > (0.75 if 2 not in used else 0.5))]
        if len(good):
            with torch.no_grad():
                y = torch.stack([model((good + 2.5 * torch.randn_like(good)).clamp(lower, upper))[:, need].amin(1)
                                 for _ in range(12)])
            good = good[(y > 1.25).float().mean(0) > (0.6 if len(used) == 1 else 0.3)]
        out.append(good[:, joints])
    return out


def extra_losses(net, geo, traj, basis):
    torch = geo.torch
    relu = torch.nn.functional.relu
    phi, base, _, w = traj
    n, s = phi.shape[:2]
    q = base + net(net_input(base, phi).reshape(n * s, -1)).reshape(n, s, 16)
    L = {"speed": (relu((q[:, 1:] - q[:, :-1]).abs() * HZ - SLEW_DEG_S) / 100.0).pow(2).sum(-1).mean()}
    poses = geo.poses(q.reshape(n * s, 16))
    faces = [geo.face(poses, d) for d in ("thumb", *FINGERS)]
    c = torch.stack([x[0] for x in faces], 1)
    nrm = torch.stack([x[1] for x in faces], 1)
    robot = (c[:, :1] - c[:, 1:]).reshape(n, s, 3, 3) * 1000.0
    human = phi[..., 20:29].reshape(n, s, 3, 3) * 50.0 @ basis.T
    dh, dr = human[:, 5:] - human[:, :-5], robot[:, 5:] - robot[:, :-5]
    near = (1.0 - human[:, 5:].norm(dim=-1) / 100.0).clamp(min=0.0) * (dh.norm(dim=-1) > 3.0)
    cos = torch.nn.functional.cosine_similarity(dh, dr, dim=-1, eps=1e-3)
    L["motion"] = (near * (1.0 - cos)).sum() / near.sum().clamp(min=1.0)
    close = phi[..., [5, 6, 9, 10, 13, 14]].mean(-1).reshape(-1)  # MCP, PIP of index..ring
    g = ((close - 0.15) / 0.2).clamp(0, 1) * ((0.95 - close) / 0.2).clamp(0, 1) * (1 - w.reshape(-1, 3).amax(1))
    centre = 0.5 * c[:, 0] + 0.5 * c[:, 1:].mean(1)
    inward = torch.nn.functional.normalize(centre[:, None] - c, dim=-1)
    L["enclose"] = (g[:, None] * relu(0.7 - (nrm * inward).sum(-1)) ** 2).sum() / g.sum().clamp(min=1.0)
    return L


def main(argv=None) -> int:
    import torch

    from leap_teleop.config import load_manus_leap, load_postures
    from leap_teleop.kinematics import LEAP_URDF, load_chain
    from leap_teleop.sim.glove_recording import find_recordings, load_recording, operator_from
    from leap_teleop.sim.scene import HANDS
    from leap_teleop.sim.session import USER_PC

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("recordings", nargs="+", type=Path)
    p.add_argument("--hold-out", nargs="*", default=[], help="gesture ids left out of training")
    p.add_argument("--calibration", type=Path, help="manus_calibration.yaml (default: from the recordings)")
    p.add_argument("--out", type=Path, default=Path("learned_out/geort.npz"))
    p.add_argument("--steps", type=int, default=1000)
    p.add_argument("--batch", type=int, default=512)
    p.add_argument("--lr", type=float, default=2e-3)
    p.add_argument("--weights", default="", help="e.g. cos=0,face=2")
    p.add_argument("--shift-mm", type=float, default=8.0, help="thumb-tip augmentation (0 = off)")
    p.add_argument("--synth", type=float, default=0.5, help="share of the batch with a made-up pinch")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--device", default="cuda")
    p.add_argument("--library-steps", type=int, default=12)
    p.add_argument("--hidden", type=int, default=384)
    p.add_argument("--bank", type=Path, help="touch data (q, fz) of tactile_bank.py: train through the tactile "
                   "model, and grow the data with what the map itself commands (--rounds)")
    p.add_argument("--rounds", type=int, default=5, help="with --bank: map -> physics -> tactile model, repeated")
    p.add_argument("--round-poses", type=int, default=3000)
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--library", type=Path, default=Path("learned_out/pinches.npz"), help="pinch_library.py output")
    a = p.parse_args(argv)
    T.TOUCH_N = 0  # the touch-pose terms are replaced by the pinches checked in physics
    T.LOSS_WEIGHTS.update(WEIGHTS)
    if a.bank:
        T.LOSS_WEIGHTS.update(gap=0.0, reach=1.0, touch=3.0, library=3.0, oppose=6.0, lip=2e-5, flat=0.3, base=0.1)
    T.LOSS_WEIGHTS.update({k: float(v) for k, v in (x.split("=") for x in a.weights.split(",") if x)})
    torch.manual_seed(a.seed)
    cfg = load_manus_leap(USER_PC / "config/manus_leap.yaml")
    fist = load_postures(USER_PC / "config/postures.yaml")[1]
    recs = [load_recording(f) for f in find_recordings(a.recordings)]
    operator = operator_from(recs, cfg, fist, load_chain(LEAP_URDF), a.calibration)
    train = [r for r in recs if r.gesture not in a.hold_out]
    data = build_data(train, operator, cfg, fist, load_chain(HANDS["v7"]))
    geo = T.Geometry(cfg, a.device)
    basis = torch.tensor(data["leap_basis"], dtype=torch.float32, device=a.device)
    flat = tuple(torch.tensor(data[k], device=a.device) for k in ("phi", "base", "gap", "w"))
    take = torch.tensor(data["take"], device=a.device)
    library, model, bank, physics = None, None, None, None
    if a.bank:
        bank = dict(np.load(a.bank))
        physics = Physics(a.workers)
    else:
        lib = np.load(a.library)
        library = [torch.tensor(lib["q"][lib["finger"] == k][:, j], device=a.device) for k, j in enumerate(LIBRARY_JOINTS)]
        if min(map(len, library[:3])) == 0:
            p.error(f"{a.library}: pinches per kind {[len(x) for x in library]}; run pinch_library")
    contact = torch.tensor(data["calibration"]["contact_mm"], dtype=torch.float32, device=a.device)
    n = len(take)
    starts = torch.nonzero(take[:n - WINDOW] == take[WINDOW:])[:, 0]
    pinch = torch.nonzero(flat[3].amax(1) > 0.3)[:, 0]
    pstart = torch.nonzero(flat[3].amax(1)[starts + WINDOW - 1] > 0.3)[:, 0]
    print(f"[geort] {len(train)} takes, {n} frames, {len(pinch)} pinching", flush=True)
    half = 0.5 * (data["limits"][1] - data["limits"][0])
    net = build((a.hidden,) * 3, dmax=np.concatenate((DMAX_DEG, half)).astype(np.float32), n_in=INPUT_DIM).to(a.device)
    geo.lower, geo.upper = (torch.tensor(v, dtype=torch.float32, device=a.device) for v in data["limits"])
    run = limited(net, geo.lower, geo.upper)
    held = None
    if a.hold_out:
        held = build_data([r for r in recs if r.gesture in a.hold_out], operator, cfg, fist, load_chain(HANDS["v7"]))
        held = tuple(torch.tensor(held[k], device=a.device) for k in ("phi", "base", "gap", "w"))

    def learn_touch():
        m = TactileModel(geo)
        score = m.fit(bank["q"], bank["fz"], 1500)
        m.freeze()
        lib = bank_library(m, bank, a.device, geo.lower, geo.upper)
        print(f"[touch] {len(bank['q'])} touches, model {score}, pinches {[len(x) for x in lib]}  "
              f"{time.time() - t0:.0f}s", flush=True)
        return m, lib

    def pose_set(frames, k, synth, shift):
        """(command, engagement, operator gap, weight) of the map at k pinching hands."""
        near = torch.nonzero(((frames[2] < 4.0) & (frames[3] > 0.8)).any(1))[:, 0] if not synth else \
            torch.arange(len(frames[0]), device=a.device)
        i = near[torch.randint(len(near), (3 * k,), device=a.device)]
        x = tuple(v[i] for v in frames)
        phi, base, gap, w = augment(*x, contact, shift, synth) if shift or synth else x
        keep = torch.nonzero(((gap < 4.0) & (w > 0.8)).any(1))[:, 0][:k]
        base = base[keep].clamp(geo.lower, geo.upper)
        with torch.no_grad():
            x = net_input(base, phi[keep])
            return (base + run(x)).clamp(geo.lower, geo.upper), engagement(x)[:, [0, 4, 8]], gap[keep], w[keep]

    def report(name, q, g, gap, w):
        fz = physics(q.cpu().numpy(), g.cpu().numpy())
        on = ((gap < 4.0) & (w > 0.8)).cpu().numpy()
        ok = np.minimum(fz[:, :1], fz[:, 1:]) > 0.5
        print(f"[touch] {name}: both sensors > 0.5 N " + " ".join(
            f"{f} {ok[on[:, k], k].mean():.2f}" for k, f in enumerate(FINGERS) if on[:, k].any())
              + f" | all {ok[on].mean():.2f}, median {np.median(np.minimum(fz[:, :1], fz[:, 1:])[on]):.2f} N"
              + f"  {time.time() - t0:.0f}s", flush=True)
        return fz

    opt = torch.optim.Adam(net.parameters(), lr=a.lr)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, a.steps)
    t0 = time.time()

    def pick(pool, k):
        return pool[torch.randint(len(pool), (k,), device=a.device)]

    def library_step(scale):  # joint space only, no FK: cheap, so many of them with a big batch
        i = torch.cat((torch.randint(n, (2048,), device=a.device), pick(pinch, 2048)))
        phi, base, gap, w = augment(*(x[i] for x in flat), contact, a.shift_mm, a.synth)
        base = torch.minimum(torch.maximum(base, geo.lower), geo.upper)
        res = run(net_input(base, phi))
        keep = 1.0 - w.amax(1, keepdim=True)
        loss = T.LOSS_WEIGHTS["library"] * scale * library_loss(base + res, gap, w, library) \
            + T.LOSS_WEIGHTS["base"] * (keep * (res / 10.0) ** 2).sum(1).mean()
        if model is not None:
            loss = loss + T.LOSS_WEIGHTS["touch"] * scale * touch_loss(model, base + res, gap, w) \
                + T.LOSS_WEIGHTS["oppose"] * scale * oppose_loss(model.tips, base + res, gap, w)
        opt.zero_grad()
        loss.backward()
        torch.nn.utils.clip_grad_norm_(net.parameters(), 10.0)
        opt.step()

    if a.bank:
        model, library = learn_touch()
    for step in range(a.steps):
        if a.bank and step and step % (a.steps // a.rounds) == 0:  # touch what the map does now, learn from it
            q, g, gap, w = pose_set(flat, a.round_poses, 0.6, a.shift_mm)
            fz = report(f"step {step}, training hands and made-up pinches", q, g, gap, w)
            bank = {"q": np.concatenate((bank["q"], q.cpu().numpy())), "fz": np.concatenate((bank["fz"], fz))}
            q2 = (q + 3.0 * torch.randn_like(q)).clamp(geo.lower, geo.upper).cpu().numpy()[:a.round_poses // 2]
            bank = {"q": np.concatenate((bank["q"], q2)), "fz": np.concatenate((bank["fz"], physics(q2, g.cpu().numpy()[:len(q2)])))}
            if held is not None:
                report("  held-out hands", *pose_set(held, 600, 0.0, 0.0))
            model, library = learn_touch()
        i = torch.cat((torch.randint(n, (a.batch // 2,), device=a.device), pick(pinch, a.batch // 2)))
        s = torch.cat((pick(starts, 8), starts[pick(pstart, 8)]))
        rows = s[:, None] + torch.arange(WINDOW, device=a.device)
        scale = min(1.0, (step + 1) / (0.3 * a.steps))
        traj = tuple(x[rows] for x in flat)
        ptraj = (net_input(traj[1], traj[0]), *traj[1:])
        phi, base, gap, w = (x[i] for x in flat)
        if a.shift_mm > 0:
            phi, base, gap, w = augment(phi, base, gap, w, contact, a.shift_mm, a.synth)
            base = torch.minimum(torch.maximum(base, geo.lower), geo.upper)
        total, parts = T.losses(run, geo, (net_input(base, phi), base, gap, w), ptraj, scale, 48, press_target)
        x_in = net_input(base, phi)
        extra = extra_losses(run, geo, traj, basis)
        if model is not None:
            q = base + run(x_in)
            extra["touch"] = scale * touch_loss(model, q, gap, w)
            extra["oppose"] = scale * oppose_loss(model.tips, q, gap, w)
            extra["reach"] = scale * reach_loss(geo, q, gap, w)
        extra["library"] = scale * library_loss(base + run(x_in), gap, w, library)
        for k, v in extra.items():
            total = total + T.LOSS_WEIGHTS[k] * v
            parts[k] = float(v)
        opt.zero_grad()
        total.backward()
        torch.nn.utils.clip_grad_norm_(net.parameters(), 10.0)
        opt.step()
        for _ in range(a.library_steps):
            library_step(scale)
        sched.step()
        if step % 250 == 0 or step == a.steps - 1:
            print(f"[geort] {step:5d} " + " ".join(f"{k} {v:.3g}" for k, v in parts.items())
                  + f"  {time.time() - t0:.0f}s", flush=True)
    print(f"[geort] sensor gap at the operator's pinches (index, middle, ring) mm: train {pinch_error(run, geo, flat)}")
    if a.hold_out:
        print(f"[geort] held out {pinch_error(run, geo, held)}, base alone "
              f"{pinch_error(lambda phi: 0.0, geo, held)}")
    if a.bank:
        torch.manual_seed(1)
        if held is not None:
            report("END held-out hands", *pose_set(held, 1000, 0.0, 0.0))
            report("END held-out hands, made-up pinches", *pose_set(held, 1500, 0.7, a.shift_mm))
    a.out.parent.mkdir(parents=True, exist_ok=True)
    export_npz(net, a.out, {"takes": [r.name for r in train], "hold_out": a.hold_out, "steps": a.steps,
                            "seed": a.seed, "weights": dict(T.LOSS_WEIGHTS), "calibration": data["calibration"],
                            "final": parts})
    print(f"[geort] -> {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
