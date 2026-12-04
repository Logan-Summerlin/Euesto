"""The publication worker hands the published manifest to the gateway before reporting done."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from src.workers import PublicationWorker


class FakeBroker:
    def __init__(self, _workspace_root: Path, _recovery_root: Path, **_options) -> None:
        pass

    def publish(self, _manifest, paths):
        assert paths == {"created.txt"}
        return SimpleNamespace(completed_paths=("created.txt",), checkpoint_id="checkpoint-1")


class FakeGateway:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.manifests: list[object] = []

    def mark_staging_published(self, manifest) -> dict:
        if self.error is not None:
            raise self.error
        self.manifests.append(manifest)
        return {"snapshot_id": "snapshot-2", "file_count": 1}


def _publish(monkeypatch, tmp_path: Path, gateway: FakeGateway) -> list[dict]:
    monkeypatch.setattr("src.workers.WorkspaceBroker", FakeBroker)
    manifest = SimpleNamespace(
        workspace_id="workspace-1", operations=(SimpleNamespace(path="created.txt"),)
    )
    completed: list[dict] = []
    failed: list[str] = []
    worker = PublicationWorker(
        manifest, tmp_path / "workspace", tmp_path / "recovery", reseed_client=gateway
    )
    worker.complete.connect(completed.append)
    worker.failed.connect(failed.append)
    worker.run()
    assert failed == []
    return completed


def test_publication_marks_the_manifest_published_before_completing(
    monkeypatch, tmp_path: Path
) -> None:
    gateway = FakeGateway()
    completed = _publish(monkeypatch, tmp_path, gateway)
    assert [manifest.workspace_id for manifest in gateway.manifests] == ["workspace-1"]
    assert completed == [
        {"completed_paths": ["created.txt"], "checkpoint_id": "checkpoint-1", "reseeded": True}
    ]


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("Published staging no longer matches the manifest: created.txt"),
        AttributeError("mark_staging_published is unavailable"),
    ],
    ids=["mismatch", "unavailable"],
)
def test_a_baseline_failure_is_reported_instead_of_claiming_clean(
    monkeypatch, tmp_path: Path, error: Exception
) -> None:
    completed = _publish(monkeypatch, tmp_path, FakeGateway(error))
    assert completed == [
        {
            "completed_paths": ["created.txt"],
            "checkpoint_id": "checkpoint-1",
            "reseeded": False,
            "reseed_error": f"Unexpected staging baseline error: {error}",
        }
    ]
