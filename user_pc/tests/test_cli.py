import io
from pathlib import Path

import numpy as np
import pytest

from leap_teleop import cli
from leap_teleop.config import load_named_posture, load_postures
from leap_teleop.sources.base import Source

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
BASE = [
    "--postures", str(CONFIG_DIR / "postures.yaml"),
    "--leader-gripper", str(CONFIG_DIR / "leader_gripper.yaml"),
]


class StoppedSource(Source):
    @property
    def stop_requested(self):
        return True

    def poll(self, now):
        return None


def test_parser_defaults():
    args = cli.build_parser().parse_args([])
    assert args.source == "keyboard"
    assert args.port == "/dev/ttyUSB0"
    assert args.rate == 50.0
    assert args.current_limit == 350
    assert (args.kp, args.kd) == (600, 200)
    assert args.dry_run is False


@pytest.mark.parametrize("rate", ["5", "500"])
def test_rate_outside_watchdog_safe_range_is_rejected(rate, capsys):
    code = cli.main(BASE + ["--dry-run", "--rate", rate])
    assert code == 2
    assert "rate" in capsys.readouterr().err


def test_grasp_synergy_runs_the_simulated_method_without_feedback(monkeypatch):
    from leap_teleop.retarget.tactile_synergy import SynergyConfig, TactileSynergyRetargeter

    monkeypatch.setattr(cli, "build_source", lambda args: StoppedSource())
    used = []
    monkeypatch.setattr(cli, "run_teleop", lambda source, retarget, guard, driver, **kw: used.append(retarget))
    assert cli.main(BASE + MANUS + ["--dry-run", "--thumb", "tactile", "--grasp", "synergy"]) == 0
    assert isinstance(used[0], TactileSynergyRetargeter)
    assert used[0]._syn == SynergyConfig() and not used[0]._syn.touch


@pytest.mark.parametrize("grasp, changes", [
    ("primitives", {}), ("primitives_v1", {"wrap_thumb": False, "touch_mm": 10.0, "press_n": 0.0}), ("top", {"top": True})])
def test_grasp_primitives_runs_the_simulated_method(monkeypatch, grasp, changes):
    from leap_teleop.retarget.hand_primitives import HandPrimitivesRetargeter, PrimitivesConfig

    monkeypatch.setattr(cli, "build_source", lambda args: StoppedSource())
    used = []
    monkeypatch.setattr(cli, "run_teleop", lambda source, retarget, guard, driver, **kw: used.append(retarget))
    assert cli.main(BASE + MANUS + ["--dry-run", "--thumb", "tactile", "--grasp", grasp]) == 0
    assert isinstance(used[0], HandPrimitivesRetargeter)
    assert used[0]._prim == PrimitivesConfig(**changes) and used[0]._syn.finger_free == 0.0


def test_hardware_mode_refuses_to_run_without_motor_calibration(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "build_source", lambda args: pytest.fail("touched the terminal"))
    missing = tmp_path / "nope.yaml"
    code = cli.main(BASE + ["--motor-calibration-file", str(missing)])
    assert code == 2
    err = capsys.readouterr().err
    assert "calibrate_motors" in err


def test_keyboard_source_without_a_terminal_is_a_clean_error(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO())
    code = cli.main(BASE + ["--dry-run", "--source", "keyboard"])
    assert code == 2
    assert "TTY" in capsys.readouterr().err


def test_dry_run_starts_and_closes_the_log_driver(monkeypatch, capsys):
    monkeypatch.setattr(cli, "build_source", lambda args: StoppedSource())
    code = cli.main(BASE + ["--dry-run"])
    assert code == 0
    out = capsys.readouterr().out
    assert "[dry-run] start" in out
    assert "[dry-run] close" in out


