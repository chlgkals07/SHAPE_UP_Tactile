import numpy as np
import pytest

from leap_teleop.hand.dry_run import LogDriver
from leap_teleop.hand.leap_driver import LeapHandDriver


class FakeController:
    def __init__(self, fail_on=None, failed_ids=()):
        self.calls = []
        self.fail_on = fail_on
        self.failed_ids = failed_ids

    def connect(self):
        self._step("connect")

    def configure(self):
        self._step("configure")

    def enable_torque(self):
        self._step("enable_torque")

    def command_degrees(self, angles):
        self.calls.append(("command", np.asarray(angles).copy()))

    def close(self):
        self.calls.append(("close",))
        return self.failed_ids

    def _step(self, name):
        self.calls.append((name,))
        if self.fail_on == name:
            raise OSError(name)


def test_start_connects_configures_then_enables_torque_in_order():
    controller = FakeController()
    LeapHandDriver(controller).start()
    assert [call[0] for call in controller.calls] == ["connect", "configure", "enable_torque"]


def test_start_failure_closes_controller_and_reraises():
    controller = FakeController(fail_on="configure")
    with pytest.raises(OSError):
        LeapHandDriver(controller).start()
    assert controller.calls[-1] == ("close",)


def test_command_forwards_angles():
    controller = FakeController()
    angles = np.arange(16, dtype=float)
    LeapHandDriver(controller).command(angles)
    name, forwarded = controller.calls[-1]
    assert name == "command"
    np.testing.assert_array_equal(forwarded, angles)


def test_close_reports_motors_that_did_not_acknowledge_torque_off():
    driver = LeapHandDriver(FakeController(failed_ids=(3, 7)))
    with pytest.raises(RuntimeError, match=r"\(3, 7\)"):
        driver.close()


def test_close_is_quiet_when_all_motors_acknowledge():
    LeapHandDriver(FakeController()).close()


def test_log_driver_logs_first_and_every_nth_command():
    lines = []
    driver = LogDriver(every=3, out=lines.append)
    driver.start()
    for _ in range(7):
        driver.command(np.zeros(16))
    driver.close()
    command_lines = [line for line in lines if "cmd" in line]
    assert len(command_lines) == 3  # commands 1, 4 and 7
    assert any("start" in line for line in lines)
    assert any("close" in line for line in lines)


def test_log_driver_reports_feedback_only_when_asked():
    command = np.arange(16.0)
    silent, echo = LogDriver(out=lambda _line: None), LogDriver(out=lambda _line: None,
                                                                echo_feedback=True)
    assert echo.read_feedback() is None  # nothing commanded yet
    for driver in (silent, echo):
        driver.command(command)
    assert silent.read_feedback() is None
    feedback = echo.read_feedback()
    np.testing.assert_array_equal(feedback.positions_degrees, command)
    assert np.isnan(feedback.currents_milliamps).all()
    assert not hasattr(echo, "last_sent_degrees")


class FeedbackController(FakeController):
    def __init__(self, error=None):
        super().__init__()
        self.error = error

    def read_feedback(self):
        if self.error:
            raise self.error
        return {"pos": [0.0]}


def test_feedback_failure_is_logged_once_per_second():
    lines, t = [], [0.0]
    error = RuntimeError("feedback sync read failed for ID None: x")
    driver = LeapHandDriver(FeedbackController(error), log=lines.append, clock=lambda: t[0])
    assert driver.read_feedback() is None and driver.read_feedback() is None
    t[0] = 1.01
    driver.read_feedback()
    assert lines == ["[leap] feedback read failed: feedback sync read failed for ID None: x"] * 2


def test_feedback_success_logs_nothing():
    lines = []
    driver = LeapHandDriver(FeedbackController(), log=lines.append)
    assert driver.read_feedback() == {"pos": [0.0]} and lines == []


def test_stop_during_configuration_does_not_enable_torque():
    def check_stop():
        if controller.calls[-1] == ("configure",):
            raise KeyboardInterrupt

    controller = FakeController()
    with pytest.raises(KeyboardInterrupt):
        LeapHandDriver(controller, check_stop=check_stop).start()
    assert controller.calls == [("connect",), ("configure",), ("close",)]
