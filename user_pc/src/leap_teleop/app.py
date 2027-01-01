"""The control loop: source -> retargeter -> stale guard -> hand driver."""

from __future__ import annotations

import time
from collections.abc import Callable

from leap_teleop.hand.base import HandDriver
from leap_teleop.safety import StaleGuard
from leap_teleop.sources.base import Source
from leap_teleop.types import Retargeter


def run_teleop(
    source: Source,
    retarget: Retargeter,
    guard: StaleGuard,
    driver: HandDriver,
    *,
    rate_hz: float = 50.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
    publisher=None,
    check_stop: Callable[[], None] = lambda: None,
) -> None:
    period = 1.0 / rate_hz
    started = False
    last_mode = None
    try:
        check_stop()
        driver.start()
        started = True
        while not source.stop_requested:
            check_stop()
            tick_start = clock()
            reading = source.poll(tick_start)
            command = retarget(reading) if reading is not None else None
            command_time = reading.timestamp if reading is not None else None
            resolved = guard.resolve(tick_start, command, command_time)
            check_stop()
            if source.stop_requested:
                break
            driver.command(resolved)
            if publisher is not None:  # record-only (Cyclo); never affects the hand
                check_stop()
                read = getattr(driver, "read_feedback", None)
                feedback = read() if read else None
                check_stop()
                publisher.publish(resolved, feedback, guard.mode, reading)
            if guard.mode != last_mode:
                last_mode = guard.mode
                log(f"[teleop] {guard.mode}")
            check_stop()
            sleep(max(0.0, period - (clock() - tick_start)))
    finally:
        # Never wait for ROS executor shutdown or log flushing before torque-off.
        try:
            if started:
                driver.close()
        finally:
            try:
                if publisher is not None:
                    publisher.close()
            finally:
                source.close()
