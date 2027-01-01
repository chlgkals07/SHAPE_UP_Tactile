"""Tests for Control Hub's D435i OpenCV camera alignment mode."""

from __future__ import annotations

import http.server
import json
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from control_hub.config import load_config
from control_hub.server import create_app

REPO = Path(__file__).resolve().parents[2]
CONFIGS = Path(__file__).resolve().parent.parent / "config"
SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
REF_IMAGE = (
    Path(__file__).resolve().parent.parent / "src" / "control_hub" / "static" / "cam_align_ref.jpg"
)
RECORDER_PY = REPO / "recorder" / ".venv" / "bin" / "python"


@pytest.mark.parametrize("name", ["hub.example.yaml", "hub.fake.yaml"])
def test_cam_align_is_configured_and_conflicts_with_camera_owners(name):
    cfg = load_config(CONFIGS / name)
    assert "cam_align" in cfg.processes
    assert "cam_align_ui" in cfg.checks
    assert cfg.checks["cam_align_ui"].kind == "http"
    assert cfg.checks["cam_align_ui"].link == ""  # does not add a framed link page
    proc = cfg.processes["cam_align"]
    assert proc.ready is not None and proc.ready.check == "cam_align_ui"
    assert {"recorder", "policy"} <= set(proc.conflicts)
    assert "cam_align" in cfg.processes["recorder"].conflicts
    assert "cam_align" in cfg.processes["policy"].conflicts
    assert "cam_align" in cfg.devices["cam_ext"].processes


def test_hub_index_and_reference_asset_present(config_path, tmux):
    assert REF_IMAGE.is_file() and REF_IMAGE.stat().st_size > 10_000
    client = TestClient(create_app(config_path, tmux, background=False))
    html = client.get("/").text
    assert 'data-page="cam_align"' in html
    assert 'id="page-cam_align"' in html
    assert 'id="align-svg"' in html
    assert client.get("/static/cam_align_ref.jpg").status_code == 200
    # When cam_align server is off, status reports running=False cleanly (no 500/502)
    res = client.get("/api/cam_align/status")
    assert res.status_code == 200
    assert res.json()["running"] is False


def test_cam_align_proxy_forwards_status_config_and_stream(tmp_path, tmux):
    """Control Hub proxies /api/cam_align/* to the configured cam_align_ui backend."""
    received_config: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            if self.path == "/api/status":
                payload = {"ok": True, "fps": 15.0, "alignment": {"status": "ok", "score": 98}}
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n\r\nFAKEJPEG\r\n")
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            received_config.append(data)
            body = json.dumps({"ok": True, "config": data}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        cfg_file = tmp_path / "hub.yaml"
        cfg_file.write_text(
            f"processes:\n"
            f"  cam_align:\n"
            f"    cmd: sleep 1\n"
            f"    ready: {{check: cam_align_ui}}\n"
            f"checks:\n"
            f"  cam_align_ui:\n"
            f"    http: http://127.0.0.1:{port}/healthz\n",
            encoding="utf-8",
        )
        client = TestClient(create_app(cfg_file, tmux, background=False))

        st = client.get("/api/cam_align/status")
        assert st.status_code == 200
        body = st.json()
        assert body["running"] is True and body["alignment"]["score"] == 98

        upd = client.post("/api/cam_align/config", json={"ghost_alpha": 0.35, "show_edges": True})
        assert upd.status_code == 200
        assert received_config == [{"ghost_alpha": 0.35, "show_edges": True}]

        stream = client.get("/api/cam_align/stream")
        assert stream.status_code == 200
        assert b"FAKEJPEG" in stream.content
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.skipif(not RECORDER_PY.is_file(), reason="recorder venv with OpenCV not installed")
def test_opencv_cam_align_engine_and_http_api():
    """Run OpenCV alignment accuracy + overlay + HTTP endpoint checks in recorder's venv."""
    code = f"""
import sys, time
import cv2
import numpy as np
from fastapi.testclient import TestClient

sys.path.insert(0, {str(SCRIPTS)!r})
import cam_align

ref = cv2.imread({str(REF_IMAGE)!r})
assert ref is not None and ref.shape == (480, 640, 3)

# 1. Reference image itself must score aligned (ok, >= 95, |dx| < 2, |dy| < 2, |roll| < 0.3)
m0 = cam_align.analyze_alignment(ref)
assert m0["status"] == "ok", m0
assert m0["score"] >= 95, m0
assert abs(m0["dx_px"]) < 2.0, m0
assert abs(m0["dy_px"]) < 2.0, m0
assert abs(m0["roll_deg"]) < 0.3, m0

# 2. Shifted / rotated frames must be detected with the right sign and non-ok status
h, w = ref.shape[:2]
bmode = cv2.BORDER_REPLICATE
shifted_r = cv2.warpAffine(ref, np.float32([[1, 0, 14], [0, 1, 0]]), (w, h), borderMode=bmode)
mr = cam_align.analyze_alignment(shifted_r)
assert mr["status"] != "ok" and mr["dx_px"] > 10.0, mr
assert any("오른쪽" in g for g in mr["guidance"]), mr

shifted_d = cv2.warpAffine(ref, np.float32([[1, 0, 0], [0, 1, 14]]), (w, h), borderMode=bmode)
md = cam_align.analyze_alignment(shifted_d)
assert md["status"] != "ok" and md["dy_px"] > 10.0, md
assert any("아래로" in g for g in md["guidance"]), md

rot_mat = cv2.getRotationMatrix2D((w / 2, h / 2), -2.5, 1.0)
rotated = cv2.warpAffine(ref, rot_mat, (w, h), borderMode=bmode)
mrot = cam_align.analyze_alignment(rotated)
assert mrot["status"] != "ok" and mrot["roll_deg"] > 1.8, mrot

# 3. Overlay rendering works with every option combination
for cfg in [
    cam_align.OverlayConfig(),
    cam_align.OverlayConfig(
        show_guide=True, show_detected=True, show_edges=True, ghost_alpha=0.4, fill_alpha=0.15
    ),
    cam_align.OverlayConfig(show_guide=False, show_detected=False),
]:
    out = cam_align.render_overlay(ref, cfg, ref_bgr=ref, metrics=m0)
    assert out.shape == ref.shape and out.dtype == np.uint8

# 4. FastAPI server endpoints in image mode
provider = cam_align.FrameProvider(
    "image",
    {{"width": 640, "height": 480}},
    image_path=cam_align.DEFAULT_REF_PATH,
    ref_bgr=ref,
)
provider.start()
try:
    for _ in range(50):
        if provider.status()["ok"]:
            break
        time.sleep(0.05)
    app = cam_align.create_app(provider, ref_bgr=ref)
    client = TestClient(app)
    assert client.get("/healthz").json()["camera_ok"] is True
    st = client.get("/api/status").json()
    assert st["ok"] is True and st["alignment"]["status"] == "ok"
    upd = client.post("/api/config", json={{"ghost_alpha": 0.25, "show_edges": True}})
    assert upd.status_code == 200 and upd.json()["config"]["ghost_alpha"] == 0.25
    snap = client.get("/snapshot.jpg")
    assert snap.status_code == 200 and snap.content[:2] == b"\\xff\\xd8"
finally:
    provider.stop()
"""
    res = subprocess.run([str(RECORDER_PY), "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
