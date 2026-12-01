"""`tactile-rec tactile`: module report, no-load summary and zeroing, against a fake board."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from conftest import PLACES_A
from test_adapters_fake_sdk import Board, BoardTimeout, FrameError, module

from tactile_rec.tactile import Module, TactileLayout, encode_payload
from tactile_rec.tools import tactile

NAMES = {0: "Thumb-Tip", 1: "Thumb-Middle", 2: "Index-Tip", 3: "Index-Middle"}


def config(places):
    stream = {"type": "paxini", "port": "/dev/x", "baudrate": 921600, "hz": 90, "places": places}
    return SimpleNamespace(streams={"tactile_a": stream})


@pytest.fixture
def board(monkeypatch):
    Board.opened = []
    module(monkeypatch, "paxini_sdk", HighSpeedHandBoard=Board,
           registers=SimpleNamespace(MODULE_NAMES=NAMES))
    module(monkeypatch, "paxini_sdk.exceptions", FrameError=FrameError, TimeoutError=BoardTimeout)
    module(monkeypatch, "paxini_sdk.protocol",
           parse_auto_push=lambda raw: SimpleNamespace(valid_data=raw[0], error_code=raw[1]))
    layout = TactileLayout(tuple(Module(n, p, n) for n, p in
                                 zip(NAMES.values(), (52, 25, 52, 25))), True, True)

    state = SimpleNamespace(fz=0)

    def frames():
        forces = {m.place: (np.array([0, 0, state.fz if m.name == "Thumb-Tip" else 0]),
                            np.zeros((m.points, 3), np.int16)) for m in layout.modules}
        return [(encode_payload(layout, forces).tobytes(), 0)] * 20

    original = Board.__init__

    def init(self, port, baudrate):
        original(self, port, baudrate)
        self.frames = frames()

    monkeypatch.setattr(Board, "__init__", init)
    return state


def test_quiet_board_with_every_module_passes_and_zero_runs_before_streaming(board):
    lines = []
    assert tactile.run(config(PLACES_A), "tactile_a", 0.05, zero=True, out=lines.append) == 0
    calls = Board.opened[0].calls
    assert calls[:2] == ["open", "push off"]  # a stale push stream is stopped first
    assert calls.index("calibrate") < calls.index("push on")
    assert calls[-2:] == ["push off", "close"]
    assert "zero: ok" in lines and lines[-1] == "PASS"


def test_missing_module_is_named_and_fails(board):
    places = {**PLACES_A, "Little-Tip": "ring_tip"}
    lines = []
    assert tactile.run(config(places), "tactile_a", 0.05, zero=False, out=lines.append) == 1
    assert any("Little-Tip" in line and "MISSING" in line for line in lines)
    assert "calibrate" not in Board.opened[0].calls


def test_load_on_a_sensor_fails_the_no_load_check(board):
    board.fz = 30  # 3 N on the thumb tip
    lines = []
    assert tactile.run(config(PLACES_A), "tactile_a", 0.05, zero=False, out=lines.append) == 1
    assert any(line.startswith("Thumb-Tip") and "영점" in line for line in lines)


def test_compare_modules():
    assert tactile.compare_modules(["A", "B"], {"B": "b", "C": "c"}) == (["A"], ["C"])
