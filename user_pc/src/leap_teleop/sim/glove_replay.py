"""Replay real Manus recordings through any retargeter into the physics sim, and compare methods.

Same loop as the hand: at 50 Hz the newest glove sample goes to the retargeter, the command is
clipped and slew-limited like hand/leap_v1.py (120 deg/s), and the V7 LEAP moves under its position
actuators with collisions and simulated Paxini taxels. No glove, hand or ROS needed.

    MUJOCO_GL=egl PYTHONPATH=src python3 -m leap_teleop.sim.glove_replay ~/shapeup_manus
    ... TAKE... --calib-from OTHER_TAKES...   # keyframes from takes that are not being scored
    ... --methods ik cik_warm --no-video

Writes metrics.json, summary.md and one side-by-side video per recording to --out.

Columns (per recording x method):
  thumb p99 / max  LEAP thumb command speed (deg/s, over 0.1 s), before the slew limit; the
                   operator's own thumb p99 is in the header
  slewed           share of ticks where the 120 deg/s limit held the command back
  pinches          operator pinches where both tip sensors read > 0.5 N for half of the pinch;
                   the rest: one (one sensor), body (thumb and finger touch, not on the sensors),
                   miss (no touch)
  gap              tip-sensor surface distance during pinches (mm, < 0 = pressed)
  false            thumb touching some finger's end links while the operator's thumb is clearly away
                   from every fingertip (FALSE_FAR_MM over the calibrated touch) and not in a fist
  rho              Spearman correlation of operator and commanded thumb-finger distance (< 60 mm)
  repeat           the same hand pose at another time: command difference (deg, median / p90)
  solve p99        retargeter time per tick (ms); over 20 ms it cannot keep 50 Hz

A pinch is the operator's glove distance within PINCH_ON_MM of the distance at their pinch keyframe,
so it inherits the glove's error. Contact forces depend on uncalibrated gains (scene.LEAP_KP).
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path

import numpy as np

from leap_teleop.config import load_manus_leap, load_postures
from leap_teleop.hand.leap_v1 import clip_sim_radians
from leap_teleop.kinematics import LEAP_URDF, load_chain
from leap_teleop.sim.glove_recording import (FINGERS, FLEX, GATE_MM, GloveRecording, Operator,
                                             find_recordings, load_recording, operator_from,
                                             quality, tip_distances)
from leap_teleop.sim.scene import use_real_motors
from leap_teleop.sim.session import DIGIT_BODIES, RETARGET_HZ, USER_PC, TeleopSession, method_spec
from leap_teleop.types import Reading

SLEW_DEG_S = 120.0  # hand/leap_v1.py default
SETTLE_S = 0.5  # hold the first command this long before the clock starts
PINCH_ON_MM, PINCH_OFF_MM = 6.0, 12.0  # glove distance over the keyframe's: pinch starts / ends
PINCH_MIN_S = 0.2
FALSE_FAR_MM = 25.0
FIST_FLEX_DEG = 45.0  # mean index-ring flexion over this counts as a fist
LOADED_N = 0.5
SPEED_WINDOW = 5  # ticks (0.1 s): a glove sample landing one tick late is not a jump
GAP_MAX_MM = 80.0
OUTCOMES = ("both", "one", "body", "miss")
DEFAULT_METHODS = ("ik", "dexpilot_cal", "gp_affine_nomid", "cik_warm")


class ReplaySession(TeleopSession):
    """TeleopSession with a recording in place of the fake hand (scene, gains and taxels as is)."""

    def __init__(self, rec: GloveRecording, operator: Operator, method: str,
                 config: Path | None = None, slew_dps: float | None = SLEW_DEG_S, extra=None,
                 from_open: bool = False, real_ma: float | None = None) -> None:
        self.rec, self.operator, self.slew_dps = rec, operator, slew_dps
        self._sample = 0
        super().__init__(method, hand="v7", config=config, extra=extra)
        if real_ma is not None:
            use_real_motors(self.model, self.info, real_ma)
        if method in ("learned", "geort"):  # its features are normalised by the operator's calibration
            from leap_teleop.learned.features import FeatureCalibration

            cal = operator.calibration
            self.retarget.feature_cal = FeatureCalibration(
                cal.open_angles, cal.closed_angles,
                np.array([operator.contact_mm[f] for f in FINGERS]), self.cfg.flip_normal)
        self.solve_ms = 0.0
        first = self._target(0.0)
        # from_open: a take that starts in a pinch would otherwise start with the parts overlapping
        self.sent = np.zeros(16) if from_open else first
        self.data.qpos[self.info.leap_qadr] = np.radians(self.sent + self.cfg.urdf_offset_deg)
        self._apply()
        for _ in range(int(SETTLE_S / self.model.opt.timestep)):
            self.mj.mj_step(self.model, self.data)
        while from_open and np.any(self.sent != first):
            step = SLEW_DEG_S / RETARGET_HZ
            self.sent = np.clip(first, self.sent - step, self.sent + step)
            self._apply()
            for _ in range(round(1.0 / RETARGET_HZ / self.model.opt.timestep)):
                self.mj.mj_step(self.model, self.data)

    def _calibrate(self):
        return self.operator.calibration

    def keyframes(self):
        return self.operator.keyframes, {}

    def human_reading(self):
        return self.rec.hands[self._sample]

    def _target(self, t: float) -> np.ndarray:
        """The newest sample at time t -> the clipped LEAP target (deg)."""
        self._sample = max(0, int(np.searchsorted(self.rec.t, t + 1e-9, side="right")) - 1)
        reading = Reading(timestamp=1.0 + float(self.rec.t[self._sample]), human=self.human_reading())
        if hasattr(self.retarget, "feel"):  # the tactile reading of the previous tick
            self.retarget.feel({p: float(self.tactile.resultant_n(p)[2]) for p in self.tactile.sensors})
        start = time.perf_counter()
        self.command = self.retarget(reading)
        self.solve_ms = 1000.0 * (time.perf_counter() - start)
        return np.degrees(clip_sim_radians(np.radians(self.command)))

    def _apply(self) -> None:
        self.data.ctrl[self.info.leap_act] = np.radians(self.sent + self.cfg.urdf_offset_deg)

    def tick(self, t: float) -> bool:
        """One 50 Hz tick: command, then 20 ms of physics. True if the slew limit was active."""
        target, limited = self._target(t), False
        if self.slew_dps is not None:
            step = self.slew_dps / RETARGET_HZ
            limited = bool(np.any(np.abs(target - self.sent) > step + 1e-9))
            target = np.clip(target, self.sent - step, self.sent + step)
        self.sent = target
        self._apply()
        for _ in range(round(1.0 / RETARGET_HZ / self.model.opt.timestep)):
            self.mj.mj_step(self.model, self.data)
        # mj_step leaves positions one step ahead of contacts; refresh both for the measurements.
        self.mj.mj_forward(self.model, self.data)
        self.tactile.update(self.data)
        return limited


@dataclass
class Trace:
    """Per tick of one recording x method (arrays of n ticks)."""

    t: np.ndarray
    sample: np.ndarray  # glove sample index
    command: np.ndarray  # (n, 16) deg, before clip and slew
    qpos: np.ndarray  # full model state, for the video
    fz: np.ndarray  # (n, 4) N: thumb, index, middle, ring tip sensors
    gap: np.ndarray  # (n, 3) mm, tip-sensor surface distance to the thumb's
    touch: np.ndarray  # (n, 3) bool, thumb end links on that finger's end links
    counts: np.ndarray  # (n, 4, taxels) Fz counts of the tip sensors
    limited: np.ndarray
    solve_ms: np.ndarray


def simulate(rec: GloveRecording, operator: Operator, method: str, config: Path | None = None,
             slew_dps: float | None = SLEW_DEG_S, from_open: bool = False,
             real_ma: float | None = None) -> Trace:
    s = ReplaySession(rec, operator, method, config, slew_dps, from_open=from_open, real_ma=real_ma)
    m, d = s.model, s.data
    tips = [f"{x}_tip" for x in ("thumb", *FINGERS)]
    geoms = [m.geom(f"{p}_sensor").id for p in tips]
    digit = {m.body(b).id: j for j, f in enumerate(("thumb", *FINGERS)) for b in DIGIT_BODIES[f]}
    rows = []
    for t in np.arange(0.0, rec.t[-1], 1.0 / RETARGET_HZ):
        limited = s.tick(t)
        touch = np.zeros(3, dtype=bool)
        for i in range(d.ncon):
            pair = sorted(digit.get(int(m.geom_bodyid[g]), -1) for g in d.contact[i].geom)
            if pair[0] == 0 and pair[1] > 0 and d.contact[i].dist <= 0.0:
                touch[pair[1] - 1] = True
        gap = [1000.0 * s.mj.mj_geomDistance(m, d, geoms[0], g, GAP_MAX_MM / 1000.0, None)
               for g in geoms[1:]]
        counts = np.array([s.tactile.counts[p][:, 2] for p in tips], dtype=np.uint8)
        rows.append((t, s._sample, s.command.copy(), d.qpos.copy(),
                     [s.tactile.resultant_n(p)[2] for p in tips], gap, touch, counts, limited, s.solve_ms))
    return Trace(*(np.array(c) for c in zip(*rows)))


# ---- metrics -------------------------------------------------------------------------------------
def find_pinches(excess: np.ndarray, gate: np.ndarray, hz: float = RETARGET_HZ) -> list[tuple[int, int]]:
    """[start, end) ticks of one finger's pinches. excess = glove distance - keyframe distance (mm)."""
    out, start = [], None
    for k, (e, g) in enumerate(zip(excess, gate)):
        if start is None and e <= PINCH_ON_MM and g > GATE_MM:
            start = k
        elif start is not None and (e > PINCH_OFF_MM or g <= 0.0):
            out.append((start, k))
            start = None
    if start is not None:
        out.append((start, len(excess)))
    return [(a, b) for a, b in out if b - a >= PINCH_MIN_S * hz]


