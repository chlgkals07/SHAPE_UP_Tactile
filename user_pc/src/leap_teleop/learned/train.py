"""Train the learned map's residual (design doc 4.5). GPU, minutes.

    PYTHONPATH=src python3 -m leap_teleop.learned.train --data learned_out/data.npz \
        --out learned_out/residual.npz

Losses (each a mean over the batch; weights in LOSS_WEIGHTS, the pinch ones ramp in over the
first ``--ramp`` fraction of steps so the map leaves its base branch gradually):
  base   ||residual / 10 deg||^2, the joints of a pinching pair down-weighted by its weight
  gap    w_f ((gap_R - (max(g_f, 0) - 3 mm)) / 3 mm)^2     tip dome surfaces follow the operator gap
         (3 mm press at the intended contact: what the GP labels give, ~2 N in the sim). g_f, w_f
         are the data's *intended* gap (data.py), not the fake skeleton's tip distance
  area   w_f relu(contact-to-taxel - 2.5 mm)^2 / (5 mm)^2    contact on the taxels of both sensors
  face   w_f relu(angle(n_t, -n_f) - 45 deg)^2 (rad)         faces within the tolerance, no more
  first  w_f relu(1 mm - (housing gap - dome gap))^2           the domes touch first, not the thumb's
         TPU tip / housing next to its sensor (the 12/09 physics failure mode)
  col    max over pairs relu(min(-1 mm, gap_base) - gap)^2 / (1 mm)^2   no new housing penetration
         beyond the proxy's 1 mm slack (or the base's own)
         (pairs with a thumb link, or two different fingers; thumb distal vs finger distal left
         out: that is the pinch, owned by gap / area)
  palm   relu(q12 - 110 deg)^2 + joint limits
  flat   ||F(phi + d) + F(phi - d) - 2 F(phi)||^2 / (1 deg)^2   (GeoRT)
  traj   relu(-dq_t . dq_t+1) per joint on approach paths (no back-and-forth)
  dir    w_f relu(-d|c_t - c_f| * d g_f) on approach paths (opening opens)
  lip    Lipschitz bound of the residual network
"""

from __future__ import annotations

import argparse
import ast
import json
import time
from pathlib import Path

import numpy as np

from leap_teleop.learned.features import FINGERS
from leap_teleop.learned.geometry import SENSORS_JSON, TIP_PLACE, CollisionModel, TorchFK, sensor_faces
from leap_teleop.learned.model import build, export_npz

LOSS_WEIGHTS = {"base": 1.0, "gap": 4.0, "area": 2.0, "face": 0.5, "cos": 40.0, "slide": 10.0, "col": 1.0, "palm": 10.0,
                "flat": 1.0, "traj": 2.0, "dir": 2.0, "lip": 1e-4, "first": 0.0}
PINCH_LOSSES = ("gap", "area", "face", "dir", "cos", "slide", "first")
FINGER_JOINTS = {"index": slice(0, 4), "middle": slice(4, 8), "ring": slice(8, 12)}
THUMB_LINKS = ("thumb_temp_base", "thumb_pip", "thumb_dip", "thumb_fingertip")
FINGER_OF_LINK = {"mcp_joint": 0, "pip": 0, "dip": 0, "fingertip": 0, "mcp_joint_2": 1, "pip_2": 1,
                  "dip_2": 1, "fingertip_2": 1, "mcp_joint_3": 2, "pip_3": 2, "dip_3": 2, "fingertip_3": 2}
FACE_TOL_DEG, TAXEL_MM, PRESS_MM, COL_ALLOW_M, PALM_MAX_DEG = 45.0, 2.5, 3.0, 0.001, 110.0
GAP_SCALE_MM, GAP_FAR_MM = 3.0, 1.5  # pressed too far / short of contact


