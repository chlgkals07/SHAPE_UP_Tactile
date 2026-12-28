"""Right-hand Manus only. No robot commands. Run inside leap_env."""
import json
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path.home() / "shapeup_manus"
CONFIG = HERE.parents[1] / "user_pc/config"
TOPIC = "/manus_glove_0"
lock = threading.Lock()
state = dict(phase="idle", message="", folder="", count=0, end=0, last=0,
             changed=0, changes=0, side="", nodes=0, angles=0, previous=None)
stop = threading.Event()


def observe(msg):
    now = time.monotonic()
    values = tuple(e.value for e in msg.ergonomics)
    with lock:
        state.update(last=now, nodes=len(msg.raw_nodes), side=str(msg.side), angles=len(values))
        if values != state["previous"]:
            state.update(previous=values, changed=now, changes=state["changes"]+1)


def validate(folder, decode):
    db, = folder.glob("*.db3")
    with sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True) as conn:
        rows = conn.execute("SELECT timestamp,data FROM messages JOIN topics ON topics.id=messages.topic_id WHERE topics.name=? ORDER BY timestamp", (TOPIC,))
        times, changes, prev, invalid = [], 0, None, 0
        for stamp, data in rows:
            msg = decode(data)
            values = tuple(e.value for e in msg.ergonomics)
            if str(msg.side) != "Right" or not values or not msg.raw_nodes:
                invalid += 1
            changes += int(prev is not None and values != prev)
            prev = values
            times.append(stamp)
    if not times or not (folder/"metadata.yaml").exists():
        raise ValueError("빈 bag 또는 metadata.yaml 누락")
    return dict(frames=len(times), updates=changes, invalid=invalid,
                span_s=round((times[-1]-times[0])/1e9, 3),
                max_gap_ms=round(max((b-a for a,b in zip(times,times[1:])),default=0)/1e6, 1))


def phase(name, duration=0, **kw):
    with lock:
        state.update(phase=name, end=time.monotonic()+duration, **kw)


def capture(meta):
    import rclpy.serialization
    from manus_ros2_msgs.msg import ManusGlove
    try:
        folder = ROOT / (datetime.now().strftime("%Y%m%d_%H%M%S_%f_")+meta["gesture"])
        folder.mkdir(parents=True)
        meta.update(topic=TOPIC, clock="rosbag receive time", status="pending")
        info = folder/"take.json"
        info.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
        for name in ("manus_calibration.yaml","manus_leap.yaml"):
            if (CONFIG/name).is_file():
                shutil.copy2(CONFIG/name, folder/name)
        phase("starting", folder=str(folder))
        with (folder/"ros.log").open("w") as log:
            proc = subprocess.Popen(["ros2","bag","record","-s","sqlite3","-o",str(folder/"bag"),TOPIC],
                                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                for _ in range(80):
                    if proc.poll() is not None or stop.is_set() or list(folder.glob("bag/*.db3")):
                        break
                    time.sleep(.1)
                if proc.poll() is not None or not list(folder.glob("bag/*.db3")):
                    raise RuntimeError("ros2 bag 시작 실패. ros.log 확인")
                for name, seconds in [("ready",3),("motion",meta["duration"])]:
                    phase(name, seconds)
                    if stop.wait(seconds):
                        break
            finally:
                phase("saving")
                if proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                    try:
                        proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        proc.wait(timeout=5)
        stats = validate(folder/"bag",lambda b:rclpy.serialization.deserialize_message(b,ManusGlove))
        warn = (stop.is_set() or stats["invalid"] or stats["updates"]<5 or
                stats["span_s"] < meta["duration"]+2 or stats["max_gap_ms"]>250)
        result = "review" if warn else "saved"
        meta.update(status=result, stats=stats, interrupted=stop.is_set())
        info.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
        phase(result, message=f'{stats["frames"]} frames · 값 변경 {stats["updates"]}회 · 최대 간격 {stats["max_gap_ms"]} ms · 불완전 {stats["invalid"]}개')
    except Exception as e:
        phase("error", message=str(e))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, code=200, mime="application/json"):
        self.send_response(code)
        self.send_header("Content-Type",mime+"; charset=utf-8")
        self.send_header("Cache-Control","no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            return self.reply((HERE/"Manus_Field_Guide.html").read_bytes(),200,"text/html")
        if self.path != "/state":
            return self.send_error(404)
        with lock:
            s = dict(state)
        del s["previous"]
        now=time.monotonic()
        s.update(left=max(0,s["end"]-now), age=now-s["last"], still=now-s["changed"],
                 calibrated=(CONFIG/"manus_calibration.yaml").is_file())
        self.reply(json.dumps(s).encode())

    def do_POST(self):
        if self.headers.get("Origin")!="http://127.0.0.1:8811" or self.headers.get("X-Capture")!="1":
            return self.send_error(403)
        if self.path=="/stop":
            stop.set()
            return self.reply(b'{}')
        if self.path!="/start":
            return self.send_error(404)
        try:
            m=json.loads(self.rfile.read(min(int(self.headers["Content-Length"]),2048)))
            assert isinstance(m,dict) and re.fullmatch("[A-F][0-9]{2}",m["gesture"])
            assert m["duration"] in (10,30,45) and len(m["note"])<=180
        except (KeyError,ValueError,AssertionError,TypeError):
            return self.send_error(400)
        with lock:
            if state["phase"] not in ("idle","saved","review","error"):
                return self.send_error(409)
            if (state["side"]!="Right" or not state["nodes"] or not state["angles"] or
                time.monotonic()-state["last"]>.6 or time.monotonic()-state["changed"]>3):
                return self.send_error(422)
            stop.clear()
            state.update(phase="starting",message="",folder="")
            threading.Thread(target=capture,args=(m,)).start()
        self.reply(b'{}')


if __name__=="__main__":
    import rclpy
    import rclpy.serialization
    from rclpy.qos import qos_profile_sensor_data
    from manus_ros2_msgs.msg import ManusGlove
    rclpy.init()
    node=rclpy.create_node("shapeup_manus_monitor")
    node.create_subscription(ManusGlove,TOPIC,observe,qos_profile_sensor_data)
    server=ThreadingHTTPServer(("127.0.0.1",8811),Handler)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    print("MANUS_CAPTURE_READY http://127.0.0.1:8811/",flush=True)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.shutdown()