def outcome(fz_thumb: np.ndarray, fz_finger: np.ndarray, touch: np.ndarray) -> str:
    """What one pinch did, by majority of its ticks."""
    thumb, finger = fz_thumb > LOADED_N, fz_finger > LOADED_N
    if np.mean(thumb & finger) >= 0.5:
        return "both"
    if np.mean(thumb | finger) >= 0.5:
        return "one"
    return "body" if np.mean(touch) >= 0.5 else "miss"


def speeds(x: np.ndarray) -> np.ndarray:
    """Largest joint speed (deg/s) over SPEED_WINDOW ticks."""
    return np.abs(x[SPEED_WINDOW:] - x[:-SPEED_WINDOW]).max(1) * RETARGET_HZ / SPEED_WINDOW


def repeatability(angles: np.ndarray, gaps: np.ndarray, command: np.ndarray) -> tuple[float, float, int]:
    """Command difference (max over joints; median, p90, pairs) between ticks > 2 s apart with the
    same hand: angles within 4 deg, thumb-tip distances within 4 mm, hand slower than 30 deg/s."""
    slow = np.flatnonzero(np.concatenate((np.full(SPEED_WINDOW, np.inf), speeds(angles))) < 30.0)[::2]
    diffs = []
    for i, k in enumerate(slow):
        later = slow[i + 1:]
        later = later[later > k + 2 * RETARGET_HZ]
        same = later[(np.abs(angles[later] - angles[k]).max(1) < 4.0)
                     & (np.abs(gaps[later] - gaps[k]).max(1) < 4.0)]
        diffs += np.abs(command[same] - command[k]).max(1).tolist()
    if not diffs:
        return float("nan"), float("nan"), 0
    return float(np.median(diffs)), float(np.percentile(diffs, 90)), len(diffs)


