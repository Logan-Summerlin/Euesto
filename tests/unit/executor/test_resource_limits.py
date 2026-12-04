"""Executor resource limits: checkpoint space and staging capacity."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from executor.checkpoints import create_checkpoint
from executor.errors import ExecutorToolError
from executor.staging import seed_staging
from tests.helpers import executor_config


def test_checkpoint_budget_is_checked_against_free_space_and_temp_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "file.txt").write_bytes(b"x" * 100)
    monkeypatch.setattr(
        "executor.checkpoints.shutil.disk_usage",
        lambda _path: SimpleNamespace(free=1_000_000_100),
    )
    with pytest.raises(ExecutorToolError, match="free space on the state volume"):
        create_checkpoint(work, max_total_bytes=100, max_files=300_000)


def test_checkpoint_fails_when_current_staging_exceeds_checkpoint_budget(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "file.txt").write_bytes(b"x" * 10)
    with pytest.raises(ExecutorToolError, match="too large"):
        create_checkpoint(work, max_total_bytes=9, max_files=300_000)


def test_seeding_refuses_a_source_over_the_staging_limits(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "large.txt").write_bytes(b"x" * 20)
    config = executor_config(source, max_staging_bytes=10, max_checkpoint_bytes=10)
    with pytest.raises(RuntimeError, match="staging limits"):
        seed_staging(config)
