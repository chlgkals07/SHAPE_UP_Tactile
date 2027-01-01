"""Command line entry point: `leap-teleop`."""

from __future__ import annotations

import argparse
import signal
import sys
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from pathlib import Path

from leap_teleop.app import run_teleop
from leap_teleop.config import (
    load_leader_gripper,
    load_manus_calibration,
    load_manus_leap,
    load_named_posture,
    load_postures,
)
from leap_teleop.hand.base import HandDriver
from leap_teleop.retarget.passthrough import passthrough
from leap_teleop.retarget.scalar_posture import ScalarPostureRetargeter
from leap_teleop.safety import StaleGuard
from leap_teleop.sources.base import Source
from leap_teleop.types import Retargeter


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="leap-teleop",
        description="Drive a LEAP Hand v1 from the keyboard, the OMY leader gripper or a Manus glove.",
    )
    parser.add_argument(
        "--source", choices=("keyboard", "leader", "manus", "policy"), default="keyboard"
    )
    parser.add_argument("--port", default="/dev/ttyUSB0", help="LEAP Hand serial port")
    parser.add_argument(
        "--motor-calibration-file", type=Path, default=Path("config/hardware_motors.yaml")
    )
    parser.add_argument("--postures", type=Path, default=Path("config/postures.yaml"))
    parser.add_argument("--leader-gripper", type=Path, default=Path("config/leader_gripper.yaml"))
    parser.add_argument("--manus-config", type=Path, default=Path("config/manus_leap.yaml"))
    parser.add_argument(
        "--manus-calibration", type=Path, default=Path("config/manus_calibration.yaml")
    )
    parser.add_argument(
        "--thumb",
        choices=("ik", "affine", "tactile", "decoupled", "hybrid", "decoupled_fan", "hybrid_fan", "geort"),
        default="ik",
        help="Manus thumb retargeting (tactile: thumb IK on the tip sensors; "
             "decoupled/hybrid: 16-DoF amplified metacarpal thumb opposition; "
             "*_fan: also amplifies outward index/ring spread to face round objects; "
             "geort: learned map whose pinches press both tip sensors, simulation only so far)",
    )
    parser.add_argument(
        "--grasp", choices=("free", "power", "synergy", "primitives", "primitives_v1", "top"), default="free",
        help="guide a closing hand into an opposed whole-hand grasp (needs --thumb tactile; a tripod "
             "pinch is lost in power and synergy). power: hand-made rules. synergy: finger ratios searched "
             "for the tactile sensors. primitives: index and middle pinch, tripod and wrap, each "
             "closed by one number. primitives_v1: the same with the wrap of 12/25, whose thumb turns late, without the harder press of pinches. "
             "top: only the grasp from above, fingers and thumb in a circle around a cup. Checked in simulation only",
    )
    parser.add_argument("--glove-side", default="Right", help="Manus glove side to follow")
    parser.add_argument("--rate", type=float, default=50.0, help="control loop Hz (10-200)")
    parser.add_argument("--stale-timeout", type=float, default=0.5)
    parser.add_argument("--release-timeout", type=float, default=3.0)
    parser.add_argument("--current-limit", type=int, default=350, help="motor current limit in mA (official LEAP: 350)")
    parser.add_argument("--kp", type=int, default=600, help="position P gain (official LEAP: 600; was 450 before 11/12)")
    parser.add_argument("--kd", type=int, default=200, help="position D gain (official LEAP: 200; was 1200 before 11/12)")
    parser.add_argument(
        "--safe-pose",
        choices=("open", "fist", "pregrasp"),
        default="open",
        help="pose while waiting for the first input and after the input is lost",
    )
    parser.add_argument(
        "--publish", action="store_true",
        help="publish /leap/* topics for Cyclo recording (needs rclpy)",
    )
    parser.add_argument(
        "--log-csv", type=Path,
        help="write a per-tick CSV (glove, command, sent, position, current) for debugging",
    )
    parser.add_argument(
        "--record-udp", nargs="?", const="127.0.0.1:47800", metavar="HOST:PORT",
        help="send hand + glove data to the tactile-rec hub over UDP (default 127.0.0.1:47800)",
    )
    parser.add_argument(
        "--policy-udp", default="127.0.0.1:47810", metavar="HOST:PORT",
        help="where --source policy listens for hand targets from policy-runner",
    )
    parser.add_argument("--dry-run", action="store_true", help="log targets, do not touch hardware")
    return parser


