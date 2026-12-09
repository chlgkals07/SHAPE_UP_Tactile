"""Differentiable LEAP V7 geometry for training the learned retargeting map (torch).

- ``TorchFK``: batched forward kinematics from the URDF (same frames as ``kinematics.Chain``
  and as the MuJoCo bodies; frame = palm_lower's parent ``base``).
- ``build_collision`` / ``CollisionModel``: the LEAP collision geoms of the MuJoCo V7 scene.
  Convex meshes (MuJoCo collides meshes by their convex hull) are covered by inscribed spheres
  (greedy on an interior grid, <= ~1 mm short of the surface); boxes are kept exact and tested
  sphere-vs-box. Only body pairs MuJoCo tests (not parent-child, not palm vs the MCP links)
  and only sphere pairs that can come close. Checked against MuJoCo by
  ``tests/test_learned_geometry.py``; losses add a margin.
- ``SensorFaces``: tip sensor face centre / normal / taxels per digit (link frame).

Torch is imported lazily so leap_teleop keeps running with numpy only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from leap_teleop.kinematics import load_chain

ASSETS = Path(__file__).resolve().parents[3] / "assets" / "leap_v7"
V7_URDF = ASSETS / "leap_v7_right.urdf"
SPHERES_JSON = ASSETS / "collision_spheres.json"
SENSORS_JSON = ASSETS / "sensors.json"
DIGITS = ("thumb", "index", "middle", "ring")
TIP_PLACE = {d: f"{d}_tip" for d in DIGITS}
PALM_EXCLUDE = ("mcp_joint", "mcp_joint_2", "mcp_joint_3", "thumb_temp_base")


class TorchFK:
    """Batched FK. ``forward(q)`` (B, 16) rad -> {link: (R (B,3,3), p (B,3))}."""

    def __init__(self, urdf: Path = V7_URDF, device="cpu", dtype=None) -> None:
        import torch

        self.torch = torch
        dtype = dtype or torch.float32
        chain = load_chain(urdf)
        joints = list(chain._by_child.values())
        order = []
        children = {j.parent: [] for j in joints}
        for j in joints:
            children.setdefault(j.parent, []).append(j)
        roots = [j.parent for j in joints if j.parent not in chain._by_child]
        stack = list(dict.fromkeys(roots))
        while stack:
            link = stack.pop(0)
            for j in children.get(link, []):
                order.append(j)
                stack.append(self._child_of(chain, j))
        self.root = roots[0]
        self.order = order
        self.child = [self._child_of(chain, j) for j in order]
        t = lambda a: torch.as_tensor(np.asarray(a), dtype=dtype, device=device)  # noqa: E731
        self.origin_R = [t(j.origin_rotation) for j in order]
        self.origin_p = [t(j.origin_xyz) for j in order]
        self.axis = [None if j.axis is None else t(j.axis) for j in order]
        self.index = [None if j.axis is None else int(j.name) for j in order]
        self.lower = t([chain._by_name[str(i)].lower for i in range(16)])
        self.upper = t([chain._by_name[str(i)].upper for i in range(16)])
        self.parent = {c: j.parent for c, j in zip(self.child, order)}

    @staticmethod
    def _child_of(chain, joint) -> str:
        return next(c for c, j in chain._by_child.items() if j is joint)

    def forward(self, q):
        torch = self.torch
        b = q.shape[0]
        eye = torch.eye(3, dtype=q.dtype, device=q.device).expand(b, 3, 3)
        poses = {self.root: (eye, torch.zeros(b, 3, dtype=q.dtype, device=q.device))}
        for j, child in enumerate(self.child):
            R0, p0 = poses[self.order[j].parent]
            R = R0 @ self.origin_R[j]
            p = p0 + R0 @ self.origin_p[j]
            if self.axis[j] is not None:
                R = R @ _rodrigues(self.axis[j], q[:, self.index[j]])
            poses[child] = (R, p)
        return poses


def _rodrigues(axis, angle):
    import torch

    k = torch.zeros(3, 3, dtype=angle.dtype, device=angle.device)
    k[0, 1], k[0, 2], k[1, 0], k[1, 2], k[2, 0], k[2, 1] = -axis[2], axis[1], axis[2], -axis[0], -axis[1], axis[0]
    s, c = torch.sin(angle)[:, None, None], torch.cos(angle)[:, None, None]
    eye = torch.eye(3, dtype=angle.dtype, device=angle.device)
    return eye + s * k + (1.0 - c) * (k @ k)


# ---- collision spheres -------------------------------------------------------------------
def _geom_points_local(model, g) -> np.ndarray:
    """Convex vertices of geom g in its body frame."""
    import mujoco

    pos, mat = model.geom_pos[g], np.zeros(9)
    mujoco.mju_quat2Mat(mat, model.geom_quat[g])
    mat = mat.reshape(3, 3)
    if model.geom_type[g] == mujoco.mjtGeom.mjGEOM_BOX:
        h = model.geom_size[g]
        local = np.array([[sx, sy, sz] for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)]) * h
    elif model.geom_type[g] == mujoco.mjtGeom.mjGEOM_MESH:
        mid = model.geom_dataid[g]
        a, n = model.mesh_vertadr[mid], model.mesh_vertnum[mid]
        local = model.mesh_vert[a:a + n].astype(np.float64)
    else:
        raise ValueError(f"geom type {model.geom_type[g]} not handled")
    return local @ mat.T + pos


def _cover(points: np.ndarray, step: float = 0.0008, min_r: float = 0.0015,
           max_spheres: int = 64, tol: float = 0.001) -> np.ndarray:
    """Inscribed spheres (x, y, z, r) covering the convex hull of ``points`` (m)."""
    from scipy.spatial import ConvexHull

    hull = ConvexHull(points)
    eq = hull.equations  # n.x + d <= 0 inside, |n| = 1
    lo, hi = points.min(0), points.max(0)
    axes = [np.arange(lo[i] + step / 2, hi[i], step) if hi[i] - lo[i] > step else np.array([(lo[i] + hi[i]) / 2])
            for i in range(3)]
    grid = np.stack(np.meshgrid(*axes, indexing="ij"), -1).reshape(-1, 3)
    depth = -(grid @ eq[:, :3].T + eq[:, 3]).max(1)  # distance to the hull surface, > 0 inside
    inside = depth > 0
    grid, depth = grid[inside], depth[inside]
    if len(grid) == 0:  # thinner than the grid: one sphere at the centroid
        c = points.mean(0)
        return np.array([[*c, max(min_r, 0.5 * float(np.ptp(points, 0).min()))]])
    need = depth >= min(min_r, depth.max())  # points a sphere of radius >= min_r can still reach
    covered = np.zeros(len(grid), bool)
    out = []
    while (need & ~covered).any() and len(out) < max_spheres:
        # deepest uncovered point, so each sphere is as large as the shape allows there
        cand = np.where(need & ~covered)[0]
        i = cand[np.argmax(depth[cand])]
        c, r = grid[i], depth[i]
        out.append([*c, r])
        # interior points within tol of a sphere count as covered (spheres stop <= tol short)
        covered |= np.linalg.norm(grid - c, axis=1) <= r + tol
    return np.array(out)


def _box_local(model, g) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(centre, rotation, half sizes) of box geom g in its body frame."""
    import mujoco

    mat = np.zeros(9)
    mujoco.mju_quat2Mat(mat, model.geom_quat[g])
    return model.geom_pos[g].copy(), mat.reshape(3, 3), model.geom_size[g].copy()


