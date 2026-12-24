"""Build the LEAP V7 URDF (our hand: +4 mm distal motors, new fingertips, Paxini) from the STEP.

    pip install gmsh scipy trimesh fast-simplification
    python3 -m leap_teleop.sim.build_leap_v7 --step ../LEAP_V7_COMPLETE.step

Output: user_pc/assets/leap_v7/ (leap_v7_right.urdf, meshes/*.stl, sensors.json, report.json).

How it works
1. Mesh every STEP solid (gmsh / OpenCASCADE), mm, CAD frame.
2. CAD -> URDF frame: the CAD axes are a 90-degree permutation of the URDF axes
   (CAD x = fingers = URDF z, CAD y = URDF y, CAD -z = palm side = URDF x). The translation is
   fitted on the stock parts (palm, MCP links, PIP motors) against the dex-urdf meshes.
3. Kinematics = dex-urdf LEAP, except joints 3/7/11 (DIP -> fingertip): +4 mm, because the
   distal motors are the "+4 mm" version. Measured on the CAD: the fingertip horns sit
   4.2 +/- 0.3 mm further out than in the URDF; the thumb matches the URDF.
4. Links the V7 did not change (palm, MCP, PIP, thumb base/pip/dip) keep the dex-urdf meshes
   and boxes. For the changed links (dip*, fingertip*, thumb_fingertip) every CAD part is moved
   into the link frame at q = 0, lightly decimated for display, and collides as its convex
   hull. Paxini sensing parts get named collision geoms (<digit>_tip_sensor, <digit>_pad_sensor).
5. *_tip_head (the fingertip point the IK uses) moves to the new fingertip ends.
"""

from __future__ import annotations

import argparse
import copy
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np

from leap_teleop.kinematics import LEAP_URDF, load_chain

OUT_DIR = LEAP_URDF.parent / "leap_v7"
DISTAL_PLUS_M = 0.004
DISTAL_JOINTS = ("3", "7", "11")
CAD_TO_URDF_R = np.array([[0.0, 0.0, -1.0], [0.0, 1.0, 0.0], [1.0, 0.0, 0.0]])
STOCK_FIT = ("palm_lower", "mcp_joint", "mcp_joint_2", "mcp_joint_3", "pip", "pip_2", "pip_3")
CHANGED_LINKS = ("dip", "dip_2", "dip_3", "fingertip", "fingertip_2", "fingertip_3",
                 "thumb_fingertip")
DIGIT_OF_LINK = {"dip": "index", "fingertip": "index", "dip_2": "middle", "fingertip_2": "middle",
                 "dip_3": "ring", "fingertip_3": "ring", "thumb_fingertip": "thumb"}
TIP_HEADS = {"index_tip_head": "fingertip", "middle_tip_head": "fingertip_2",
             "ring_tip_head": "fingertip_3", "thumb_tip_head": "thumb_fingertip"}
HAND_RGBA = "0.5 0.5 0.5 1"       # the grey MuJoCo gives the dex-urdf LEAP (no material) ...
SENSOR_RGBA = "0.12 0.12 0.13 1"  # ... except the Paxini sensors (dark, like the real modules)


STOCK_PART_LINK = {"palm_lower": "palm_lower", "mcp_joint": "mcp_joint", "mcp_joint_2": "mcp_joint_2",
                   "mcp_joint_3": "mcp_joint_3", "pip": "pip", "pip_2": "pip_2", "pip_3": "pip_3",
                   "pip_4": "thumb_temp_base", "thumb_pip": "thumb_pip",
                   "thumb_dip_STOCK": "thumb_dip"}


def link_of(part: str) -> str:
    """URDF link a CAD part belongs to (by the CAD's naming); the rest is the V7 thumb tip."""
    if part in STOCK_PART_LINK:
        return STOCK_PART_LINK[part]
    for prefix in ("fingertip_2", "fingertip_3", "fingertip", "dip_2", "dip_3", "dip"):
        if part.startswith(prefix + "_"):
            return prefix
    return "thumb_fingertip"