def build_source(args: argparse.Namespace) -> Source:
    if args.source == "policy":
        from leap_teleop.sources.policy_udp import PolicyUdpSource

        host, _, port = args.policy_udp.rpartition(":")
        if not host or not port.isdigit():
            raise ValueError("--policy-udp expects HOST:PORT, e.g. 127.0.0.1:47810")
        return PolicyUdpSource(host, int(port))
    if args.source == "manus":
        from leap_teleop.sources.manus import Ros2ManusSource

        return Ros2ManusSource(args.manus.topic, side=args.glove_side)
    if args.source == "leader":
        from leap_teleop.sources.ros2_leader import Ros2LeaderSource

        return Ros2LeaderSource(load_leader_gripper(args.leader_gripper))
    from leap_teleop.sources.keyboard import KeyboardSource

    return KeyboardSource()


def build_retargeter(
    args: argparse.Namespace, open_pose, fist_pose
) -> Retargeter:
    if args.source == "policy":
        return passthrough
    if args.source != "manus":
        return ScalarPostureRetargeter(open_pose, fist_pose)
    if args.grasp != "free" and args.thumb != "tactile":
        raise ValueError(f"--grasp {args.grasp} needs --thumb tactile")
    from leap_teleop.kinematics import LEAP_URDF, load_chain
    from leap_teleop.retarget.manus_leap import ManusLeapRetargeter

    if not args.manus_calibration.exists():
        raise FileNotFoundError(
            f"{args.manus_calibration} not found. Run "
            "`python3 -m leap_teleop.tools.calibrate_manus` first "
            "(for --dry-run, config/manus_calibration.example.yaml also works)."
        )
    if not args.dry_run and args.manus_calibration.name.endswith(".example.yaml"):
        raise ValueError(
            f"{args.manus_calibration} is a nominal example, not this operator's hand. "
            "Run `python3 -m leap_teleop.tools.calibrate_manus`."
        )
    calibration, chain = load_manus_calibration(args.manus_calibration), load_chain(LEAP_URDF)
    if args.thumb in ("decoupled", "hybrid", "decoupled_fan", "hybrid_fan"):
        from leap_teleop.retarget.thumb_oppose import ThumbOpposeConfig, ThumbOpposeRetargeter

        fan = args.thumb.endswith("_fan")
        mode = args.thumb.removesuffix("_fan")
        print(f"[teleop] thumb: 16-DoF {mode} (spread_fan={fan})")
        return ThumbOpposeRetargeter(
            args.manus, calibration, fist_pose, chain,
            oppose=ThumbOpposeConfig(mode=mode, spread_fan=fan),
        )
    if args.thumb == "geort":
        from leap_teleop.retarget.geort_map import WEIGHTS, GeoRTMapRetargeter

        print(f"[teleop] thumb and fingers: learned map (geort), {WEIGHTS.name}")
        return GeoRTMapRetargeter(args.manus, calibration, fist_pose, chain, WEIGHTS)
    if args.thumb == "tactile":  # the simulator's ik_tactile_unbend
        from leap_teleop.retarget.thumb_tactile import ThumbTactileConfig, ThumbTactileRetargeter

        print(f"[teleop] thumb: tactile IK, grasp: {args.grasp}")
        if args.grasp == "power":  # the simulator's power_guide
            from leap_teleop.retarget.power_guide import PowerGuideRetargeter

            return PowerGuideRetargeter(args.manus, calibration, fist_pose, chain)
        if args.grasp == "synergy":  # the simulator's synergy, without contact feedback
            from leap_teleop.retarget.tactile_synergy import TactileSynergyRetargeter

            return TactileSynergyRetargeter(args.manus, calibration, fist_pose, chain)
        if args.grasp in ("primitives", "primitives_v1", "top"):
            from leap_teleop.retarget.hand_primitives import HandPrimitivesRetargeter, PrimitivesConfig

            return HandPrimitivesRetargeter(args.manus, calibration, fist_pose, chain,
                                            primitives=PrimitivesConfig(
                                                wrap_thumb=False, touch_mm=10.0, press_n=0.0) if args.grasp == "primitives_v1"
                                            else PrimitivesConfig(top=args.grasp == "top"))
        return ThumbTactileRetargeter(
            args.manus, calibration, fist_pose, chain, ThumbTactileConfig(unbend=True))
    return ManusLeapRetargeter(args.manus, calibration, fist_pose, chain, args.thumb)


