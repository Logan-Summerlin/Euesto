"""A parser for the block-YAML subset the workflows use; the dev lock has no YAML library.

``parse_workflow`` turns a workflow into plain dicts, lists, and strings (quoted scalars keep
their quotes; block scalars are their joined lines) and rejects what GitHub would reject or
hide: tabs, duplicate keys, and indentation it cannot read.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
BLOCK_MARKERS = {"|", "|-", "|+", ">", ">-", ">+"}


class WorkflowError(Exception):
    """A workflow file that GitHub would reject or hide."""


class _Line:
    __slots__ = ("number", "indent", "text", "raw")

    def __init__(self, number: int, indent: int, text: str, raw: str) -> None:
        self.number = number
        self.indent = indent
        self.text = text
        self.raw = raw


def _tokenize(source: str, name: str) -> list[_Line]:
    lines: list[_Line] = []
    for number, raw in enumerate(source.splitlines(), 1):
        if "\t" in raw:
            raise WorkflowError(f"{name}:{number}: tab character")
        indent = len(raw) - len(raw.lstrip(" "))
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        lines.append(_Line(number, indent, text, raw))
    return lines


def split_key(text: str, name: str, number: int) -> tuple[str, str | None]:
    quote = text[:1]
    if quote in {'"', "'"}:
        end = text.find(quote, 1)
        if end == -1:
            raise WorkflowError(f"{name}:{number}: unterminated quoted key")
        rest = text[end + 1 :].lstrip()
        if not rest.startswith(":"):
            return text, None
        return text[1:end], rest[1:].strip()
    for position, character in enumerate(text):
        if character == ":" and (position + 1 == len(text) or text[position + 1] in " \t"):
            return text[:position].strip(), text[position + 1 :].strip()
    return text, None


class _Parser:
    def __init__(self, lines: list[_Line], name: str) -> None:
        self.lines = lines
        self.name = name
        self.index = 0

    def peek(self) -> _Line | None:
        return self.lines[self.index] if self.index < len(self.lines) else None

    def block(self, indent: int):
        line = self.peek()
        if line is None or line.indent < indent:
            return None
        if line.text == "-" or line.text.startswith("- "):
            return self.sequence(line.indent)
        return self.mapping(line.indent)

    def sequence(self, indent: int) -> list:
        items: list = []
        while True:
            line = self.peek()
            if (
                line is None
                or line.indent != indent
                or not (line.text == "-" or line.text.startswith("- "))
            ):
                break
            body = line.text[1:].strip()
            self.index += 1
            if not body:
                items.append(self.block(indent + 1))
                continue
            key, value = split_key(body, self.name, line.number)
            if value is None:
                items.append(body)
                continue
            mapping: dict = {}
            self.entry(mapping, key, value, line, indent + 2)
            self.extend(mapping, indent + 2)
            items.append(mapping)
        return items

    def entry(self, mapping: dict, key: str, value: str, line: _Line, indent: int) -> None:
        if key in mapping:
            raise WorkflowError(f"{self.name}:{line.number}: duplicate key {key!r}")
        if value in BLOCK_MARKERS:
            mapping[key] = self.scalar(line, indent)
        elif value == "":
            following = self.peek()
            mapping[key] = (
                self.block(following.indent)
                if following is not None and following.indent > indent
                else None
            )
        else:
            mapping[key] = value

    def scalar(self, line: _Line, indent: int) -> str:
        collected: list[str] = []
        while True:
            following = self.peek()
            if following is None or following.indent <= indent:
                break
            collected.append(following.raw.strip())
            self.index += 1
        return "\n".join(collected)

    def extend(self, mapping: dict, indent: int) -> dict:
        while True:
            line = self.peek()
            if line is None or line.indent != indent:
                break
            if line.text == "-" or line.text.startswith("- "):
                raise WorkflowError(f"{self.name}:{line.number}: sequence item in a mapping")
            key, value = split_key(line.text, self.name, line.number)
            if value is None:
                raise WorkflowError(f"{self.name}:{line.number}: expected 'key: value'")
            self.index += 1
            self.entry(mapping, key, value, line, indent)
        return mapping

    def mapping(self, indent: int) -> dict:
        mapping: dict = {}
        self.extend(mapping, indent)
        return mapping


def parse_workflow(path: Path) -> dict:
    """Parse one workflow file into plain dicts, lists, and strings."""
    lines = _tokenize(path.read_text(encoding="utf-8"), path.name)
    if not lines:
        raise WorkflowError(f"{path.name}: empty")
    parser = _Parser(lines, path.name)
    document = parser.block(lines[0].indent)
    if parser.index != len(lines):
        line = lines[parser.index]
        raise WorkflowError(f"{path.name}:{line.number}: unexpected indentation")
    if not isinstance(document, dict):
        raise WorkflowError(f"{path.name}: top level must be a mapping")
    return document


def workflow_files() -> list[Path]:
    return sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))


def minutes(value: object) -> int | None:
    """A ``timeout-minutes`` value as a whole number, or ``None``."""
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def as_list(value: object) -> list:
    return value if isinstance(value, list) else []


def step_text(step: object) -> str:
    """A step as ``key: value`` lines, nested mappings and block scalars included."""
    if isinstance(step, dict):
        lines = []
        for key, value in step.items():
            if isinstance(value, dict | list):
                lines.append(f"{key}:")
                lines.append(step_text(value))
            else:
                lines.append(f"{key}: {'' if value is None else value}")
        return "\n".join(lines)
    if isinstance(step, list):
        return "\n".join(step_text(item) for item in step)
    return "" if step is None else str(step)
