from __future__ import annotations

import threading
import time
from typing import Any

import cv2
import numpy as np
from tactile_rec import features, live
from tactile_rec.hub import Hub
from tactile_rec.streams.fake import FakeStream
from tactile_rec.streams.specs import HAND_MODES

from policy_runner.align_obs import ObsAligner
from policy_runner.chunk import check_reply
from policy_runner.commands.arm_omy import ArmOmyCommand, TrajectoryPublisher
from policy_runner.commands.dry_run import DryRunCommand
from policy_runner.commands.hand_udp import HandUdpCommand
from policy_runner.config import RunnerConfig
from policy_runner.episodes import EpisodeLog
from policy_runner.executor import FAULT, HOLD, READY, RUNNING, Executor
from policy_runner.inference import (
    ACTION_DIM,
    Disconnected,
    InferenceWorker,
    InferTimeout,
    PolicyClient,
    ServerError,
)
from policy_runner.monitor import JointHistory, finite_list
from policy_runner.pregrasp import Pregrasp
from policy_runner.trace import Trace

MS = 1_000_000
HISTORY_S = 10
PREVIEW_WIDTH = 480


class StartError(RuntimeError):
    pass


class NotReady(RuntimeError):
    pass


def synthetic_request(cfg: RunnerConfig, hub: Hub) -> dict:
    images = {}
    dataset_crop = hub.config.dataset.crop
    for name in cfg.cameras:
        meta = hub.streams[name].spec.meta
        crop = features.resolve_crop(name, meta, dataset_crop)
        shape = features.oriented_shape(int(meta["height"]), int(meta["width"]),
                                        int(meta["rotation_deg"]), crop)
        images[name] = np.zeros(shape, dtype=np.uint8)
    request: dict[str, Any] = {"state": np.zeros(ACTION_DIM, dtype=np.float32), "images": images,
                               "prompt": cfg.prompt}
    if cfg.manifest.tactile:
        request["tactile"] = {place: np.zeros((taxels, 3), dtype=np.float32)
                              for place, taxels in cfg.manifest.tactile.items()}
    return request


def finite_max(values: np.ndarray) -> float | None:
    values = values[np.isfinite(values)]
    return float(values.max()) if values.size else None