def _allowed(a: str, b: str, parent: dict[str, str]) -> bool:
    """Body pairs MuJoCo tests in the V7 scene (not parent-child, not the palm excludes)."""
    if a == b or parent.get(a) == b or parent.get(b) == a:
        return False
    return not ({a, b} & {"palm_lower"} and ({a, b} - {"palm_lower"}) <= set(PALM_EXCLUDE))


def build_collision(out: Path = SPHERES_JSON, reach_mm: float = 4.0, samples: int = 20480,
                    device: str = "cpu") -> dict:
    """Collision proxy of the V7 scene, written to JSON.

    - spheres: every collision geom (boxes and convex meshes) covered by inscribed spheres;
    - boxes: the box geoms exactly (MuJoCo's own shape);
    - pairs: per allowed body pair, sphere-vs-box when one side is made of boxes only
      (exact on that side), else sphere-vs-sphere; kept only if the two come within reach_mm
      for some of ``samples`` uniform random joint vectors (pairs that never get close
      cannot matter).
    """
    import torch

    from leap_teleop.sim.scene import build_scene

    model, _ = build_scene(hand="v7")
    sensor_geoms = {model.geom(f"{place}_sensor").id: d for d, place in TIP_PLACE.items()}
    spheres, boxes, body_types = [], [], {}
    for g in range(model.ngeom):
        body = model.body(model.geom_bodyid[g]).name
        if body.startswith("human") or body == "world" or not (model.geom_contype[g] or model.geom_conaffinity[g]):
            continue
        is_box = int(model.geom_type[g]) == 6
        body_types.setdefault(body, set()).add("box" if is_box else "mesh")
        tag = f"tip_sensor:{sensor_geoms[g]}" if g in sensor_geoms else ""
        for x, y, z, r in _cover(_geom_points_local(model, g)):
            spheres.append([body, float(x), float(y), float(z), float(r), tag, int(g)])
        if is_box:
            c, rot, h = _box_local(model, g)
            boxes.append([body, c.tolist(), rot.tolist(), h.tolist(), int(g)])
    fk = TorchFK(device=device)
    links = sorted(body_types)
    box_only = {b for b, t in body_types.items() if t == {"box"}}
    cm = CollisionModel({"spheres": spheres, "boxes": boxes, "ss": [], "sb": []}, fk, device=device)
    ss, sb = [], []
    sidx = {b: [i for i, r in enumerate(spheres) if r[0] == b] for b in links}
    bidx = {b: [i for i, r in enumerate(boxes) if r[0] == b] for b in links}
    for i, a in enumerate(links):
        for b in links[i + 1:]:
            if not _allowed(a, b, fk.parent):
                continue
            if b in box_only or a in box_only:
                # spheres of one side against the exact boxes of the other; both ways when
                # both sides are boxes (inscribed spheres of a thin box miss its corners)
                for s_side, b_side in ((a, b), (b, a)):
                    if b_side in box_only:
                        sb += [(x, y) for x in sidx[s_side] for y in bidx[b_side]]
            else:
                ss += [(x, y) for x in sidx[a] for y in sidx[b]]
    ss, sb = torch.tensor(ss, device=device), torch.tensor(sb, device=device)
    gen = torch.Generator(device=device).manual_seed(0)
    mins = [torch.full((len(ss),), 9.0, device=device), torch.full((len(sb),), 9.0, device=device)]
    for _ in range(samples // 64):
        q = fk.lower + (fk.upper - fk.lower) * torch.rand(64, 16, device=device, generator=gen)
        sw, bc, br, bh = cm.world(q)
        for k, (pairs, fn) in enumerate(((ss, cm.ss_gap), (sb, cm.sb_gap))):
            for c in range(0, len(pairs), 250_000):
                mins[k][c:c + 250_000] = torch.minimum(
                    mins[k][c:c + 250_000], fn(pairs[c:c + 250_000], sw, bc, br, bh).min(0).values)
    keep_ss = ss[mins[0] < reach_mm / 1000.0].tolist()
    keep_sb = sb[mins[1] < reach_mm / 1000.0].tolist()
    data = {"note": "LEAP V7 collision proxy (body = URDF link frame, m): inscribed spheres per geom, "
                    "exact boxes, and the sphere-sphere / sphere-box pairs that can come within "
                    f"{reach_mm} mm. Built by leap_teleop.learned.geometry.build_collision.",
            "spheres": spheres, "boxes": boxes, "ss": keep_ss, "sb": keep_sb}
    Path(out).write_text(json.dumps(data), encoding="utf-8")
    return data


class CollisionModel:
    """Signed gaps (m, < 0 = penetration) for the proxy pairs, batched in torch.

    ``ignore_tags``: sphere-sphere pairs between two tip sensors are flagged so a loss can
    leave them out (the pinch term owns sensor-sensor contact)."""

    def __init__(self, data: dict, fk: TorchFK, device="cpu") -> None:
        import torch

        self.torch, self.fk = torch, fk
        links = sorted({r[0] for r in data["spheres"]} | {r[0] for r in data["boxes"]})
        self.links = links
        li = {l: i for i, l in enumerate(links)}
        t = lambda a, dt=torch.float32: torch.tensor(a, dtype=dt, device=device)  # noqa: E731
        sp = data["spheres"]
        self.s_link = t([li[r[0]] for r in sp], torch.long)
        self.s_c = t([r[1:4] for r in sp])
        self.s_r = t([r[4] for r in sp])
        self.s_sensor = [r[5].split(":")[1] if r[5] else "" for r in sp]
        bx = data["boxes"] or [["palm_lower", [0, 0, 0], np.eye(3).tolist(), [0, 0, 0], -1]]
        self.b_link = t([li[r[0]] for r in bx], torch.long)
        self.b_c, self.b_R, self.b_h = t([r[1] for r in bx]), t([r[2] for r in bx]), t([r[3] for r in bx])
        self.ss = t(data["ss"], torch.long).reshape(-1, 2)
        self.sb = t(data["sb"], torch.long).reshape(-1, 2)
        sens = np.array([bool(x) for x in self.s_sensor])
        if len(self.ss):
            ss = self.ss.cpu().numpy()
            self.ss_sensor_pair = t(sens[ss[:, 0]] & sens[ss[:, 1]], torch.bool)
        else:
            self.ss_sensor_pair = t([], torch.bool)
        self.ss_body = (self.s_link[self.ss[:, 0]], self.s_link[self.ss[:, 1]]) if len(self.ss) else None
        self.sb_body = (self.s_link[self.sb[:, 0]], self.b_link[self.sb[:, 1]]) if len(self.sb) else None

    @classmethod
    def load(cls, fk: TorchFK, path: Path = SPHERES_JSON, device="cpu") -> "CollisionModel":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")), fk, device)

    def world(self, q, poses=None):
        """Sphere centres (B, S, 3), box centres (B, X, 3), rotations (B, X, 3, 3), half sizes."""
        torch = self.torch
        poses = poses or self.fk.forward(q)
        R = torch.stack([poses[l][0] for l in self.links], 1)
        P = torch.stack([poses[l][1] for l in self.links], 1)
        sw = torch.einsum("bnij,nj->bni", R[:, self.s_link], self.s_c) + P[:, self.s_link]
        Rb = R[:, self.b_link]
        bc = torch.einsum("bnij,nj->bni", Rb, self.b_c) + P[:, self.b_link]
        br = Rb @ self.b_R
        return sw, bc, br, self.b_h

    def ss_gap(self, pairs, sw, *_):
        a, b = pairs[:, 0], pairs[:, 1]
        return (sw[:, a] - sw[:, b]).norm(dim=-1) - self.s_r[a] - self.s_r[b]

    def sb_gap(self, pairs, sw, bc, br, bh):
        torch = self.torch
        s, x = pairs[:, 0], pairs[:, 1]
        local = torch.einsum("bnji,bnj->bni", br[:, x], sw[:, s] - bc[:, x])  # box frame
        d = local.abs() - bh[x]
        outside = d.clamp(min=0).norm(dim=-1)
        inside = d.max(dim=-1).values.clamp(max=0)
        return outside + inside - self.s_r[s]

    def gaps(self, q, poses=None):
        """(ss gaps (B, P1), sb gaps (B, P2))."""
        sw, bc, br, bh = self.world(q, poses)
        return self.ss_gap(self.ss, sw), self.sb_gap(self.sb, sw, bc, br, bh)


# ---- sensors -----------------------------------------------------------------------------
@dataclass(frozen=True)
class SensorFace:
    link: str
    center: np.ndarray  # outer surface point (config thumb_face.sensors, m)
    normal: np.ndarray  # outward unit normal
    taxels: np.ndarray  # (n, 3) link frame, m
    radius: float  # active-area radius around the centre, in the face plane (m)


def sensor_faces(cfg) -> dict[str, SensorFace]:
    """Tip sensor faces from the retargeter config (centre/normal) + sensors.json taxels."""
    data = {s["place"]: s for s in json.loads(SENSORS_JSON.read_text(encoding="utf-8"))["sensors"]}
    out = {}
    for d in DIGITS:
        f = cfg.thumb_face.sensors[d]
        tax = np.array(data[TIP_PLACE[d]]["taxels_m"])
        rel = tax - f.center_m
        inplane = rel - np.outer(rel @ f.normal, f.normal)
        # taxels lying within 45 deg of the face normal (the pulp side of the dome)
        facing = (rel @ f.normal) / np.maximum(np.linalg.norm(rel, axis=1), 1e-9) < -np.cos(np.radians(45))
        r = float(np.percentile(np.linalg.norm(inplane[facing], axis=1), 90)) if facing.any() else 0.006
        out[d] = SensorFace(f.link, np.asarray(f.center_m), np.asarray(f.normal), tax, r)
    return out
