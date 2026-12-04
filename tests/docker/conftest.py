"""Shared by the live container checks: when they can run, and how they run a command."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ["docker", "compose", "--file", str(ROOT / "docker" / "compose.yaml")]
WORKSPACE_KEY = "c1c1c1c1c1c1"


def _available() -> bool:
    """Docker and the disposable fixtures from ``scripts/docker-fixtures.sh`` are present."""
    return bool(
        shutil.which("docker")
        and os.environ.get("LOCAL_CHAT_SECRETS_DIR")
        and os.environ.get("LOCAL_CHAT_WORKSPACE")
    )


def _env(**extra: str) -> dict[str, str]:
    return {
        **os.environ,
        "LOCAL_CHAT_WORKSPACE_ID": os.environ.get("LOCAL_CHAT_WORKSPACE_ID", "ci-workspace"),
        "LOCAL_CHAT_WORKSPACE_KEY": WORKSPACE_KEY,
        # The fixture workspace holds a handful of files, and a hosted CI runner has far less
        # free space than the production 8 GB work capacity: with the default `coding` profile
        # the executor exits at seed time ("Configured work capacity exceeds the actual /work
        # capacity") and the whole agent profile never becomes healthy. The `small` profile's
        # 512 MB staging and checkpoint limits need 2 GB, which every runner has.
        "LOCAL_CHAT_EXECUTOR_PROFILE": "small",
        "LOCAL_CHAT_WORK_CAPACITY_BYTES": "3000000000",
        **extra,
    }


def _run(
    arguments: list[str],
    *,
    check: bool = True,
    timeout: int = 900,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        arguments,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=env or _env(),
        input=stdin,
    )