def test_hardware_mode_refuses_the_nominal_example_calibration(capsys, monkeypatch):
    monkeypatch.setattr(cli, "build_source", lambda args: pytest.fail("touched the terminal"))
    example = CONFIG_DIR / "hardware_motors.example.yaml"
    code = cli.main(BASE + ["--motor-calibration-file", str(example)])
    assert code == 2
    assert "calibrate_motors" in capsys.readouterr().err


def test_safe_pose_defaults_to_open():
    assert cli.build_parser().parse_args([]).safe_pose == "open"


def test_safe_pose_fist_closes_the_hand_while_waiting(monkeypatch, capsys):
    monkeypatch.setattr(cli, "build_source", lambda args: StoppedSource())
    commands = []
    monkeypatch.setattr(cli, "run_teleop", lambda source, retarget, guard, driver, **kw: commands.append(guard.resolve(0.0, None, None)))
    code = cli.main(BASE + ["--dry-run", "--safe-pose", "fist"])
    assert code == 0
    _, fist_pose = load_postures(CONFIG_DIR / "postures.yaml")
    np.testing.assert_array_equal(commands[0], fist_pose)


def test_safe_pose_pregrasp_uses_pregrasp_posture_while_waiting(monkeypatch):
    monkeypatch.setattr(cli, "build_source", lambda args: StoppedSource())
    commands = []
    monkeypatch.setattr(cli, "run_teleop", lambda source, retarget, guard, driver, **kw: commands.append(guard.resolve(0.0, None, None)))
    code = cli.main(BASE + ["--dry-run", "--safe-pose", "pregrasp"])
    assert code == 0
    pregrasp_pose = load_named_posture(CONFIG_DIR / "postures.yaml", "pregrasp")
    np.testing.assert_array_equal(commands[0], pregrasp_pose)


MANUS = [
    "--source", "manus",
    "--manus-config", str(CONFIG_DIR / "manus_leap.yaml"),
    "--manus-calibration", str(CONFIG_DIR / "manus_calibration.example.yaml"),
]


def test_manus_parser_defaults():
    args = cli.build_parser().parse_args(["--source", "manus"])
    assert args.thumb == "ik"
    assert args.glove_side == "Right"


def test_manus_dry_run_uses_the_manus_retargeter(monkeypatch):
    from leap_teleop.retarget.manus_leap import ManusLeapRetargeter

    monkeypatch.setattr(cli, "build_source", lambda args: StoppedSource())
    used = []
    monkeypatch.setattr(cli, "run_teleop", lambda source, retarget, guard, driver, **kw: used.append(retarget))
    assert cli.main(BASE + MANUS + ["--dry-run", "--thumb", "affine"]) == 0
    assert isinstance(used[0], ManusLeapRetargeter)


def test_thumb_tactile_runs_the_simulated_method(monkeypatch):
    """--thumb tactile must be what glove_replay scored as ik_tactile_unbend; ik stays the default."""
    from leap_teleop.retarget.thumb_tactile import ThumbTactileConfig, ThumbTactileRetargeter

    monkeypatch.setattr(cli, "build_source", lambda args: StoppedSource())
    used = []
    monkeypatch.setattr(cli, "run_teleop", lambda source, retarget, guard, driver, **kw: used.append(retarget))
    assert cli.main(BASE + MANUS + ["--dry-run", "--thumb", "tactile"]) == 0
    assert cli.main(BASE + MANUS + ["--dry-run"]) == 0
    assert isinstance(used[0], ThumbTactileRetargeter) and used[0]._opt == ThumbTactileConfig(unbend=True)
    assert not isinstance(used[1], ThumbTactileRetargeter)


