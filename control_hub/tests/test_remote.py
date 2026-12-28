from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time

import pytest

from conftest import wait_for
from control_hub.command import build_command
from control_hub.config import load_config
from control_hub.remote import PROBE, TAG, RemoteWatcher, probe_command, run_probe
from control_hub.supervisor import HubError, Supervisor

LOCAL_PROBE = [sys.executable, "-c", PROBE]


def tagged_sleep(tag: str) -> subprocess.Popen:
    # through bash -c "a && b" like a real remote command: bash execs the last command away
    return subprocess.Popen(["bash", "-c", f"export {TAG}={tag} && sleep 30"],
                            env={**os.environ, TAG: ""})


def test_probe_finds_tagged_processes_and_stops_them():
    child = tagged_sleep("leftover_test")
    try:
        found = wait_for(lambda: run_probe(LOCAL_PROBE, ["leftover_test", "other"]),
                         what="tagged process")
        assert list(found) == ["leftover_test"]
        assert found["leftover_test"][0][0] == child.pid
        assert "sleep 30" in found["leftover_test"][0][1]
        after = run_probe(LOCAL_PROBE, ["leftover_test"], "INT", "leftover_test")
        assert child.wait(5) != 0  # SIGINT ended it
        assert after["leftover_test"]  # reported as seen when the signal went out
        assert run_probe(LOCAL_PROBE, ["leftover_test"]) == {}
    finally:
        child.kill()


def test_probe_reports_a_failed_link():
    with pytest.raises(OSError, match="no route"):
        run_probe(["bash", "-c", "echo 'ssh: no route to host' >&2; exit 255"], ["x"])


def test_remote_commands_carry_the_tag(cfg):
    host = cfg.hosts["robot_container"]
    argv = probe_command(host)
    assert argv[:2] == ["ssh", "-o"] and argv[-2] == host.ssh
    assert "ControlMaster=no" in argv and "ControlPath=none" in argv
    assert argv[-1].startswith("docker exec -i open_manipulator python3 -c ")
    local = build_command(cfg, cfg.processes["server"])
    assert TAG not in local


REMOTE = """
processes:
  far:
    title: 멀리
    host: robot_container
    cmd: sleep 60
    confirm_stop: [받치고 있다]
  near:
    title: 가까이
    cmd: sleep 60
"""


@pytest.fixture
def remote_cfg(config_path):
    text = config_path.read_text(encoding="utf-8")
    head = text.split("processes:")[0]
    config_path.write_text(head + textwrap.dedent(REMOTE), encoding="utf-8")
    return load_config(config_path)


class FakeHost:
    """Stands in for ssh + the probe: a set of tagged process ids that are 'still running'."""

    def __init__(self) -> None:
        self.running: dict[str, list[list]] = {}
        self.signals: list[tuple[str, str]] = []
        self.down = False

    def __call__(self, argv, ids, signal=None, target=None):
        if self.down:
            raise OSError("ssh: connect to host robot.invalid: No route to host")
        found = {k: v for k, v in self.running.items() if k in ids}
        if signal:
            self.signals.append((target, signal))
        return found


def test_leftover_is_shown_blocks_start_and_can_be_stopped(remote_cfg, tmux):
    host = FakeHost()
    watcher = RemoteWatcher(remote_cfg, runner=host)
    sup = Supervisor(remote_cfg, tmux, remote=watcher)
    assert "export CONTROL_HUB_ID=far && sleep 60" in build_command(remote_cfg, remote_cfg.processes["far"])

    watcher.check("robot_container")
    assert "remote_left" not in sup.status()["far"]

    # the ssh link died, the launch kept running in the container
    host.running["far"] = [[4242, "/usr/bin/python3 /opt/ros/jazzy/bin/ros2 launch x y"]]
    time.sleep(1.1)
    watcher.check("robot_container")
    state = sup.status()["far"]
    assert state["state"] == "off"
    assert state["remote_left"]["count"] == 1
    assert "ros2 launch" in state["remote_left"]["procs"][0]
    assert any("Robot PC" in b for b in state["blockers"])
    with pytest.raises(HubError, match="Robot PC"):
        sup.start("far")
    assert "remote_left" not in sup.status()["near"]  # a local process is never asked about

    with pytest.raises(HubError, match="확인"):
        sup.remote_stop("far")
    assert sup.remote_stop("far", confirmed=True) == 1
    assert host.signals == [("far", "INT")]
    assert sup.status()["far"]["remote_left"]["stop_sent_at"]
    sup.remote_stop("far", force=True, confirmed=True)
    assert host.signals[-1] == ("far", "KILL")

    host.running.clear()
    watcher.check("robot_container")
    state = sup.status()["far"]
    assert "remote_left" not in state and not state["blockers"]
    with pytest.raises(HubError, match="남은 프로세스가 없습니다"):
        sup.remote_stop("far", confirmed=True)


def test_unreachable_host_is_reported_only_for_a_failed_process(remote_cfg, tmux):
    host = FakeHost()
    host.down = True
    watcher = RemoteWatcher(remote_cfg, runner=host)
    sup = Supervisor(remote_cfg, tmux, remote=watcher)
    watcher.check("robot_container")
    assert "remote_unknown" not in sup.status()["far"]  # off: nothing to worry about
    with pytest.raises(HubError, match="닿지 않습니다"):
        sup.remote_stop("far", confirmed=True)
    with pytest.raises(HubError, match="원격 프로세스가 아닙니다"):
        sup.remote_stop("near")