def role_of(part: str) -> str:
    """sensor_tip, sensor_pad, sensor_body, hardware, motor, tpu, print."""
    if "S2015_0" in part:
        return "sensor_tip"
    if "S1610_ENVELOPE" in part or "S1610_cap" in part:
        return "sensor_pad"
    if "S1610_case" in part or "S2015_1" in part:
        return "sensor_body"
    if any(k in part for k in ("connector", "side_head", "M1_4_head")):
        return "hardware"
    if "motor" in part or "STOCK" in part or part in ("pip", "pip_2", "pip_3", "pip_4"):
        return "motor"
    if "TPU" in part:
        return "tpu"
    return "print"


# ---- STEP -> meshes --------------------------------------------------------------------------
def mesh_step(step: Path, keep=None, size_max: float = 3.0, size_min: float = 0.4,
              per_2pi: int = 12) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """{part name: (vertices mm, faces)} for the STEP solids whose name passes ``keep``."""
    import gmsh

    gmsh.initialize()
    gmsh.option.setNumber("General.Terminal", 0)
    gmsh.option.setNumber("Geometry.OCCImportLabels", 1)
    gmsh.model.occ.importShapes(str(step))
    gmsh.model.occ.synchronize()
    if keep is not None:
        # Hide the other solids and mesh only what is visible (occ.remove on this STEP stalls).
        drop = [(3, t) for _, t in gmsh.model.getEntities(3)
                if not keep(gmsh.model.getEntityName(3, t).split("/")[-1])]
        gmsh.model.setVisibility(drop, 0, recursive=True)
        gmsh.option.setNumber("Mesh.MeshOnlyVisible", 1)
    gmsh.option.setNumber("Mesh.MeshSizeMin", size_min)
    gmsh.option.setNumber("Mesh.MeshSizeMax", size_max)
    gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", per_2pi)
    gmsh.option.setNumber("Mesh.Algorithm", 6)
    gmsh.option.setNumber("General.NumThreads", 4)
    gmsh.option.setNumber("Mesh.MaxNumThreads2D", 4)
    gmsh.model.mesh.generate(2)
    parts = {}
    for _, tag in gmsh.model.getEntities(3):
        name = gmsh.model.getEntityName(3, tag).split("/")[-1]
        if keep is not None and not keep(name):
            continue
        vertices, faces, index = [], [], {}
        for _, surf in gmsh.model.getBoundary([(3, tag)], oriented=False):
            node_tags, coords, _ = gmsh.model.mesh.getNodes(2, surf, includeBoundary=True)
            for node, xyz in zip(node_tags, coords.reshape(-1, 3)):
                if node not in index:
                    index[node] = len(vertices)
                    vertices.append(xyz)
            types, _, nodes = gmsh.model.mesh.getElements(2, surf)
            for kind, ns in zip(types, nodes):
                if kind == 2:  # 3-node triangle
                    faces.extend([[index[n] for n in tri] for tri in ns.reshape(-1, 3)])
        parts[name] = (np.array(vertices), np.array(faces, dtype=np.int64))
    gmsh.finalize()
    return parts


def surface_samples(v, f, n, rng):
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    area = np.linalg.norm(np.cross(b - a, c - a), axis=1) / 2
    idx = rng.choice(len(f), n, p=area / area.sum())
    u, w = rng.random((n, 1)), rng.random((n, 1))
    flip = (u + w) > 1
    u[flip], w[flip] = 1 - u[flip], 1 - w[flip]
    return a[idx] + u * (b[idx] - a[idx]) + w * (c[idx] - a[idx])


# ---- frames ------------------------------------------------------------------------------------
def stock_world_points_mm(model) -> dict[str, np.ndarray]:
    """dex-urdf visual mesh vertices per link, world (= URDF root) frame at q = 0, mm."""
    import mujoco

    data = mujoco.MjData(model)
    mujoco.mj_kinematics(model, data)
    out: dict[str, list] = {}
    for g in range(model.ngeom):
        if model.geom_type[g] != mujoco.mjtGeom.mjGEOM_MESH or model.geom_group[g] != 1:
            continue
        mesh = model.geom_dataid[g]
        start, count = model.mesh_vertadr[mesh], model.mesh_vertnum[mesh]
        verts = model.mesh_vert[start:start + count]
        world = data.geom_xpos[g] + verts @ data.geom_xmat[g].reshape(3, 3).T
        out.setdefault(model.body(model.geom_bodyid[g]).name, []).append(world * 1000.0)
    return {k: np.concatenate(v) for k, v in out.items()}


