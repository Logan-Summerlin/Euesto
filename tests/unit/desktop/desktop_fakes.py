"""Fakes shared by the desktop service tests: a recorded signal and the bridge as services see it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from PySide6.QtCore import QObject

from shared.policy import WorkspacePolicy


class Recorder:
    """Stands in for a Qt signal: records each emit."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def emit(self, *args: Any) -> None:
        self.calls.append(args)

    def connect(self, *_args: Any) -> None:
        return None

    def __len__(self) -> int:
        return len(self.calls)


class FakeHost(QObject):
    """The desktop bridge as the services see it: recorded signals and no-op collaborators."""

    SIGNALS = (
        "stateChanged",
        "settingsChanged",
        "conversationsChanged",
        "transcriptChanged",
        "modelsChanged",
        "permissionsChanged",
        "commandsChanged",
        "skillsChanged",
        "presetsChanged",
        "focusComposerRequested",
        "infoRequested",
        "errorRequested",
        "approvalRequested",
        "runtimeSetupStarted",
        "runtimeSetupFinished",
        "meterChanged",
        "conflictsChanged",
        "leaveRequested",
        "policyChanged",
        "reviewChanged",
    )

    def __init__(self) -> None:
        super().__init__()
        for name in self.SIGNALS:
            setattr(self, name, Recorder())
        self.status_text = "Ready"
        self.statuses: list[str] = []
        self.confirmations: dict[str, tuple[str, str, Any, Any]] = {}
        self.model_reloads = 0
        self.permission_loads = 0
        self.runtime: Any = SimpleNamespace(
            workspace_path="",
            network_mode="none",
            gateway_token="",
            connection=lambda: None,
            identity=lambda: "workspace",
            has_capability=lambda _name: False,
            workspace_ready=lambda: False,
            show_status=lambda: None,
        )
        self.settings: Any = SimpleNamespace(
            reload_skills=lambda: None,
            refresh_catalog_if_stale=lambda: None,
            catalog=SimpleNamespace(models=lambda: []),
            catalog_autorefresh_attempted=False,
        )
        noop = lambda *_args, **_kwargs: None  # noqa: E731
        self.history: Any = SimpleNamespace(
            refresh_transcript=noop,
            schedule_transcript_refresh=noop,
            new_conversation=noop,
            fork=noop,
            compact_context=noop,
            inspect_context=noop,
            show_usage=noop,
        )
        self.generation: Any = SimpleNamespace(
            running=False,
            live_events=[],
            live_text="",
            auto_mode=False,
            stop_auto=lambda: None,
            reset_for_workspace_change=lambda: None,
            continue_queued_input=lambda: None,
        )
        self.staging: Any = SimpleNamespace(busy=False, publishing=False)
        self.policy: Any = SimpleNamespace(
            effective=lambda: WorkspacePolicy(),
            refresh=noop,
            allows_registries=lambda: False,
            runtime_settings=lambda base, network_mode: base,
            offer_setup=noop,
        )

    def set_status(self, text: str) -> None:
        self.status_text = text
        self.statuses.append(text)

    def confirm(self, token, title, body, on_accept, on_decline=None) -> None:
        self.confirmations[token] = (title, body, on_accept, on_decline)

    def accept(self, token: str) -> None:
        self.confirmations.pop(token)[2]()

    def reload_models(self) -> None:
        self.model_reloads += 1

    def loadPermissionRules(self) -> None:
        self.permission_loads += 1
