from control_hub.tmux import path_without_venv


def test_hub_venv_bin_is_dropped_from_path():
    path = "/hub/.venv/bin:/home/u/.local/bin:/usr/bin"
    assert path_without_venv(path, "/hub/.venv") == "/home/u/.local/bin:/usr/bin"
    assert path_without_venv(path, None) == path
