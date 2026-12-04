"""Render the run's active skills into the executor context; the desktop discovers them."""

from __future__ import annotations

from shared.requests import MAX_SKILL_BYTES, SKILL_NAME, SKILL_SCOPES


def render_skill_context(
    skills: tuple[dict[str, object], ...], available_tools: set[str]
) -> str:
    rendered: list[str] = []
    seen: set[str] = set()
    for raw in sorted(skills, key=lambda item: str(item.get("name") or "")):
        name = str(raw.get("name") or "").casefold()
        description = str(raw.get("description") or "")
        instructions = str(raw.get("instructions") or "")
        scope = str(raw.get("scope") or "")
        required = tuple(str(item) for item in raw.get("required_tools") or ())
        if name in seen or not SKILL_NAME.fullmatch(name) or scope not in SKILL_SCOPES:
            raise ValueError("Malformed or duplicate skill")
        if any(tool not in available_tools for tool in required):
            raise ValueError(f"Skill {name} requires unavailable tools")
        if (
            not description
            or not instructions
            or len(instructions.encode("utf-8")) > MAX_SKILL_BYTES
        ):
            raise ValueError("Malformed skill content")
        seen.add(name)
        rendered.append(
            f"SKILL [{scope}] {name}\nDescription: {description}\n"
            f"Required tools: {', '.join(required) or 'none'}\n{instructions}"
        )
    return "\n\n".join(rendered)
