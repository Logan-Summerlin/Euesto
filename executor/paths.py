from __future__ import annotations

import fnmatch
import os
import re
import stat
import unicodedata
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from runner.process import OUTPUT_DIRECTORY
from shared import policy
from shared.policy import matches_publish_glob as matches_publish_glob

from .errors import INVALID_ARGUMENTS, PATH_INVALID_TYPE, PATH_UNSAFE, ExecutorToolError

RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
SECRET_PARTS = frozenset(
    {
        ".env",
        ".aws",
        ".azure",
        ".ssh",
        ".gnupg",
        ".npmrc",
        ".pypirc",
        "credentials",
        "id_rsa",
        "id_ed25519",
        ".netrc",
        ".git-credentials",
        "kubeconfig",
        ".dockercfg",
    }
)
# Segment globs (matched case-insensitively) for key stores, certificates, Terraform state,
# and secrets files. A workspace policy may add patterns (``configure_secret_patterns``) but
# never remove these.
SECRET_GLOBS = (
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.tfstate",
    "*.tfstate.*",
    "secrets.*",
)
_extra_secret_globs: tuple[str, ...] = ()
# Matched against every path segment, so only names that are unambiguously metadata,
# dependency, or cache directories belong here. A bare "env" is deliberately absent:
# real source trees use env/ for configuration and loaders, and silently dropping it
# would hide it from staging, tools, and publication. Name virtualenvs .venv or venv.
STAGING_EXCLUDED_PARTS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        ".tox",
        ".nox",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".hypothesis",
        # Full Bash output logs (``.euesto-output/<request_id>.log``): readable through Bash,
        # never shown to the file tools, checkpointed, or published.
        OUTPUT_DIRECTORY,
    }
)


class UnsafePath(ExecutorToolError):
    """A path rejected by workspace containment rules; always reported as ``path.unsafe``."""

    def __init__(self, message: str) -> None:
        ExecutorToolError.__init__(self, PATH_UNSAFE, message)


def validate_secret_patterns(patterns: object) -> tuple[str, ...]:
    """Workspace-added secret name globs (``shared.policy``), as a typed executor error."""
    try:
        return policy.validate_secret_patterns(patterns)
    except ValueError as exc:
        raise ExecutorToolError(INVALID_ARGUMENTS, str(exc)) from exc


def validate_publish_globs(patterns: object) -> tuple[str, ...]:
    """``never_publish`` path globs (``shared.policy``), as a typed executor error."""
    try:
        return policy.validate_publish_globs(patterns)
    except ValueError as exc:
        raise ExecutorToolError(INVALID_ARGUMENTS, str(exc)) from exc


def configure_secret_patterns(patterns: object) -> tuple[str, ...]:
    """Add workspace secret name globs to the built-in set for this process."""
    global _extra_secret_globs
    _extra_secret_globs = validate_secret_patterns(patterns)
    return _extra_secret_globs


def _is_secret_part(part: str) -> bool:
    folded = part.casefold()
    if folded in SECRET_PARTS or folded.startswith(".env"):
        return True
    return any(
        fnmatch.fnmatchcase(folded, glob) for glob in (*SECRET_GLOBS, *_extra_secret_globs)
    )


def is_hidden_part(part: str) -> bool:
    """Whether one path segment is secret, staging-excluded, or executor metadata."""
    return (
        _is_secret_part(part)
        or part.casefold() in STAGING_EXCLUDED_PARTS
        or part.startswith(".local-chat-")
    )


def is_secret_path(value: str) -> bool:
    return any(_is_secret_part(part) for part in PurePosixPath(value).parts)


def is_staging_excluded(value: str) -> bool:
    return any(part.casefold() in STAGING_EXCLUDED_PARTS for part in PurePosixPath(value).parts)


def is_tool_excluded(value: str) -> bool:
    """Return whether read-oriented tools must omit this path."""
    return any(is_hidden_part(part) for part in PurePosixPath(value).parts)


