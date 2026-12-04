"""The dependency setup command that runs in the runner image (``runner/setup.py``)."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from runner.setup import (
    TIMEOUT_EXIT,
    SetupError,
    main,
    run_setup,
    setup_command,
    setup_environment,
)


def test_the_setup_command_is_validated_before_anything_runs() -> None:
    assert setup_command({"LOCAL_CHAT_SETUP_COMMAND": " npm ci "}) == ("npm ci", 900)
    for environ in (
        {},
        {"LOCAL_CHAT_SETUP_COMMAND": "x" * 1_001},
        {"LOCAL_CHAT_SETUP_COMMAND": "npm ci", "LOCAL_CHAT_SETUP_TIMEOUT": "0"},
        {"LOCAL_CHAT_SETUP_COMMAND": "npm ci", "LOCAL_CHAT_SETUP_TIMEOUT": "99999"},
    ):
        with pytest.raises(SetupError):
            setup_command(environ)
    assert main({}) == 2


def test_the_setup_environment_is_fixed_apart_from_the_proxy() -> None:
    environment = setup_environment(
        {
            "LOCAL_CHAT_EGRESS_PROXY": "http://172.31.250.2:3128",
            "OPENROUTER_API_KEY": "leak",
            "PATH": "/evil",
        },
        # The setup service only runs in the Linux runner, so these are container paths: pass
        # POSIX paths rather than letting the host's path flavour decide the assertion.
        work_root=PurePosixPath("/work"),
        cache_root=PurePosixPath("/cache"),
    )
    assert environment["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert environment["HTTPS_PROXY"] == "http://172.31.250.2:3128"
    assert environment["UV_CACHE_DIR"] == "/cache/uv"
    assert environment["UV_PROJECT_ENVIRONMENT"] == "/work/.venv"
    assert "OPENROUTER_API_KEY" not in environment and "leak" not in environment.values()
    assert "HTTPS_PROXY" not in setup_environment({})
    with pytest.raises(SetupError):
        setup_environment({"LOCAL_CHAT_EGRESS_PROXY": "socks5://x:1"})


@pytest.mark.posix
def test_the_setup_command_runs_in_work_and_is_killed_at_its_limit(tmp_path: Path) -> None:
    environment = setup_environment({}, work_root=tmp_path, cache_root=tmp_path / "cache")
    environment["HOME"] = str(tmp_path / "home")
    assert run_setup("touch .venv-made && exit 3", 30, environment, work_root=tmp_path) == 3
    assert (tmp_path / ".venv-made").exists()
    assert run_setup("sleep 30", 1, environment, work_root=tmp_path) == TIMEOUT_EXIT