class Geometry:
    """FK + sensor faces + collision pairs on one device."""

    def __init__(self, cfg, device) -> None:
        import torch

        self.torch = torch
        self.fk = TorchFK(device=device)
        self.cm = CollisionModel.load(self.fk, device=device)
        self.offset = torch.tensor(cfg.urdf_offset_deg, dtype=torch.float32, device=device)
        faces = sensor_faces(cfg)
        self.faces = {d: (f.link, torch.tensor(f.center, dtype=torch.float32, device=device),
                          torch.tensor(f.normal, dtype=torch.float32, device=device)) for d, f in faces.items()}
        names = self.cm.links
        thumb = torch.tensor([n in THUMB_LINKS for n in names], device=device)
        finger = torch.tensor([FINGER_OF_LINK.get(n, -1) for n in names], device=device)
        thumb_tip = torch.tensor([n == "thumb_fingertip" for n in names], device=device)
        finger_tip = torch.tensor([n in ("fingertip", "fingertip_2", "fingertip_3") for n in names], device=device)
        sel = []
        for (a, b), extra in ((self.cm.ss_body, ~self.cm.ss_sensor_pair), (self.cm.sb_body, None)):
            m = thumb[a] | thumb[b] | ((finger[a] >= 0) & (finger[b] >= 0) & (finger[a] != finger[b]))
            # thumb distal vs finger distal = the pinch itself (pressed domes bring the housing
            # spheres next to them together); the gap / taxel terms own it
            m = m & ~((thumb_tip[a] & finger_tip[b]) | (thumb_tip[b] & finger_tip[a]))
            sel.append(m if extra is None else m & extra)
        self.ss = self.cm.ss[sel[0]]
        self.sb = self.cm.sb[sel[1]]
        self.lower = torch.rad2deg(self.fk.lower) - self.offset
        self.upper = torch.rad2deg(self.fk.upper) - self.offset
        # tip sensor domes: their collision spheres (link frame) and taxels; and the rest of
        # each distal link (housing), which must not touch before the domes do
        self.dome, self.housing = {}, {}
        for d, f in faces.items():
            idx = [i for i, tag in enumerate(self.cm.s_sensor) if tag == d]
            self.dome[d] = (f.link, self.cm.s_c[idx], self.cm.s_r[idx],
                            torch.tensor(f.taxels, dtype=torch.float32, device=device))
            li = self.cm.links.index(f.link)
            hid = [i for i in range(len(self.cm.s_sensor))
                   if int(self.cm.s_link[i]) == li and not self.cm.s_sensor[i]]
            self.housing[d] = (f.link, self.cm.s_c[hid], self.cm.s_r[hid])
        # vendor z of each tip sensor (link frame, outward): the simulated taxels read the
        # contact force along it (sim/tactile.py), so a contact normal far from it reads ~0 N
        sens = {x["place"]: x for x in json.loads(SENSORS_JSON.read_text(encoding="utf-8"))["sensors"]}
        # open-hand command: the base maps the calibrated open hand to 0 deg (checked with
        # gp_affine_nomid on the fake hand); approaches start from there (touch_pose)
        self.q_open = torch.zeros(16, dtype=torch.float32, device=device)
        self.vz = {d: torch.tensor(np.array(sens[TIP_PLACE[d]]["frame_rot"])[:, 2], dtype=torch.float32,
                                   device=device) for d in faces}

    def poses(self, q_deg):
        return self.fk.forward(self.torch.deg2rad(q_deg + self.offset))

    def face(self, poses, d):
        link, c, n = self.faces[d]
        R, p = poses[link]
        return p + R @ c, R @ n

    def collision_gaps(self, q_deg, poses=None):
        poses = poses or self.poses(q_deg)
        sw, bc, br, bh = self.cm.world(None, poses)
        return self.cm.ss_gap(self.ss, sw), self.cm.sb_gap(self.sb, sw, bc, br, bh)


def _dome(geo, poses, d):
    link, c, r, tax = geo.dome[d]
    R, p = poses[link]
    return (torch_einsum(geo)("bij,nj->bni", R, c) + p[:, None], r,
            torch_einsum(geo)("bij,nj->bni", R, tax) + p[:, None])


def _softmin_gap(geo, xa, ra, xb, rb, temp=0.5):
    g = (xa[:, :, None] - xb[:, None]).norm(dim=-1) - ra[None, :, None] - rb[None, None]
    return -temp * geo.torch.logsumexp(-g.flatten(1) * 1000.0 / temp, dim=1)


def _housing(geo, poses, d):
    link, c, r = geo.housing[d]
    R, p = poses[link]
    return geo.torch.einsum("bij,nj->bni", R, c) + p[:, None], r


def first_contact(geo, poses, gaps):
    """(B, 3) mm: how far the thumb housing / finger housing is from touching *before* the
    domes do: min(housing gaps) - dome gap. Must stay >= 1 mm."""
    torch = geo.torch
    xt, rt, _ = _dome(geo, poses, "thumb")
    ht, hrt = _housing(geo, poses, "thumb")
    out = []
    for k, f in enumerate(FINGERS):
        xf, rf, _ = _dome(geo, poses, f)
        hf, hrf = _housing(geo, poses, f)
        h = torch.minimum(_softmin_gap(geo, ht, hrt, xf, rf), _softmin_gap(geo, xt, rt, hf, hrf))
        out.append(h - gaps[:, k])
    return torch.stack(out, 1)


