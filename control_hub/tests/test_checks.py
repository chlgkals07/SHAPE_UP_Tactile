from __future__ import annotations

import os

import pytest
from fake_sysfs import make_usb

from control_hub import checks
from control_hub.checks import CheckRunner, run_check
from control_hub.config import Check, Host, load_config
from control_hub.sysfs import usb_devices


def test_ping_reports_ms(monkeypatch):
    # _sh keeps the last line, and that is ping's summary
    monkeypatch.setattr(checks, "_sh", lambda *a, **k: (
        0, "rtt min/avg/max/mdev = 0.412/0.412/0.412/0.000 ms"))
    result = run_check(Check("p", "p", "ping", "10.42.0.241"), {})
    assert result.ok and result.info["ms"] == pytest.approx(0.412)


def test_usb_devices_lists_tty_and_by_id(tmp_path):
    sys_root, dev_root = make_usb(
        tmp_path, "1-2", "0403:6014", serial="FT8ZABCD", tty="ttyUSB0", latency=1,
        by_id="usb-FTDI_Serial_FT8ZABCD-if00-port0", product="USB Serial")
    [dev] = usb_devices(sys_root, dev_root)
    assert dev.usb_id == "0403:6014" and dev.serial == "FT8ZABCD" and dev.speed_mbps == 480
    assert dev.ttys == ("ttyUSB0",) and dev.by_id == ("usb-FTDI_Serial_FT8ZABCD-if00-port0",)
    assert dev.bus_path == "1-2" and dev.product == "USB Serial"


def test_serial_found_with_latency_warning(tmp_path):
    sys_root, dev_root = make_usb(tmp_path, "1-2", "0403:6014", serial="FT8ZABCD",
                                  tty="ttyUSB0", latency=16, by_id="usb-FTDI-port0")
    check = Check("l", "l", "serial", str(dev_root / "ttyUSB0"))
    result = run_check(check, {}, sys_root=sys_root, dev_root=dev_root)
    assert result.ok and result.info["serial"] == "FT8ZABCD"
    assert result.info["tty"] == "ttyUSB0" and result.info["by_id"] == ["usb-FTDI-port0"]
    assert result.info["latency_timer"] == 16 and "latency timer 16" in result.warn


def test_serial_latency_one_has_no_warning(tmp_path):
    sys_root, dev_root = make_usb(tmp_path, "1-2", "0403:6014", tty="ttyUSB0", latency=1)
    result = run_check(Check("l", "l", "serial", str(dev_root / "ttyUSB*")), {},
                       sys_root=sys_root, dev_root=dev_root)
    assert result.ok and result.warn == ""


def test_serial_missing(tmp_path):
    result = run_check(Check("l", "l", "serial", str(tmp_path / "ttyUSB0")), {},
                       sys_root=tmp_path, dev_root=tmp_path)
    assert result.ok is False and result.detail == "없음"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_serial_no_permission(tmp_path):
    sys_root, dev_root = make_usb(tmp_path, "1-2", "0403:6014", tty="ttyUSB0")
    (dev_root / "ttyUSB0").chmod(0)
    result = run_check(Check("l", "l", "serial", str(dev_root / "ttyUSB0")), {},
                       sys_root=sys_root, dev_root=dev_root)
    assert result.ok is False and "권한 없음" in result.detail


def test_usb_speed_warning(tmp_path):
    sys_root, dev_root = make_usb(tmp_path, "2-1", "8086:0b5b", serial="335122272125",
                                  speed=480, product="Intel RealSense D405")
    check = Check("c", "c", "usb", "8086:0b5b", warn_below_mbps=5000)
    result = run_check(check, {}, sys_root=sys_root, dev_root=dev_root)
    assert result.ok and "480 Mbps" in result.warn and result.info["serial"] == "335122272125"


def test_usb_absent(tmp_path):
    result = run_check(Check("c", "c", "usb", "8086:0b5b"), {}, sys_root=tmp_path,
                       dev_root=tmp_path)
    assert result.ok is False and result.detail == "꽂혀 있지 않음"


def test_ssh_disables_control_master(monkeypatch):
    seen: list[list[str]] = []

    def fake_sh(args, timeout, shell=False):
        seen.append(list(args))
        return 0, ""

    monkeypatch.setattr(checks, "_sh", fake_sh)
    hosts = {"robot": Host("robot", "root@10.42.0.241")}
    result = run_check(Check("s", "s", "ssh", "robot"), hosts)
    assert result.ok
    assert seen == [[
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2",
        "-o", "ControlMaster=no", "-o", "ControlPath=none",
        "root@10.42.0.241", "true",
    ]]


def test_check_runner_throttles_backs_off_and_skips_when_ping_fails(tmp_path, monkeypatch):
    path = tmp_path / "hub.yaml"
    path.write_text(
        "hosts:\n"
        "  robot: {ssh: root@10.42.0.241}\n"
        "checks:\n"
        "  robot_ping: {ping: 10.42.0.241}\n"
        "  robot_ssh: {ssh: robot}\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    now = [100.0]
    ping_ok = [True]
    ssh_ok = [True]
    ssh_calls = [0]

    def fake_run_check(check, hosts):
        if check.kind == "ping":
            return checks.CheckResult(ping_ok[0], "0.2 ms" if ping_ok[0] else "timeout", now[0])
        ssh_calls[0] += 1
        return checks.CheckResult(ssh_ok[0], "접속됨" if ssh_ok[0] else "timed out", now[0])

    monkeypatch.setattr(checks, "run_check", fake_run_check)
    runner = CheckRunner(cfg, ssh_interval_s=30.0, ssh_max_backoff_s=120.0, now=lambda: now[0])

    # First run probes SSH; second run inside 30 s reuses cached result.
    runner.run_once()
    assert ssh_calls[0] == 1 and runner.results()["robot_ssh"].ok is True
    now[0] += 10.0
    runner.run_once()
    assert ssh_calls[0] == 1

    # After 30 s, SSH runs again; failure backs off 30 -> 60 -> 120 s.
    ssh_ok[0] = False
    now[0] = 130.0
    runner.run_once()
    assert ssh_calls[0] == 2 and runner.results()["robot_ssh"].ok is False
    now[0] = 159.0
    runner.run_once()
    assert ssh_calls[0] == 2
    now[0] = 160.0
    runner.run_once()
    assert ssh_calls[0] == 3
    now[0] = 219.0
    runner.run_once()
    assert ssh_calls[0] == 3
    now[0] = 220.0
    runner.run_once()
    assert ssh_calls[0] == 4
    now[0] = 339.0
    runner.run_once()
    assert ssh_calls[0] == 4
    now[0] = 340.0
    runner.run_once()
    assert ssh_calls[0] == 5

    # Ping failure skips SSH and resets backoff so SSH runs immediately on recovery.
    ping_ok[0] = False
    runner.run_once()
    assert ssh_calls[0] == 5 and runner.results()["robot_ssh"].detail == "ping 없음"
    ping_ok[0] = True
    ssh_ok[0] = True
    now[0] += 1.0
    runner.run_once()
    assert ssh_calls[0] == 6 and runner.results()["robot_ssh"].ok is True
