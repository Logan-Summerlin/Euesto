"""The app-controlled runtime lifecycle: start, readiness, shutdown, and setup."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
from PySide6.QtCore import QObject, QThread, Signal

from shared.responses import GatewayStatus

from ..gateway_client import DEFAULT_GATEWAY_URL
from ..workers import stop_thread, track
from .docker import (
    CREATE_NO_WINDOW,
    DOCKER_INFO,
    DOCKER_RESOURCES,
    _redact_output,
    _spawn_detached,
    bundle_root,
    compose_base_args,
    compose_path,
    locate_docker,
    locate_docker_desktop,
    run_docker,
)
from .images import (
    RuntimeErrorMessage,
    RuntimeImages,
    RuntimeSettings,
    RuntimeTarget,
    detect_runner_target,
    workspace_key,
)
from .sessions import (
    DEFAULT_RETENTION_DAYS,
    record_staged_session,
    remove_staged_session,
    staged_sessions,
)
from .setup import (
    EGRESS_OVERLAY,
    MAX_AUDIT_ENTRIES,
    SETUP_OVERLAY,
    ComposeSession,
    SetupRequest,
    SetupWorker,
    egress_overlays,
    read_audit,
)

SESSION_TOKEN_BYTES = 32
READINESS_TIMEOUT_SECONDS = 180
DOCKER_START_TIMEOUT_SECONDS = 120


@dataclass(frozen=True, slots=True)
class RuntimeResult:
    target: RuntimeTarget
    gateway_token: str
    session: ComposeSession | None = None


def create_session_tokens(session_dir: Path) -> tuple[str, str]:
    session_dir.mkdir(parents=True, exist_ok=True)
    gateway_token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
    executor_token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
    _write_secret(session_dir / "gateway_token.txt", gateway_token)
    _write_secret(session_dir / "executor_token.txt", executor_token)
    return gateway_token, executor_token


def _write_secret(path: Path, value: str) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(value, encoding="utf-8", newline="")
    with contextlib.suppress(OSError):
        os.chmod(temporary, 0o600)
    os.replace(temporary, path)


class RuntimeWorker(QThread):
    progress = Signal(str, str)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        bundle: Path,
        data_dir: Path,
        target: RuntimeTarget,
        images: RuntimeImages,
        settings: RuntimeSettings | None = None,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self.bundle = bundle
        self.data_dir = data_dir
        self.target = target
        self.images = images
        self.settings = settings or RuntimeSettings()
        self.runner_target = "base"
        self.stop_event = threading.Event()
        self.docker: Path | None = None
        self.environment: dict[str, str] = {}
        self.secret_values: tuple[str, ...] = ()
        self.compose_file = compose_path(bundle)
        self.overlays: tuple[Path, ...] = ()

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        try:
            if not self.compose_file.is_file():
                raise RuntimeErrorMessage("The bundled Docker Compose file is missing.")
            self.settings.validated()
            if self.target.workspace:
                self.overlays = egress_overlays(
                    self.bundle, network_mode=self.settings.network_mode
                )
                self.runner_target = (
                    detect_runner_target(self.target.workspace)
                    if self.settings.runner_target == "auto"
                    else self.settings.runner_target
                )
            self.docker = locate_docker()
            if self.docker is None:
                raise RuntimeErrorMessage(
                    "Docker Desktop is not installed or docker.exe is unavailable. "
                    "Install Docker Desktop using Linux containers, then try again."
                )
            self.secret_values = create_session_tokens(self.data_dir / "gateway-session")
            gateway_token = self.secret_values[0]
            self.environment = self._compose_environment()
            self.progress.emit("starting", "Checking Docker Desktop…")
            self._ensure_docker_ready()
            self._check_stopped()
            if self.target.workspace:
                self.environment.update(self._runner_environment())

            self.progress.emit("stopping", "Reconciling the previous local runtime…")
            self._compose(["down", "--remove-orphans"], timeout=45, allow_failure=True)
            self._check_stopped()

            profile = ["--profile", "agent"] if self.target.workspace else []
            if self.images.prebuilt:
                self.progress.emit("pulling", "Downloading the Local Chat runtime…")
                self._compose([*profile, "pull"], timeout=600)
            else:
                self.progress.emit("building", "Building the developer Docker runtime…")

            self.progress.emit("starting", "Starting the local gateway and executor…")
            up_args = [*profile, "up", "--detach"]
            if not self.images.prebuilt:
                up_args.append("--build")
            self._compose(up_args, timeout=600)
            self._check_stopped()

            self.progress.emit("checking", "Waiting for the selected workspace to be ready…")
            self._wait_for_readiness(gateway_token)
            if self.target.workspace and self.target.workspace_identity:
                with contextlib.suppress(OSError):
                    record_staged_session(
                        self.data_dir,
                        workspace_key(self.target.workspace_identity),
                        self.target.workspace,
                        self.runner_target,
                    )
            assert self.docker is not None
            session = ComposeSession(
                self.docker,
                self.bundle,
                dict(self.environment),
                self.overlays,
                self.settings.network_mode if self.target.workspace else "none",
            )
            self.succeeded.emit(RuntimeResult(self.target, gateway_token, session))
        except RuntimeErrorMessage as exc:
            if not self.stop_event.is_set():
                self.failed.emit(str(exc))
        except Exception as exc:
            if not self.stop_event.is_set():
                self.failed.emit(f"Local runtime setup failed: {exc}")

    def _compose_environment(self) -> dict[str, str]:
        environment = os.environ.copy()
        environment.update(
            {
                "LOCAL_CHAT_SECRETS_DIR": str(self.data_dir / "gateway-session"),
                "LOCAL_CHAT_GATEWAY_IMAGE": self.images.gateway,
                "LOCAL_CHAT_EXECUTOR_IMAGE": self.images.executor,
                "LOCAL_CHAT_EGRESS_PROXY_IMAGE": self.images.egress_proxy,
                # The confirmed workspace policy (plan 4.6 and 5.2); never read from staging.
                "LOCAL_CHAT_EGRESS_ALLOWED_HOSTS": ",".join(self.settings.registry_hosts),
                "LOCAL_CHAT_SECRET_PATTERNS": json.dumps(list(self.settings.secret_patterns)),
                "LOCAL_CHAT_NEVER_PUBLISH": json.dumps(list(self.settings.never_publish)),
            }
        )
        if self.target.workspace:
            environment["LOCAL_CHAT_WORKSPACE"] = str(self.target.workspace)
            environment["LOCAL_CHAT_WORKSPACE_ID"] = self.target.workspace_identity or ""
        else:
            environment.pop("LOCAL_CHAT_WORKSPACE", None)
            environment["LOCAL_CHAT_WORKSPACE_ID"] = ""
        return environment

    def _runner_environment(self) -> dict[str, str]:
        """Volume key, runner image, and runner resources for the agent profile (plan 2.1-2.7)."""
        try:
            docker_cpus, docker_memory = (
                int(value) for value in self._run(DOCKER_RESOURCES, timeout=8).split()[:2]
            )
        except (RuntimeErrorMessage, ValueError):
            docker_cpus, docker_memory = 2, 4 * 1024**3
        cpus, memory_gb = self.settings.resolved(docker_cpus, docker_memory)
        return {
            "LOCAL_CHAT_WORKSPACE_KEY": workspace_key(self.target.workspace_identity or ""),
            "LOCAL_CHAT_RUNNER_IMAGE": self.images.runner(self.runner_target),
            "LOCAL_CHAT_RUNNER_TARGET": f"runner-{self.runner_target}",
            "LOCAL_CHAT_RUNNER_CPUS": f"{cpus:g}",
            "LOCAL_CHAT_RUNNER_MEMORY": f"{memory_gb}g",
            "LOCAL_CHAT_RUNNER_PIDS": str(self.settings.pids),
            "LOCAL_CHAT_GIT_HISTORY_DEPTH": str(self.settings.git_history_depth),
        }

    def _ensure_docker_ready(self) -> None:
        if not self._docker_responds():
            desktop = locate_docker_desktop()
            if desktop is None:
                raise RuntimeErrorMessage(
                    "Docker Desktop is installed incorrectly or is not running. "
                    "Start Docker Desktop and try again."
                )
            self.progress.emit("starting", "Starting Docker Desktop…")
            try:
                _spawn_detached([str(desktop)])
            except OSError as exc:
                raise RuntimeErrorMessage(f"Could not start Docker Desktop: {exc}") from exc
            deadline = time.monotonic() + DOCKER_START_TIMEOUT_SECONDS
            while not self._docker_responds():
                self._check_stopped()
                if time.monotonic() >= deadline:
                    raise RuntimeErrorMessage(
                        "Docker Desktop did not become ready within two minutes. "
                        "Open Docker Desktop, confirm Linux containers are enabled, and retry."
                    )
                time.sleep(1)
        try:
            self._run(["compose", "version"], timeout=8)
        except RuntimeErrorMessage as exc:
            raise RuntimeErrorMessage(
                "Docker Compose is not available in this Docker Desktop installation. "
                f"Update Docker Desktop and retry. ({exc})"
            ) from exc

    def _docker_responds(self) -> bool:
        try:
            self._run(DOCKER_INFO, timeout=8)
        except RuntimeErrorMessage:
            return False
        return True

    def _compose(
        self, arguments: list[str], *, timeout: float, allow_failure: bool = False
    ) -> str:
        return self._run(
            [*compose_base_args(self.compose_file, overlays=self.overlays), *arguments],
            timeout=timeout,
            allow_failure=allow_failure,
        )

    def _run(self, arguments: list[str], *, timeout: float, allow_failure: bool = False) -> str:
        assert self.docker is not None
        code, text = run_docker(
            self.docker,
            arguments,
            cwd=self.bundle,
            environment=self.environment,
            timeout=timeout,
            stop_event=self.stop_event,
        )
        if code and not allow_failure:
            raise RuntimeErrorMessage(self._command_error(arguments, text))
        return text

    def _command_error(self, arguments: list[str], output: str) -> str:
        summary = _redact_output(output, self.environment, self.secret_values)
        command = " ".join(arguments[:3])
        if "pull" in arguments:
            return (
                "Could not download the Local Chat runtime images. "
                "Check your internet connection and Docker Desktop registry access. "
                f"({command}: {summary})"
            )
        if "up" in arguments and self.target.workspace:
            return (
                "Could not start the isolated workspace. Docker may not be able to access "
                f"the selected folder. ({command}: {summary})"
            )
        return f"Docker command failed ({command}): {summary}"

    def _wait_for_readiness(self, gateway_token: str) -> None:
        deadline = time.monotonic() + READINESS_TIMEOUT_SECONDS
        headers = {"Authorization": f"Bearer {gateway_token}"}
        last_detail = ""
        while time.monotonic() < deadline:
            self._check_stopped()
            try:
                with httpx.Client(timeout=3, follow_redirects=False) as client:
                    health = client.get(f"{DEFAULT_GATEWAY_URL}/health")
                    if health.status_code != 200:
                        raise RuntimeErrorMessage("Gateway health endpoint is not ready.")
                    status_response = client.get(
                        f"{DEFAULT_GATEWAY_URL}/v1/status", headers=headers
                    )
                    if status_response.status_code == 401:
                        raise RuntimeErrorMessage("Gateway credentials were rejected.")
                    status_response.raise_for_status()
                    payload = status_response.json()
                status = GatewayStatus.from_dict(payload) if isinstance(payload, dict) else None
                if status is None or not status.ready:
                    last_detail = "Gateway is still starting."
                elif not self.target.workspace:
                    return
                elif status.serves_workspace(self.target.workspace_identity):
                    return
                else:
                    last_detail = "The isolated executor is still preparing the workspace."
            except (
                httpx.HTTPError,
                OSError,
                TypeError,
                ValueError,
                RuntimeErrorMessage,
            ) as exc:
                last_detail = str(exc)
            self.progress.emit("checking", last_detail)
            time.sleep(1)
        raise RuntimeErrorMessage(
            f"The local runtime did not become ready within three minutes. {last_detail}"
        )

    def _check_stopped(self) -> None:
        if self.stop_event.is_set():
            raise RuntimeErrorMessage("Runtime setup was cancelled.")


class RuntimeManager(QObject):
    """Own the app-controlled Docker lifecycle without exposing Docker to QML."""

    progressChanged = Signal(str, str)
    ready = Signal(object)
    failed = Signal(str)
    setupStarted = Signal()
    setupFinished = Signal(bool)
    # The dependency setup phase (plan 5.1), distinct from runtime setup above.
    dependencyOutput = Signal(str)
    dependencySetupFinished = Signal(bool, object)

    def __init__(self, data_dir: Path, parent: QObject | None = None):
        super().__init__(parent)
        self.data_dir = Path(data_dir)
        self.bundle = bundle_root()
        self.image_error = ""
        self.images: RuntimeImages | None = None
        try:
            self.images = RuntimeImages.for_bundle(self.bundle)
        except RuntimeErrorMessage as exc:
            self.image_error = str(exc)
        self.worker: RuntimeWorker | None = None
        self.target: RuntimeTarget | None = None
        self.session: ComposeSession | None = None
        self.setup_worker: SetupWorker | None = None

    def ensure(self, workspace: Path | None, settings: RuntimeSettings | None = None) -> None:
        target = RuntimeTarget.from_workspace(workspace)
        self._stop("worker", 1500)
        self._stop("setup_worker", 5000)
        self.target = target
        self.session = None
        self.setupStarted.emit()
        if self.images is None:
            self._failed(self.image_error)
            return
        worker = RuntimeWorker(
            bundle=self.bundle,
            data_dir=self.data_dir,
            target=target,
            images=self.images,
            settings=settings,
            parent=self,
        )
        worker.progress.connect(self.progressChanged)
        worker.succeeded.connect(self._ready)
        worker.failed.connect(self._failed)
        track(self, "worker", worker)
        worker.start()

    def _stop(self, attr: str, grace_ms: int) -> None:
        """Stop the runtime or setup worker held in ``attr``, waiting up to ``grace_ms``."""
        worker = getattr(self, attr)
        if worker is not None:
            stop_thread(worker, grace_ms)
            setattr(self, attr, None)

    def shutdown(self) -> None:
        target = self.target
        self._stop("worker", 1500)
        docker = locate_docker()
        compose_file = compose_path(self.bundle)
        if docker is None or not compose_file.is_file():
            return
        environment = {
            **os.environ,
            "LOCAL_CHAT_SECRETS_DIR": str(self.data_dir / "gateway-session"),
        }
        self._stop("setup_worker", 5000)
        agent = bool(target and target.workspace)
        # The setup overlays name the proxy too, so `down` removes it whichever ran last.
        overlays: tuple[Path, ...] = ()
        if agent:
            docker_dir = self.bundle / "docker"
            overlays = tuple(
                path
                for path in (docker_dir / EGRESS_OVERLAY, docker_dir / SETUP_OVERLAY)
                if path.is_file()
            )
        with contextlib.suppress(OSError):
            _spawn_detached(
                [
                    str(docker),
                    *compose_base_args(compose_file, overlays=overlays),
                    *(["--profile", "agent"] if agent else []),
                    "down",
                    "--remove-orphans",
                ],
                cwd=str(self.bundle),
                env=environment,
            )

    @property
    def network_mode(self) -> str:
        return self.session.network_mode if self.session else "none"

    @property
    def setup_running(self) -> bool:
        return self.setup_worker is not None

    def run_setup(self, request: SetupRequest) -> None:
        """Start an approved dependency setup against the running workspace runtime."""
        if self.setup_worker is not None:
            return
        target = self.target
        if self.session is None or target is None or target.workspace is None:
            self.dependencySetupFinished.emit(
                False, "Start the workspace runtime before running dependency setup."
            )
            return
        worker = SetupWorker(
            session=self.session,
            workspace=target.workspace,
            data_dir=self.data_dir,
            request=request,
            parent=self,
        )
        worker.output.connect(self.dependencyOutput)
        worker.succeeded.connect(lambda result: self.dependencySetupFinished.emit(True, result))
        worker.failed.connect(lambda message: self.dependencySetupFinished.emit(False, message))
        track(self, "setup_worker", worker)
        worker.start()

    def egress_audit(self, limit: int = 200) -> list[dict[str, object]]:
        """Recent proxy decisions, newest first: kept entries plus the live proxy's log when
        this session runs with registry access."""
        session = self.session
        if session is not None and session.network_mode == "registries":
            session.collect_audit(self.data_dir, timeout=30)
        entries = read_audit(self.data_dir)
        return list(reversed(entries[-max(1, min(limit, MAX_AUDIT_ENTRIES)) :]))

    def staged_sessions(self, retention_days: int = DEFAULT_RETENTION_DAYS) -> list[dict]:
        return staged_sessions(self._docker_cli(), self.data_dir, retention_days=retention_days)

    def remove_staged_session(self, key: str) -> None:
        identity = self.target.workspace_identity if self.target else None
        remove_staged_session(
            self._docker_cli(),
            self.data_dir,
            key,
            active_key=workspace_key(identity) if identity else None,
        )

    def _docker_cli(self) -> Callable[[list[str]], str]:
        docker = locate_docker()
        if docker is None:
            raise RuntimeErrorMessage("Docker Desktop is not installed.")

        def run(arguments: list[str]) -> str:
            try:
                completed = subprocess.run(
                    [str(docker), *arguments],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                    creationflags=CREATE_NO_WINDOW,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RuntimeErrorMessage(f"Docker command failed: {exc}") from exc
            if completed.returncode:
                raise RuntimeErrorMessage(
                    f"Docker command failed: {_redact_output(completed.stderr, {})}"
                )
            return completed.stdout

        return run

    def _ready(self, result: object) -> None:
        if isinstance(result, RuntimeResult):
            self.session = result.session
        self.ready.emit(result)
        self.setupFinished.emit(True)

    def _failed(self, message: str) -> None:
        self.failed.emit(message)
        self.setupFinished.emit(False)