def test_remote_watcher_backs_off_and_respects_should_probe(remote_cfg):
    host = FakeHost()
    calls = 0

    def counting_runner(argv, ids, signal=None, target=None):
        nonlocal calls
        calls += 1
        return host(argv, ids, signal, target)

    now = [100.0]
    reachable = True
    watcher = RemoteWatcher(remote_cfg, runner=counting_runner,
                            now=lambda: now[0],
                            should_probe=lambda _host: reachable)
    assert watcher.interval_s == 30.0
    assert watcher.next_wait_s() == 30.0

    host.down = True
    watcher.check("robot_container")
    assert calls == 1 and watcher.next_wait_s() == 30.0
    watcher.check("robot_container")
    assert calls == 2 and watcher.next_wait_s() == 60.0
    watcher.check("robot_container")
    assert calls == 3 and watcher.next_wait_s() == 120.0
    watcher.check("robot_container")
    assert calls == 4 and watcher.next_wait_s() == 120.0

    watcher.refresh()
    assert watcher.next_wait_s() == 3.0
    now[0] += 20.0

    watcher.check("robot_container")
    assert calls == 5 and watcher.next_wait_s() == 30.0
    host.down = False
    watcher.check("robot_container")
    assert calls == 6 and watcher.next_wait_s() == 30.0

    reachable = False
    report = watcher.check("robot_container")
    assert calls == 6 and report.error == "ping 없음" and watcher.next_wait_s() == 30.0


def test_remote_watcher_fast_poll_window_after_refresh_and_signal(remote_cfg):
    now = [100.0]
    host = FakeHost()
    host.running["far"] = [[1234, "sleep 60"]]
    watcher = RemoteWatcher(remote_cfg, runner=host, now=lambda: now[0])
    assert watcher.next_wait_s() == 30.0

    watcher.refresh()
    assert watcher.next_wait_s() == 3.0
    now[0] = 119.0
    assert watcher.next_wait_s() == 3.0
    now[0] = 120.0
    assert watcher.next_wait_s() == 30.0

    watcher.signal("robot_container", "far", "INT")
    assert watcher.next_wait_s() == 3.0
    now[0] = 140.0
    assert watcher.next_wait_s() == 30.0


def test_supervisor_kill_remote_process_triggers_refresh(remote_cfg, tmux):
    class SpyWatcher(RemoteWatcher):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.refreshes = 0

        def refresh(self) -> None:
            self.refreshes += 1
            super().refresh()

    watcher = SpyWatcher(remote_cfg, runner=FakeHost())
    sup = Supervisor(remote_cfg, tmux, remote=watcher)
    sup.start("far")
    sup.kill("far")
    assert watcher.refreshes == 1


def left_over(remote_cfg, tmux, conflicts=False):
    host = FakeHost()
    host.running["far"] = [[4242, "ros2 launch x y"]]
    watcher = RemoteWatcher(remote_cfg, runner=host)
    sup = Supervisor(remote_cfg, tmux, remote=watcher)
    watcher.check("robot_container")
    return host, watcher, sup


def test_a_look_that_failed_does_not_forget_what_is_still_running(remote_cfg, tmux):
    host, watcher, sup = left_over(remote_cfg, tmux)
    host.down = True
    watcher.check("robot_container")
    assert watcher.report("robot_container").error
    assert sup.status()["far"]["remote_left"] and sup.status()["far"]["blockers"]
    watcher._should_probe = lambda _host: False  # one lost ping
    watcher.check("robot_container")
    with pytest.raises(HubError, match="Robot PC"):
        sup.start("far")


def test_a_left_over_process_also_blocks_the_ones_it_conflicts_with(remote_cfg, config_path, tmux):
    text = config_path.read_text(encoding="utf-8")
    near = "    title: 가까이\n"
    config_path.write_text(text.replace(near, near + "    conflicts: [far]\n"), encoding="utf-8")
    _, _, sup = left_over(load_config(config_path), tmux)
    with pytest.raises(HubError, match="멀리"):
        sup.start("near")


def test_after_a_cut_link_nothing_starts_until_the_host_answered(remote_cfg, tmux):
    host = FakeHost()
    watcher = RemoteWatcher(remote_cfg, runner=host)
    sup = Supervisor(remote_cfg, tmux, remote=watcher)
    sup.start("far")
    sup.kill("far")
    host.down = True
    watcher.check("robot_container")
    with pytest.raises(HubError, match="남았는지 확인"):
        sup.start("far")
    sup.clear("far")  # a person looked at the robot PC
    assert not sup.status()["far"]["blockers"]
    sup._unconfirmed.add("far")
    host.down = False
    time.sleep(1.1)
    watcher.check("robot_container")
    assert not sup.status()["far"]["blockers"]


@pytest.mark.parametrize("answer", ["", "[]", "Welcome"])
def test_a_strange_answer_is_an_error_and_the_watcher_lives_on(remote_cfg, answer):
    with pytest.raises(ValueError):
        run_probe(["echo", answer], ["x"])
    watcher = RemoteWatcher(remote_cfg, interval_s=0.05,
                            runner=lambda argv, *_: run_probe(["echo", answer], ["x"]))
    watcher.start()
    try:
        wait_for(lambda: watcher.report("robot_container"), what="report")
        time.sleep(0.2)
        assert watcher._thread.is_alive() and watcher.report("robot_container").error
    finally:
        watcher.stop()


def test_no_start_while_a_remote_stop_is_on_its_way(remote_cfg, tmux):
    host, watcher, sup = left_over(remote_cfg, tmux)
    refused = []
    real = watcher.signal

    def signal(*args):
        with pytest.raises(HubError, match="끄는 중") as error:
            sup.start("far")
        refused.append(error)
        return real(*args)

    watcher.signal = signal
    sup.remote_stop("far", confirmed=True)
    assert refused and not sup._signalling