def fit_translation(parts, stock, rng) -> tuple[np.ndarray, float]:
    """t (mm) with URDF = R @ CAD + t, R fixed to the axis permutation; trimmed ICP."""
    from scipy.spatial import cKDTree

    src = np.concatenate([surface_samples(*parts[p], 6000, rng) for p in STOCK_FIT]) @ CAD_TO_URDF_R.T
    dst = np.concatenate([stock[p] for p in STOCK_FIT])
    tree = cKDTree(dst)
    t = dst.mean(0) - src.mean(0)
    for _ in range(60):
        d, j = tree.query(src + t)
        keep = d < np.percentile(d, 85)
        t = t + (dst[j[keep]] - (src[keep] + t)).mean(0)
    d, _ = tree.query(src + t)
    return t, float(np.median(d))


def modified_urdf_root() -> ET.Element:
    root = ET.parse(LEAP_URDF).getroot()
    for joint in root.findall("joint"):
        if joint.get("name") in DISTAL_JOINTS:
            origin = joint.find("origin")
            xyz = np.array(origin.get("xyz").split(), dtype=float)
            xyz[1] -= DISTAL_PLUS_M  # dip frame -y points along the finger at q = 0
            origin.set("xyz", " ".join(f"{v:.6g}" for v in xyz))
    return root


# ---- Paxini --------------------------------------------------------------------------------
PAXINI_DATA = LEAP_URDF.parents[2] / "third_party" / "paxini" / "paxini_sdk" / "data"
SENSOR_MODELS = {"tip": ("PXSR-STDDP03G", "pxsr_stddp03g_points.json"),   # DP-S2015-Elite, 52
                 "pad": ("PXSR-STDIP03B", "pxsr_stdip03b_points.json")}   # IP-S1610-Elite, 25


def vendor_taxels(segment: str) -> np.ndarray:
    data = json.loads((PAXINI_DATA / SENSOR_MODELS[segment][1]).read_text(encoding="utf-8"))
    return np.array([[p["x_mm"], p["y_mm"], p["z_mm"]] for p in data["points"]]) / 1000.0


def place_sensor(segment: str, body_v: np.ndarray, out_hint: np.ndarray, y_hint: np.ndarray):
    """Vendor sensor frame in the link frame from the CAD sensor body.

    z = outward normal (the body's thinnest principal axis, signed toward ``out_hint``),
    y = the body's longest in-plane axis (the vendor y is the long side of both sensors),
    signed toward ``y_hint``; base plane z = 0 on the inner face. Tip (S2015): the rounded end
    (vendor y max) at the body's far end along y. Pad (S1610): vendor y centred on the body.
    """
    centre = body_v.mean(0)
    _, _, axes = np.linalg.svd(body_v - centre)
    z = axes[2] * np.sign(axes[2] @ out_hint)
    in_plane = [a - (a @ z) * z for a in axes[:2]]
    extents = [np.ptp((body_v - centre) @ (a / np.linalg.norm(a))) for a in in_plane]
    y = in_plane[int(np.argmax(extents))]
    y /= np.linalg.norm(y)
    y *= np.sign(y @ y_hint) or 1.0
    x = np.cross(y, z)
    rot = np.column_stack((x, y, z))
    local = (body_v - centre) @ rot
    taxels = vendor_taxels(segment)
    origin_local = np.array([0.5 * (local[:, 0].max() + local[:, 0].min()), 0.0, local[:, 2].min()])
    if segment == "tip":
        origin_local[1] = local[:, 1].max() - taxels[:, 1].max()
    else:
        origin_local[1] = 0.5 * (local[:, 1].max() + local[:, 1].min()) - 0.5 * (
            taxels[:, 1].max() + taxels[:, 1].min())
    origin = centre + rot @ origin_local
    return rot, origin, origin + taxels @ rot.T


