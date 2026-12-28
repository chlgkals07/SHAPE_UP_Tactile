"""Simulated Paxini taxels on the LEAP V7 model (assets/leap_v7/sensors.json).

MuJoCo contacts are rigid: a sensor touching something gives a few contact points with a 3D
force each, not a pressure map. Each contact force is spread over the sensor's taxels with a
Gaussian of the taxel-to-contact distance (sigma TAXEL_SIGMA_M), so the total is kept. Forces
are then expressed like the board reports them:

  per taxel, sensor (vendor) axes: Fx, Fy = shear, Fz = pressing into the sensor (>= 0),
  counts = round(F / 0.1 N); Fx, Fy int8, Fz uint8 (the board's low-byte saturation).

Accuracy: where and roughly how hard a sensor is touched. Not a pressure distribution; the
sensor's sign of Fx/Fy is our assumption (the vendor axis convention is unverified, as in the
recorder's viewer). Drawing follows the recorder UI: light grey at rest, a blue ramp that is
darkest at FULL_SCALE_COUNTS (3 N), radius 0.4 mm + 0.05 mm per count (max +1.5 mm).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

SENSORS_JSON = Path(__file__).resolve().parents[3] / "assets" / "leap_v7" / "sensors.json"
NEWTON_PER_COUNT = 0.1
TAXEL_SIGMA_M = 0.002
FULL_SCALE_COUNTS = 30.0
DRAW_LIFT_M = 0.0015  # taxels sit ~1 mm under the CAD sensor surface; draw them just outside
DRAW_SCALE = 2.5  # the recorder's dot sizes are for a zoomed 2D panel; on the hand they need more
REST = np.array([210, 215, 220]) / 255.0
RAMP_LOW = np.array([230, 241, 251]) / 255.0
RAMP_HIGH = np.array([24, 95, 165]) / 255.0


@dataclass
class Sensor:
    place: str  # rig.yaml name, e.g. "index_tip"
    body_id: int
    geom_id: int
    rot: np.ndarray  # link frame <- vendor frame (columns x, y, z)
    taxels: np.ndarray  # (n, 3) link frame, m
    vendor_mm: np.ndarray  # (n, 3) the vendor coordinates (mm), for the 2D panel


class TactileSim:
    def __init__(self, model, sensors_json: Path = SENSORS_JSON) -> None:
        import mujoco

        self.mj = mujoco
        self.model = model
        data = json.loads(Path(sensors_json).read_text(encoding="utf-8"))["sensors"]
        self.sensors: dict[str, Sensor] = {}
        for s in data:
            geom = model.geom(f"{s['place']}_sensor").id
            rot, taxels = np.array(s["frame_rot"]), np.array(s["taxels_m"])
            vendor = (taxels - np.array(s["frame_origin_m"])) @ rot * 1000.0
            self.sensors[s["place"]] = Sensor(s["place"], model.body(s["link"]).id, geom, rot,
                                              taxels, vendor)
        self._by_geom = {s.geom_id: s for s in self.sensors.values()}
        self.counts = {p: np.zeros((len(s.taxels), 3), dtype=np.int16) for p, s in self.sensors.items()}
        self.newtons = {p: np.zeros((len(s.taxels), 3)) for p, s in self.sensors.items()}

    def update(self, data) -> dict[str, np.ndarray]:
        """Recompute every taxel from the current contacts. Returns counts per place."""
        mj, m = self.mj, self.model
        for p in self.newtons:
            self.newtons[p][:] = 0.0
        wrench = np.zeros(6)
        for i in range(data.ncon):
            c = data.contact[i]
            for geom, sign in ((c.geom1, -1.0), (c.geom2, 1.0)):
                sensor = self._by_geom.get(int(geom))
                if sensor is None:
                    continue
                mj.mj_contactForce(m, data, i, wrench)
                frame = c.frame.reshape(3, 3)  # rows: normal (geom1 -> geom2), tangents
                force_world = sign * (frame.T @ wrench[:3])  # force on this sensor's geom
                rot_b = data.xmat[sensor.body_id].reshape(3, 3)
                pos_b = data.xpos[sensor.body_id]
                point = rot_b.T @ (c.pos - pos_b)  # link frame
                force_sensor = sensor.rot.T @ (rot_b.T @ force_world)  # vendor axes
                force_sensor[2] = -force_sensor[2]  # Fz = pressing into the sensor
                d2 = np.sum((sensor.taxels - point) ** 2, axis=1)
                w = np.exp(-d2 / (2 * TAXEL_SIGMA_M**2))
                if w.sum() < 1e-9:  # contact far from every taxel: give it to the nearest
                    w = (d2 == d2.min()).astype(float)
                self.newtons[sensor.place] += np.outer(w / w.sum(), force_sensor)
        for place, f in self.newtons.items():
            counts = np.round(f / NEWTON_PER_COUNT)
            counts[:, :2] = np.clip(counts[:, :2], -128, 127)
            counts[:, 2] = np.clip(counts[:, 2], 0, 255)
            self.counts[place] = counts.astype(np.int16)
        return self.counts

    def resultant_n(self, place: str) -> np.ndarray:
        """Sum over taxels in newtons, from the quantised counts (like the board's resultant)."""
        return self.counts[place].sum(0) * NEWTON_PER_COUNT

    def loaded(self, min_counts: int = 1) -> dict[str, float]:
        """{place: Fz newtons} for the sensors that feel something."""
        out = {}
        for place, c in self.counts.items():
            fz = float(c[:, 2].sum()) * NEWTON_PER_COUNT
            if c[:, 2].max() >= min_counts:
                out[place] = fz
        return out

    def taxels_world(self, data, place: str, lift: float = 0.0) -> np.ndarray:
        """Taxel positions (world), optionally lifted along the sensor's outward normal."""
        s = self.sensors[place]
        rot = data.xmat[s.body_id].reshape(3, 3)
        return data.xpos[s.body_id] + (s.taxels + lift * s.rot[:, 2]) @ rot.T

    def draw(self, scn, data) -> None:
        """Add taxel spheres to a MuJoCo scene (viewer.user_scn or renderer.scene)."""
        mj = self.mj
        for place in self.sensors:
            fz = self.counts[place][:, 2]
            for pos, counts in zip(self.taxels_world(data, place, DRAW_LIFT_M), fz):
                if scn.ngeom >= scn.maxgeom:
                    return
                if counts <= 0:
                    rgb = REST
                else:
                    t = min(1.0, counts / FULL_SCALE_COUNTS)
                    rgb = RAMP_LOW + (RAMP_HIGH - RAMP_LOW) * t
                radius = DRAW_SCALE * (0.4 + min(1.5, max(0.0, counts * 0.05))) / 1000.0
                mj.mjv_initGeom(scn.geoms[scn.ngeom], mj.mjtGeom.mjGEOM_SPHERE,
                                np.array([radius, 0, 0]), np.asarray(pos, dtype=np.float64),
                                np.eye(3).ravel(), np.array([*rgb, 1.0], dtype=np.float32))
                scn.ngeom += 1


# ---- 2D panel, as the recorder UI draws a sensor -------------------------------------------------
PANEL_ORDER = (("thumb_tip", "index_tip", "middle_tip", "ring_tip"),
               ("thumb_pad", "index_pad", "middle_pad", "ring_pad"))
VIEW_YAW, VIEW_PITCH = -0.35, 0.6  # recorder DEFAULT_VIEW


def _project(points: np.ndarray) -> np.ndarray:
    """recorder app.js project(): yaw about the sensor normal, then tip back. -> (x, y up, depth)."""
    cy, sy, cp, sp = np.cos(VIEW_YAW), np.sin(VIEW_YAW), np.cos(VIEW_PITCH), np.sin(VIEW_PITCH)
    x, y, z = points.T
    x1, y1 = x * cy - y * sy, x * sy + y * cy
    return np.column_stack((x1, y1 * cp + z * sp, -y1 * sp + z * cp))


def _rgb255(counts: float) -> tuple[int, int, int]:
    if counts <= 0:
        rgb = REST
    else:
        rgb = RAMP_LOW + (RAMP_HIGH - RAMP_LOW) * min(1.0, counts / FULL_SCALE_COUNTS)
    return tuple(int(round(c * 255)) for c in rgb)


def panel_image(sim: "TactileSim", cell_w: int = 200, cell_h: int = 170) -> np.ndarray:
    """RGB image (uint8) of the 8 sensors: tips on top, pads below, thumb..ring left to right.
    Each sensor is drawn from its vendor 3D taxel coordinates (with the dome curvature) the way
    the recorder UI does: grey at rest, blue ramp to 3 N, dot size with Fz, resultant Fz label."""
    from PIL import Image, ImageDraw

    rows, cols = len(PANEL_ORDER), len(PANEL_ORDER[0])
    image = Image.new("RGB", (cols * cell_w, rows * cell_h), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    for r, row in enumerate(PANEL_ORDER):
        for c, place in enumerate(row):
            x0, y0 = c * cell_w, r * cell_h
            draw.rectangle([x0, y0, x0 + cell_w - 1, y0 + cell_h - 1], outline=(220, 222, 226))
            if place not in sim.sensors:
                continue
            fz_counts = sim.counts[place][:, 2]
            fz = float(fz_counts.sum()) * NEWTON_PER_COUNT
            draw.text((x0 + 8, y0 + 6), f"{place}", fill=(40, 40, 40))
            draw.text((x0 + cell_w - 70, y0 + 6), f"Fz {fz:4.1f} N",
                      fill=(24, 95, 165) if fz > 0 else (140, 140, 140))
            proj = _project(sim.sensors[place].vendor_mm)
            lo, hi = proj[:, :2].min(0), proj[:, :2].max(0)
            mid = (lo + hi) / 2
            area_w, area_h, top = cell_w - 16, cell_h - 34, y0 + 26
            scale = min(area_w / (hi[0] - lo[0] + 3.8), area_h / (hi[1] - lo[1] + 3.8))
            for k in np.argsort(proj[:, 2]):  # far points first
                px = x0 + cell_w / 2 + (proj[k, 0] - mid[0]) * scale
                py = top + area_h / 2 - (proj[k, 1] - mid[1]) * scale
                counts = float(fz_counts[k])
                rad = max(3.0, (0.4 + min(1.5, max(0.0, counts * 0.05))) * scale)
                draw.ellipse([px - rad, py - rad, px + rad, py + rad], fill=_rgb255(counts),
                             outline=(24, 95, 165) if counts > 0 else (174, 180, 189))
    return np.asarray(image)
