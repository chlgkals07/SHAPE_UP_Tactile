import sys, numpy as np
from dataclasses import replace
from leap_teleop.sim.session import TeleopSession
from leap_teleop.sim.human_hand import GESTURES, HandPose, gesture_pose, smoothstep
from leap_teleop.retarget.manus_leap import ManusLeapRetargeter
from leap_teleop.types import Reading
kw = eval(sys.argv[1]) if len(sys.argv) > 1 else {}
s = TeleopSession("affine", hand="v7")
cfg = replace(s.cfg, thumb_face=replace(s.cfg.thumb_face, **{"enabled": True, "target": "pulp", **kw}))
finals = []
for path in (("pinch_index",), ("fist", "power", "pinch_index")):
    rt = ManusLeapRetargeter(cfg, s.calibration, s.fist_pose, s.chain, "ik")
    pose = gesture_pose(s.human, GESTURES["open"]); t = 0
    for name in path:
        goal = gesture_pose(s.human, GESTURES[name], 0.0)
        for i in range(140):
            t += 0.02; c = rt(Reading(timestamp=t, human=s._palm_hand(HandPose.lerp(pose, goal, smoothstep(min(1, (i + 1) / 50))))))
        pose = goal
    finals.append(c)
d = finals[0] - finals[1]
print(kw, "max", round(np.abs(d).max(), 1), "per joint", np.round(d, 1))
