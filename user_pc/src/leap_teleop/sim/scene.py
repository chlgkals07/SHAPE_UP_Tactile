"""One MuJoCo scene: the LEAP Hand (actuated, colliding) and a human hand beside it (kinematic).

World frame = the LEAP URDF frame: x = LEAP palm normal (palm side +), y = across (toward the
index/thumb side), z = along the fingers. The human hand is built at true size from the same
template as human_hand.HumanHandModel and placed beside the LEAP Hand with the same palm axes.

LEAP: position actuators (kp, kv, force limit = URDF effort 0.95 N m) on joints "0".."15";
its URDF collision boxes and fingertip meshes collide with each other (gravity off by default).
Human: hinge joints driven kinematically (session writes qpos from the "human/*" actuators'
ctrl, so the viewer's Control sliders pose it); its geoms never collide.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from leap_teleop.sim.assets import ASSETS_DIR, fetch_meshes, leap_mjcf_from_urdf
from leap_teleop.sim.human_hand import FINGERS, TEMPLATE, HumanHandModel

# Human palm axes (x across, y along, z normal) -> world (y, z, x): same palm axes as the LEAP.
HUMAN_TO_WORLD = np.array([[0.0, 0.0, 1.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])
HUMAN_WRIST_POS = np.array([0.0, -0.20, 0.01])  # beside the LEAP, away from its thumb
FINGER_JOINTS = ("spread", "mcp", "pip", "dip")
THUMB_JOINTS = ("opp", "abd", "mcp", "ip")
FINGER_RANGE_DEG = {"spread": (-25, 25), "mcp": (-10, 95), "pip": (-5, 110), "dip": (-5, 90)}
THUMB_RANGE_DEG = {"opp": (-15, 75), "abd": (-30, 40), "mcp": (-10, 75), "ip": (-20, 85)}
HUMAN_SITES = ("wrist", "thumb_cmc", "thumb_ip", "thumb_tip", "index_mcp", "index_tip",
               "middle_mcp", "pinky_mcp")
LEAP_KP, LEAP_KV, LEAP_EFFORT = 3.0, 0.08, 0.95
# The motors as run on hardware (kp 600, 350 mA limit), from the 2026-12-24 teleop log (71 k ticks):
# current = 26.4 mA per degree of position error on the flexion joints (19.8 on *_side, gain scale
# 0.75), flat at 350 mA. Torque uses the reseller-listed 0.93 N m at 1.8 A (5 V stall), so the N m are
# an estimate and gear friction is not in them. LEAP_KP / LEAP_EFFORT above are about 4x / 5x too much.
REAL_NM_PER_A = 0.93 / 1.8
REAL_KP = 26.4e-3 * REAL_NM_PER_A * 180.0 / np.pi  # 0.78 N m/rad
REAL_EFFORT = 0.350 * REAL_NM_PER_A  # 0.18 N m
REAL_SIDE_SCALE, SIDE_JOINTS = 0.75, (0, 4, 8, 12)
REAL_ARMATURE, REAL_DAMPING = 0.001, 0.03  # with 1 tick of delay: 0.75 deg rms on 46 s of free motion
SKIN = [0.93, 0.74, 0.6, 1.0]


def _quat_from_matrix(r: np.ndarray) -> np.ndarray:
    import mujoco

    q = np.zeros(4)
    mujoco.mju_mat2Quat(q, np.asarray(r, dtype=np.float64).ravel())
    return q


def human_joint_names() -> list[str]:
    names = [f"human/thumb_{j}" for j in THUMB_JOINTS]
    for f in FINGERS:
        names += [f"human/{f}_{j}" for j in FINGER_JOINTS]
    return names


@dataclass
class SceneInfo:
    leap_qadr: np.ndarray  # qpos address of LEAP joints "0".."15"
    leap_act: np.ndarray  # actuator ids, same order
    human_qadr: dict[str, int]  # human joint name -> qpos address
    human_act: dict[str, int]  # human joint name -> actuator id
    site: dict[str, int]  # human keypoint name -> site id


HANDS = {
    # dex-urdf LEAP Hand (the kinematics leap_teleop's IK uses)
    "dex": ASSETS_DIR / "leap_hand_right.urdf",
    # our hand from LEAP_V7_COMPLETE.step: +4 mm distal motors, new tips, Paxini (build_leap_v7)
    "v7": ASSETS_DIR / "leap_v7" / "leap_v7_right.urdf",
}


def build_scene(gravity: bool = False, fetch: bool = True, hand: str = "dex", extra=None):
    """(MjModel, SceneInfo). ``hand``: which LEAP model the scene simulates (see HANDS).
    ``extra(spec)`` may add to the scene before it is compiled (an object to grasp)."""
    import mujoco

    urdf = HANDS[hand]
    if fetch:
        fetch_meshes()  # v7 reuses the dex-urdf meshes for its unchanged links
    if not urdf.is_file():
        raise FileNotFoundError(f"{urdf} missing (v7: python3 -m leap_teleop.sim.build_leap_v7)")
    spec = mujoco.MjSpec.from_string(leap_mjcf_from_urdf(urdf))
    spec.meshdir = str(urdf.parent)
    spec.modelname = "leap_retarget_bench"
    spec.option.timestep = 0.002
    spec.option.gravity = [0.0, 0.0, -9.81] if gravity else [0.0, 0.0, 0.0]
    spec.visual.global_.offwidth, spec.visual.global_.offheight = 1920, 1080
    spec.visual.headlight.ambient = [0.35, 0.35, 0.35]
    spec.visual.headlight.diffuse = [0.55, 0.55, 0.55]

    _add_stage(spec)
    for i in range(16):
        joint = spec.joint(str(i))
        joint.damping = [0.05, 0.0, 0.0]
        joint.armature = 0.002
        act = spec.add_actuator(name=f"leap/{i}", target=str(i), trntype=mujoco.mjtTrn.mjTRN_JOINT)
        act.set_to_position(kp=LEAP_KP, kv=LEAP_KV)
        act.forcelimited = mujoco.mjtLimited.mjLIMITED_TRUE
        act.forcerange = [-LEAP_EFFORT, LEAP_EFFORT]
        act.ctrlrange = joint.range
        act.ctrllimited = mujoco.mjtLimited.mjLIMITED_TRUE
    # The palm is welded to the world, so MuJoCo does not filter palm-vs-child contacts by
    # itself; without these the URDF boxes lock the MCP joints at 0.
    for child in ("mcp_joint", "mcp_joint_2", "mcp_joint_3", "thumb_temp_base"):
        spec.add_exclude(bodyname1="palm_lower", bodyname2=child)
    _add_human(spec)
    if extra is not None:
        extra(spec)
    model = spec.compile()

    info = SceneInfo(
        leap_qadr=np.array([model.joint(str(i)).qposadr[0] for i in range(16)]),
        leap_act=np.array([model.actuator(f"leap/{i}").id for i in range(16)]),
        human_qadr={n: int(model.joint(n).qposadr[0]) for n in human_joint_names()},
        human_act={n: int(model.actuator(n).id) for n in human_joint_names()},
        site={n: int(model.site(f"human/{n}").id) for n in HUMAN_SITES},
    )
    return model, info


def use_real_motors(model, info: "SceneInfo", current_ma: float = 350.0) -> None:
    """Replace the bench gains with the ones measured on our hand, in place. ``current_ma``: the
    motors' current limit (measured at 350; other values scale the torque limit)."""
    effort = REAL_EFFORT * current_ma / 350.0
    for j, act in enumerate(info.leap_act):
        kp = REAL_KP * (REAL_SIDE_SCALE if j in SIDE_JOINTS else 1.0)
        model.actuator_gainprm[act, 0] = kp
        model.actuator_biasprm[act, 1:3] = -kp, 0.0
        model.actuator_forcerange[act] = -effort, effort
        dof = model.joint(str(j)).dofadr[0]
        model.dof_armature[dof], model.dof_damping[dof] = REAL_ARMATURE, REAL_DAMPING


