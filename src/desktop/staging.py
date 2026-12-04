"""Staged-change review, discard, rebase, declared checks, and the leave guard.

Staging persists across sessions (plan 2.4), so this service also publishes staged work
kept from an earlier session, rebases staging onto host changes, resolves conflicts, and
guards closing the app or switching workspace so staged work is never lost silently (0.6).
The review pane (4.4) lists each staged change with its diff and risk flags (4.3); the user
publishes all of it or a selected subset, and the rest stays staged. Declared checks (3.4)
run from the pane against the current staged snapshot.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QTimer, Slot

from shared.publication_risk import (
    FLAG_LABELS,
    classify_manifest,
    needs_confirmation,
    review_order,
)
from shared.tools import PublishManifest

from ..approval_display import (
    describe_rebase,
    describe_staged_changes,
    file_mode,
    staged_conflicts,
)
from ..gateway_client import GatewayClient
from ..settings import app_data_dir
from ..workers import CallWorker, PublicationWorker, staging_worker, track
from .publication import PublicationMixin

if TYPE_CHECKING:
    from ..qml_backend import DesktopBridge


class StagingPublicationService(PublicationMixin, QObject):
    """Staged-change review and discard, and reviewed, batched publication to the host.

    The publication half lives in ``publication.py``; this class owns the state of both.
    """

    def __init__(self, host: DesktopBridge, *, recovery_root: Callable[[], Path] | None = None):
        super().__init__(host)
        self.host = host
        self._recovery_root = recovery_root or (lambda: app_data_dir() / "recovery")
        self.publication_worker: PublicationWorker | None = None
        # Discard, inspection, publishing kept work, rebasing, or checking staging before
        # leaving the workspace: one staging request at a time.
        self.action_worker: CallWorker | None = None
        self._pending_leave: Callable[[], None] | None = None
        # Open drift conflicts from the latest inspection or rebase, shown for resolution.
        self.conflicts: list[dict[str, Any]] = []
        # Multi-batch publication: the batch in flight and the next batch awaiting its turn.
        self.active_publication: tuple[PublishManifest, bool] | None = None
        self.next_publication: tuple[PublishManifest, bool, GatewayClient | None] | None = None
        self._continuation_clients: dict[str, GatewayClient] = {}
        # The review pane: the latest review, the selected paths, and the running check.
        self.review_data: dict[str, Any] | None = None
        self.review_selection: set[str] = set()
        self.review_worker: CallWorker | None = None
        self.check_worker: CallWorker | None = None
        self.running_check = ""
        # The path selection of the partial publication in flight; later batches keep it.
        self.publication_paths: tuple[str, ...] | None = None

    @property
    def busy(self) -> bool:
        return any((self.publication_worker, self.action_worker, self.check_worker))

    def request_discard(self) -> None:
        workspace = self.host.runtime.workspace_path
        if self.host.generation.running or self.action_worker or not workspace:
            return
        self.host.confirm(
            f"discard-staging:{workspace}",
            "Discard staged changes?",
            "This deletes the private staged copy and reseeds it from the selected source workspace. "
            "It does not change host files, but staged edits will be lost.",
            self._discard,
        )

    def _discard(self, then: Callable[[], None] | None = None) -> None:
        self._start_action(
            "discard",
            "Discarding staged changes and reseeding workspace…",
            lambda result: self._on_discarded(result, then),
            lambda message: self.host.errorRequested.emit("Could not discard staging", message),
        )

    def _on_discarded(
        self, result: dict[str, Any], then: Callable[[], None] | None = None
    ) -> None:
        self.host.set_status(
            "Staging reseeded"
            + (f" · {int(result.get('file_count') or 0):,} files" if result else "")
        )
        if then is not None:
            QTimer.singleShot(0, then)

    def review(self) -> None:
        if self.host.generation.running or self.busy or not self.host.runtime.workspace_path:
            return
        self._start_action(
            "inspect",
            "Reviewing staged changes…",
            self._on_inspected,
            lambda message: self.host.errorRequested.emit("Could not review staging", message),
        )

    def _on_inspected(self, result: dict[str, Any]) -> None:
        self.host.infoRequested.emit("Staged workspace review", describe_staged_changes(result))
        self.host.set_status("Staging reviewed")
        self._set_conflicts(staged_conflicts(result))

    # -- persistent staging: publish kept work, rebase, resolve conflicts (plan 2.4) -----

    def _client(self) -> GatewayClient | None:
        connection = self.host.runtime.connection()
        if not connection or not self.host.runtime.workspace_path:
            self.host.errorRequested.emit(
                "Workspace runtime required", "Select a ready workspace first."
            )
            return None
        return GatewayClient(connection)

    def _start_action(
        self,
        action: str,
        status: str,
        on_complete: Callable[[dict[str, Any]], None],
        on_failed: Callable[[str], None],
        resolutions: dict[str, list[str]] | None = None,
        *,
        paths: tuple[str, ...] | None = None,
    ) -> bool:
        if self.host.generation.running or self.busy:
            self.host.set_status("Wait for the active run or staging request to finish…")
            return False
        client = self._client()
        if client is None:
            return False
        worker = staging_worker(
            client, self.host.runtime.identity(), action, resolutions, paths=paths
        )
        worker.complete.connect(on_complete)
        worker.failed.connect(on_failed)
        track(self, "action_worker", worker, after=self.host.stateChanged.emit)
        self.host.set_status(status)
        self.host.stateChanged.emit()
        worker.start()
        return True

    def publish_staged(self, paths: tuple[str, ...] | None = None) -> None:
        """Review and publish staged work, or only ``paths`` (partial publication, 4.4)."""
        self.publication_paths = tuple(paths) if paths else None
        self._start_action(
            "publish",
            "Preparing staged changes for review…",
            self._on_staged_publication,
            lambda message: self.host.errorRequested.emit(
                "Could not prepare publication", message
            ),
            paths=self.publication_paths,
        )

    def _on_staged_publication(self, result: dict[str, Any]) -> None:
        try:
            manifest = PublishManifest.from_dict(result.get("manifest"))  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            self.host.errorRequested.emit("Publication blocked", str(exc))
            return
        if not manifest.operations:
            self.host.set_status("Nothing to publish: staging matches the workspace")
            return
        self.host.set_status("Review the staged changes to publish")
        self.confirm_publication(
            manifest, f"publish-staged:{manifest.publication_id}:{manifest.batch_index}"
        )

    def rebase(self, resolutions: dict[str, list[str]] | None = None) -> None:
        """Bring host changes into staging; ``resolutions`` settles named conflicts."""
        self._start_action(
            "rebase",
            "Bringing host changes into staging…",
            self._on_rebased,
            lambda message: self.host.errorRequested.emit("Could not rebase staging", message),
            resolutions,
        )

    def resolve_conflict(self, path: str, choice: str) -> None:
        """Settle one conflict: ``keep_staged`` keeps the agent's version, ``take_host`` the host's."""
        if choice not in {"keep_staged", "take_host"} or not path:
            self.host.errorRequested.emit(
                "Invalid conflict resolution",
                "Choose to keep the staged or take the host file.",
            )
            return
        self.rebase({choice: [path]})

    def _on_rebased(self, result: dict[str, Any]) -> None:
        self.host.set_status(describe_rebase(result))
        self._set_conflicts(
            staged_conflicts({"data": {"conflicts": result.get("open_conflicts")}})
        )

    def _set_conflicts(self, conflicts: list[dict[str, Any]]) -> None:
        if conflicts != self.conflicts:
            self.conflicts = conflicts
            self.host.conflictsChanged.emit()

    # -- review pane, partial publication, and declared checks (plan 4.4, 3.4) ---------

    def open_review(self) -> None:
        """Load the staged changes with per-file diffs and declared check results."""
        if self.review_worker or not self.host.runtime.workspace_path:
            return
        client = self._client()
        if client is None:
            return
        worker = staging_worker(client, self.host.runtime.identity(), "review")
        worker.complete.connect(self._on_reviewed)
        worker.failed.connect(
            lambda message: self.host.errorRequested.emit("Could not review staging", message)
        )
        track(self, "review_worker", worker)
        self.host.set_status("Loading staged changes for review…")
        worker.start()

    @Slot(object)
    def _on_reviewed(self, result: dict[str, Any]) -> None:
        previous = self.review_data
        self.review_data = result
        paths = {str(item.get("path")) for item in result.get("changes") or () if item}
        if previous is None:
            self.review_selection = set(paths)
        else:
            # Keep the user's choices; select files that are new since the last review.
            known = {str(item.get("path")) for item in previous.get("changes") or () if item}
            self.review_selection = (self.review_selection & paths) | (paths - known)
        self.host.set_status(str(result.get("summary") or "Staged changes loaded"))
        self.host.reviewChanged.emit()

    def close_review(self) -> None:
        self.review_data = None
        self.review_selection = set()
        self.host.reviewChanged.emit()

    def set_review_selected(self, path: str, selected: bool) -> None:
        if selected:
            self.review_selection.add(path)
        else:
            self.review_selection.discard(path)
        self.host.reviewChanged.emit()

    def set_review_all(self, selected: bool) -> None:
        changes = (self.review_data or {}).get("changes") or ()
        self.review_selection = (
            {str(item.get("path")) for item in changes if isinstance(item, dict)}
            if selected
            else set()
        )
        self.host.reviewChanged.emit()

    def publish_selection(self) -> None:
        """Publish the selected files only; unselected changes stay staged (4.4)."""
        changes = (self.review_data or {}).get("changes") or ()
        all_paths = {str(item.get("path")) for item in changes if isinstance(item, dict)}
        selected = tuple(sorted(self.review_selection & all_paths))
        if not selected:
            self.host.set_status("Select at least one file to publish")
            return
        partial = set(selected) != all_paths or bool((self.review_data or {}).get("truncated"))
        self.publish_staged(selected if partial else None)

    def run_check(self, name: str) -> None:
        """Run one declared check in the runner against the current staged snapshot (3.4)."""
        if self.check_worker or self.host.generation.running or self.publishing:
            self.host.set_status("Wait for the active run or check to finish…")
            return
        client = self._client()
        if client is None:
            return
        worker = staging_worker(client, self.host.runtime.identity(), "check", check=name)
        track(self, "check_worker", worker, after=self._on_check_finished)
        self.running_check = name
        worker.complete.connect(self._on_check_complete)
        worker.failed.connect(
            lambda message: self.host.errorRequested.emit(
                f"Check {name} failed to run", message
            )
        )
        self.host.set_status(f"Running check {name} against the staged snapshot…")
        self.host.stateChanged.emit()
        self.host.reviewChanged.emit()
        worker.start()

    @Slot(object)
    def _on_check_complete(self, result: dict[str, Any]) -> None:
        self.host.set_status(f"Check {result.get('name', '')}: {result.get('outcome', 'done')}")

    def _on_check_finished(self) -> None:
        self.running_check = ""
        self.host.stateChanged.emit()
        self.host.reviewChanged.emit()
        if self.review_data is not None:
            QTimer.singleShot(0, self.open_review)

    def review_view(self) -> dict[str, Any]:
        """The review pane for QML: flagged files first, each with its diff and selection."""
        data = self.review_data
        if data is None:
            return {"open": False}
        changes = [item for item in data.get("changes") or () if isinstance(item, dict)]
        operations = [
            {
                "path": item.get("path"),
                "operation": item.get("operation"),
                "base_mode": file_mode(item.get("base_mode")),
                "staged_mode": file_mode(item.get("staged_mode")),
                "content": None,
            }
            for item in changes
        ]
        flags = classify_manifest(operations)
        diffs = {
            str(item.get("path")): item
            for item in data.get("diffs") or ()
            if isinstance(item, dict)
        }
        by_path = {str(item.get("path")): item for item in changes}
        files = []
        for path in review_order(flags):
            item = by_path[path]
            diff = diffs.get(path, {})
            text = str(diff.get("text") or "")
            if not text and diff.get("kind") and diff.get("kind") != "text":
                text = f"({diff.get('kind')})"
            files.append(
                {
                    "path": path,
                    "operation": str(item.get("operation") or ""),
                    "flags": [FLAG_LABELS[flag] for flag in flags.get(path, ())],
                    "confirm": needs_confirmation({path: flags.get(path, ())}),
                    "selected": path in self.review_selection,
                    "diff": text[:20_000],
                    "added": int(diff.get("added_lines") or 0),
                    "removed": int(diff.get("removed_lines") or 0),
                }
            )
        required = set(self.host.policy.effective().verify_before_publish)
        checks = [
            {
                "name": str(item.get("name") or ""),
                "command": str(item.get("command") or ""),
                "status": str(item.get("status") or "not_run"),
                "current": bool(item.get("current")),
                "required": str(item.get("name") or "") in required,
                "running": item.get("name") == self.running_check,
                "output": str((item.get("result") or {}).get("output") or "")[-4_000:]
                if isinstance(item.get("result"), dict)
                else "",
            }
            for item in data.get("checks") or ()
            if isinstance(item, dict)
        ]
        return {
            "open": True,
            "summary": str(data.get("summary") or ""),
            "files": files,
            "selectedCount": len(self.review_selection & set(by_path)),
            "truncated": bool(data.get("truncated")),
            "neverPublish": [str(item) for item in data.get("never_publish") or ()][:50],
            "checks": checks,
            "fingerprint": str(data.get("fingerprint") or "")[:12],
        }

    # -- leaving a workspace (plan 0.6) ------------------------------------------------

    def guard_leave(self, proceed: Callable[[], None], *, closing: bool) -> None:
        """Run ``proceed`` once staged work is safe: clean, or the user chose what to do.

        Staging persists in its workspace's volumes, so *Keep for later* simply proceeds; the
        next session for the same workspace resumes it.
        """
        connection = self.host.runtime.connection()
        if (
            not connection
            or not self.host.runtime.workspace_path
            or not self.host.runtime.workspace_ready()
            or self.busy
        ):
            proceed()
            return
        self._pending_leave = proceed
        worker = staging_worker(
            GatewayClient(connection), self.host.runtime.identity(), "inspect"
        )
        worker.complete.connect(lambda result: self._on_leave_inspected(result, closing))
        worker.failed.connect(lambda _message: self.resolve_leave("keep"))
        track(self, "action_worker", worker, after=self.host.stateChanged.emit)
        self.host.set_status("Checking staged changes…")
        worker.start()

    def _on_leave_inspected(self, result: dict[str, Any], closing: bool) -> None:
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        if not data.get("unpublished_changes"):
            self.resolve_leave("keep")
            return
        title = (
            "Close with unpublished staged changes?"
            if closing
            else ("Switch workspace with unpublished staged changes?")
        )
        body = (
            describe_staged_changes(result)
            + "\n\nReview and publish writes them to the workspace after you approve each "
            "file; Discard deletes them; Keep for later leaves them staged for the next "
            "session with this workspace."
        )
        self.host.leaveRequested.emit(title, body)

    def resolve_leave(self, choice: str) -> None:
        proceed, self._pending_leave = self._pending_leave, None
        if proceed is None:
            return
        if choice == "keep":
            QTimer.singleShot(0, proceed)
        elif choice == "discard":
            QTimer.singleShot(0, lambda: self._discard(then=proceed))
        elif choice == "publish":
            # Publication is reviewed; leaving waits for the user to close or switch again.
            QTimer.singleShot(0, self.publish_staged)
        else:
            self.host.set_status("Kept the workspace open")
