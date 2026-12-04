"""Skill discovery and loading: the desktop reads skill files, the gateway only renders them."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

from shared.requests import MAX_SKILL_BYTES, SKILL_NAME, SKILL_SCOPES
from shared.tools import TOOL_NAMES

MAX_REFERENCE_BYTES = 64_000


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    instructions: str
    required_tools: tuple[str, ...] = ()
    references: tuple[str, ...] = ()
    scope: str = "global"

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["required_tools"] = list(self.required_tools)
        data["references"] = list(self.references)
        return data


def discover_skills(root: Path, *, scope: str = "global") -> list[Skill]:
    if scope not in SKILL_SCOPES or not root.is_dir():
        return []
    try:
        resolved_root = root.resolve(strict=True)
    except OSError:
        return []
    skills: list[Skill] = []
    for path in sorted(root.glob("*.md"), key=lambda item: item.name.casefold()):
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_nlink > 1:
                continue
            if not path.resolve(strict=True).is_relative_to(resolved_root):
                continue
            raw = path.read_bytes()
            if len(raw) > MAX_SKILL_BYTES or b"\x00" in raw:
                continue
            skill = parse_skill(raw.decode("utf-8"), scope=scope)
        except (OSError, UnicodeError, ValueError):
            continue
        skills.append(skill)
    return skills


def parse_skill(text: str, *, scope: str) -> Skill:
    metadata, instructions = _frontmatter(text)
    name = metadata.get("name", "").strip().casefold()
    description = metadata.get("description", "").strip()
    if not SKILL_NAME.fullmatch(name) or not description or not instructions.strip():
        raise ValueError("Skill requires a safe name, description, and instructions")
    required = tuple(_csv(metadata.get("required_tools", "")))
    if any(tool not in TOOL_NAMES for tool in required):
        raise ValueError("Skill requires an unavailable tool")
    references = tuple(_safe_reference(item) for item in _csv(metadata.get("references", "")))
    return Skill(name, description[:1000], instructions.strip(), required, references, scope)


def _frontmatter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---\n"):
        raise ValueError("Skill must begin with YAML-like frontmatter")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise ValueError("Skill frontmatter is not closed")
    metadata: dict[str, str] = {}
    for line in text[4:end].splitlines():
        key, separator, value = line.partition(":")
        if not separator or key.strip() in metadata:
            raise ValueError("Malformed skill frontmatter")
        metadata[key.strip()] = value.strip()
    return metadata, text[end + 5 :]


def _csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _safe_reference(value: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not value or "\\" in value:
        raise ValueError("Unsafe skill reference")
    return path.as_posix()


def available_skills(global_root: Path, workspace: Path | None) -> list[Skill]:
    by_name: dict[str, Skill] = {
        skill.name: skill for skill in discover_skills(global_root, scope="global")
    }
    if workspace:
        workspace_root = workspace / ".local-chat" / "skills"
        for skill in discover_skills(workspace_root, scope="workspace"):
            # A workspace skill deliberately shadows a global skill with the same name.
            by_name[skill.name] = skill
    return [by_name[name] for name in sorted(by_name)]


def load_selected_skills(
    global_root: Path,
    workspace: Path | None,
    selected: list[str],
) -> list[dict[str, object]]:
    skills = {skill.name: skill for skill in available_skills(global_root, workspace)}
    loaded: list[dict[str, object]] = []
    for name in sorted(set(selected)):
        skill = skills.get(name)
        if skill is None:
            continue
        instructions = skill.instructions
        root = global_root if skill.scope == "global" else workspace / ".local-chat" / "skills"
        for reference in skill.references:
            path = root / reference
            try:
                resolved_root = root.resolve(strict=True)
                if path.is_symlink() or not path.is_file() or path.stat().st_nlink > 1:
                    continue
                if not path.resolve(strict=True).is_relative_to(resolved_root):
                    continue
                raw = path.read_bytes()
                if len(raw) > MAX_REFERENCE_BYTES or b"\x00" in raw:
                    continue
                text = raw.decode("utf-8")
            except (OSError, UnicodeError):
                continue
            instructions += f"\n\nREFERENCE {reference}:\n{text}"
        data = skill.to_dict()
        data["instructions"] = instructions
        loaded.append(data)
    return loaded
