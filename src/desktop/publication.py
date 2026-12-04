"""Reviewed, batched publication of staged work to the host.

Every publication is an exact, hash-checked manifest applied by the desktop broker. A
multi-batch publication keeps the batch in flight and the next batch awaiting approval;
Auto sessions continue automatically, everything else is confirmed batch by batch. Auto
never publishes a batch that changes host-executable files, dependencies, or the workspace
policy without explicit confirmation, nor before the policy's required checks pass.
"""

from __future__ import annotations

import stat
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QTimer, Slot

from shared.publication_risk import classify_manifest, needs_confirmation
from shared.tools import PublishManifest

from ..approval_display import publication_summary
from ..gateway_client import GatewayClient
from ..workers import PublicationWorker, track
from ..workspace_broker import BrokerError

if TYPE_CHECKING:
    from ..qml_backend import DesktopBridge


class PublicationMixin:
    """The batch chain and its confirm/publish cycle, composed into the staging service."""

    host: DesktopBridge
    publication_worker: PublicationWorker | None
    active_publication: tuple[PublishManifest, bool] | None
    next_publication: tuple[PublishManifest, bool, GatewayClient | None] | None
    publication_paths: tuple[str, ...] | None
    review_data: dict[str, Any] | None
    _continuation_clients: dict[str, GatewayClient]
    _recovery_root: Callable[[], Path]
    open_review: Callable[[], None]

    @property
    def publishing(self) -> bool:
        return self.publication_worker is not None

    def handle_manifest(
        self, payload: object, *, token: str, auto: bool, auto_authorized: bool
    ) -> None:
        """Publish or ask to publish a manifest announced by an agent run."""
        try:
            manifest = PublishManifest.from_dict(payload)  # type: ignore[arg-type]
            if auto:
                if not auto_authorized:
                    raise ValueError(
                        "Auto publication is not authorized by this desktop session"
                    )
                self.start_publication(manifest, auto=True)
            else:
                self.confirm_publication(manifest, token)
        except (TypeError, ValueError) as exc:
            self.host.generation.stop_auto()
            self.host.errorRequested.emit("Publication blocked", str(exc))

    def start_publication(
        self, value: object, *, auto: bool, client: GatewayClient | None = None
    ) -> None:
        try:
            manifest = (
                value
                if isinstance(value, PublishManifest)
                else PublishManifest.from_dict(value)
            )  # type: ignore[arg-type]
            workspace = self.host.runtime.workspace_path
            if not workspace:
                raise BrokerError("Select the workspace that produced this manifest first")
            if self.publication_worker:
                raise BrokerError("Another publication is already running")
            if client is None:
                connection = self.host.runtime.connection()
                client = GatewayClient(connection) if connection else None
            if auto and client is None:
                raise BrokerError("Auto publication requires the local gateway")
            if auto and needs_confirmation(self.risk_flags(manifest)):
                # D5: Auto stops at host-executable, dependency, and policy changes.
                self.host.set_status(
                    "Auto paused: this batch changes files that need your confirmation"
                )
                self.confirm_publication(
                    manifest,
                    f"publish-flagged:{manifest.publication_id}:{manifest.batch_index}",
                    detail="Auto stopped here because this batch changes files the host runs, "
                    "dependencies, or the workspace policy. ",
                    client=client,
                )
                return
            policy = self.host.policy.effective()
            worker = PublicationWorker(
                manifest,
                Path(workspace),
                self._recovery_root(),
                reseed_client=client,
                paths=self.publication_paths,
                required_checks=policy.verify_before_publish if auto else (),
                never_publish=policy.never_publish,
            )
            track(self, "publication_worker", worker, after=self._on_publication_finished)
            self.active_publication = (manifest, auto)
            worker.complete.connect(self._on_publication_complete)
            worker.failed.connect(self._on_publication_failed)
            position = (
                f" (batch {manifest.batch_index} of {manifest.batch_count})"
                if manifest.batch_count > 1
                else ""
            )
            self.host.set_status(f"Publishing validated staged changes{position}…")
            worker.start()
        except (BrokerError, OSError, TypeError, ValueError) as exc:
            if auto:
                self.host.generation.stop_auto()
            self.host.errorRequested.emit("Publication blocked", str(exc))

    def confirm_publication(
        self,
        manifest: PublishManifest,
        token: str,
        *,
        detail: str = "",
        client: GatewayClient | None = None,
    ) -> None:
        if client is not None:
            self._continuation_clients[manifest.manifest_id] = client
        if manifest.batch_count > 1:
            title = f"Publish batch {manifest.batch_index} of {manifest.batch_count}?"
            body = (
                f"{detail}This batch contains {len(manifest.operations)} file operation(s). Large changesets are "
                "published as separately approved, hash-checked batches; each batch is written all-or-nothing."
            )
        else:
            title = "Publish staged changes to the host?"
            body = (
                f"{detail}The approved staging checkpoint contains {len(manifest.operations)} file operation(s). "
                "Confirm to write the exact, hash-checked manifest to the selected workspace."
            )
        body += "\n\n" + publication_summary(manifest.to_dict(), base_reader=self.base_reader())
        required = self.host.policy.effective().verify_before_publish
        if required:
            body += (
                "\n\nThe workspace policy requires these checks before publishing: "
                + ", ".join(required)
                + ". Run them from the review pane; Auto does not publish until they pass."
            )

        def accept() -> None:
            client = self._continuation_clients.pop(manifest.manifest_id, None)
            self.start_publication(manifest, auto=False, client=client)

        self.host.confirm(token, title, body, accept)

    @Slot(dict)
    def _on_publication_complete(self, result: dict[str, Any]) -> None:
        completed = result.get("completed_paths") or ()
        checkpoint = str(result.get("checkpoint_id") or "")
        batch = (
            f" (batch {result['batch_index']} of {result['batch_count']})"
            if int(result.get("batch_count") or 1) > 1
            else ""
        )
        self.host.set_status(
            f"Published {len(completed)} file(s){batch}; checkpoint {checkpoint[:8]}"
        )
        if result.get("reseed_error"):
            self.host.generation.stop_auto()
            progress = f" {result['progress']}" if result.get("progress") else ""
            self.host.errorRequested.emit(
                "Published, but Auto stopped",
                "Host files were updated, but staging could not be reseeded: "
                + str(result["reseed_error"])
                + progress,
            )
        elif result.get("next_batch_error"):
            self.host.generation.stop_auto()
            self.host.errorRequested.emit(
                "Publication paused",
                f"Batch {result.get('batch_index')} was published, but the next batch could not be prepared: "
                f"{result['next_batch_error']} {result.get('progress') or ''}".strip(),
            )
        elif result.get("next_manifest"):
            try:
                following = PublishManifest.from_dict(result["next_manifest"])
            except (TypeError, ValueError) as exc:
                self.host.generation.stop_auto()
                self.host.errorRequested.emit("Publication blocked", str(exc))
            else:
                auto = bool(
                    self.active_publication
                    and self.active_publication[1]
                    and self.host.generation.auto_mode
                )
                client = (
                    self.publication_worker.continuation_client
                    if self.publication_worker
                    else None
                )
                self.next_publication = (following, auto, client)
        self.host.stateChanged.emit()

    @Slot(str)
    def _on_publication_failed(self, message: str) -> None:
        self.host.generation.stop_auto()
        self.host.errorRequested.emit("Publication blocked", message)
        active = self.active_publication
        if active and active[0].batch_count > 1:
            # The failed batch was rolled back on the host; earlier batches stay published.
            # Offer to retry the same reviewed batch, which resumes the remainder.
            manifest = active[0]
            self.confirm_publication(
                manifest,
                f"publish-retry:{manifest.publication_id}:{manifest.batch_index}",
                detail=f"Batch {manifest.batch_index} of {manifest.batch_count} failed and was rolled back. ",
            )

    def _on_publication_finished(self) -> None:
        self.active_publication = None
        self.host.stateChanged.emit()
        queued, self.next_publication = self.next_publication, None
        if queued is None:
            self.publication_paths = None
            # A published policy change only takes effect once confirmed (4.6).
            self.host.policy.refresh()
            # A published manifest or lockfile change offers setup again (5.1).
            self.host.policy.offer_setup()
            if self.review_data is not None:
                QTimer.singleShot(0, self.open_review)
        if queued is not None:
            manifest, auto, client = queued
            if auto:
                self.start_publication(manifest, auto=True, client=client)
            else:
                if client is not None:
                    self._continuation_clients[manifest.manifest_id] = client
                self.confirm_publication(
                    manifest,
                    f"publish:{manifest.publication_id}:{manifest.batch_index}",
                    detail=f"Batch {manifest.batch_index - 1} of {manifest.batch_count} is published. ",
                )
            return
        if not self.host.generation.running:
            self.host.generation.continue_queued_input()

    def base_reader(self) -> Callable[[str], str | None]:
        """Read a host file's current text (bounded, never through a link) so risk flags can
        tell a dependency change from a package-script change."""
        root = Path(self.host.runtime.workspace_path or ".")

        def read(path: str) -> str | None:
            target = root / path
            try:
                info = target.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > 1_000_000:
                    return None
                return target.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                return None

        return read

    def risk_flags(self, manifest: PublishManifest) -> dict[str, tuple[str, ...]]:
        return classify_manifest(
            manifest.to_dict()["operations"], base_reader=self.base_reader()
        )
