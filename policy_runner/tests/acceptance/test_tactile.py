from __future__ import annotations

import numpy as np
import pytest
from tactile_rec import features
from tactile_rec.clock import FakeClock
from tactile_rec.types import NO_TIME
from test_equivalence import WIDE, record_and_convert

from policy_runner import config as runner_config
from policy_runner.align_obs import ObsAligner, to_request
from policy_runner.manifest import Manifest
from policy_runner.runner import synthetic_request

from conftest import (
    PLACES,
    Replay,
    fresh_hub_like,
    manifest_dict,
    passive_hub,
    passive_rig,
    rig_dict,
    runner_dict,
)

MS = 1_000_000
TAXELS = {place: 52 if place.endswith("tip") else 25 for place in PLACES.values()}
AGES = {**WIDE, "tactile_a": 100}


def test_online_touch_matches_the_converted_dataset(timed_rig):
    rig = timed_rig()
    _, converted = record_and_convert(rig)
    clock = FakeClock()
    hub = fresh_hub_like(rig.hub, clock)
    replay = Replay(hub, clock, rig.collected)
    aligner = ObsAligner(hub, (), {**WIDE, "tactile_a": 10_000}, 10_000, TAXELS)
    pressed = 0
    for step, t in enumerate(converted.grid_ns):
        replay.until(int(t))
        obs = aligner.align(int(t))
        assert obs.ok, obs.problems
        order = rig.hub.config.dataset.tactile_order
        flat = np.concatenate([obs.tactile[place].reshape(-1) for place in order])
        assert flat.dtype == np.float32
        assert np.array_equal(flat, converted.arrays[features.KEY_TACTILE_DIST][step]), step
        pressed += flat.max() > 1.0
    assert pressed > 10


def filled(tmp_path, tactile_age_ms=0):
    clock = FakeClock(start_ns=10_000 * MS)
    hub, makers = passive_rig(tmp_path, clock)
    now = clock.now_ns()
    for name in ("arm_state", "hand", "cam_wrist", "cam_ext", "tactile_a"):
        t_ns = now - (tactile_age_ms * MS if name == "tactile_a" else 0)
        src = NO_TIME if name == "tactile_a" else t_ns
        hub.streams[name].push(makers[name].make(t_ns / 1e9), t_src_ns=src, t_recv_ns=t_ns)
    return hub, now


def test_request_has_touch_only_when_the_manifest_asks(tmp_path):
    hub, now = filled(tmp_path)
    with_touch = ObsAligner(hub, (), AGES, 200, {"thumb_tip": 52, "ring_pad": 25}).align(now)
    request = to_request(with_touch, "x")
    assert {k: v.shape for k, v in request["tactile"].items()} == {
        "thumb_tip": (52, 3), "ring_pad": (25, 3)}
    assert "tactile" not in to_request(ObsAligner(hub, (), AGES, 200).align(now), "x")


def test_old_touch_stops_the_request(tmp_path):
    hub, now = filled(tmp_path, tactile_age_ms=150)
    obs = ObsAligner(hub, (), AGES, 200, TAXELS).align(now)
    assert not obs.ok and any("tactile_a" in p for p in obs.problems)


def test_another_sensor_model_stops_the_request(tmp_path):
    hub, now = filled(tmp_path)
    obs = ObsAligner(hub, (), AGES, 200, {"thumb_tip": 31}).align(now)
    assert not obs.ok and any("thumb_tip: 52 taxels, manifest 31" in p for p in obs.problems)


def test_config_accepts_the_touch_board_and_rejects_an_unknown_place(files, tmp_path):
    ages = {"observation": {"max_age_ms": {**AGES}}}
    cfg = runner_config.load(files(manifest=manifest_dict(tactile=TAXELS),
                                   runner=runner_dict(**ages)))
    assert "tactile_a" in cfg.required_streams
    request = synthetic_request(cfg, passive_hub(tmp_path))
    assert request["tactile"]["index_pad"].shape == (25, 3)
    with pytest.raises(runner_config.ConfigError, match="palm"):
        runner_config.load(files(manifest=manifest_dict(tactile={"palm": 25}),
                                 runner=runner_dict(**ages)))


def test_a_manifest_without_touch_is_unchanged(tmp_path):
    plain = Manifest.from_dict(manifest_dict())
    assert "tactile" not in plain.to_dict()
    assert plain.differences(manifest_dict()) == []
    assert plain.differences(manifest_dict(tactile=TAXELS)) != []
    assert "tactile" in rig_dict(tmp_path)["dataset"]
