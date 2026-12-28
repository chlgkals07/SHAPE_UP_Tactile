# retarget_eval: quick kinematic checks for thumb_face (pulp / offset)

Run from `user_pc/` with `MUJOCO_GL=egl PYTHONPATH=src python3 scripts/retarget_eval/<script> "<dict>"`.
The dict overrides `thumb_face` fields, e.g. `"{'target':'offset','dip_offset_deg':30.0}"`.

- `approach_naturalness.py`: open -> gesture (1 s) -> hold. Per gesture: final n.n (pulp face opposition,
  -1 = opposed) vs off, largest correction vs off (deg), `rev` (how much the correction goes back and
  forth; 1 = monotonic), onset distance, drift during the hold, peak command speed.
- `kinematic_sequence.py`: the full gesture sequence; peak/p99 speed, solver p99 ms, per-pinch normal gap,
  lateral offset and n.n of the sensor faces.
- `path_dependence.py`: pinch_index reached directly vs via fist -> power; max |deg| difference.
- `distal_offset_sweep.py`: fixed DIP / thumb IP offsets, thumb re-solved to put the face centres
  together; n.n and V7 housing contacts.
