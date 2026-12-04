"""The approved dependency setup phase, its mounts and egress overlays, and the proxy audit."""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal

from shared.policy import (
    SETUP_OUTPUT_DIRECTORIES,
    setup_manifests,
)

from .docker import _redact_output, compose_base_args, compose_path, run_docker
from .images import RuntimeErrorMessage
from .sessions import _replace_text

EGRESS_OVERLAY = "compose.egress.yaml"
SETUP_OVERLAY = "compose.setup.yaml"
SETUP_MOUNTS_FILE = "setup-mounts.json"
# Proxy audit lines kept from setup runs and registry sessions (docs/EGRESS.md, "Audit log").
AUDIT_FILE = "egress-audit.jsonl"
MAX_AUDIT_ENTRIES = 2_000
AUDIT_FIELDS = (
    "event",
    "reason",
    "method",
    "host",
    "port",
    "client",
    "timestamp",
    "duration_seconds",
    "bytes_up",
    "bytes_down",
)
MAX_SETUP_OUTPUT_CHARS = 16_000
# Extra time a setup run gets beyond its own limit, to start the proxy and the container.
SETUP_START_SECONDS = 180


@dataclass(frozen=True, slots=True)
class ComposeSession:
    """How the running runtime was started, so later commands (setup, audit) address it."""

    docker: Path
    bundle: Path
    environment: dict[str, str]
    overlays: tuple[Path, ...]
    network_mode: str = "none"

    @property
    def compose_file(self) -> Path:
        return compose_path(self.bundle)

    def run(
        self,
        arguments: list[str],
        *,
        timeout: float,
        overlays: tuple[Path, ...] | None = None,
        environment: dict[str, str] | None = None,
        stop_event: threading.Event | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> tuple[int, str]:
        """Run ``docker compose`` against this runtime, with its own overlays and environment
        unless others are given."""
        return run_docker(
            self.docker,
            [
                *compose_base_args(
                    self.compose_file, overlays=self.overlays if overlays is None else overlays
                ),
                *arguments,
            ],
            cwd=self.bundle,
            environment=self.environment if environment is None else environment,
            timeout=timeout,
            stop_event=stop_event or threading.Event(),
            on_line=on_line,
        )

    def collect_audit(
        self,
        data_dir: Path,
        *,
        timeout: float,
        overlays: tuple[Path, ...] | None = None,
        environment: dict[str, str] | None = None,
    ) -> None:
        """Keep the live egress proxy's decisions in the audit log before the proxy goes."""
        with contextlib.suppress(RuntimeErrorMessage, OSError):
            code, logs = self.run(
                ["--profile", "agent", "logs", "--no-color", "egress-proxy"],
                timeout=timeout,
                overlays=overlays,
                environment=environment,
            )
            if not code:
                append_audit(data_dir, parse_audit_lines(logs))


def egress_overlays(bundle: Path, *, network_mode: str) -> tuple[Path, ...]:
    """Compose overlays for the agent phase's network mode (plan 5.3).

    ``none`` (the default) adds nothing, so the runner keeps ``network_mode: none``.
    ``registries`` adds ``docker/compose.egress.yaml``: the runner joins the internal network
    whose only other member is the allowlisted proxy. Release builds pull the digest-pinned
    proxy image from their manifest; developer builds build it.
    """
    if network_mode == "none":
        return ()
    if network_mode != "registries":
        raise RuntimeErrorMessage("The network mode must be none or registries.")
    overlay = bundle / "docker" / EGRESS_OVERLAY
    if not overlay.is_file():
        raise RuntimeErrorMessage("The allowlisted egress Compose overlay is missing.")
    return (overlay,)


def setup_mounts(workspace: Path, *, isolated: bool) -> dict[str, object]:
    """The generated Compose overlay that gives the setup container its ``/work``.

    Full setup mounts the whole staging volume. Isolated setup mounts a private ``/work``
    holding only the host's dependency manifests and lockfiles (read-only) and the staging
    volume's ``.venv`` and ``node_modules`` directories, so install scripts never see the
    source tree while the network is open.
    """
    if not isolated:
        volumes: list[dict[str, object]] = [
            {"type": "volume", "source": "work", "target": "/work"}
        ]
        return {"services": {"setup": {"volumes": volumes}}}
    volumes = [
        {
            "type": "bind",
            "source": str(workspace / name),
            "target": f"/work/{name}",
            "read_only": True,
        }
        for name in setup_manifests(workspace)
    ]
    volumes.extend(
        {
            "type": "volume",
            "source": "work",
            "target": f"/work/{directory}",
            "volume": {"subpath": directory},
        }
        for directory in SETUP_OUTPUT_DIRECTORIES
    )
    return {
        "services": {
            "setup": {
                "tmpfs": ["/work:size=256m,mode=1777,nosuid,nodev,exec"],
                "volumes": volumes,
            }
        }
    }


def parse_audit_lines(text: str) -> list[dict[str, object]]:
    """Proxy audit entries from ``docker compose logs`` output (one JSON object per line)."""
    entries: list[dict[str, object]] = []
    for line in text.splitlines():
        start = line.find("{")
        if start < 0:
            continue
        try:
            value = json.loads(line[start:])
        except ValueError:
            continue
        if not isinstance(value, dict) or value.get("event") not in {
            "egress.allowed",
            "egress.denied",
        }:
            continue
        entries.append({key: value[key] for key in AUDIT_FIELDS if key in value})
    return entries


def append_audit(data_dir: Path, entries: list[dict[str, object]]) -> None:
    """Keep proxy audit entries after the proxy container is gone, newest last, bounded."""
    if not entries:
        return
    existing = read_audit(data_dir)
    seen = {_audit_key(item) for item in existing}
    merged = existing + [item for item in entries if _audit_key(item) not in seen]
    merged = merged[-MAX_AUDIT_ENTRIES:]
    _replace_text(
        data_dir / AUDIT_FILE,
        "".join(json.dumps(item, sort_keys=True) + "\n" for item in merged),
    )


def read_audit(data_dir: Path) -> list[dict[str, object]]:
    try:
        text = (data_dir / AUDIT_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return []
    return parse_audit_lines(text)


def _audit_key(entry: dict[str, object]) -> tuple[object, ...]:
    return tuple(entry.get(key) for key in ("timestamp", "event", "host", "port", "client"))


@dataclass(frozen=True, slots=True)
class SetupRequest:
    """One approved dependency setup (plan 5.1)."""

    command: str
    isolated: bool = True
    timeout_seconds: int = 900


class SetupWorker(QThread):
    """Run the approved setup command once, with registry access, then close the network.

    The ``setup`` service (``docker/compose.setup.yaml``) joins the internal egress network for
    this run only. Afterwards the proxy's audit lines are kept in ``egress-audit.jsonl`` and,
    unless the session itself opted into registry access, the proxy is stopped, so the agent
    loop's runner stays without any network.
    """

    output = Signal(str)
    succeeded = Signal(dict)
    failed = Signal(str)

    def __init__(
        self,
        *,
        session: ComposeSession,
        workspace: Path,
        data_dir: Path,
        request: SetupRequest,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self.session = session
        self.workspace = workspace
        self.data_dir = data_dir
        self.request = request
        self.stop_event = threading.Event()

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        try:
            result = self._setup()
        except RuntimeErrorMessage as exc:
            if not self.stop_event.is_set():
                self.failed.emit(str(exc))
            return
        except Exception as exc:
            if not self.stop_event.is_set():
                self.failed.emit(f"Dependency setup failed: {exc}")
            return
        if self.stop_event.is_set():
            return
        if result["exit_code"] == 0:
            self.succeeded.emit(result)
        else:
            self.failed.emit(
                f"The setup command exited with {result['exit_code']}. {result['output_tail']}"
            )

    def files(self) -> tuple[Path, ...]:
        docker_dir = self.session.bundle / "docker"
        return (
            docker_dir / EGRESS_OVERLAY,
            docker_dir / SETUP_OVERLAY,
            self.data_dir / SETUP_MOUNTS_FILE,
        )

    def _setup(self) -> dict[str, object]:
        overlays = self.files()
        if not all(path.is_file() for path in overlays[:2]):
            raise RuntimeErrorMessage("The setup Compose overlays are missing.")
        environment = {
            **self.session.environment,
            "LOCAL_CHAT_SETUP_COMMAND": self.request.command,
            "LOCAL_CHAT_SETUP_TIMEOUT": str(self.request.timeout_seconds),
        }
        if self.request.isolated:
            # Volume subpaths must exist before they can be mounted; create them in staging.
            self._docker(
                self.session.overlays,
                ["--profile", "agent", "exec", "-T", "runner", "mkdir", "-p"]
                + [f"/work/{name}" for name in SETUP_OUTPUT_DIRECTORIES],
                environment,
                timeout=60,
            )
        mounts = setup_mounts(self.workspace, isolated=self.request.isolated)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / SETUP_MOUNTS_FILE).write_text(json.dumps(mounts), encoding="utf-8")
        tail: list[str] = []

        def line(value: str) -> None:
            text = _redact_output(value, environment)
            tail.append(text)
            del tail[:-200]
            self.output.emit(text)

        try:
            code, _output = self.session.run(
                [
                    "--profile",
                    "agent",
                    "--profile",
                    "setup",
                    "run",
                    "--rm",
                    "--no-TTY",
                    "setup",
                ],
                timeout=self.request.timeout_seconds + SETUP_START_SECONDS,
                overlays=overlays,
                environment=environment,
                stop_event=self.stop_event,
                on_line=line,
            )
        finally:
            self._close_network(environment)
        output_tail = "".join(tail)[-MAX_SETUP_OUTPUT_CHARS:]
        return {
            "exit_code": code,
            "isolated": self.request.isolated,
            "command": self.request.command,
            "output_tail": output_tail.strip()[-1_200:],
            "output": output_tail,
        }

    def _close_network(self, environment: dict[str, str]) -> None:
        overlays = self.files()
        self.session.collect_audit(
            self.data_dir, timeout=60, overlays=overlays, environment=environment
        )
        if self.session.network_mode != "registries":
            with contextlib.suppress(RuntimeErrorMessage, OSError):
                self._docker(
                    overlays,
                    ["--profile", "agent", "rm", "--stop", "--force", "egress-proxy"],
                    environment,
                    timeout=60,
                )

    def _docker(
        self,
        overlays: tuple[Path, ...],
        arguments: list[str],
        environment: dict[str, str],
        *,
        timeout: float,
    ) -> tuple[int, str]:
        code, text = self.session.run(
            arguments, timeout=timeout, overlays=overlays, environment=environment
        )
        if code:
            raise RuntimeErrorMessage(
                f"Docker command failed ({' '.join(arguments[:3])}): "
                f"{_redact_output(text, environment)}"
            )
        return code, text
