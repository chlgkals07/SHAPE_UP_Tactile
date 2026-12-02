"""LEAP Hand meshes and the MuJoCo model built from the same URDF the IK uses.

The URDF in user_pc/assets is dex-urdf@f5e7132 unchanged, so its FK is the FK of
leap_teleop.kinematics (checked in tests). The meshes (~9 MB) are not committed;
fetch_meshes() downloads them from the same commit into user_pc/assets/meshes (gitignored).
"""

from __future__ import annotations

import os
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from leap_teleop.kinematics import LEAP_URDF

DEX_URDF_COMMIT = "f5e7132f22108164577fea4c25ef99b5cc0e1900"
MESH_URL = (
    "https://raw.githubusercontent.com/dexsuite/dex-urdf/"
    f"{DEX_URDF_COMMIT}/robots/hands/leap_hand/{{path}}"
)
ASSETS_DIR = LEAP_URDF.parent


def mesh_paths(urdf_path: Path = LEAP_URDF) -> list[str]:
    """Mesh files the URDF refers to, relative to its folder (e.g. meshes/visual/pip.obj)."""
    root = ET.parse(urdf_path).getroot()
    return sorted({m.get("filename") for m in root.iter("mesh")})


def missing_meshes(assets_dir: Path = ASSETS_DIR) -> list[str]:
    return [p for p in mesh_paths() if not (assets_dir / p).is_file()]


def fetch_meshes(assets_dir: Path = ASSETS_DIR, log=print) -> None:
    """Download the meshes that are not there yet (pinned dex-urdf commit)."""
    for path in missing_meshes(assets_dir):
        target = assets_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        log(f"[sim] downloading {path}")
        urllib.request.urlretrieve(MESH_URL.format(path=path), target)


def leap_mjcf_from_urdf(urdf_path: Path = LEAP_URDF) -> str:
    """URDF text with the MuJoCo compiler block MuJoCo needs to keep the visual meshes."""
    text = urdf_path.read_text(encoding="utf-8")
    root = ET.fromstring(text)
    compiler = (
        '<mujoco><compiler meshdir="." discardvisual="false" balanceinertia="true" '
        'fusestatic="false" strippath="false"/></mujoco>'
    )
    open_tag = f'<robot name="{root.get("name")}">'
    if open_tag not in text:
        raise ValueError(f"could not find {open_tag} in {urdf_path}")
    return text.replace(open_tag, open_tag + compiler, 1)


def load_leap_model(assets_dir: Path = ASSETS_DIR, fetch: bool = True):
    """MjModel of the LEAP Hand (kinematic use: qpos is set directly, no actuators)."""
    import mujoco

    if fetch:
        fetch_meshes(assets_dir)
    missing = missing_meshes(assets_dir)
    if missing:
        raise FileNotFoundError(f"LEAP meshes missing: {missing}. Run with fetch=True.")
    xml = leap_mjcf_from_urdf(assets_dir / LEAP_URDF.name)
    cwd = os.getcwd()
    os.chdir(assets_dir)  # mesh paths in the URDF are relative to its folder
    try:
        model = mujoco.MjModel.from_xml_string(xml)
    finally:
        os.chdir(cwd)
    model.vis.global_.offwidth = max(model.vis.global_.offwidth, 1920)
    model.vis.global_.offheight = max(model.vis.global_.offheight, 1080)
    return model
