from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from policy_runner.runner import NotReady, Runner

STATIC = Path(__file__).parent / "static"


class Prompt(BaseModel):
    text: str = Field(min_length=1, max_length=500)


class Label(BaseModel):
    success: bool | None
    note: str = Field(default="", max_length=2000)


def jpeg(data: bytes | None) -> Response:
    if data is None:
        raise HTTPException(404, "no frame yet")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


def make_app(runner: Runner) -> FastAPI:
    app = FastAPI(title="policy-runner")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/app.js")
    def script() -> FileResponse:
        return FileResponse(STATIC / "app.js")

    @app.get("/panels.js")
    def panels() -> FileResponse:
        return FileResponse(STATIC / "panels.js")

    @app.get("/api/state")
    def state() -> dict:
        return runner.status()

    @app.post("/api/arm")
    def arm() -> dict:
        runner.arm()
        return runner.status()

    @app.post("/api/disarm")
    def disarm() -> dict:
        runner.disarm()
        return runner.status()

    @app.post("/api/reset")
    def reset() -> dict:
        runner.reset()
        return runner.status()

    @app.post("/api/prompt")
    def prompt(body: Prompt) -> dict:
        text = body.text.strip()
        if not text:
            raise HTTPException(422, "the prompt is empty")
        try:
            runner.set_prompt(text)
        except NotReady as error:
            raise HTTPException(409, str(error)) from error
        return runner.status()

    @app.post("/api/episodes/{episode_id}")
    def label(episode_id: str, body: Label) -> dict:
        try:
            return runner.episodes.label(episode_id, body.success, body.note.strip())
        except KeyError as error:
            raise HTTPException(404, f"no finished episode {episode_id}") from error

    @app.get("/api/joints")
    def joints(after: int = 0) -> dict:
        return runner.joints(after)

    @app.get("/api/camera/{name}/{kind}.jpg")
    def camera(name: str, kind: str) -> Response:
        if name not in runner.cfg.cameras or kind not in ("live", "input"):
            raise HTTPException(404, f"no camera view {name}/{kind}")
        return jpeg(runner.live_jpeg(name) if kind == "live" else runner.input_jpeg(name))

    return app


def serve(runner: Runner) -> None:
    import uvicorn

    host, port = runner.cfg.ui
    print(f"[policy-runner] open http://{host}:{port}")
    uvicorn.run(make_app(runner), host=host, port=port, log_level="warning")
