"""Plain helper functions shared by tests (the test folders are not packages)."""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path

from executor.config import ExecutorConfig
from src.workspace_broker import workspace_id

TOKEN = "t" * 43
# The executor's default limits, in the keyword form its dispatcher passes to each tool.
DEFAULT_LIMITS = {
    item.name: item.default for item in fields(ExecutorConfig) if item.name.startswith("max_")
}
CHECKPOINT_LIMITS = {
    "max_checkpoint_files": DEFAULT_LIMITS["max_staged_files"],
    "max_checkpoint_bytes": DEFAULT_LIMITS["max_checkpoint_bytes"],
}
BASH_LIMITS = {
    "max_command_bytes": ExecutorConfig.HARD_CEILINGS["max_command_bytes"],
    "max_stdin_bytes": ExecutorConfig.HARD_CEILINGS["max_bash_stdin_bytes"],
}
SEARCH_LIMITS = {"max_seconds": DEFAULT_LIMITS["max_search_seconds"]}


def executor_config(source: Path, **overrides: object) -> ExecutorConfig:
    """An executor for ``source`` (created if missing) with its staging root and socket beside it."""
    source.mkdir(parents=True, exist_ok=True)
    values: dict[str, object] = {
        "source_root": source,
        "work_root": source.parent / "work",
        "socket_path": source.parent / "executor.sock",
        "token": TOKEN,
        "workspace_id": workspace_id(source),
    }
    return ExecutorConfig(**{**values, **overrides})  # type: ignore[arg-type]