def torch_einsum(geo):
    return geo.torch.einsum


def pinch_terms(geo, q_deg, *_, with_cos: bool = False):
    """Per finger f, (B, 3) each:
    gap  - thumb tip dome to f tip dome surface distance (mm): softmin over their collision
           spheres (temperature 0.5 mm), < 0 = pressed in
    off  - how far the contact point is from the nearest taxel, worse of the two sensors (mm);
           the contact point is the softmin-weighted midpoint between the closest spheres
    ang  - angle between n_thumb and -n_f (rad)
    cos  - (with_cos, (B, 3, 2): thumb, finger) cos(contact normal, vendor z): the share of the
           contact force their taxels read as pressing (Fz / |F|)"""
    torch = geo.torch
    poses = geo.poses(q_deg)
    xt, rt, tt = _dome(geo, poses, "thumb")
    _, nt = geo.face(poses, "thumb")
    gaps, offs, angs, coss = [], [], [], []
    zt = torch_einsum(geo)("bij,j->bi", poses[geo.dome["thumb"][0]][0], geo.vz["thumb"])
    for f in FINGERS:
        xf, rf, tf = _dome(geo, poses, f)
        _, nf = geo.face(poses, f)
        diff = xt[:, :, None] - xf[:, None]  # (B, St, Sf, 3)
        g = diff.norm(dim=-1) - rt[None, :, None] - rf[None, None]
        flat = g.flatten(1) * 1000.0
        wgt = torch.softmax(-flat / 0.5, dim=1)
        gaps.append(-0.5 * torch.logsumexp(-flat / 0.5, dim=1))
        u = diff / diff.norm(dim=-1, keepdim=True).clamp(min=1e-9)
        pt = (xt[:, :, None] - rt[None, :, None, None] * u).flatten(1, 2)  # thumb surface points
        pf = (xf[:, None] + rf[None, None, :, None] * u).flatten(1, 2)
        point = (wgt[..., None] * 0.5 * (pt + pf)).sum(1)  # (B, 3)
        off_t = (point[:, None] - tt).norm(dim=-1).min(1).values * 1000.0
        off_f = (point[:, None] - tf).norm(dim=-1).min(1).values * 1000.0
        offs.append(torch.maximum(off_t, off_f))
        angs.append(torch.acos(torch.clamp(-(nt * nf).sum(-1), -0.999999, 0.999999)))
        if with_cos:
            n = -(wgt[..., None] * u.flatten(1, 2)).sum(1)  # contact normal, thumb -> finger (u: f -> t)
            n = n / n.norm(dim=-1, keepdim=True).clamp(min=1e-9)
            zf = torch_einsum(geo)("bij,j->bi", poses[geo.dome[f][0]][0], geo.vz[f])
            coss.append(torch.stack(((n * zt).sum(-1), -(n * zf).sum(-1)), -1))
    out = (torch.stack(gaps, 1), torch.stack(offs, 1), torch.stack(angs, 1), poses)
    return out + (torch.stack(coss, 1),) if with_cos else out


def contact(geo, poses, f, temp: float = 0.5):
    """Thumb dome vs finger f dome at one pose: (gap mm, thumb surface point, finger surface
    point (world, softmin-weighted), unit normal thumb -> finger)."""
    torch = geo.torch
    xt, rt, _ = _dome(geo, poses, "thumb")
    xf, rf, _ = _dome(geo, poses, f)
    diff = xt[:, :, None] - xf[:, None]
    g = (diff.norm(dim=-1) - rt[None, :, None] - rf[None, None]).flatten(1) * 1000.0
    wgt = torch.softmax(-g / temp, dim=1)[..., None]
    u = (diff / diff.norm(dim=-1, keepdim=True).clamp(min=1e-9)).flatten(1, 2)  # f -> t
    pt = (wgt * (xt[:, :, None] - rt[None, :, None, None] * diff / diff.norm(dim=-1, keepdim=True).clamp(min=1e-9)).flatten(1, 2)).sum(1)
    pf = (wgt * (xf[:, None] + rf[None, None, :, None] * diff / diff.norm(dim=-1, keepdim=True).clamp(min=1e-9)).flatten(1, 2)).sum(1)
    n = -(wgt * u).sum(1)
    return -temp * torch.logsumexp(-g / temp, dim=1), pt, pf, n / n.norm(dim=-1, keepdim=True).clamp(min=1e-9)