def rot_z(angle: float) -> np.ndarray:
    c, s_ = np.cos(angle), np.sin(angle)
    return np.array([[c, -s_, 0.0], [s_, c, 0.0], [0.0, 0.0, 1.0]])


def fit_taxels_to_surface(taxels: np.ndarray, rot0: np.ndarray, origin0: np.ndarray,
                          surface: np.ndarray, rotate: bool = True, iters: int = 80):
    """ICP of the vendor taxel cloud (with its dome curvature) onto the CAD sensor's outer
    surface, from the frame place_sensor guessed. ``rotate`` False = translation only (flat pads:
    a plane does not fix the in-plane angle, the CAD outline from place_sensor does). With
    rotation, the frame turned 180 degrees about its normal is also tried and only kept if it
    fits clearly better. Returns (rot, origin, placed taxels, median distance m)."""
    from scipy.spatial import cKDTree

    tree = cKDTree(surface)
    results = []
    for turn in ((0.0, np.pi) if rotate else (0.0,)):
        rot = rot0 @ rot_z(turn)
        origin = origin0.copy()
        for _ in range(iters):
            placed = origin + taxels @ rot.T
            d, j = tree.query(placed)
            keep = d <= np.percentile(d, 90)
            a, b = placed[keep], surface[j[keep]]
            ca, cb = a.mean(0), b.mean(0)
            if rotate:
                u, _, vt = np.linalg.svd((a - ca).T @ (b - cb))
                step = vt.T @ np.diag([1.0, 1.0, np.sign(np.linalg.det(vt.T @ u.T))]) @ u.T
            else:
                step = np.eye(3)
            rot, origin = step @ rot, step @ (origin - ca) + cb
        placed = origin + taxels @ rot.T
        err = float(np.median(tree.query(placed)[0]))
        if rot[:, 2] @ rot0[:, 2] > 0.8:
            results.append((rot, origin, placed, err))
    best = results[0]
    if len(results) > 1 and results[1][3] < 0.8 * best[3]:
        best = results[1]
    return best


def outer_surface(v: np.ndarray, f: np.ndarray, normal: np.ndarray, n: int = 20000):
    """Dense points on the faces of a sensor mesh that do not face back into the finger."""
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    fn = np.cross(b - a, c - a)
    area = np.linalg.norm(fn, axis=1)
    ok = (fn @ normal) / np.maximum(area, 1e-12) > -0.2
    rng = np.random.default_rng(1)
    return surface_samples(v, f[ok], n, rng)


# ---- build -------------------------------------------------------------------------------------
def decimate(v, f, target):
    import fast_simplification

    if len(f) <= target:
        return v, f
    v2, f2 = fast_simplification.simplify(v.astype(np.float32), f.astype(np.int32),
                                          target_reduction=1.0 - target / len(f))
    return v2.astype(np.float64), f2.astype(np.int64)


def write_stl(path: Path, v, f) -> None:
    import trimesh

    trimesh.Trimesh(v, f, process=False).export(path)


# Parts whose convex hull would cover the sensor they hold: the finger tip shell (P7) is a cup
# around the S2015; as one hull it fills the cup (28 % of the sensor's tip end). These collide as
# a CoACD convex decomposition instead. The three P7 are the same part: decomposed once.
DECOMPOSE_SUFFIX = "_P7"
DECOMPOSE_LINKS = ("fingertip", "fingertip_2", "fingertip_3")


def convex_pieces(v: np.ndarray, f: np.ndarray, cache: Path | None) -> list[tuple]:
    if cache is not None and cache.is_file():
        data = np.load(cache, allow_pickle=True)
        return list(data["pieces"])
    import coacd

    coacd.set_log_level("error")
    pieces = coacd.run_coacd(coacd.Mesh(v, f), threshold=0.03, max_convex_hull=16)
    if cache is not None:
        np.savez_compressed(cache, pieces=np.array(pieces, dtype=object))
    return pieces


FINE_MESH = dict(size_max=1.5, size_min=0.2, per_2pi=20)  # changed links, for display


