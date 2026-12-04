"""Runtime images, runner settings, and workspace targets."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from shared.policy import (
    DEFAULT_REGISTRY_HOSTS,
    NETWORK_MODES,
    REGISTRY_ADDITIONS,
    RUNNER_IMAGES,
    validate_publish_globs,
    validate_secret_patterns,
)

from ..workspace_broker import workspace_id

DEFAULT_GATEWAY_IMAGE = "local-openrouter-chat-gateway:1.1.0"
DEFAULT_EXECUTOR_IMAGE = "local-openrouter-chat-executor:1.1.0"
DEFAULT_EGRESS_PROXY_IMAGE = "local-openrouter-chat-egress-proxy:1.1.0"
RUNNER_TARGETS = tuple(image for image in RUNNER_IMAGES if image != "auto")
DEFAULT_RUNNER_IMAGES = {
    target: f"local-openrouter-chat-runner-{target}:1.1.0" for target in RUNNER_TARGETS
}
RELEASE_MANIFEST_SCHEMA = 3
# Runner resource ceilings (docs/LIMITS.md, "Runner resources"); values outside fail closed.
RUNNER_CPU_RANGE = (2.0, 8.0)
RUNNER_MEMORY_GB_RANGE = (2, 16)
RUNNER_PIDS_RANGE = (256, 4_096)
DEFAULT_RUNNER_PIDS = 1_024
MAX_GIT_HISTORY_DEPTH = 100_000
DEFAULT_GIT_HISTORY_DEPTH = 200
WORKSPACE_KEY_LENGTH = 12
IMAGE_REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9./_:@-]{0,511}$")
IMAGE_DIGEST_PATTERN = re.compile(r"@sha256:[0-9a-f]{64}$")


class RuntimeErrorMessage(RuntimeError):
    """An actionable, user-facing runtime setup failure."""


@dataclass(frozen=True, slots=True)
class RuntimeImages:
    gateway: str
    executor: str
    prebuilt: bool
    runners: tuple[tuple[str, str], ...] = tuple(DEFAULT_RUNNER_IMAGES.items())
    egress_proxy: str = DEFAULT_EGRESS_PROXY_IMAGE

    def runner(self, target: str) -> str:
        return dict(self.runners)[target]

    @classmethod
    def for_bundle(
        cls, bundle_root: Path, *, require_manifest: bool | None = None
    ) -> RuntimeImages:
        manifest = bundle_root / "docker" / "release-images.json"
        if not manifest.is_file():
            if require_manifest is None:
                require_manifest = bool(getattr(sys, "frozen", False))
            if require_manifest:
                raise RuntimeErrorMessage(
                    "This Windows release is missing its Docker image manifest. Reinstall the application."
                )
            return cls(DEFAULT_GATEWAY_IMAGE, DEFAULT_EXECUTOR_IMAGE, False)
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeErrorMessage(
                f"The bundled Docker image manifest is invalid: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise RuntimeErrorMessage("The bundled Docker image manifest must be an object.")
        if data.get("schema_version") != RELEASE_MANIFEST_SCHEMA:
            raise RuntimeErrorMessage(
                "The bundled Docker image manifest has an unsupported version."
            )
        gateway = _image_ref(data.get("gateway"), "gateway")
        executor = _image_ref(data.get("executor"), "executor")
        egress_proxy = _image_ref(data.get("egress_proxy"), "egress proxy")
        runners = data.get("runners")
        if not isinstance(runners, dict) or set(runners) != set(RUNNER_TARGETS):
            raise RuntimeErrorMessage(
                "The bundled Docker image manifest must list the base, python, node, and "
                "polyglot runner images."
            )
        runner_images = tuple(
            (target, _image_ref(runners[target], f"{target} runner"))
            for target in RUNNER_TARGETS
        )
        references = (
            gateway,
            executor,
            egress_proxy,
            *(image for _target, image in runner_images),
        )
        if not all(IMAGE_DIGEST_PATTERN.search(reference) for reference in references):
            raise RuntimeErrorMessage("The bundled Docker image manifest is not digest-pinned.")
        return cls(gateway, executor, True, runner_images, egress_proxy)


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """User-chosen runner settings; ``None`` resources default from Docker's allocation.

    ``network_mode`` is the agent phase's network (plan 5.3): ``none`` keeps the runner off
    every network; ``registries`` loads the allowlisted-egress overlay for a session that
    opted in. ``registry_hosts``, ``secret_patterns``, and ``never_publish`` come from the
    confirmed workspace policy (4.6), never from staging.
    """

    runner_target: str = "auto"
    cpus: float | None = None
    memory_gb: int | None = None
    pids: int = DEFAULT_RUNNER_PIDS
    git_history_depth: int = DEFAULT_GIT_HISTORY_DEPTH
    network_mode: str = "none"
    registry_hosts: tuple[str, ...] = DEFAULT_REGISTRY_HOSTS
    secret_patterns: tuple[str, ...] = ()
    never_publish: tuple[str, ...] = ()

    def validated(self) -> RuntimeSettings:
        """Return these settings, or fail closed on any value outside its ceiling."""
        if self.runner_target != "auto" and self.runner_target not in RUNNER_TARGETS:
            raise RuntimeErrorMessage(
                "The runner image must be auto, base, python, node, or polyglot."
            )
        if self.network_mode not in NETWORK_MODES:
            raise RuntimeErrorMessage("The network mode must be none or registries.")
        allowed_hosts = {*DEFAULT_REGISTRY_HOSTS, *REGISTRY_ADDITIONS}
        if not self.registry_hosts or any(
            host not in allowed_hosts for host in self.registry_hosts
        ):
            raise RuntimeErrorMessage("Registry hosts must be allowlisted public registries.")
        try:
            validate_secret_patterns(list(self.secret_patterns))
            validate_publish_globs(list(self.never_publish))
        except ValueError as exc:
            raise RuntimeErrorMessage(f"The workspace policy is invalid: {exc}") from exc
        if self.cpus is not None and not (
            isinstance(self.cpus, int | float)
            and RUNNER_CPU_RANGE[0] <= self.cpus <= RUNNER_CPU_RANGE[1]
        ):
            raise RuntimeErrorMessage(
                f"Runner CPUs must be from {RUNNER_CPU_RANGE[0]:g} to {RUNNER_CPU_RANGE[1]:g}."
            )
        bounded = [
            ("Runner process limit", self.pids, RUNNER_PIDS_RANGE),
            ("Git history depth", self.git_history_depth, (0, MAX_GIT_HISTORY_DEPTH)),
        ]
        if self.memory_gb is not None:
            bounded.append(("Runner memory (GB)", self.memory_gb, RUNNER_MEMORY_GB_RANGE))
        for name, value, (low, high) in bounded:
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or not low <= value <= high
            ):
                raise RuntimeErrorMessage(
                    f"{name} must be a whole number from {low} to {high}."
                )
        return self

    def resolved(self, docker_cpus: int, docker_memory_bytes: int) -> tuple[float, int]:
        """CPUs and memory (GB) for the runner: the settings, else a share of Docker's."""
        cpus = self.cpus
        if cpus is None:
            cpus = float(min(max(docker_cpus - 1, RUNNER_CPU_RANGE[0]), RUNNER_CPU_RANGE[1]))
        memory = self.memory_gb
        if memory is None:
            half = docker_memory_bytes // 2 // 1024**3
            memory = min(max(half, RUNNER_MEMORY_GB_RANGE[0]), RUNNER_MEMORY_GB_RANGE[1])
        return cpus, memory