def normalize_relative(value: str, *, allow_secret: bool = False) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise UnsafePath("Path must be text without NUL bytes")
    if not value:
        return "."
    if "\\" in value or value.startswith(("/", "\\", "//")) or re.match(r"^[A-Za-z]:", value):
        raise UnsafePath("Absolute, drive, and UNC paths are forbidden")
    path = PurePosixPath(value)
    parts = path.parts
    if any(part in {"", ".", ".."} for part in parts):
        raise UnsafePath("Traversal and ambiguous path segments are forbidden")
    normalized_parts: list[str] = []
    for part in parts:
        if part.endswith((" ", ".")) or ":" in part:
            raise UnsafePath("Windows aliases and alternate streams are forbidden")
        base = part.split(".", 1)[0].upper()
        if base in RESERVED:
            raise UnsafePath("Reserved DOS names are forbidden")
        canonical = unicodedata.normalize("NFC", part)
        if canonical != part:
            raise UnsafePath("Non-canonical Unicode path is forbidden")
        if not allow_secret and is_secret_path(part):
            raise UnsafePath("Secret-like paths are blocked")
        normalized_parts.append(part)
    return "/".join(normalized_parts)


def safe_path(
    root: Path, relative: str, *, must_exist: bool = True, allow_secret: bool = False
) -> Path:
    normalized = normalize_relative(relative, allow_secret=allow_secret)
    candidate = root if normalized == "." else root.joinpath(*normalized.split("/"))
    root_real = root.resolve(strict=True)
    if must_exist:
        _reject_links(root, normalized)
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root_real):
            raise UnsafePath("Path escaped the workspace")
    else:
        parent = candidate.parent
        if parent.exists():
            _reject_links(root, str(PurePosixPath(normalized).parent))
            if not parent.resolve(strict=True).is_relative_to(root_real):
                raise UnsafePath("Path parent escaped the workspace")
    return candidate


def _reject_links(root: Path, relative: str) -> None:
    current = root
    if relative == ".":
        return
    for part in PurePosixPath(relative).parts:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            return
        if stat.S_ISLNK(mode):
            raise UnsafePath("Symbolic links are forbidden")
        if hasattr(os.stat_result, "st_file_attributes"):
            attributes = getattr(current.lstat(), "st_file_attributes", 0)
            if attributes & 0x400:
                raise UnsafePath("Windows reparse points are forbidden")


def require_regular_file(path: Path, tool: str) -> None:
    """File tools act only on regular files with a single link: a hard link would let a change
    through one path alter content reachable through another."""
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink > 1:
        raise ExecutorToolError(
            PATH_INVALID_TYPE, f"{tool} target must be a regular, non-hard-linked file"
        )


def assert_unique_paths(paths: list[str]) -> None:
    aliases: set[str] = set()
    for value in paths:
        normalized = normalize_relative(value)
        key = unicodedata.normalize("NFC", normalized).casefold()
        if key in aliases:
            raise UnsafePath("Case or Unicode path collision")
        aliases.add(key)


# Open a source file for reading without following a final link (``O_NOFOLLOW`` and binary
# mode where the platform has them).
SOURCE_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


def iter_source_files(source: Path) -> Iterator[tuple[str, Path, os.stat_result]]:
    """Walk the publishable part of ``source`` in sorted order, parents before children.

    Yields ``(relative, path, lstat)`` for each directory and regular file. Secret and
    staging-excluded paths are skipped; a link anywhere, a non-regular file, or a hard-linked
    file raises :class:`UnsafePath`.
    """
    for current, dirnames, filenames in os.walk(source, topdown=True, followlinks=False):
        current_path = Path(current)
        retained: list[str] = []
        for dirname in sorted(dirnames):
            path = current_path / dirname
            relative = path.relative_to(source).as_posix()
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise UnsafePath(f"Source link is forbidden: {relative}")
            if is_secret_path(relative) or is_staging_excluded(relative):
                continue
            retained.append(dirname)
            yield relative, path, info
        dirnames[:] = retained
        for filename in sorted(filenames):
            path = current_path / filename
            relative = path.relative_to(source).as_posix()
            if is_secret_path(relative) or is_staging_excluded(relative):
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise UnsafePath(f"Source link is forbidden: {relative}")
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                raise UnsafePath(f"Unsupported source file: {relative}")
            yield relative, path, info