def _to_link(poses, link, p):
    R, t = poses[link]
    return torch_einsum_any(R, p - t, "bji,bj->bi")


def _from_link(poses, link, p):
    R, t = poses[link]
    return torch_einsum_any(R, p, "bij,bj->bi") + t


def torch_einsum_any(a, b, eq):
    import torch  # noqa: PLC0415
    return torch.einsum(eq, a, b)


def touch_terms(geo, q, q_open):
    """Contact quality read where the domes first touch (touch_pose), per finger, (B, 3) each:
    cos_t, cos_f - cos(contact normal, sensor vendor z): the share of the force each sensor's
                   taxels read (sim/tactile.py); MuJoCo agrees at the physics end poses
    off          - contact point to the nearest taxel, worse sensor (mm)
    slide        - the rest of the command (touch -> command) moves the two contact points
                   relative to each other: tangential / max(normal, 1 mm); > ~0.6 slides off"""
    torch = geo.torch
    qt = touch_pose(geo, q, q_open)
    pc = geo.poses(q)
    out = {k: [] for k in ("cos_t", "cos_f", "off", "slide", "touched", "margin")}
    for k, f in enumerate(FINGERS):
        pk = geo.poses(qt[:, k])
        g, pt, pf, n = contact(geo, pk, f)
        lt, lf = geo.dome["thumb"][0], geo.dome[f][0]
        zt = torch.einsum("bij,j->bi", pk[lt][0], geo.vz["thumb"])
        zf = torch.einsum("bij,j->bi", pk[lf][0], geo.vz[f])
        out["cos_t"].append((n * zt).sum(-1))
        out["cos_f"].append(-(n * zf).sum(-1))
        _, _, tt = _dome(geo, pk, "thumb")
        _, _, tf = _dome(geo, pk, f)
        point = 0.5 * (pt + pf)
        out["off"].append(torch.maximum((point[:, None] - tt).norm(dim=-1).min(1).values,
                                        (point[:, None] - tf).norm(dim=-1).min(1).values) * 1000.0)
        # contact points carried by their links to the command pose
        dt = _from_link(pc, lt, _to_link(pk, lt, pt)) - pt
        df = _from_link(pc, lf, _to_link(pk, lf, pf)) - pf
        rel = (df - dt) * 1000.0  # finger relative to thumb, mm
        nn = -(rel * n).sum(-1)  # > 0: pressing in
        tan = (rel - (rel * n).sum(-1, keepdim=True) * n).norm(dim=-1)
        out["slide"].append(tan / torch.clamp(nn, min=1.0))
        if LOSS_WEIGHTS["first"] > 0:  # housings vs domes where the domes first touch (not overlapping)
            out["margin"].append(first_contact(geo, pk, pinch_terms(geo, qt[:, k])[0])[:, k])
        out["touched"].append((g < TOUCH_MM + 0.5).float())
    return {k: torch.stack(v, 1) for k, v in out.items() if v}


TOUCH_N = 512  # pinch samples per batch that get the touch-pose terms
COS_MIN = float(np.cos(np.radians(50.0)))  # Fz/|F| >= 0.64 on both sensors (gp pinches that load: finger ~0.65)
SLIDE_MAX = 0.6  # press tangential / normal (friction 1 in the scene; leave margin)
TOUCH_MM = 1.0  # proxy dome gap at MuJoCo first contact (inscribed spheres sit ~1 mm inside)


def touch_pose(geo, q_deg, q_open, iters: int = 14):
    """(B, 3, 16): per finger, where the domes first touch (proxy gap TOUCH_MM) on the way from
    the open-hand command q_open to the command: q_open + t*(q - q_open), t by bisection.
    Physics stops the fingers about there and the rest of the command is press force, so the
    contact geometry (normal, point) is read at this pose, not at the overlapping command
    (whose closest sphere pairs can lie on the far side of a thin sensor). t is constant to
    autograd. Samples whose domes never come within TOUCH_MM keep the command."""
    torch = geo.torch
    with torch.no_grad():
        q = q_deg.detach()
        d = q - q_open
        g1 = pinch_terms(geo, q)[0]
        lo = torch.zeros_like(g1)
        hi = torch.ones_like(g1)
        for _ in range(iters):
            mid = 0.5 * (lo + hi)
            b, n = g1.shape  # one FK for the three fingers' poses, then each finger's own gap
            g = pinch_terms(geo, (q_open + mid[..., None] * d[:, None]).reshape(b * n, 16))[0]
            g = g.reshape(b, n, n).diagonal(dim1=1, dim2=2)
            far = g > TOUCH_MM
            lo = torch.where(far, mid, lo)
            hi = torch.where(far, hi, mid)
        t = torch.where(g1 > TOUCH_MM, torch.ones_like(hi), hi)
    return q_open + t[..., None] * (q_deg[:, None] - q_open)