def _add_stage(spec) -> None:
    import mujoco

    tex = spec.add_texture(name="grid", type=mujoco.mjtTexture.mjTEXTURE_2D,
                           builtin=mujoco.mjtBuiltin.mjBUILTIN_CHECKER, width=512, height=512,
                           rgb1=[0.86, 0.86, 0.84], rgb2=[0.78, 0.78, 0.76])
    spec.add_texture(name="sky", type=mujoco.mjtTexture.mjTEXTURE_SKYBOX,
                     builtin=mujoco.mjtBuiltin.mjBUILTIN_GRADIENT, width=256, height=256,
                     rgb1=[0.95, 0.95, 0.94], rgb2=[0.75, 0.76, 0.78])
    mat = spec.add_material(name="grid", texrepeat=[8, 8], reflectance=0.0)
    mat.textures[mujoco.mjtTextureRole.mjTEXROLE_RGB] = tex.name
    spec.worldbody.add_geom(name="floor", type=mujoco.mjtGeom.mjGEOM_PLANE, size=[0.6, 0.6, 0.01],
                            pos=[0.0, -0.1, -0.03], material="grid", contype=0, conaffinity=0)
    spec.worldbody.add_light(pos=[0.6, -0.1, 0.8], dir=[-0.6, 0.0, -0.8], diffuse=[0.6, 0.6, 0.6])
    spec.worldbody.add_light(pos=[-0.4, -0.4, 0.6], dir=[0.4, 0.4, -0.6], diffuse=[0.25, 0.25, 0.25])
    for name, pos, target in (
        ("front", [0.55, -0.10, 0.22], [0.0, -0.09, 0.09]),
        ("leap_palm", [0.40, 0.05, 0.16], [0.02, 0.04, 0.11]),
        ("leap_side", [0.16, 0.36, 0.17], [0.02, 0.04, 0.11]),
        ("leap_top", [0.30, 0.05, 0.42], [0.02, 0.04, 0.12]),
    ):
        spec.worldbody.add_camera(name=name, pos=pos, quat=_look_at(np.array(pos), np.array(target)))


