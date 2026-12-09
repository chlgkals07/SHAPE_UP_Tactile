"""Learned map geometry (torch): FK = numpy FK, collision proxy vs MuJoCo, sensor faces."""

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from leap_teleop.config import load_manus_leap  # noqa: E402
from leap_teleop.kinematics import load_chain  # noqa: E402
from leap_teleop.learned.geometry import (  # noqa: E402
    DIGITS, SPHERES_JSON, V7_URDF, CollisionModel, TorchFK, sensor_faces,
)
from leap_teleop.sim.session import USER_PC  # noqa: E402


def test_torch_fk_matches_numpy_chain():
    chain = load_chain(V7_URDF)
    fk = TorchFK(dtype=torch.float64)
    lo, hi = chain.limits([str(i) for i in range(16)])
    q = np.random.default_rng(0).uniform(lo, hi, (20, 16))
    poses = fk.forward(torch.tensor(q))
    for b in range(len(q)):
        for link in ("fingertip", "fingertip_2", "fingertip_3", "thumb_fingertip", "thumb_tip_head"):
            rot, pos = chain.link_pose(link, {str(i): q[b, i] for i in range(16)})
            assert np.allclose(poses[link][1][b].numpy(), pos, atol=1e-9)
            assert np.allclose(poses[link][0][b].numpy(), rot, atol=1e-9)


def test_sensor_faces_have_unit_normals_and_an_active_area():
    faces = sensor_faces(load_manus_leap(USER_PC / "config/manus_leap.yaml"))
    assert set(faces) == set(DIGITS)
    for f in faces.values():
        assert abs(np.linalg.norm(f.normal) - 1.0) < 1e-3
        assert 0.004 < f.radius < 0.012
        assert len(f.taxels) == 52


@pytest.mark.skipif(not SPHERES_JSON.is_file(), reason="python3 -c 'from leap_teleop.learned.geometry "
                    "import build_collision; build_collision()'")
def test_collision_proxy_finds_mujoco_penetrations():
    mujoco = pytest.importorskip("mujoco")
    from leap_teleop.sim.scene import build_scene

    m, _ = build_scene(hand="v7")
    d = mujoco.MjData(m)
    fk = TorchFK()
    cm = CollisionModel.load(fk)
    nl = len(cm.links)
    li = {name: i for i, name in enumerate(cm.links)}
    keys = [torch.minimum(*body) * nl + torch.maximum(*body) for body in (cm.ss_body, cm.sb_body)]
    qadr = [m.joint(str(i)).qposadr[0] for i in range(16)]
    leap = {b for b in range(1, m.nbody) if not m.body(b).name.startswith("human")}
    lo, hi = fk.lower.numpy(), fk.upper.numpy()
    q = lo + (hi - lo) * np.random.default_rng(3).random((60, 16))
    with torch.no_grad():
        gaps = cm.gaps(torch.tensor(q, dtype=torch.float32))
        body_gap = torch.full((len(q), nl * nl), 9.0)
        for k, g in zip(keys, gaps):
            body_gap.scatter_reduce_(1, k.expand(len(q), -1), g, "amin")
    pen = missed = 0
    for n in range(len(q)):
        d.qpos[qadr] = q[n]
        mujoco.mj_forward(m, d)
        for c in d.contact[:d.ncon]:
            b1, b2 = m.geom_bodyid[c.geom1], m.geom_bodyid[c.geom2]
            if b1 in leap and b2 in leap and c.dist < -0.001:
                a, b = li[m.body(b1).name], li[m.body(b2).name]
                pen += 1
                missed += body_gap[n, min(a, b) * nl + max(a, b)] > 0.001  # 1 mm margin
    assert pen > 50
    assert missed / pen < 0.02
