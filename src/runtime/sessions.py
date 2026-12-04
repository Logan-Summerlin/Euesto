"""Persistent staged sessions: the per-workspace volumes Docker keeps between runs."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path

from .images import RuntimeErrorMessage, _is_key

STAGED_SESSIONS_FILE = "staged-sessions.json"
DEFAULT_RETENTION_DAYS = 30
VOLUME_KINDS = ("work", "state", "cache")


def record_staged_session(
    data_dir: Path, key: str, workspace: Path, runner_target: str, *, now: float | None = None
) -> None:
    """Remember when a workspace's persistent staging was last used (for retention)."""
    sessions = _load_staged_sessions(data_dir)
    sessions[key] = {
        "workspace": str(workspace),
        "runner": runner_target,
        "last_used": time.time() if now is None else now,
    }
    _save_staged_sessions(data_dir, sessions)


def _save_staged_sessions(data_dir: Path, sessions: dict[str, dict]) -> None:
    _replace_text(
        data_dir / STAGED_SESSIONS_FILE, json.dumps(sessions, indent=1, sort_keys=True)
    )


def _replace_text(path: Path, text: str) -> None:
    """Write ``text`` beside ``path`` and swap it in, so a reader never sees a partial file."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _load_staged_sessions(data_dir: Path) -> dict[str, dict]:
    try:
        value = json.loads((data_dir / STAGED_SESSIONS_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        key: item for key, item in value.items() if isinstance(item, dict) and _is_key(str(key))
    }


def staged_sessions(
    docker: Callable[[list[str]], str],
    data_dir: Path,
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: float | None = None,
) -> list[dict[str, object]]:
    """Persistent staged sessions Docker holds, with size and age; stale ones are flagged.

    ``docker`` runs one Docker CLI command and returns its output.
    """
    names = docker(
        ["volume", "ls", "--filter", "label=io.euesto.kind=work", "--format", "{{.Name}}"]
    ).split()
    sizes: dict[str, str] = {}
    try:
        usage = json.loads(docker(["system", "df", "--verbose", "--format", "json"]) or "{}")
        for volume in usage.get("Volumes") or ():
            if isinstance(volume, dict):
                sizes[str(volume.get("Name"))] = str(volume.get("Size") or "")
    except (ValueError, RuntimeErrorMessage):
        pass
    records = _load_staged_sessions(data_dir)
    current = time.time() if now is None else now
    sessions: list[dict[str, object]] = []
    for name in names:
        key = name.removeprefix("euesto-work-")
        if not _is_key(key):
            continue
        record = records.get(key, {})
        last_used = record.get("last_used")
        age_days = (
            int((current - float(last_used)) // 86_400)
            if isinstance(last_used, int | float)
            else None
        )
        sessions.append(
            {
                "key": key,
                "workspace": str(record.get("workspace") or ""),
                "runner": str(record.get("runner") or ""),
                "size": sizes.get(name, ""),
                "age_days": age_days,
                "stale": age_days is None or age_days >= retention_days,
            }
        )
    return sorted(sessions, key=lambda item: (item["age_days"] is None, item["age_days"] or 0))


def remove_staged_session(
    docker: Callable[[list[str]], str], data_dir: Path, key: str, *, active_key: str | None
) -> None:
    """Delete a workspace's staging, state, and cache volumes (Discard session)."""
    if not _is_key(key):
        raise RuntimeErrorMessage("That staged session is not valid.")
    if key == active_key:
        raise RuntimeErrorMessage(
            "Close or switch away from this workspace before removing its staged session."
        )
    docker(["volume", "rm", "--force", *(f"euesto-{kind}-{key}" for kind in VOLUME_KINDS)])
    sessions = _load_staged_sessions(data_dir)
    if sessions.pop(key, None) is not None:
        _save_staged_sessions(data_dir, sessions)