def _command_distances(command: np.ndarray, chain, offset_deg: np.ndarray) -> np.ndarray:
    """(n, 3) mm between the thumb's and each finger's tip-sensor centre, by FK on the command."""
    from leap_teleop.retarget.keyframe import FINGER, pad_points

    pads = pad_points()
    out = []
    for q in np.radians(command + offset_deg):
        joints = {str(i): v for i, v in enumerate(q)}
        points = []
        for link in ("thumb_fingertip", *(FINGER[f][2] for f in FINGERS)):
            rot, pos = chain.link_pose(link, joints)
            points.append(pos + rot @ pads[link])
        out.append([1000.0 * np.linalg.norm(points[0] - p) for p in points[1:]])
    return np.array(out)


def measure(rec: GloveRecording, operator: Operator, trace: Trace, chain, offset_deg) -> dict:
    from leap_teleop.sim.sequence import spearman

    hand_gap, gate = (x[trace.sample] for x in tip_distances(rec.hands))
    angles = rec.angles()[trace.sample]
    contact = np.array([operator.contact_mm[f] for f in FINGERS])
    away = ((hand_gap - contact > FALSE_FAR_MM).all(1)
            & (angles[:, FLEX].mean(1) - operator.calibration.open_angles[FLEX].mean() < FIST_FLEX_DEG))
    events, gaps, force = [], [], []
    for j, f in enumerate(FINGERS):
        for a, b in find_pinches(hand_gap[:, j] - operator.contact_mm[f], gate[:, j]):
            thumb, finger = trace.fz[a:b, 0], trace.fz[a:b, 1 + j]
            events.append({"finger": f, "start_s": round(float(trace.t[a]), 2),
                           "seconds": round((b - a) / RETARGET_HZ, 2),
                           "outcome": outcome(thumb, finger, trace.touch[a:b, j]),
                           "gap_mm": round(float(np.median(trace.gap[a:b, j])), 1),
                           "fz_thumb_n": round(float(np.median(thumb)), 1),
                           "fz_finger_n": round(float(np.median(finger)), 1)})
            gaps += trace.gap[a:b, j].tolist()
            force += np.minimum(thumb, finger).tolist()
    robot = _command_distances(trace.command, chain, offset_deg)
    rho = {f: round(spearman(hand_gap[near, j], robot[near, j]), 2)
           for j, f in enumerate(FINGERS) for near in [hand_gap[:, j] < 60.0]}
    thumb = speeds(trace.command[:, 12:16])
    median, p90, pairs = repeatability(angles[:, :16], hand_gap, trace.command)
    return {
        "thumb_p99_dps": round(float(np.percentile(thumb, 99))), "thumb_max_dps": round(float(thumb.max())),
        "hand_thumb_p99_dps": round(float(np.percentile(speeds(angles[:, :4]), 99))),
        "slewed": round(float(trace.limited.mean()), 3),
        "pinches": {o: sum(e["outcome"] == o for e in events) for o in OUTCOMES},
        "pinch_gap_mm": round(float(np.median(gaps)), 1) if gaps else None,
        "pinch_force_n": round(float(np.median(force)), 2) if force else None,
        "false_touch": round(float(trace.touch[away].any(1).mean()), 3) if away.any() else None,
        "rho": rho, "repeat_deg": [round(median, 1), round(p90, 1)], "repeat_pairs": pairs,
        "solve_ms_p50": round(float(np.percentile(trace.solve_ms, 50)), 2),
        "solve_ms_p99": round(float(np.percentile(trace.solve_ms, 99)), 2),
        "events": events,
    }