def losses(net, geo, batch, traj, scale: float, col_n: int, target=None):
    """``target``: operator gap (mm) -> robot sensor gap; default max(gap, 0) - PRESS_MM."""
    torch = geo.torch
    relu = torch.nn.functional.relu
    phi, base, gap, w = batch
    res = net(phi)
    q = base + res
    L = {}
    jw = torch.ones_like(res)
    for k, f in enumerate(FINGERS):
        drop = (0.9 * w[:, k:k + 1])
        jw[:, FINGER_JOINTS[f]] = jw[:, FINGER_JOINTS[f]] * (1 - drop)
    jw[:, 12:16] = jw[:, 12:16] * (1 - 0.9 * w.max(1, keepdim=True).values)
    L["base"] = (jw * (res / 10.0) ** 2).sum(1).mean()
    dist, off, ang, poses = pinch_terms(geo, q)
    wsum = w.sum().clamp(min=1.0)
    err = dist - (relu(gap) - PRESS_MM if target is None else target(gap))  # > 0: short of the target (no contact) - the worse side
    miss = (relu(err) / GAP_FAR_MM) ** 2 + (relu(-err) / GAP_SCALE_MM) ** 2
    if target is not None:  # made-up hands can be out of reach: linear far away, so they cannot dominate
        miss = 2.0 * (torch.sqrt(1.0 + miss) - 1.0)
    L["gap"] = (w * miss).sum() / wsum
    sel = torch.nonzero(w.max(1).values > 0.05)[:, 0][:TOUCH_N]
    if len(sel):
        tt = touch_terms(geo, q[sel], geo.q_open)
        ws = w[sel] * tt["touched"]
        wss = ws.sum().clamp(min=1.0)
        L["area"] = (ws * (relu(tt["off"] - TAXEL_MM) / 5.0) ** 2).sum() / wss
        L["cos"] = (ws * (relu(COS_MIN - tt["cos_t"]) ** 2 + relu(COS_MIN - tt["cos_f"]) ** 2)).sum() / wss
        L["slide"] = (ws * relu(tt["slide"] - SLIDE_MAX) ** 2).sum() / wss
        if "margin" in tt:
            L["first"] = (ws * relu(1.0 - tt["margin"]).clamp(max=6.0) ** 2).sum() / wss
    else:
        L["area"] = L["cos"] = L["slide"] = q.sum() * 0
    L["face"] = (w * relu(ang - np.radians(FACE_TOL_DEG)) ** 2).sum() / wsum
    L["palm"] = (relu(q[:, 12] - PALM_MAX_DEG) / 10.0).pow(2).mean() + \
        ((relu(q - geo.upper) + relu(geo.lower - q)) / 10.0).pow(2).sum(1).mean()
    idx = torch.randperm(len(q), device=q.device)[:col_n]
    with torch.no_grad():
        base_gaps = geo.collision_gaps(base[idx])
    worst = 0.0
    for g, gb in zip(geo.collision_gaps(q[idx]), base_gaps):
        # the proxy sits <= 1 mm inside the surface: allow 1 mm proxy overlap, or the base's own
        excess = relu(torch.clamp(gb, max=-COL_ALLOW_M) - g) / 0.001
        worst = torch.maximum(torch.as_tensor(worst, device=g.device), excess.max(1).values)
    L["col"] = (worst ** 2).mean()  # deepest new penetration per sample (mm^2)
    d = 0.02 * torch.randn_like(phi)
    L["flat"] = ((net(phi + d) + net(phi - d) - 2 * res) ** 2).sum(1).mean()
    # approach paths: (T, S, ...) trajectories
    tphi, tbase, tgap, tw = traj
    T, S = tphi.shape[:2]
    tq = tbase + net(tphi.reshape(T * S, -1)).reshape(T, S, 16)
    dq = tq[:, 1:] - tq[:, :-1]
    L["traj"] = relu(-(dq[:, 1:] * dq[:, :-1])).sum(-1).mean()
    tdist = pinch_terms(geo, tq.reshape(T * S, 16))[0].reshape(T, S, 3)
    ww = 0.5 * (tw[:, 1:] + tw[:, :-1])
    L["dir"] = (ww * relu(-(tdist[:, 1:] - tdist[:, :-1]) * (tgap[:, 1:] - tgap[:, :-1]))).sum() / ww.sum().clamp(min=1.0)
    L["lip"] = net.lipschitz_bound()
    total = sum(LOSS_WEIGHTS[k] * (scale if k in PINCH_LOSSES else 1.0) * v for k, v in L.items())
    return total, {k: float(v) for k, v in L.items()}