def _look_at(pos: np.ndarray, target: np.ndarray, up=np.array([0.0, 0.0, 1.0])) -> np.ndarray:
    """Camera quaternion looking from pos at target (MuJoCo cameras look along -z)."""
    fwd = (target - pos) / np.linalg.norm(target - pos)
    x = np.cross(fwd, up)
    x /= np.linalg.norm(x)
    y = np.cross(x, fwd)
    return _quat_from_matrix(np.column_stack((x, y, -fwd)))


def _add_human(spec) -> None:
    """Human hand bodies mirroring HumanHandModel's FK (mm template -> m, world axes)."""
    import mujoco

    ref = HumanHandModel()
    to_w = HUMAN_TO_WORLD / 1000.0  # mm, human axes -> m, world axes
    rot = HUMAN_TO_WORLD
    palm = spec.worldbody.add_body(name="human/palm", pos=HUMAN_WRIST_POS)
    hinge = mujoco.mjtJoint.mjJNT_HINGE
    skin = dict(rgba=SKIN, contype=0, conaffinity=0, group=2)
    palm.add_site(name="human/wrist", size=[0.004, 0, 0], rgba=[0.2, 0.2, 0.2, 1])

    def bone(body, vec_mm, radius):
        body.add_geom(type=mujoco.mjtGeom.mjGEOM_CAPSULE, fromto=[0, 0, 0, *(to_w @ vec_mm)],
                      size=[radius, 0, 0], **skin)

    for f in FINGERS:
        base_mm = np.array(TEMPLATE[f][0])
        bone(palm, base_mm, 0.004)  # metacarpal, for looks
        lat = rot @ ref._lateral[f]
        body = palm.add_body(name=f"human/{f}_mcp", pos=to_w @ base_mm)
        body.add_joint(name=f"human/{f}_spread", type=hinge, axis=rot @ np.array([0, 0, -1.0]),
                       range=np.radians(FINGER_RANGE_DEG["spread"]))
        body.add_joint(name=f"human/{f}_mcp", type=hinge, axis=lat,
                       range=np.radians(FINGER_RANGE_DEG["mcp"]))
        body.add_site(name=f"human/{f}_mcp", size=[0.005, 0, 0], rgba=SKIN)
        bones = ref._bones[f]
        for k, joint in enumerate(("pip", "dip")):
            bone(body, bones[k], 0.0075 - 0.001 * k)
            body = body.add_body(name=f"human/{f}_{joint}", pos=to_w @ bones[k])
            body.add_joint(name=f"human/{f}_{joint}", type=hinge, axis=lat,
                           range=np.radians(FINGER_RANGE_DEG[joint]))
        bone(body, bones[2], 0.0055)
        body.add_site(name=f"human/{f}_tip", pos=to_w @ bones[2], size=[0.007, 0, 0],
                      rgba=[0.85, 0.3, 0.3, 1] if f == "index" else SKIN)

    tb = ref._tbones
    cmc_mm = np.array(TEMPLATE["thumb"][0])
    bone(palm, cmc_mm, 0.006)
    body = palm.add_body(name="human/thumb_cmc", pos=to_w @ cmc_mm)
    body.add_joint(name="human/thumb_opp", type=hinge, axis=rot @ ref._opp_axis,
                   range=np.radians(THUMB_RANGE_DEG["opp"]))
    body.add_joint(name="human/thumb_abd", type=hinge, axis=rot @ ref._abd_axis,
                   range=np.radians(THUMB_RANGE_DEG["abd"]))
    body.add_site(name="human/thumb_cmc", size=[0.005, 0, 0], rgba=SKIN)
    bone(body, tb[0], 0.008)
    body = body.add_body(name="human/thumb_mcp", pos=to_w @ tb[0])
    body.add_joint(name="human/thumb_mcp", type=hinge, axis=rot @ ref._flex_axis,
                   range=np.radians(THUMB_RANGE_DEG["mcp"]))
    bone(body, tb[1], 0.0075)
    body = body.add_body(name="human/thumb_ip", pos=to_w @ tb[1])
    body.add_joint(name="human/thumb_ip", type=hinge, axis=rot @ ref._flex_axis,
                   range=np.radians(THUMB_RANGE_DEG["ip"]))
    body.add_site(name="human/thumb_ip", size=[0.005, 0, 0], rgba=SKIN)
    bone(body, tb[2], 0.0065)
    body.add_site(name="human/thumb_tip", pos=to_w @ tb[2], size=[0.007, 0, 0],
                  rgba=[0.85, 0.3, 0.3, 1])

    for name in human_joint_names():
        act = spec.add_actuator(name=name, target=name, trntype=mujoco.mjtTrn.mjTRN_JOINT)
        act.set_to_position(kp=0.0, kv=0.0)  # slider only: the session copies ctrl -> qpos
        act.ctrllimited = mujoco.mjtLimited.mjLIMITED_TRUE
        act.ctrlrange = spec.joint(name).range