def detect_runner_target(workspace: Path) -> str:
    """Choose a runner image from the project's top-level files (plan 2.2)."""
    try:
        names = {entry.name for entry in workspace.iterdir()}
    except OSError:
        return "base"
    python = bool(
        names
        & {"pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "Pipfile", "uv.lock"}
    )
    node = bool(names & {"package.json", "pnpm-lock.yaml", "yarn.lock", "package-lock.json"})
    other = bool(
        names & {"go.mod", "Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts"}
    )
    if other or (python and node):
        return "polyglot"
    if node:
        return "node"
    if python:
        return "python"
    return "base"


def workspace_key(identity: str) -> str:
    """The volume-name key for a workspace identity: its first 12 lowercase hex digits."""
    key = identity[:WORKSPACE_KEY_LENGTH].lower()
    if not _is_key(key):
        raise RuntimeErrorMessage("The workspace identity is invalid.")
    return key


def _is_key(value: str) -> bool:
    """Whether ``value`` is a workspace key: exactly 12 lowercase hex digits."""
    return re.fullmatch(f"[0-9a-f]{{{WORKSPACE_KEY_LENGTH}}}", value) is not None


@dataclass(frozen=True, slots=True)
class RuntimeTarget:
    workspace: Path | None
    workspace_identity: str | None

    @classmethod
    def from_workspace(cls, workspace: Path | None) -> RuntimeTarget:
        """The target for ``workspace``, which the desktop runtime has already canonicalised."""
        return cls(workspace, workspace_id(workspace) if workspace else None)


def _image_ref(value: object, name: str) -> str:
    reference = str(value or "").strip()
    if not IMAGE_REF_PATTERN.fullmatch(reference):
        raise RuntimeErrorMessage(f"The bundled {name} image reference is invalid.")
    return reference