def load_data(path: Path, device):
    import torch

    d = np.load(path)
    t = lambda a: torch.tensor(a, device=device)  # noqa: E731
    flat = (t(d["phi"]), t(d["base"]), t(d["target_gap_mm"]), t(d["target_weight"]))
    traj_ids = d["traj"]
    ids = np.unique(traj_ids[traj_ids >= 0])
    order = np.lexsort((d["step"], traj_ids))
    sel = order[traj_ids[order] >= 0]
    steps = int(d["step"].max()) + 1
    keep = np.array([np.sum(traj_ids == i) == steps for i in ids])
    rows = sel.reshape(len(ids), steps) if keep.all() else None
    if rows is None:
        raise ValueError("incomplete trajectories in the data")
    traj = tuple(x[t(rows)] for x in flat[:1] + flat[1:])
    cal = ast.literal_eval(str(d["calibration"]))
    return flat, traj, cal


def main(argv=None) -> int:
    import torch

    from leap_teleop.config import load_manus_leap
    from leap_teleop.sim.session import USER_PC

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--data", type=Path, default=Path("learned_out/data.npz"))
    p.add_argument("--out", type=Path, default=Path("learned_out/residual.npz"))
    p.add_argument("--steps", type=int, default=6000)
    p.add_argument("--batch", type=int, default=2048)
    p.add_argument("--traj-batch", type=int, default=64)
    p.add_argument("--col-batch", type=int, default=48)
    p.add_argument("--lr", type=float, default=1e-3)
    p.add_argument("--ramp", type=float, default=0.3)
    p.add_argument("--weights", type=str, default="{}", help="override LOSS_WEIGHTS, python dict")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--device", default="cuda")
    a = p.parse_args(argv)
    LOSS_WEIGHTS.update(ast.literal_eval(a.weights))
    torch.manual_seed(a.seed)
    cfg = load_manus_leap(USER_PC / "config/manus_leap.yaml")
    geo = Geometry(cfg, a.device)
    flat, traj, cal = load_data(a.data, a.device)
    net = build().to(a.device)
    opt = torch.optim.Adam(net.parameters(), lr=a.lr)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, a.steps)
    n, nt = len(flat[0]), len(traj[0])
    t0, log = time.time(), []
    for step in range(a.steps):
        i = torch.randint(0, n, (a.batch,), device=a.device)
        j = torch.randint(0, nt, (a.traj_batch,), device=a.device)
        scale = min(1.0, (step + 1) / max(1, a.ramp * a.steps))
        total, parts = losses(net, geo, tuple(x[i] for x in flat), tuple(x[j] for x in traj), scale, a.col_batch)
        opt.zero_grad()
        total.backward()
        torch.nn.utils.clip_grad_norm_(net.parameters(), 10.0)
        opt.step()
        sched.step()
        if step % 250 == 0 or step == a.steps - 1:
            parts["total"] = float(total)
            parts["step"] = step
            log.append(parts)
            print(f"[train] {step:5d} " + " ".join(f"{k} {v:.4g}" for k, v in parts.items() if k != "step")
                  + f"  {time.time() - t0:.0f}s", flush=True)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    meta = {"data": str(a.data), "steps": a.steps, "weights": LOSS_WEIGHTS, "calibration": cal,
            "face_tol_deg": FACE_TOL_DEG, "taxel_mm": TAXEL_MM, "press_mm": PRESS_MM, "final": log[-1]}
    export_npz(net, a.out, meta)
    a.out.with_suffix(".log.json").write_text(json.dumps(log), encoding="utf-8")
    print(f"[train] -> {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
