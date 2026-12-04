"""Plain helper functions shared by tests (the test folders are not packages)."""

from __future__ import annotations

import asyncio
from dataclasses import fields
from pathlib import Path
from typing import Any

from executor.app import ExecutorService
from executor.config import ExecutorConfig
from shared.tools import ToolRequest, ToolResult
from src.workspace_broker import workspace_id

TOKEN = "t" * 43
# Every test rendezvous is bounded: pytest-timeout's thread method cannot interrupt a task
# parked on an event nobody sets, so an unbounded wait would wedge the tier instead of failing
# the test that stopped signalling (docs/TESTING.md, "Async test policy").
RENDEZVOUS_TIMEOUT_SECONDS = 5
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


def executor_service(
    tmp_path: Path, files: dict[str, str | bytes] | None = None, **config: object
) -> ExecutorService:
    """An executor over ``tmp_path/source`` holding ``files`` (relative path to text or bytes)."""
    source = tmp_path / "source"
    source.mkdir(parents=True, exist_ok=True)
    for relative, content in (files or {}).items():
        target = source / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    return ExecutorService(executor_config(source, **config))


def run_tool(
    service: ExecutorService,
    tool: str,
    arguments: dict[str, Any] | None = None,
    *,
    mode: str = "agent",
    request_id: str = "req",
) -> ToolResult:
    """Run one tool call through the executor's dispatcher."""
    request = ToolRequest(request_id, "run", tool, mode, arguments or {})  # type: ignore[arg-type]
    return asyncio.run(service.execute(request))
