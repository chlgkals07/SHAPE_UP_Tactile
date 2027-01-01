"""Exercise orchestration without creating any real subprocess."""

import json
import os
from types import SimpleNamespace

import pytest

import replicate as rep


@pytest.mark.parametrize("fail", [False, True])
def test_sequence(monkeypatch, tmp_path, fail):
    monkeypatch.setattr(rep, "HERE", tmp_path)
    monkeypatch.setattr(rep, "RUNS", tmp_path)
    monkeypatch.setattr(rep.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="jiwoo"))
    monkeypatch.setattr(rep.sys, "argv", ["replicate.py", "--train"])
    monkeypatch.setattr(rep.os, "environ", dict(os.environ, TMUX="mock", CUDA_VISIBLE_DEVICES="0"))
    monkeypatch.setattr(rep.time, "tzset", lambda: None)
    monkeypatch.setattr(rep, "preview", lambda seeds: None)
    monkeypatch.setattr(rep.subprocess, "run", lambda *a, **kw: None)
    calls = []

    def mock_launch(log, name, cmd, env):
        calls.append(name)
        assert env["XLA_PYTHON_CLIENT_PREALLOCATE"] == "false"
        if "--train" in cmd:
            seed = int(cmd[cmd.index("--seed") + 1])
            mode = name[3:]
            out = rep.run_dir(mode, seed)
            assert cmd[cmd.index("--output-dir") + 1] == str(out)
            assert cmd[cmd.index("--config") + 1] == str(rep.run_dir(mode, 0) / "config.yaml")
            out.mkdir()
            for file in ("last_actor.msgpack", "best_actor.msgpack", "last_state.msgpack",
                         "eval.jsonl", "last_explorer.msgpack", "synergy_basis.npz"):
                (out / file).write_bytes(b"x")
            summary = dict(seed=seed, exploration_mode=mode, online_frames=99999 if fail else 100000)
        else:
            seed = int(cmd[cmd.index("--train-seed") + 1])
            assert "--run" in cmd
            out = rep.eval_dir(seed)
            assert cmd[cmd.index("--output") + 1] == str(out)
            out.mkdir()
            (out / "results.md").write_text("ok")
            summary = dict(train_seed=seed, base_repeat_exact=50, successes=dict.fromkeys(range(10), 1))
        (out / "summary.json").write_text(json.dumps(summary))

    monkeypatch.setattr(rep, "launch", mock_launch)
    if fail:
        with pytest.raises(ValueError, match="Incomplete training"):
            rep.main()
        assert calls == ["s1_iid"]
    else:
        rep.main()
        assert calls == [f"s{s}_{m}" for s in (1, 2) for m in (*rep.MODES, "paired")]
