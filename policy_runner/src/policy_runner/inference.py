from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from tactile_rec.clock import Clock
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI
from websockets.sync.client import ClientConnection, connect

from policy_runner import wire
from policy_runner.align_obs import AlignedObs, ObsAligner, to_request
from policy_runner.chunk import ActionChunk, check_reply
from policy_runner.manifest import Manifest
from policy_runner.trace import Trace

ACTION_DIM = 22
MS = 1_000_000


class ServerError(RuntimeError):
    pass


class InferTimeout(TimeoutError):
    pass


class Disconnected(ConnectionError):
    pass


class ManifestMismatch(ServerError):
    pass


def manifest_problems(manifest: Manifest, metadata: dict[str, Any]) -> list[str]:
    server = metadata.get("manifest") or {}
    return manifest.differences(server) if server else ["server metadata has no manifest"]


class PolicyClient:
    def __init__(self, endpoint: str, connect_timeout_s: float, manifest: Manifest | None = None):
        self.endpoint = endpoint
        self.connect_timeout_s = connect_timeout_s
        self.manifest = manifest
        self.connection: ClientConnection | None = None
        self.metadata: dict[str, Any] = {}

    @property
    def connected(self) -> bool:
        return self.connection is not None

    def connect(self) -> dict[str, Any]:
        self.close()
        try:
            self.connection = connect(self.endpoint, open_timeout=self.connect_timeout_s,
                                      max_size=None, compression=None, legacy=True,
                                      ping_interval=None)
            self.metadata = wire.unpackb(self.connection.recv(timeout=self.connect_timeout_s))
        except (OSError, TimeoutError, InvalidHandshake, InvalidURI, ConnectionClosed) as error:
            self.close()
            raise Disconnected(f"cannot connect to {self.endpoint}: {error}") from error
        problems = manifest_problems(self.manifest, self.metadata) if self.manifest else []
        if problems:
            self.close()
            raise ManifestMismatch("manifest differs from the server: " + "; ".join(problems))
        return self.metadata

    def infer(self, obs: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        if self.connection is None:
            self.connect()
        assert self.connection is not None
        try:
            self.connection.send(wire.packb(obs))
            raw = self.connection.recv(timeout=timeout_s)
        except TimeoutError as error:
            self.close()
            raise InferTimeout(f"no reply within {timeout_s * 1000:.0f} ms") from error
        except ConnectionClosed as error:
            self.close()
            raise Disconnected(f"server closed the connection: {error}") from error
        if isinstance(raw, str):
            self.close()
            raise ServerError(raw)
        return wire.unpackb(raw)

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None


class InferenceWorker:
    def __init__(self, client: PolicyClient, aligner: ObsAligner, prompt: str, clock: Clock,
                 timeout_s: float, pred_horizon: int, retry_ns: int, max_failures: int,
                 obs_fail_after_ns: int, trace: Trace):
        self.client = client
        self.aligner = aligner
        self.prompt = prompt
        self.clock = clock
        self.timeout_s = timeout_s
        self.pred_horizon = pred_horizon
        self.retry_ns = retry_ns
        self.max_failures = max_failures
        self.obs_fail_after_ns = obs_fail_after_ns
        self.trace = trace
        self._failures = 0
        self._obs_bad_since: int | None = None
        self.fault = ""
        self.problems: deque[str] = deque(maxlen=10)
        self.last_obs_ages_ms: dict[str, float] = {}
        self.last_input: AlignedObs | None = None
        self.last_rtt_ms: float | None = None
        self.last_infer_ms: float | None = None
        self._wanted: int | None = None
        self.start_check: Callable[[AlignedObs], str] | None = None
        self._first_chunk = True
        self._generation = 0
        self._in_flight = False
        self._ready: ActionChunk | None = None
        self._chunk_ids = 0
        self._wake = threading.Condition()
        self._stopping = False
        self._thread = threading.Thread(target=self._serve, name="policy-inference", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        with self._wake:
            self._stopping = True
            self._wake.notify_all()
        self._thread.join(timeout=self.timeout_s + 2)
        self.client.close()

    def request(self, now_ns: int) -> None:
        with self._wake:
            self._generation += 1
            self._wanted = now_ns
            self._ready = None
            self._wake.notify_all()

    def take(self, now_ns: int) -> ActionChunk | None:
        with self._wake:
            chunk, self._ready = self._ready, None
            return chunk

    def clear(self) -> None:
        with self._wake:
            self._generation += 1
            self._in_flight = False
            self._wanted, self._ready = None, None
            self._first_chunk = True
            self._failures, self._obs_bad_since = 0, None
            self._wake.notify_all()

    def clear_fault(self) -> None:
        with self._wake:
            self.fault = ""
            self._failures, self._obs_bad_since = 0, None

    def status(self) -> dict[str, Any]:
        with self._wake:
            return {
                "connected": self.client.connected,
                "rtt_ms": self.last_rtt_ms,
                "infer_ms": self.last_infer_ms,
                "waiting": self._wanted is not None or self._in_flight,
                "ready": self._ready is not None,
                "obs_age_ms": dict(self.last_obs_ages_ms),
                "problems": list(self.problems),
            }

    def _next_request(self) -> tuple[int, int] | None:
        with self._wake:
            while self._wanted is None and not self._stopping:
                self._wake.wait()
            if self._stopping:
                return None
            wanted, self._wanted = self._wanted, None
            self._in_flight = True
            return wanted, self._generation

    def _serve(self) -> None:
        while (request := self._next_request()) is not None:
            t_obs_ns, generation = request
            chunk = self._attempt(t_obs_ns, generation)
            with self._wake:
                if generation != self._generation:
                    continue
                self._in_flight = False
                if chunk is not None:
                    self._ready = chunk
                    self._first_chunk = False
                elif not self.fault and not self._stopping:
                    self._wanted = max(self.clock.now_ns(), t_obs_ns + self.retry_ns)
                    self._wake.wait(self.retry_ns / 1e9)

    def _attempt(self, t_obs_ns: int, generation: int) -> ActionChunk | None:
        t_obs_ns = max(t_obs_ns, self.clock.now_ns())
        obs = self.aligner.align(t_obs_ns)
        with self._wake:
            if generation != self._generation:
                return None
            if obs.ok and self._first_chunk and self.start_check is not None:
                problem = self.start_check(obs)
                if problem:
                    obs.problems.append(problem)
        self.last_obs_ages_ms = {name: p.age_ns / MS for name, p in obs.picks.items()}
        self.trace.write("obs", self.clock.now_ns(), obs_id=obs.obs_id, t_obs_ns=obs.t_obs_ns,
                         ok=obs.ok, problems=obs.problems,
                         picks={name: {"seq": p.seq, "t_ns": p.t_ns, "age_ns": p.age_ns}
                                for name, p in obs.picks.items()})
        with self._wake:
            if generation != self._generation:
                return None
            if not obs.ok:
                self._observation_failed(obs.t_obs_ns, obs.problems[0])
                return None
            self._obs_bad_since = None
            self.last_input = obs
            prompt = self.prompt
        self.trace.write("request", self.clock.now_ns(), obs_id=obs.obs_id)
        start = time.monotonic()
        try:
            reply = self.client.infer(to_request(obs, prompt), self.timeout_s)
            problems = check_reply(reply, self.pred_horizon, ACTION_DIM)
            if problems:
                raise ServerError(f"bad reply: {problems[0]}")
        except (InferTimeout, Disconnected, ServerError) as error:
            with self._wake:
                if generation == self._generation:
                    self._failed(obs.obs_id, start, last_line(str(error)),
                                 fault=isinstance(error, ServerError))
            return None
        with self._wake:
            if generation != self._generation:
                return None
            return self._success(obs, start, reply)

    def _success(self, obs: AlignedObs, start: float, reply: dict) -> ActionChunk:
        self._failures = 0
        self.last_rtt_ms = (time.monotonic() - start) * 1000
        self.last_infer_ms = reply.get("server_timing", {}).get("infer_ms")
        self.trace.write("reply", self.clock.now_ns(), obs_id=obs.obs_id, ok=True, problems=[],
                         rtt_ms=self.last_rtt_ms, infer_ms=self.last_infer_ms)
        self._chunk_ids += 1
        return ActionChunk(chunk_id=self._chunk_ids, obs_id=obs.obs_id, t_obs_ns=obs.t_obs_ns,
                           t_reply_ns=self.clock.now_ns(), actions=reply["actions"])

    def _failed(self, obs_id: int, start: float, problem: str, fault: bool) -> None:
        self.trace.write("reply", self.clock.now_ns(), obs_id=obs_id, ok=False,
                         problems=[problem], rtt_ms=(time.monotonic() - start) * 1000,
                         infer_ms=None)
        self._note(problem)
        self._failures += 1
        if fault:
            self.fault = problem
        elif self._failures >= self.max_failures:
            self.fault = f"{self._failures} requests failed in a row: {problem}"
        return None

    def _observation_failed(self, t_obs_ns: int, problem: str) -> None:
        self._note(problem)
        if self._obs_bad_since is None:
            self._obs_bad_since = t_obs_ns
        elif t_obs_ns - self._obs_bad_since >= self.obs_fail_after_ns:
            self.fault = (f"observation failing for {(t_obs_ns - self._obs_bad_since) / MS:.0f} ms:"
                          f" {problem}")

    def _note(self, problem: str) -> None:
        with self._wake:
            if not self.problems or self.problems[-1] != problem:
                self.problems.append(problem)


def last_line(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return lines[-1] if lines else text