class Runner:
    def __init__(self, cfg: RunnerConfig, hub: Hub | None = None,
                 arm_publisher: TrajectoryPublisher | None = None):
        self.cfg = cfg
        self.hub = hub or Hub(cfg.rig)
        self.clock = self.hub.clock
        self.trace_path = cfg.trace_dir / f"{time.strftime('%Y-%m-%d_%H%M%S')}.jsonl"
        self.trace = Trace(self.trace_path)
        self.aligner = ObsAligner(self.hub, cfg.cameras, cfg.max_age_ms, cfg.max_skew_ms,
                                  cfg.manifest.tactile)
        self.client = PolicyClient(cfg.endpoint, cfg.connect_timeout_s, cfg.manifest)
        self.worker = InferenceWorker(self.client, self.aligner, cfg.prompt, self.clock,
                                      cfg.infer_timeout_s, cfg.manifest.pred_horizon, cfg.dt_ns,
                                      cfg.max_failures, int(cfg.obs_fail_after_ms * MS),
                                      self.trace)
        self.dry_run = DryRunCommand()
        self.arm_cmd: ArmOmyCommand | None = None
        self.commands: list[Any] = []
        if cfg.mode in ("arm", "live"):
            assert cfg.arm is not None
            self.arm_cmd = ArmOmyCommand(
                self.hub, cfg.arm, cfg.max_age_ms[cfg.rig.dataset.arm_state],
                publisher=arm_publisher,
            )
            self.commands.append(self.arm_cmd)
        pregrasp = None
        if cfg.mode in ("hand", "live"):
            if cfg.pregrasp is None:
                raise StartError("hand control requires pregrasp settings")
            hand = HandUdpCommand(*cfg.hand_udp, cfg.rig.dataset.arm_dof)
            self.commands.append(hand)
            name = cfg.rig.dataset.hand
            pregrasp = Pregrasp(cfg.pregrasp, self.hub.streams[name], cfg.max_age_ms[name], hand)
            self.worker.start_check = pregrasp.check_input
        self.commands.append(self.dry_run)
        self.executor = Executor(cfg.dt_ns, cfg.exec_horizon, self.worker, self.commands,
                                 self.trace, prefetch_steps=cfg.prefetch_steps,
                                 blend_steps=cfg.blend_steps, pregrasp=pregrasp,
                                 chunk_mode=cfg.chunk_mode, ensemble_decay=cfg.ensemble_decay,
                                 smoothing_alpha=cfg.smoothing_alpha,
                                 hand_start=cfg.rig.dataset.arm_dof)
        self._stopping = threading.Event()
        self._ticker = threading.Thread(target=self._tick_forever, name="policy-ticks",
                                        daemon=True)
        self.history = JointHistory(HISTORY_S * round(cfg.rig.dataset.fps))
        self.episodes = EpisodeLog(cfg.trace_dir / "episodes.jsonl", self.trace_path.stem)
        self._sent_before_arm = 0
        self.started = False
        self.warmup_ms: float | None = None

    def start(self) -> None:
        if (self.executor.pregrasp is not None
                and isinstance(self.hub.streams[self.cfg.rig.dataset.hand], FakeStream)):
            raise StartError("hand/live requires measured LEAP feedback; use dry_run for fake rigs")
        try:
            self.client.connect()
        except (Disconnected, ServerError) as error:
            raise StartError(str(error)) from error
        self.warmup_ms = self.warm_up()
        self.hub.start()
        if self.arm_cmd is not None:
            try:
                self.arm_cmd.open()
            except (OSError, RuntimeError, ValueError, ImportError) as error:
                raise StartError(f"arm publisher failed to open: {error}") from error
        self.worker.start()
        self._ticker.start()
        self.started = True

    def warm_up(self) -> float:
        start = time.monotonic()
        try:
            reply = self.client.infer(synthetic_request(self.cfg, self.hub),
                                      self.cfg.warmup_timeout_s)
        except (InferTimeout, Disconnected, ServerError) as error:
            raise StartError(f"warm-up request failed: {error}") from error
        problems = check_reply(reply, self.cfg.manifest.pred_horizon, ACTION_DIM)
        if problems:
            raise StartError(f"warm-up reply: {problems[0]}")
        return (time.monotonic() - start) * 1000

    def stop(self) -> None:
        self._stopping.set()
        if self.started:
            self._ticker.join(timeout=2)
            self.executor.disarm(self.clock.now_ns())
            self.end_episode("runner stopped")
            self.worker.stop()
            self.started = False
        self.client.close()
        self.hub.stop()
        for command in self.commands:
            command.close()
        self.trace.close()

    @property
    def prompt(self) -> str:
        return self.worker.prompt

    def set_prompt(self, text: str) -> None:
        if self.executor.state != READY:
            raise NotReady(f"the prompt can change only in READY, not {self.executor.state}")
        self.worker.prompt = text

    def arm(self) -> None:
        now_ns = self.clock.now_ns()
        if self.executor.state != READY:
            return
        episode = self.episodes.begin(now_ns, prompt=self.prompt, mode=self.cfg.mode,
                                      checkpoint=self.cfg.manifest.checkpoint,
                                      exec_horizon=self.cfg.exec_horizon,
                                      prefetch_steps=self.cfg.prefetch_steps,
                                      blend_steps=self.cfg.blend_steps,
                                      chunk_mode=self.cfg.chunk_mode,
                                      ensemble_decay=self.cfg.ensemble_decay,
                                      smoothing_alpha=self.cfg.smoothing_alpha,
                                      trace=self.trace_path.name)
        if episode is None:
            return
        self._sent_before_arm = self.dry_run.status()["sent"]
        self.trace.write("episode", now_ns, id=episode["id"], prompt=self.prompt)
        self.executor.arm(now_ns)

    def disarm(self) -> None:
        self.executor.disarm(self.clock.now_ns())
        self.end_episode("stop")

    def end_episode(self, reason: str) -> None:
        now_ns = self.clock.now_ns()
        ticks = self.executor.status(now_ns)["ticks"]
        try:
            episode = self.episodes.end(now_ns, reason, ticks)
        except OSError as error:
            self.worker.problems.append(f"episode was not saved: {error}")
            return
        if episode is not None:
            self.trace.write("episode_end", now_ns, id=episode["id"], reason=reason)

    def measured(self) -> np.ndarray | None:
        dataset = self.cfg.rig.dataset
        arm = self.hub.streams[dataset.arm_state].latest()
        hand = self.hub.streams[dataset.hand].latest()
        if arm is None or hand is None:
            return None
        return features.joint_vector(arm.data["pos"], hand.data["pos"], dataset.arm_dof)

    def record_tick(self, now_ns: int) -> None:
        sent = self.dry_run.status()
        held = self.executor.state in (RUNNING, HOLD) and sent["sent"] > self._sent_before_arm
        command = sent["last"] if held else None
        measured = self.measured()
        self.history.add(now_ns, measured, command)
        if self.episodes.active:
            dataset = self.cfg.rig.dataset
            arm = self.hub.streams[dataset.arm_state].latest()
            hand = self.hub.streams[dataset.hand].latest()
            self.trace.write(
                "feedback", now_ns,
                arm_recv_ns=arm.t_recv_ns if arm else None,
                hand_src_ns=hand.t_src_ns if hand else None,
                arm_pos_rad=finite_list(arm.data["pos"][:dataset.arm_dof]) if arm else None,
                arm_sent_rad=self.arm_cmd.status()["last"] if self.arm_cmd else None,
                hand_pos_deg=finite_list(hand.data["pos"]) if hand else None,
                hand_sent_deg=finite_list(hand.data["sent"]) if hand else None,
            )
        if self.episodes.active and self.executor.state == FAULT:
            self.end_episode(f"fault: {self.executor.last_problem}")

    def joints(self, after: int) -> dict[str, Any]:
        plan = self.executor.plan()
        if plan is not None:
            plan = {**plan, "actions": np.round(plan["actions"].astype(float), 4).tolist()}
        return {"run": self.trace_path.stem, "names": self.cfg.manifest.joint_names,
                "dt_ns": self.cfg.dt_ns, "window_s": HISTORY_S,
                "rows": self.history.after(after), "plan": plan}

    def live_jpeg(self, camera: str) -> bytes | None:
        frame = live.preview_jpeg(self.hub, camera, PREVIEW_WIDTH)
        return frame[1] if frame is not None else None

    def input_jpeg(self, camera: str) -> bytes | None:
        obs = self.worker.last_input
        if obs is None or camera not in obs.images:
            return None
        ok, encoded = cv2.imencode(".jpg", cv2.cvtColor(obs.images[camera], cv2.COLOR_RGB2BGR))
        return encoded.tobytes() if ok else None

    def reset(self) -> None:
        if self.executor.state != FAULT:
            return
        self.worker.clear()
        self.worker.clear_fault()
        self.end_episode(f"fault: {self.executor.last_problem}")
        self.executor.reset(self.clock.now_ns())

    def hand_status(self, now_ns: int) -> dict[str, Any]:
        sample = self.hub.streams[self.cfg.rig.dataset.hand].latest()
        if sample is None:
            return {"mode": None, "age_ms": None, "limited_deg": None, "lag_deg": None}
        data = sample.data
        code = int(data["mode"])
        return {
            "mode": HAND_MODES[code] if 0 <= code < len(HAND_MODES) else "unknown",
            "age_ms": (now_ns - sample.t_recv_ns) / MS,
            "limited_deg": finite_max(np.abs(data["cmd"] - data["sent"])),
            "lag_deg": finite_max(np.abs(data["sent"] - data["pos"])),
        }

    def status(self) -> dict[str, Any]:
        now_ns = self.clock.now_ns()
        executor = self.executor.status(now_ns)
        health = self.hub.health()
        infer = self.worker.status()
        obs_age_ms = infer["obs_age_ms"]
        problems = infer.pop("problems")
        if executor["problem"] and executor["problem"] not in problems:
            problems.append(executor["problem"])
        return {
            "state": executor["state"],
            "mode": self.cfg.mode,
            "endpoint": self.cfg.endpoint,
            "checkpoint": self.cfg.manifest.checkpoint,
            "server_checkpoint": (self.client.metadata.get("manifest") or {}).get("checkpoint"),
            "prompt": self.prompt,
            "cameras": list(self.cfg.cameras),
            "episodes": self.episodes.status(self.cfg.manifest.checkpoint, mode=self.cfg.mode,
                                             prompt=self.prompt),
            "warmup_ms": self.warmup_ms,
            "streams": {
                name: {**health[name].to_json(), "obs_age_ms": obs_age_ms.get(name),
                       "max_age_ms": self.cfg.max_age_ms[name]}
                for name in self.cfg.required_streams
            },
            "infer": infer,
            "pregrasp": executor["pregrasp"],
            "chunk": executor["chunk"],
            "ticks": executor["ticks"],
            "hand": {**self.hand_status(now_ns), "clips": executor["hand_clips"]},
            "arm": self.arm_cmd.status() if self.arm_cmd is not None else None,
            "sent": self.dry_run.status(),
            "problems": problems[-10:],
            "trace": str(self.trace_path),
        }

    def _tick_forever(self) -> None:
        dt_ns = self.cfg.dt_ns
        next_ns = self.clock.now_ns()
        while not self._stopping.is_set():
            now_ns = self.clock.now_ns()
            if now_ns < next_ns:
                self._stopping.wait((next_ns - now_ns) / 1e9)
                continue
            self.executor.tick(now_ns, next_ns)
            self.record_tick(now_ns)
            next_ns += dt_ns * ((now_ns - next_ns) // dt_ns + 1)
