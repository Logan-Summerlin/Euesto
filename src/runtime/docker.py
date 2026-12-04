"""Locating and running the Docker CLI without a console window."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from queue import Empty, Queue

from .images import RuntimeErrorMessage

PROJECT_NAME = "local-openrouter-chat"
DOCKER_INFO = ["info", "--format", "{{.ServerVersion}}"]
DOCKER_RESOURCES = ["info", "--format", "{{.NCPU}} {{.MemTotal}}"]
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def compose_path(bundle: Path) -> Path:
    return bundle / "docker" / "compose.yaml"


def bundle_root() -> Path:
    """Return the source root or the PyInstaller extraction root."""
    frozen_root = getattr(sys, "_MEIPASS", None)
    return Path(frozen_root) if frozen_root else Path(__file__).resolve().parents[2]


def locate_docker() -> Path | None:
    found = shutil.which("docker")
    return _first_file(
        [Path(found)] if found else [],
        ("ProgramFiles", "Docker/Docker/resources/bin/docker.exe"),
        ("LOCALAPPDATA", "Docker/resources/bin/docker.exe"),
    )


def locate_docker_desktop() -> Path | None:
    return _first_file(
        [],
        ("ProgramFiles", "Docker/Docker/Docker Desktop.exe"),
        ("LOCALAPPDATA", "Programs/DockerDesktop/Docker Desktop.exe"),
    )


def _first_file(candidates: list[Path], *windows_paths: tuple[str, str]) -> Path | None:
    """The first existing file among ``candidates`` and, on Windows, ``(env root, path)`` pairs."""
    if sys.platform == "win32":
        for variable, relative in windows_paths:
            root = os.environ.get(variable)
            if root:
                candidates.append(Path(root, *relative.split("/")))
    return next((path for path in candidates if path.is_file()), None)


def compose_base_args(compose_file: Path, *, overlays: tuple[Path, ...] = ()) -> list[str]:
    arguments = ["compose", "--project-name", PROJECT_NAME, "--file", str(compose_file)]
    for overlay in overlays:
        arguments.extend(("--file", str(overlay)))
    return arguments


def _spawn_detached(command: list[str], **options: object) -> None:
    """Start a process that outlives the app, without a console window or output pipes."""
    subprocess.Popen(
        command,
        close_fds=True,
        creationflags=CREATE_NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **options,
    )


def run_docker(
    docker: Path,
    arguments: list[str],
    *,
    cwd: Path,
    environment: dict[str, str],
    timeout: float,
    stop_event: threading.Event,
    on_line: Callable[[str], None] | None = None,
) -> tuple[int, str]:
    """Run one Docker CLI command without a console window; return its exit code and output.

    A set ``stop_event`` terminates the command (exit code 0, no output); the deadline kills it
    and raises. ``on_line`` sees each output line as it arrives.
    """
    try:
        process = subprocess.Popen(
            [str(docker), *arguments],
            cwd=str(cwd),
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
    except OSError as exc:
        raise RuntimeErrorMessage(f"Could not run Docker: {exc}") from exc

    output: list[str] = []
    chunks: Queue[str] = Queue()

    def read_output() -> None:
        if not process.stdout:
            return
        try:
            for line in process.stdout:
                chunks.put(line)
        except OSError:
            return

    def take(line: str) -> None:
        output.append(line)
        if on_line is not None:
            on_line(line)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    while process.poll() is None:
        if stop_event.is_set():
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            return 0, ""
        if time.monotonic() >= deadline:
            process.kill()
            process.wait()
            raise RuntimeErrorMessage(f"Docker command timed out: {' '.join(arguments[:3])}")
        try:
            take(chunks.get(timeout=0.1))
        except Empty:
            continue
    reader.join(timeout=1)
    while not chunks.empty():
        take(chunks.get_nowait())
    return int(process.returncode or 0), "".join(output)


def _redact_output(
    output: str, environment: dict[str, str], secret_values: tuple[str, ...] = ()
) -> str:
    value = output.strip()
    environment_secrets = (
        environment.get(key, "")
        for key in ("LOCAL_CHAT_GATEWAY_TOKEN", "LOCAL_CHAT_EXECUTOR_TOKEN")
    )
    for secret in (*environment_secrets, *secret_values):
        if secret:
            value = value.replace(secret, "[REDACTED]")
    for token_name in ("gateway_token.txt", "executor_token.txt"):
        value = value.replace(token_name, "[TOKEN_FILE]")
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if not lines:
        return "no diagnostic output"
    return " ".join(lines[-3:])[:1_200]
