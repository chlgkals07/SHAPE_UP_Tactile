"""python smoke_test.py   (requires mujoco)"""
from pathlib import Path
import mujoco as mj
import numpy as np
for path in sorted((Path(__file__).parent/'MuJoCo').glob('*.xml')):
    m=mj.MjModel.from_xml_path(str(path))
    d=mj.MjData(m)
    for _ in range(1200):
        mj.mj_step(m,d)
    print(path.name,round(m.body_mass[1]*1000,2),'g',d.ncon,'contacts',d.qpos[:3])
    assert d.ncon and np.isfinite(d.qpos).all() and abs(d.qpos[2])<.003
    if path.name.startswith('Cup'):
        point=np.array([0.,0.,.18],dtype=np.float64)
        gid=np.array([-1],dtype=np.int32)
        distance=mj.mj_ray(m,d,point,np.array([0.,0.,-1.]),None,1,-1,gid)
        assert .17 < distance < .185 and gid[0]>0, (distance,gid)