def build(step: Path, out_dir: Path = OUT_DIR, cache: Path | None = None,
          fine_cache: Path | None = None, pieces_cache: Path | None = None, log=print) -> dict:
    import trimesh

    from leap_teleop.sim.assets import load_leap_model

    rng = np.random.default_rng(0)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "meshes").mkdir(exist_ok=True)
    if cache is not None and cache.is_file():
        data = np.load(cache, allow_pickle=True)
        parts = {k: tuple(v) for k, v in data["parts"].item().items()}
    else:
        log("[v7] meshing the STEP (a few minutes)")
        parts = mesh_step(step)
        if cache is not None:
            np.savez_compressed(cache, parts=np.array(parts, dtype=object))
    log(f"[v7] {len(parts)} solids")
    # The changed links are meshed again, finer (the stock parts above are only for the fit).
    if fine_cache is not None and fine_cache.is_file():
        data = np.load(fine_cache, allow_pickle=True)
        fine = {k: tuple(v) for k, v in data["parts"].item().items()}
    else:
        log("[v7] fine meshing of the changed links (several minutes)")
        fine = mesh_step(step, keep=lambda n: link_of(n) in CHANGED_LINKS, **FINE_MESH)
        if fine_cache is not None:
            np.savez_compressed(fine_cache, parts=np.array(fine, dtype=object))

    stock = stock_world_points_mm(load_leap_model())
    t_mm, residual = fit_translation(parts, stock, rng)
    log(f"[v7] CAD->URDF translation {np.round(t_mm, 2).tolist()} mm, stock residual {residual:.2f} mm")

    root = modified_urdf_root()
    tmp = out_dir / "_kinematics.urdf"
    ET.ElementTree(root).write(tmp)
    chain = load_chain(tmp)
    tmp.unlink()

    def to_link(v_mm, link):
        rot, pos = chain.link_pose(link, {})
        world = (v_mm @ CAD_TO_URDF_R.T + t_mm) / 1000.0
        return (world - pos) @ rot

    links = {el.get("name"): el for el in root.findall("link")}
    by_link: dict[str, dict[str, list]] = {}
    for name, (v, f) in parts.items():
        link, role = link_of(name), role_of(name)
        if link in CHANGED_LINKS:
            v, f = fine[name]
        by_link.setdefault(link, {}).setdefault(role, []).append((name, to_link(v, link), f))

    report = {"translation_mm": t_mm.tolist(), "stock_residual_mm": residual,
              "distal_plus_mm": DISTAL_PLUS_M * 1000, "links": {}, "tip_heads": {}}
    # Unchanged links keep the dex-urdf meshes (clean, light); point them at user_pc/assets/meshes.
    for mesh in root.iter("mesh"):
        if mesh.get("filename", "").startswith("meshes/"):
            mesh.set("filename", "../" + mesh.get("filename"))
    for link, roles in by_link.items():
        if link not in CHANGED_LINKS:
            continue
        el = links[link]
        for child in list(el):
            if child.tag in ("visual", "collision"):
                el.remove(child)
        report["links"][link] = {}
        for role, items in roles.items():
            report["links"][link][role] = {}
            for part, pv, pf in items:  # one visual per CAD part, lightly decimated
                vd, fd = decimate(pv, pf, 2000 if role == "hardware" else 12000)
                mesh_name = f"{link}__{part}.stl"
                write_stl(out_dir / "meshes" / mesh_name, vd, fd)
                visual = ET.SubElement(el, "visual", name=f"{link}__{part}__{role}")
                ET.SubElement(visual, "origin", xyz="0 0 0", rpy="0 0 0")
                ET.SubElement(ET.SubElement(visual, "geometry"), "mesh",
                              filename=f"meshes/{mesh_name}")
                report["links"][link][role][part] = int(len(fd))
            if link not in CHANGED_LINKS or role == "hardware":
                continue
            # Collision: one convex hull per CAD part (MuJoCo collides meshes by their hull),
            # except the tip shells, which get their convex decomposition (see DECOMPOSE_*).
            for part, pv, pf in items:
                if link in DECOMPOSE_LINKS and part.endswith(DECOMPOSE_SUFFIX):
                    if "p7_pieces" not in report:
                        log("[v7] convex decomposition of the tip shell (several minutes)")
                        ref_v, ref_f = next((v, f) for p_, v, f in by_link["fingertip"]["print"]
                                            if p_.endswith(DECOMPOSE_SUFFIX))
                        ref_v, ref_f = decimate(ref_v, ref_f, 12000)
                        pieces = convex_pieces(ref_v, ref_f, pieces_cache)
                        report["p7_pieces"] = len(pieces)
                    for k, (cv, cf) in enumerate(pieces):
                        hull = trimesh.Trimesh(cv, cf).convex_hull
                        piece_name = f"{link}__{part}__cvx{k}.stl"
                        write_stl(out_dir / "meshes" / piece_name, hull.vertices, hull.faces)
                        col = ET.SubElement(el, "collision", name=f"{link}__{part}__cvx{k}")
                        ET.SubElement(col, "origin", xyz="0 0 0", rpy="0 0 0")
                        ET.SubElement(ET.SubElement(col, "geometry"), "mesh",
                                      filename=f"meshes/{piece_name}")
                    continue
                hull = trimesh.Trimesh(pv, pf, process=False).convex_hull
                hull_name = f"{link}__{part}__hull.stl"
                write_stl(out_dir / "meshes" / hull_name, hull.vertices, hull.faces)
                digit = DIGIT_OF_LINK[link]
                cname = {"sensor_tip": f"{digit}_tip_sensor", "sensor_pad": f"{digit}_pad_sensor"
                         }.get(role, f"{link}__{part}")
                col = ET.SubElement(el, "collision", name=cname)
                ET.SubElement(col, "origin", xyz="0 0 0", rpy="0 0 0")
                ET.SubElement(ET.SubElement(col, "geometry"), "mesh",
                              filename=f"meshes/{hull_name}")

    # New fingertip points: same centre line as dex-urdf's *_tip_head, moved to the far end
    # of the new tip shell along that line (the IK and the metrics use these points).
    for head, link in TIP_HEADS.items():
        joint = next(j for j in root.findall("joint") if j.find("child").get("link") == head)
        old = np.array(joint.find("origin").get("xyz").split(), dtype=float)
        shell = np.concatenate([v for role in ("print", "tpu") for _, v, _ in
                                by_link[link].get(role, []) if v.size])
        axis = old / np.linalg.norm(old)
        lateral = np.linalg.norm((shell - old) - np.outer((shell - old) @ axis, axis), axis=1)
        near_line = shell[lateral < 3e-3]  # within 3 mm of the centre line
        new = axis * float((near_line @ axis).max())
        joint.find("origin").set("xyz", " ".join(f"{x:.5f}" for x in new))
        report["tip_heads"][head] = {"old_m": old.tolist(), "new_m": new.tolist(),
                                     "moved_mm": float((np.linalg.norm(new) - np.linalg.norm(old)) * 1000)}

    # Paxini placement per place (rig.yaml names) and the taxels in the link frame.
    sensors = []
    for link, digit in DIGIT_OF_LINK.items():
        for segment in ("tip", "pad"):
            tip_link = {"index": "fingertip", "middle": "fingertip_2", "ring": "fingertip_3",
                        "thumb": "thumb_fingertip"}[digit]
            pad_link = {"index": "dip", "middle": "dip_2", "ring": "dip_3",
                        "thumb": "thumb_fingertip"}[digit]
            if link != (tip_link if segment == "tip" else pad_link):
                continue
            names = ("S2015_0",) if segment == "tip" else ("S1610_case",)
            body = np.concatenate([v for role in ("sensor_tip", "sensor_body", "sensor_pad")
                                   for n, v, _ in by_link[link].get(role, [])
                                   if any(k in n for k in names)])
            rot_l, _ = chain.link_pose(link, {})
            out_hint = rot_l.T @ np.array([1.0, 0.0, 0.0])  # palm side at q = 0, link frame
            if segment == "pad":  # case -> cap. The thumb faces sideways at q = 0, so there the
                # palm hint is a coin toss (thumb_pad was stored inside out until 12/23).
                part = {r: np.concatenate([v for n, v, _ in by_link[link][r] if "S1610" in n])
                        for r in ("sensor_body", "sensor_pad")}
                out_hint = part["sensor_pad"].mean(0) - part["sensor_body"].mean(0)
            head = next(h for h, l in TIP_HEADS.items() if l == tip_link)
            tip_rot, tip_pos = chain.link_pose(head, {})
            along_hint = rot_l.T @ (tip_pos - chain.link_pose(link, {})[1])
            along_hint /= np.linalg.norm(along_hint)
            # Tip: vendor y toward the fingertip. Pad: the S1610's long side lies across the
            # finger; its sign is not visible on the CAD, we take "toward the thumb side" (+y).
            y_hint = along_hint if segment == "tip" else rot_l.T @ np.array([0.0, 1.0, 0.0])
            rot, origin, taxels = place_sensor(segment, body, out_hint, y_hint)
            code = SENSOR_MODELS[segment][0]
            # Refine on the sensing part's outer surface (S2015 body / S1610 envelope or cap).
            sens = [(v, f) for role in ("sensor_tip", "sensor_pad")
                    for _, v, f in by_link[link].get(role, [])]
            surface = np.concatenate([outer_surface(v, f, rot[:, 2]) for v, f in sens])
            rot, origin, taxels, _ = fit_taxels_to_surface(vendor_taxels(segment), rot, origin,
                                                           surface, rotate=segment == "tip")
            from scipy.spatial import cKDTree
            gap = cKDTree(surface).query(taxels)[0] * 1000
            sensors.append({
                "place": f"{digit}_{segment}", "link": link, "vendor_part_code": code,
                "points": len(taxels), "frame_rot": rot.tolist(), "frame_origin_m": origin.tolist(),
                "taxels_m": taxels.round(6).tolist(),
                "taxel_to_cad_surface_mm": {"median": float(np.median(gap)), "max": float(gap.max())},
            })
    (out_dir / "sensors.json").write_text(json.dumps(
        {"note": "Paxini taxels in URDF link frames (vendor coordinates placed on the CAD sensor "
                 "parts; the CAD sensors are approximate). frame_rot columns = vendor x, y, z.",
         "sensors": sensors}, indent=1), encoding="utf-8")
    report["sensors"] = {s_["place"]: s_["taxel_to_cad_surface_mm"] for s_ in sensors}

    # One colour for every visual (dex-urdf ones included), sensors apart.
    for el in [c for c in root if c.tag == "material"]:
        root.remove(el)
    for visual in root.iter("visual"):
        for mat in visual.findall("material"):
            visual.remove(mat)
        role = (visual.get("name") or "").split("__")[-1]
        sensor = role in ("sensor_tip", "sensor_pad", "sensor_body")
        mat = ET.SubElement(visual, "material", name="v7_sensor" if sensor else "v7_hand")
        ET.SubElement(mat, "color", rgba=SENSOR_RGBA if sensor else HAND_RGBA)

    root.set("name", "leap_v7_right")
    root.insert(0, ET.Comment(
        " Generated by leap_teleop.sim.build_leap_v7 from LEAP_V7_COMPLETE.step. Kinematics: "
        "dex-urdf LEAP right hand (MIT) with joints 3/7/11 +4 mm; meshes from the V7 CAD "
        "(LEAP Hand v1 CAD, CC BY-SA 4.0, adapted). "))
    ET.indent(root)
    ET.ElementTree(root).write(out_dir / "leap_v7_right.urdf", encoding="unicode")
    (out_dir / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--step", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    parser.add_argument("--cache", type=Path, default=None, help="npz cache of the STEP meshes")
    parser.add_argument("--fine-cache", type=Path, default=None,
                        help="npz cache of the fine meshes of the changed links")
    parser.add_argument("--pieces-cache", type=Path, default=None,
                        help="npz cache of the tip shell's convex decomposition")
    args = parser.parse_args(argv)
    report = build(args.step, args.out, args.cache, args.fine_cache, args.pieces_cache)
    print(json.dumps({k: report[k] for k in ("translation_mm", "stock_residual_mm", "tip_heads")},
                     indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