def build_driver(
    args: argparse.Namespace, *, check_stop: Callable[[], None] = lambda: None
) -> HandDriver:
    if args.dry_run:
        from leap_teleop.hand.dry_run import LogDriver

        return LogDriver(echo_feedback=args.source == "policy")
    from leap_teleop.hand.leap_driver import LeapHandDriver
    from leap_teleop.hand.leap_v1 import LeapHandHardwareController

    controller = LeapHandHardwareController(
        args.port,
        current_limit_milliamps=args.current_limit,
        position_p_gain=args.kp,
        position_d_gain=args.kd,
        motor_calibration=args.motor_calibration_file,
    )
    return LeapHandDriver(controller, check_stop=check_stop)


@contextmanager
def stop_on_signals():
    """Interrupt between SDK transactions, never in a read or during torque-off."""
    pending = False

    def request_stop(_signum, _frame):
        nonlocal pending
        pending = True

    def check_stop():
        if pending:
            raise KeyboardInterrupt

    previous = {}
    try:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[number] = signal.signal(number, request_stop)
        yield check_stop
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def main(argv: Sequence[str] | None = None) -> int:
    with stop_on_signals() as check_stop:
        try:
            return _run(argv, check_stop)
        except KeyboardInterrupt:
            print("interrupted")
            return 0


def _run(argv: Sequence[str] | None, check_stop: Callable[[], None]) -> int:
    args = build_parser().parse_args(argv)
    try:
        if not 10.0 <= args.rate <= 200.0:
            raise ValueError("rate must be between 10 and 200 Hz (the bus watchdog is 500 ms)")
        open_pose, fist_pose = load_postures(args.postures)
        args.manus = load_manus_leap(args.manus_config) if args.source == "manus" else None
        if not args.dry_run and not args.motor_calibration_file.exists():
            raise FileNotFoundError(
                f"{args.motor_calibration_file} not found. Run "
                "`python3 -m leap_teleop.tools.calibrate_motors` first; "
                "refusing to use nominal zeros."
            )
        if not args.dry_run and args.motor_calibration_file.name.endswith(".example.yaml"):
            raise ValueError(
                f"{args.motor_calibration_file} is the nominal template, not a measurement. "
                "Run `python3 -m leap_teleop.tools.calibrate_motors` and use its output."
            )
        if args.safe_pose == "open":
            safe_pose = open_pose
        elif args.safe_pose == "fist":
            safe_pose = fist_pose
        else:
            safe_pose = load_named_posture(args.postures, args.safe_pose)
        guard = StaleGuard(safe_pose, args.stale_timeout, args.release_timeout)
        retarget = build_retargeter(args, open_pose, fist_pose)
        # Input first: a missing ROS / Manus package must fail before the hand is opened.
        check_stop()
        source = build_source(args)
        try:
            driver = build_driver(args, check_stop=check_stop)
            if args.publish:
                from leap_teleop.ros_out import RosPublisher

                publisher = RosPublisher()
            else:
                publisher = None
            if args.log_csv is not None:
                from leap_teleop.diag_log import CsvLogger, Tee

                logger = CsvLogger(args.log_csv, driver)
                publisher = Tee(publisher, logger) if publisher is not None else logger
                print(f"[teleop] logging to {args.log_csv}")
            if args.record_udp is not None:
                from leap_teleop.diag_log import Tee
                from leap_teleop.record_sink import UdpRecordSink

                host, _, port = args.record_udp.rpartition(":")
                if not host or not port.isdigit():
                    raise ValueError("--record-udp expects HOST:PORT, e.g. 127.0.0.1:47800")
                sink = UdpRecordSink(host, int(port), driver)
                publisher = Tee(publisher, sink) if publisher is not None else sink
                print(f"[teleop] sending record data to udp://{host}:{port}")
        except BaseException:
            source.close()
            raise
    except (FileNotFoundError, ValueError, RuntimeError, ImportError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    run_teleop(source, retarget, guard, driver, rate_hz=args.rate, publisher=publisher,
               check_stop=check_stop)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
