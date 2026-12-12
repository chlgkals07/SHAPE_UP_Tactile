"""Physics pinch probe (ground truth for the learned map's contact proxy).

Per run (method x pinch x seed; seed -1 = the nominal gesture, else fingers +-8 deg / thumb
preference +-5 deg, operator touching): the thumb-distal / finger-distal contact force per geom
pair, MuJoCo exact distances at the end pose (dome-dome, housing-dome, housing-housing), both
tip sensors' Fz, the actual pose and the command. Rows go to a JSON file.

    LEAP_LEARNED_WEIGHTS=learned_out/residual_v8.npz MUJOCO_GL=egl PYTHONPATH=src \
        python3 -m leap_teleop.learned.contact_probe out.json  [CALIB_METHODS=learned]
"""
import json
import multiprocessing as mp
import os
import sys

import mujoco as mj
import numpy as np
from leap_teleop.sim.human_hand import GESTURES, HandPose
from leap_teleop.sim.sequence import HOLD_S, MOVE_S
from leap_teleop.sim.session import TeleopSession
TIP = {"index": "fingertip", "middle": "fingertip_2", "ring": "fingertip_3"}
TARGETS = [(("tip","index"),"pinch_index","index"),(("tip","middle"),"pinch_middle","middle"),
           (("tip","ring"),"pinch_ring","ring"),(("mid",("index","middle")),"tripod","index")]

def geoms(m, body):
    b = mj.mj_name2id(m, mj.mjtObj.mjOBJ_BODY, body)
    return [g for g in range(m.ngeom) if m.geom_bodyid[g] == b and m.geom_contype[g]]

def run(args):
    method, ti, seed = args
    target, gesture, f = TARGETS[ti]
    rng = np.random.default_rng(abs(seed) + 100)
    s = TeleopSession(method, hand="v7"); m, d = s.model, s.data
    g = GESTURES[gesture]; pose = HandPose()
    sd = 0 if seed < 0 else 1
    for fi in pose.fingers:
        pose.fingers[fi] = np.array(g.fingers.get(fi, [0,15,20,10]), float) + sd*rng.normal(0, [4,8,8,8])
    pose.thumb = s.human.solve_thumb(pose, target, np.array(g.thumb[2], float) + sd*rng.normal(0,5,4), 0.0)
    s.run_for(0.3); s.play(pose, MOVE_S); s.run_for(MOVE_S + HOLD_S)
    name = lambda x: mj.mj_id2name(m, mj.mjtObj.mjOBJ_GEOM, x)
    tg, fg = geoms(m, "thumb_fingertip"), geoms(m, TIP[f])
    ts, fs = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "thumb_tip_sensor"), mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, f"{f}_tip_sensor")
    force = {}; w = np.zeros(6)
    for i in range(d.ncon):
        c = d.contact[i]
        if {c.geom1, c.geom2} & set(tg) and {c.geom1, c.geom2} & set(fg):
            mj.mj_contactForce(m, d, i, w)
            k = name(c.geom1) + "|" + name(c.geom2)
            force[k] = force.get(k, 0) + abs(w[0])
    ft = np.zeros(6)
    dist = lambda a, b: float(mj.mj_geomDistance(m, d, a, b, 0.05, None))
    md = {"dome": dist(ts, fs),
          "thumbhous_fdome": min(dist(a, fs) for a in tg if a != ts),
          "tdome_fhous": min(dist(ts, b) for b in fg if b != fs),
          "hous_hous": min(dist(a, b) for a in tg if a != ts for b in fg if b != fs)}
    loaded = s.tactile.loaded()
    return {"method": method, "gesture": gesture, "finger": f, "seed": seed, "q": s.leap_q_deg().tolist(),
            "cmd": s.command.tolist(), "force": force, "mj": md,
            "thumb_n": loaded.get("thumb_tip", 0.0), "finger_n": loaded.get(f"{f}_tip", 0.0)}

if __name__ == "__main__":
    jobs = [(mth, ti, sd) for mth in os.environ.get("CALIB_METHODS", "gp_affine_nomid,learned").split(",") for ti in range(4) for sd in [-1] + list(range(8))]
    with mp.get_context("fork").Pool(24) as p:
        rows = p.map(run, jobs)
    json.dump(rows, open(sys.argv[1], "w"))
    for r in rows:
        both = r["thumb_n"] > .5 and r["finger_n"] > .5
        top = sorted(r["force"].items(), key=lambda x: -x[1])[:2]
        print(f'{r["method"][:7]} {r["gesture"]:12s} {r["seed"]:2d} both {int(both)} T {r["thumb_n"]:.1f} F {r["finger_n"]:.1f} mj ' +
              " ".join(f"{k} {v*1000:5.1f}" for k, v in r["mj"].items()) + " | " + "; ".join(f"{k.replace('thumb_fingertip__','T:').replace('fingertip__','F:')} {v:.2f}" for k, v in top))