def _table(rows: list[dict]) -> list[str]:
    out = ["| method | thumb p99 / max °/s | slewed | pinches both (one/body/miss) | gap mm | false | "
           "rho i / m / r | repeat ° | solve p99 ms |", "|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        p = r["pinches"]
        out.append(
            f"| `{r['method']}` | {r['thumb_p99_dps']} / {r['thumb_max_dps']} | {100 * r['slewed']:.0f}% "
            f"| **{p['both']}/{sum(p.values())}** ({p['one']}/{p['body']}/{p['miss']}) "
            f"| {'-' if r['pinch_gap_mm'] is None else r['pinch_gap_mm']} "
            f"| {'-' if r['false_touch'] is None else format(100 * r['false_touch'], '.0f') + '%'} "
            f"| {' / '.join(format(v, '.2f') for v in r['rho'].values())} "
            f"| {r['repeat_deg'][0]} / {r['repeat_deg'][1]} | {r['solve_ms_p99']:.1f} |")
    return out


def summary(results: list[dict], operator: Operator, notes: Sequence[str]) -> str:
    lines = ["# Glove replay", "", *notes, "", "Operator keyframes: "
             + ", ".join(f"{k}: {v}" for k, v in operator.picked.items()),
             "Glove distance at the pinch keyframes (mm): "
             + ", ".join(f"{f} {v:.1f}" for f, v in operator.contact_mm.items()), ""]
    methods = list(dict.fromkeys(r["method"] for r in results))
    names = list(dict.fromkeys(r["recording"] for r in results))
    if len(names) > 1:
        total = []
        for m in methods:
            rs = [r for r in results if r["method"] == m]
            med = lambda key: [r[key] for r in rs if r[key] is not None]  # noqa: E731
            total.append({
                "method": m, "thumb_p99_dps": round(np.median(med("thumb_p99_dps"))),
                "thumb_max_dps": max(med("thumb_max_dps")), "slewed": np.mean(med("slewed")),
                "pinches": {o: sum(r["pinches"][o] for r in rs) for o in OUTCOMES},
                "pinch_gap_mm": round(float(np.median(med("pinch_gap_mm"))), 1) if med("pinch_gap_mm") else None,
                "false_touch": np.mean(med("false_touch")) if med("false_touch") else None,
                "rho": {f: float(np.nanmedian([r["rho"][f] for r in rs]))
                        if np.isfinite([r["rho"][f] for r in rs]).any() else float("nan") for f in FINGERS},
                "repeat_deg": [round(float(np.nanmedian(v)), 1) if np.isfinite(v).any() else float("nan")
                               for v in np.array([r["repeat_deg"] for r in rs]).T],
                "solve_ms_p99": max(med("solve_ms_p99"))})
        lines += [f"## All {len(names)} recordings",
                  "(medians over recordings; pinches summed; max speed and solve time are the worst)",
                  "", *_table(total), ""]
    for name in names:
        rs = [r for r in results if r["recording"] == name]
        lines += [f"## {name} {rs[0]['gesture']}".rstrip(),
                  f"operator thumb p99 {rs[0]['hand_thumb_p99_dps']} °/s", "", *_table(rs), ""]
    return "\n".join(lines)


# ---- batch ---------------------------------------------------------------------------------------
def _job(args):
    rec, operator, method, config, slew, from_open, real_ma = args
    trace = simulate(rec, operator, method, config, slew, from_open, real_ma)
    from leap_teleop.sim.scene import HANDS

    cfg = load_manus_leap(config or USER_PC / "config/manus_leap.yaml")
    result = {"recording": rec.name, "gesture": rec.gesture, "method": method,
              **measure(rec, operator, trace, load_chain(HANDS["v7"]), cfg.urdf_offset_deg)}
    return result, trace


def pool(workers: int) -> ProcessPoolExecutor:
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[name] = "1"  # the workers inherit it; one core each
    os.environ["LP_NUM_THREADS"] = "1"  # the same for Mesa's software renderer (no GPU for EGL)
    return ProcessPoolExecutor(workers, mp_context=get_context("spawn"))


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("recordings", nargs="+", type=Path, help="takes, bags, episodes, .jsonl, or folders of them")
    p.add_argument("--methods", nargs="+", default=list(DEFAULT_METHODS), type=method_spec,
                   metavar="METHOD[@field=value]", help="config changes per method, e.g. ik@pinch_blend_mm=20:90")
    p.add_argument("--calib-from", nargs="+", type=Path, help="keyframes from these (default: the replayed ones)")
    p.add_argument("--calibration", type=Path, help="manus_calibration.yaml (default: the take's own copy, "
                                                    "else open/fist from the recordings)")
    p.add_argument("--config", type=Path, default=None, help="default config/manus_leap.yaml")
    p.add_argument("--side", default="Right")
    p.add_argument("--no-slew", action="store_true", help="without the hand driver's 120 deg/s limit")
    p.add_argument("--from-open", action="store_true", help="close from the open hand to the first sample "
                   "before the clock starts (default: start there, even if the parts overlap)")
    p.add_argument("--real-motors", type=float, metavar="MA", help="motor gains measured on our hand (kp 600) "
                   "with this current limit, e.g. 550 (default: the bench gains, about 4x stiffer)")
    p.add_argument("--no-video", action="store_true")
    p.add_argument("--span", nargs=2, type=float, metavar=("START", "END"), help="seconds to put in the video")
    p.add_argument("--workers", type=int, default=min(12, max(1, (os.cpu_count() or 2) // 2)))
    p.add_argument("--out", type=Path, default=USER_PC / "sim_out/glove")
    args = p.parse_args(argv)
    weights = Path(os.environ.get("LEAP_LEARNED_WEIGHTS", USER_PC / "learned_out/residual.npz"))
    if "learned" in args.methods and not weights.is_file():
        p.error(f"method learned: no weights at {weights} (set LEAP_LEARNED_WEIGHTS)")

    recs = [load_recording(f, args.side) for f in find_recordings(args.recordings)]
    if len({r.name for r in recs}) != len(recs):
        p.error("two recordings have the same name")
    source = [load_recording(f, args.side) for f in find_recordings(args.calib_from)] if args.calib_from else recs
    own = {r.meta["calibration"]: Path(r.meta["calibration"]).read_text() for r in source if "calibration" in r.meta}
    if args.calibration is None and len(set(own.values())) > 1:
        p.error("the takes carry different manus_calibration.yaml files; choose one with --calibration")
    calibration = args.calibration or next(map(Path, own), None)
    cfg = load_manus_leap(args.config or USER_PC / "config/manus_leap.yaml")
    fist = load_postures(USER_PC / "config/postures.yaml")[1]
    try:
        operator = operator_from(source, cfg, fist, load_chain(LEAP_URDF), calibration)
    except ValueError as error:
        p.error(str(error))
    for rec in recs:
        print("[replay] " + json.dumps(quality(rec), ensure_ascii=False), flush=True)
    seen = {r.meta["source"] for r in recs} & {r.meta["source"] for r in source}
    notes = [f"- calibration: {calibration or 'open/fist from the recordings'}",
             f"- slew limit: {'off' if args.no_slew else f'{SLEW_DEG_S:g} deg/s'}"]
    if seen:
        notes.append(f"- WARNING: in-sample: {len(seen)} of {len(recs)} replayed recordings also gave "
                     "keyframes (flatters gp/keyframe methods; use --calib-from)")

    notes += [f"- WARNING: {w}" for w in operator.warnings()]

    args.out.mkdir(parents=True, exist_ok=True)
    jobs = [(r, operator, m, args.config, None if args.no_slew else SLEW_DEG_S, args.from_open, args.real_motors)
            for r in recs for m in args.methods]
    results, traces = [], {}
    with pool(min(args.workers, len(jobs))) as ex:
        for job, (result, trace) in zip(jobs, ex.map(_job, jobs)):
            results.append(result)
            if not args.no_video:
                traces[job[0].name, job[2]] = trace
            print(f"[replay] {result['recording']} {result['method']}: pinches {result['pinches']}, "
                  f"thumb p99 {result['thumb_p99_dps']} deg/s", flush=True)
    text = summary(results, operator, notes)
    (args.out / "summary.md").write_text(text + "\n", encoding="utf-8")
    (args.out / "metrics.json").write_text(json.dumps(
        {"notes": notes, "keyframes": operator.picked, "contact_mm": operator.contact_mm,
         "recordings": [quality(r) for r in recs], "results": results}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(text)
    if not args.no_video:
        from leap_teleop.sim.glove_video import write_videos

        for path in write_videos(recs, operator, args.methods, traces, args.out, args.workers, args.span):
            print(f"[replay] wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