@pytest.mark.parametrize("thumb, mode, fan", [
    ("decoupled", "decoupled", False),
    ("hybrid", "hybrid", False),
    ("decoupled_fan", "decoupled", True),
    ("hybrid_fan", "hybrid", True),
])
def test_thumb_oppose_16dof_modes_run_from_cli(monkeypatch, thumb, mode, fan):
    from leap_teleop.retarget.thumb_oppose import ThumbOpposeConfig, ThumbOpposeRetargeter

    monkeypatch.setattr(cli, "build_source", lambda args: StoppedSource())
    used = []
    monkeypatch.setattr(cli, "run_teleop", lambda source, retarget, guard, driver, **kw: used.append(retarget))
    assert cli.main(BASE + MANUS + ["--dry-run", "--thumb", thumb]) == 0
    assert isinstance(used[0], ThumbOpposeRetargeter)
    assert used[0]._opp == ThumbOpposeConfig(mode=mode, spread_fan=fan)


def test_geort_runs_from_cli_with_the_shipped_weights_on_numpy_alone():
    import subprocess
    import sys

    code = (
        "import sys; sys.modules.update(torch=None, mujoco=None, scipy=None)\n"
        "import leap_teleop.cli as cli\n"
        "from leap_teleop.config import load_manus_leap, load_postures\n"
        f"args = cli.build_parser().parse_args({BASE + MANUS + ['--dry-run', '--thumb', 'geort']!r})\n"
        "args.manus = load_manus_leap(args.manus_config)\n"
        "rt = cli.build_retargeter(args, *load_postures(args.postures))\n"
        "assert type(rt).__name__ == 'GeoRTMapRetargeter' and rt.net is not None\n"
        "assert rt.net.W[0].shape[1] == 31 and rt.net.dmax.shape == (32,)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          env={"PYTHONPATH": str(Path(cli.__file__).parents[1]), "PATH": ""})
    assert done.returncode == 0, done.stderr


def test_grasp_power_is_opt_in_and_needs_the_tactile_thumb(monkeypatch, capsys):
    from leap_teleop.retarget.power_guide import PowerGuideConfig, PowerGuideRetargeter

    monkeypatch.setattr(cli, "build_source", lambda args: StoppedSource())
    used = []
    monkeypatch.setattr(cli, "run_teleop", lambda source, retarget, guard, driver, **kw: used.append(retarget))
    assert cli.main(BASE + MANUS + ["--dry-run", "--thumb", "tactile", "--grasp", "power"]) == 0
    assert cli.main(BASE + MANUS + ["--dry-run", "--thumb", "tactile"]) == 0
    assert isinstance(used[0], PowerGuideRetargeter) and used[0]._guide == PowerGuideConfig()
    assert not isinstance(used[1], PowerGuideRetargeter)
    assert cli.main(BASE + MANUS + ["--dry-run", "--grasp", "power"]) == 2
    assert "--thumb tactile" in capsys.readouterr().err


def test_hardware_mode_refuses_the_example_glove_calibration(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "build_source", lambda args: pytest.fail("touched ROS"))
    monkeypatch.setattr(cli, "build_driver", lambda args: pytest.fail("touched the hand"))
    motors = tmp_path / "hardware_motors.yaml"  # a "measured" file, so the motor check passes
    motors.write_text((CONFIG_DIR / "hardware_motors.example.yaml").read_text())
    code = cli.main(BASE + MANUS + ["--motor-calibration-file", str(motors)])
    assert code == 2
    assert "calibrate_manus" in capsys.readouterr().err


def test_manus_requires_a_glove_calibration(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "build_source", lambda args: pytest.fail("touched ROS"))
    args = BASE + MANUS[:-1] + [str(tmp_path / "missing.yaml"), "--dry-run"]
    assert cli.main(args) == 2
    assert "calibrate_manus" in capsys.readouterr().err


def test_missing_ros_package_fails_cleanly_before_the_hand_is_opened(monkeypatch, capsys):
    def no_manus_msgs(args):
        raise ModuleNotFoundError("No module named 'manus_ros2_msgs'")

    monkeypatch.setattr(cli, "build_source", no_manus_msgs)
    monkeypatch.setattr(cli, "build_driver", lambda args: pytest.fail("opened the hand first"))
    assert cli.main(BASE + MANUS + ["--dry-run"]) == 2
    assert "manus_ros2_msgs" in capsys.readouterr().err
