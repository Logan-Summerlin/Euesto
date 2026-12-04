"""The workspace snapshot and AGENTS.md the executor hands the gateway (``executor/snapshot.py``)."""

from __future__ import annotations

import os
from pathlib import Path

from executor.snapshot import MAX_AGENTS_MD_BYTES, agents_md, workspace_snapshot


def test_workspace_snapshot_is_bounded_and_deterministic(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src" / "pkg" / "deep").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "node_modules" / "dep").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[tool.ruff]\n[tool.pytest.ini_options]\n")
    (root / "package.json").write_text('{"scripts": {"test": "vitest", "lint": "eslint ."}}')
    (root / "pnpm-lock.yaml").write_text("")
    (root / "src" / "app.py").write_text("x = 1\n")
    (root / "src" / "pkg" / "deep" / "x.ts").write_text("export const x = 1\n")
    (root / "tests" / "test_app.py").write_text("def test(): pass\n")
    (root / "node_modules" / "dep" / "index.js").write_text("")
    (root / ".env").write_text("SECRET=1")

    first = workspace_snapshot(root)
    assert first == workspace_snapshot(root)
    assert first["file_count"] == 6
    assert {"path": "src", "type": "directory", "files": 2} in first["layout"]
    assert {"path": "src/pkg", "type": "directory", "files": 1} in first["layout"]
    assert not any(
        item["path"].startswith(("node_modules", ".env")) for item in first["layout"]
    )
    assert all(item["path"].count("/") <= 1 for item in first["layout"])
    assert first["checks"] == ["ruff check .", "pytest -q", "pnpm test", "pnpm run lint"]
    assert {"name": "Python", "files": 2} in first["languages"]
    assert "pyproject.toml" in first["manifests"]


def test_agents_md_is_bounded_and_never_followed_through_a_link(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("r" * (MAX_AGENTS_MD_BYTES + 10), encoding="utf-8")
    text, truncated = agents_md(tmp_path)
    assert truncated and len(text) == MAX_AGENTS_MD_BYTES
    linked = tmp_path / "linked"
    linked.mkdir()
    if os.name == "posix":
        (linked / "AGENTS.md").symlink_to(tmp_path / "AGENTS.md")
        assert agents_md(linked) == ("", False)
