"""Web server. A thin layer: every action is a Supervisor method.

The browser can only name things from the config (a process id, a flag id) and type one line
into a process that asks for input. It can never send a command to run.

There is no login. Bind to 127.0.0.1 unless the lab network is trusted.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from control_hub.checks import CheckRunner
from control_hub.command import build_command
from control_hub.config import LOCAL, ConfigError, HubConfig, Process, Step, load_config
from control_hub.foot_pedal import FootPedalService
from control_hub.incidents import Incidents
from control_hub.leapcheck import LEAP_JOINTS
from control_hub.remote import RemoteWatcher
from control_hub.session import SessionLog
from control_hub.supervisor import HubError, Supervisor
from control_hub.tmux import Tmux, TmuxError
from control_hub.watcher import Watcher

STATIC = Path(__file__).parent / "static"


class StartBody(BaseModel):
    flags: list[str] | None = None
    confirmed: bool = False


class StopBody(BaseModel):
    confirmed: bool = False


class RemoteStopBody(BaseModel):
    force: bool = False
    confirmed: bool = False


class InputBody(BaseModel):
    text: str = ""


class PedalConfigBody(BaseModel):
    paused: bool | None = None
    save_and_return: bool | None = None


class PedalSimulateBody(BaseModel):
    pedal: str
    gesture: str = "short"


class CamAlignConfigBody(BaseModel):
    show_guide: bool | None = None
    show_detected: bool | None = None
    show_edges: bool | None = None
    ghost_alpha: float | None = None
    fill_alpha: float | None = None


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/"


def _cam_align_base(cfg: HubConfig) -> str:
    check = cfg.checks.get("cam_align_ui")
    if check is not None and check.kind == "http":
        return _origin(check.target)
    return "http://127.0.0.1:8812/"


def _page_http_base(cfg: HubConfig, page: str) -> str | None:
    for check in cfg.checks.values():
        if check.kind == "http" and check.link and (check.page or "rec") == page:
            return _origin(check.target)
    return None


def _where(cfg: HubConfig, proc: Process) -> str:
    if proc.host == LOCAL:
        return "이 PC"
    host = cfg.hosts[proc.host]
    if host.container:
        return f"{host.ssh} 의 컨테이너 {host.container}"
    return host.ssh


def _title(cfg: HubConfig, ref: str) -> str:
    if ref in cfg.processes:
        return cfg.processes[ref].title
    return cfg.checks[ref].title if ref in cfg.checks else ref


def _step(step: Step) -> dict[str, Any]:
    if step.section is not None:
        return {"section": step.section}
    if step.note is not None:
        return {"note": step.note, "detail": step.detail}
    out: dict[str, Any] = {"process": step.process}
    if step.choices:
        out["choices"] = list(step.choices)
    if step.first:
        out["first"] = list(step.first)
    for key in ("title", "sub", "prepare", "optional"):
        if getattr(step, key):
            out[key] = getattr(step, key)
    return out


def describe(cfg: HubConfig, tmux: Tmux) -> dict[str, Any]:
    processes = {}
    for proc in cfg.processes.values():
        ready = ""
        if proc.ready is not None:
            ready = (f"로그에 /{proc.ready.log.pattern}/ 가 나오면" if proc.ready.log is not None
                     else f"점검 '{_title(cfg, proc.ready.check or '')}' 이 통과하면")
        processes[proc.id] = {
            "id": proc.id, "title": proc.title, "group": proc.group, "kind": proc.kind,
            "where": _where(cfg, proc), "remote": proc.host != LOCAL, "help": proc.help,
            "env_lines": list(cfg.envs.get(proc.env, ())) if proc.env else [],
            "cmd": proc.cmd,
            "ready_check": proc.ready.check if proc.ready is not None else None,
            "full_command": build_command(cfg, proc, [f.id for f in proc.flags if f.default]),
            "flags": [{"id": f.id, "label": f.label, "arg": f.arg, "default": f.default,
                       "group": f.group}
                      for f in proc.flags],
            "requires": [{"id": r, "title": _title(cfg, r)} for r in proc.requires],
            "conflicts": [{"id": r, "title": _title(cfg, r)} for r in proc.conflicts],
            "confirm_start": [{"text": c.text, "unless_flag": c.unless_flag}
                              for c in proc.confirm_start],
            "confirm_stop": [c.text for c in proc.confirm_stop],
            "input": proc.input, "ready": ready, "stop_grace_s": proc.stop_grace_s,
            "page": proc.page, "short": proc.short or proc.title, "trial": proc.trial,
        }
    return {
        "config_path": str(cfg.path),
        "attach": tmux.attach_hint(),
        "processes": processes,
        "groups": list(dict.fromkeys(p.group for p in cfg.processes.values())),
        "checks": {c.id: {"id": c.id, "title": c.title, "kind": c.kind, "target": c.target,
                          "help": c.help, "link": c.link, "page": c.page}
                   for c in cfg.checks.values()},
        "profiles": [
            {"id": p.id, "title": p.title, "help": p.help, "page": p.page,
             "steps": [_step(s) for s in p.steps]}
            for p in cfg.profiles
        ],
        "devices": {
            d.id: {"id": d.id, "title": d.title, "kind": d.kind, "help": d.help,
                   "recorder_stream": list(d.recorder_stream), "checks": list(d.checks),
                   "processes": list(d.processes), "tools": list(d.tools),
                   "joints": list(LEAP_JOINTS) if d.kind == "leap" else []}
            for d in cfg.devices.values()
        },
    }


def recording_problem(cfg: HubConfig) -> str | None:
    """Why the arm must stay still: the recorder is recording, or does not say. None: go ahead.

    A recorder that is off refuses the connection, which is fine. One that is up but does not
    answer may be in the middle of an episode, so that is a no.
    """
    for check in cfg.checks.values():
        if check.kind != "http" or not check.link or check.page != "rec":
            continue
        try:
            with urllib.request.urlopen(  # noqa: S310 - config URL
                    urljoin(check.target, "/api/state"), timeout=2.0) as response:
                state = json.load(response)["recorder"]["state"]
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ConnectionRefusedError):
                continue
            return "녹화 중인지 확인하지 못했습니다. 녹화기를 보고 다시 누릅니다"
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            return "녹화 중인지 확인하지 못했습니다. 녹화기를 보고 다시 누릅니다"
        if state == "recording":
            return "녹화 중에는 팔을 움직이지 않습니다. 녹화를 먼저 정지합니다"
    return None


def create_app(config_path: Path | str, tmux: Tmux | None = None,
               background: bool = True) -> FastAPI:
    """``background=False`` (tests) starts neither the checks nor the watcher thread."""
    config_path = Path(config_path)
    cfg = load_config(config_path)
    hub: dict[str, Any] = {"cfg": cfg, "config_error": None, "loaded_at": time.time()}
    tmux = tmux or Tmux(cfg.tmux_socket, cfg.tmux_session)
    runner = CheckRunner(cfg)

    def _host_reachable(host_name: str) -> bool:
        current_cfg = hub["cfg"]
        host = current_cfg.hosts.get(host_name)
        if host is None:
            return False
        addr = host.ssh.rpartition("@")[2]
        results = runner.results()
        for cid, chk in current_cfg.checks.items():
            if chk.kind == "ping" and chk.target == addr:
                res = results.get(cid)
                if res is not None and res.ok is False:
                    return False
        return True

    remote = RemoteWatcher(cfg, should_probe=_host_reachable)
    supervisor = Supervisor(cfg, tmux, runner.results, remote,
                            lambda: recording_problem(hub["cfg"]))
    session = SessionLog(cfg.session_dir, cfg.keep_sessions)
    incidents = Incidents(session, supervisor.log_path)
    watcher = Watcher(cfg, supervisor, runner, session, incidents)
    pedal = FootPedalService(cfg, supervisor)
    pedal_clients: set[WebSocket] = set()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def on_pedal_event(event: dict[str, Any]) -> None:
        loop = loop_holder.get("loop")
        if loop is None or not pedal_clients:
            return
        payload = json.dumps({"type": "pedal_event", "event": event})

        async def _send_all() -> None:
            for ws in list(pedal_clients):
                try:
                    await asyncio.wait_for(ws.send_text(payload), 2.0)
                except Exception:  # noqa: BLE001 - closed tab
                    pedal_clients.discard(ws)

        loop.call_soon_threadsafe(asyncio.create_task, _send_all())

    pedal.add_listener(on_pedal_event)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        loop_holder["loop"] = asyncio.get_running_loop()
        if background:
            runner.start()
            watcher.start()
            remote.start()
            pedal.start()
        try:
            yield
        finally:
            pedal.stop()
            remote.stop()
            watcher.stop()
            runner.stop()  # the processes themselves belong to tmux and keep running

    app = FastAPI(title="Control Hub", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.supervisor = supervisor
    app.state.remote = remote
    app.state.runner = runner
    app.state.watcher = watcher
    app.state.incidents = incidents
    app.state.pedal = pedal

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        """Refuse a POST that another web page made the browser send.

        A browser attaches an Origin header to cross-site POSTs. If it names a different host
        than the one we were reached at, some other page is trying to press our buttons.
        """
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return JSONResponse({"detail": "다른 사이트에서 온 요청은 받지 않습니다"}, 403)
        return await call_next(request)

    @app.exception_handler(HubError)
    async def hub_error(_request: Request, exc: HubError):
        return JSONResponse({"detail": str(exc)}, 409)

    @app.exception_handler(TmuxError)
    async def tmux_error(_request: Request, exc: TmuxError):
        return JSONResponse({"detail": str(exc)}, 503)

    def call(action, pid: str, *args, **kwargs) -> dict[str, Any]:
        try:
            action(pid, *args, **kwargs)
        except KeyError:
            raise HTTPException(404, f"'{pid}' 는 설정에 없습니다") from None
        return {"ok": True}

    @app.get("/api/describe")
    def api_describe() -> dict[str, Any]:
        return describe(hub["cfg"], tmux)

    @app.get("/api/state")
    def api_state() -> dict[str, Any]:
        return {
            "time": time.time(),
            "loaded_at": hub["loaded_at"],
            "config_error": hub["config_error"],
            "processes": supervisor.status(),
            "checks": {cid: result.to_json() for cid, result in runner.results().items()},
            "pedal": pedal.snapshot(),
            **watcher.snapshot(),  # devices, scan, session: at most one watcher step old
        }

    @app.get("/api/pedal")
    def api_pedal() -> dict[str, Any]:
        return pedal.snapshot()

    @app.post("/api/pedal/config")
    def api_pedal_config(body: PedalConfigBody) -> dict[str, Any]:
        pedal.set_runtime(paused=body.paused, save_and_return=body.save_and_return)
        return pedal.snapshot()

    @app.post("/api/pedal/simulate")
    def api_pedal_simulate(body: PedalSimulateBody) -> dict[str, Any]:
        if body.pedal not in ("left", "middle", "right"):
            raise HTTPException(400, "pedal 은 left, middle, right 중 하나여야 합니다")
        if body.gesture not in ("short", "long"):
            raise HTTPException(400, "gesture 는 short 또는 long 이어야 합니다")
        event = pedal.simulate(body.pedal, body.gesture)
        return {"ok": event["ok"], "event": event, "pedal": pedal.snapshot()}

    @app.websocket("/ws/pedal")
    async def ws_pedal(websocket: WebSocket) -> None:
        await websocket.accept()
        pedal_clients.add(websocket)
        try:
            init_msg = json.dumps({"type": "pedal_state", "pedal": pedal.snapshot()})
            await websocket.send_text(init_msg)
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            pedal_clients.discard(websocket)

    @app.post("/api/process/{pid}/start")
    def api_start(pid: str, body: StartBody) -> dict[str, Any]:
        return call(supervisor.start, pid, body.flags, body.confirmed)

    @app.post("/api/process/{pid}/stop")
    def api_stop(pid: str, body: StopBody) -> dict[str, Any]:
        return call(supervisor.stop, pid, body.confirmed)

    @app.post("/api/process/{pid}/kill")
    def api_kill(pid: str) -> dict[str, Any]:
        return call(supervisor.kill, pid)

    @app.post("/api/process/{pid}/remote-stop")
    def api_remote_stop(pid: str, body: RemoteStopBody) -> dict[str, Any]:
        """What a dropped ssh link left running on the Robot PC: Ctrl+C, or SIGKILL with force."""
        try:
            count = supervisor.remote_stop(pid, body.force, body.confirmed)
        except KeyError:
            raise HTTPException(404, f"'{pid}' 는 설정에 없습니다") from None
        return {"ok": True, "signalled": count}

    @app.post("/api/process/{pid}/clear")
    def api_clear(pid: str) -> dict[str, Any]:
        return call(supervisor.clear, pid)

    @app.post("/api/process/{pid}/input")
    def api_input(pid: str, body: InputBody) -> dict[str, Any]:
        return call(supervisor.send_input, pid, body.text)

    @app.get("/api/process/{pid}/log")
    def api_log(pid: str, offset: int = 0, run: str | None = None) -> dict[str, Any]:
        try:
            return supervisor.read_log(pid, offset, run)
        except KeyError:
            raise HTTPException(404, f"'{pid}' 는 설정에 없습니다") from None

    @app.get("/api/process/{pid}/runs")
    def api_runs(pid: str) -> dict[str, Any]:
        try:
            return {"runs": supervisor.runs(pid)}
        except KeyError:
            raise HTTPException(404, f"'{pid}' 는 설정에 없습니다") from None

    @app.post("/api/reload")
    def api_reload() -> dict[str, Any]:
        """Read the config again. A broken file changes nothing; running processes are kept."""
        try:
            new = load_config(config_path)
        except ConfigError as exc:
            hub["config_error"] = str(exc)
            raise HTTPException(400, str(exc)) from None
        hub.update(cfg=new, config_error=None, loaded_at=time.time())
        supervisor.reload(new)
        runner.reload(new)
        watcher.reload(new)
        remote.reload(new)
        pedal.reload(new)
        return {"ok": True}

    def confined(read, *args):
        """Session and incident ids come from the URL: anything not shaped like one is 404."""
        try:
            return read(*args)
        except KeyError:
            raise HTTPException(404, "그런 세션이나 사고가 없습니다") from None

    @app.get("/api/sessions")
    def api_sessions() -> dict[str, Any]:
        return {"current": session.current, "sessions": session.sessions()}

    @app.post("/api/sessions/new")
    def api_new_session() -> dict[str, Any]:
        return {"current": session.new_session()}

    @app.get("/api/sessions/{sid}/events")
    def api_events(sid: str, dev: str | None = None, level: str | None = None,
                   limit: int = 500) -> dict[str, Any]:
        events = [e for e in confined(session.read_events, sid)
                  if (dev is None or e["dev"] == dev) and (level is None or e["level"] == level)]
        return {"events": events[-limit:] if limit > 0 else events}

    @app.get("/api/sessions/{sid}/incidents")
    def api_incidents(sid: str) -> dict[str, Any]:
        return {"incidents": confined(incidents.list, sid)}

    @app.get("/api/sessions/{sid}/incidents/{iid}")
    def api_incident(sid: str, iid: str) -> dict[str, Any]:
        return confined(incidents.read, sid, iid)

    @app.get("/api/sessions/{sid}/export")
    def api_export(sid: str, incident: str | None = None) -> Response:
        data = confined(incidents.zip, sid, incident)
        name = f"{sid}_{incident}.zip" if incident else f"{sid}.zip"
        disposition = f"attachment; filename*=UTF-8''{quote(name)}"
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": disposition})

    @app.get("/api/cam_align/status")
    def api_cam_align_status() -> dict[str, Any]:
        base = _cam_align_base(hub["cfg"])
        try:
            with urllib.request.urlopen(  # noqa: S310 - config URL
                    urljoin(base, "api/status"), timeout=1.5) as response:
                data = json.load(response)
            data["running"] = True
            return data
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
            return {"running": False, "ok": False, "error": None}

    @app.post("/api/cam_align/config")
    def api_cam_align_config(body: CamAlignConfigBody) -> dict[str, Any]:
        base = _cam_align_base(hub["cfg"])
        payload = json.dumps(body.model_dump(exclude_none=True)).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310 - config URL
            urljoin(base, "api/config"),
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=2.0) as response:
                return json.load(response)
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
            raise HTTPException(503, f"카메라 정렬 서버에 연결할 수 없습니다: {exc}") from None

    async def _proxy_mjpeg(url: str) -> StreamingResponse:
        try:
            upstream = await asyncio.to_thread(
                urllib.request.urlopen, url, None, 3.0  # noqa: S310 - config URL
            )
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise HTTPException(503, f"영상 스트림을 열 수 없습니다: {exc}") from None
        content_type = (
            upstream.headers.get("Content-Type") or "multipart/x-mixed-replace; boundary=frame"
        )

        async def chunks():
            try:
                while True:
                    chunk = await asyncio.to_thread(upstream.read, 16384)
                    if not chunk:
                        break
                    yield chunk
            except (asyncio.CancelledError, OSError, http.client.HTTPException):
                pass
            finally:
                try:
                    upstream.close()
                except Exception:  # noqa: BLE001
                    pass

        return StreamingResponse(chunks(), media_type=content_type)

    @app.get("/api/cam_align/stream")
    async def api_cam_align_stream() -> StreamingResponse:
        return await _proxy_mjpeg(urljoin(_cam_align_base(hub["cfg"]), "stream"))

    @app.get("/api/cam_align/fallback-stream")
    async def api_cam_align_fallback_stream(source: str = "rec") -> StreamingResponse:
        cfg_now = hub["cfg"]
        if source == "policy":
            base = _page_http_base(cfg_now, "policy")
            if not base:
                raise HTTPException(404, "모델 실행기 주소가 설정에 없습니다")
            img_url = urljoin(base, "api/camera/cam_ext/live.jpg")

            async def poll_frames():
                while True:
                    try:
                        def _fetch() -> bytes:
                            with urllib.request.urlopen(img_url, timeout=1.5) as resp:  # noqa: S310
                                return resp.read()
                        data = await asyncio.to_thread(_fetch)
                        yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + data + b"\r\n"
                    except (urllib.error.URLError, OSError, http.client.HTTPException):
                        break
                    await asyncio.sleep(0.1)

            return StreamingResponse(
                poll_frames(), media_type="multipart/x-mixed-replace; boundary=frame"
            )

        base = _page_http_base(cfg_now, "rec")
        if not base:
            raise HTTPException(404, "녹화기 주소가 설정에 없습니다")
        return await _proxy_mjpeg(urljoin(base, "api/stream/cam_ext"))

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
