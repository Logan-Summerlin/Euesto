"""What the model has seen of each staged file this run: byte coverage by hash, earlier
reads, the unchanged re-read note, and the expected hash filled into writes."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from shared.tools import (
    ToolResult,
)

from .budgets import (
    STANDARD_CODING_PROFILE,
    BudgetProfile,
)
from .results import (
    READ_OVERHEAD_BYTES,
    coverage_percent,
)
from .tool_calls import Message


@dataclass(slots=True)
class SeenFile:
    """What the model has seen of one staged file, keyed by its current hash.

    ``covered`` holds merged, sorted, non-overlapping byte ranges, so several contiguous
    chunked reads prove the same thing as one whole-file read. A changed hash starts a new
    record: coverage of older content never vouches for a rewrite of newer content.
    """

    sha256: str
    size_bytes: int
    covered: list[tuple[int, int]] = field(default_factory=list)
    complete: bool = False


@dataclass(slots=True)
class FileLedger:
    """What the model has seen this run: each path's coverage, keyed by its current hash, and
    earlier reads by read key as (hash, tool_call_id, model text, read view)."""

    seen: dict[str, SeenFile] = field(default_factory=dict)
    reads: dict[tuple[Any, ...], tuple[str, str, str, dict[str, Any] | None]] = field(
        default_factory=dict
    )


class FileLedgerMixin:
    """``AgentRuntime``'s file-ledger steps; they use its run state."""

    def _executor_arguments(
        self, run_id: str, name: str, arguments: dict[str, Any], profile: BudgetProfile
    ) -> dict[str, Any]:
        """Arguments as sent to the executor: reads clamped to the result cap, and the last
        hash the agent saw filled in as ``expected_sha256`` so a stale write fails clearly."""
        arguments = dict(arguments)
        if name == "read":
            cap = profile.result_cap("read") - READ_OVERHEAD_BYTES
            requested = arguments.get("max_bytes")
            if not isinstance(requested, int) or isinstance(requested, bool) or requested > cap:
                arguments["max_bytes"] = cap
            return arguments
        seen = self._state_of(run_id).files.seen
        if name in {"edit", "write"}:
            _fill_expected_hash(arguments, seen, tool=name)
        elif name == "apply_patch" and isinstance(arguments.get("operations"), list):
            operations = []
            for item in arguments["operations"]:
                if isinstance(item, dict):
                    item = dict(item)
                    _fill_expected_hash(item, seen, tool=str(item.get("operation") or ""))
                operations.append(item)
            arguments["operations"] = operations
        return arguments

    def _observe_files(
        self, run_id: str, name: str, arguments: dict[str, Any], result: ToolResult
    ) -> None:
        """Update the per-path coverage record from one executor result."""
        files = self._state_of(run_id).files
        seen = files.seen
        data = result.data or {}
        if name == "bash":
            # A command may have changed anything, including on a kept non-zero exit; the
            # agent must look again rather than trust an earlier hash or coverage record.
            if not data.get("rolled_back"):
                seen.clear()
                files.reads.clear()
            return
        if not result.ok:
            path = str(data.get("path") or "")
            if result.error_code == "staging.conflict" and path:
                seen.pop(path, None)
            elif result.error_code == "staging.shrink_warning" and path:
                _enrich_shrink_coverage(result, seen.get(path))
            return
        if name == "read" and data.get("path") and data.get("sha256"):
            path = str(data["path"])
            digest = str(data["sha256"])
            size = _int_field(data, "size_bytes")
            record = seen.get(path)
            if record is None or record.sha256 != digest:
                record = SeenFile(digest, size)
            else:
                record.size_bytes = size
            offset = _int_field(data, "byte_offset")
            consumed = _int_field(data, "consumed_bytes")
            record.covered = _merge_coverage(record.covered, offset, offset + consumed, size)
            record.complete = _coverage_complete(record.covered, size)
            seen[path] = record
        elif name == "write" and data.get("path") and data.get("new_sha256"):
            path = str(data["path"])
            digest = str(data["new_sha256"])
            size = _int_field(data, "size_bytes")
            mode = str(data.get("mode") or "replace")
            old_digest = data.get("old_sha256")
            previous = seen.get(path)
            known = previous if previous and previous.sha256 == str(old_digest or "") else None
            if mode == "append" and old_digest is not None:
                covered = list(known.covered) if known else []
                appended = _int_field(data, "appended_bytes")
                old_size = max(0, size - appended)
                covered = _merge_coverage(covered, old_size, size, size)
                complete = bool(known and known.complete)
                seen[path] = SeenFile(digest, size, covered, complete)
            else:
                seen[path] = _seen_whole(digest, size)
        elif name == "edit" and data.get("path") and data.get("new_sha256"):
            path = str(data["path"])
            digest = str(data["new_sha256"])
            size = _int_field(data, "size_bytes")
            previous = seen.get(path)
            old_digest = str(data.get("old_sha256") or "")
            complete = bool(previous and previous.complete and previous.sha256 == old_digest)
            seen[path] = _seen_whole(digest, size) if complete else SeenFile(digest, size)
        elif name == "apply_patch":
            for item in data.get("operations") or ():
                if not isinstance(item, dict) or not item.get("path"):
                    continue
                path = str(item["path"])
                if item.get("operation") == "delete":
                    seen.pop(path, None)
                elif item.get("new_sha256"):
                    digest = str(item["new_sha256"])
                    size = _int_field(item, "size_bytes")
                    if item.get("operation") == "write":
                        seen[path] = _seen_whole(digest, size)
                    else:
                        previous = seen.get(path)
                        old_digest = str(item.get("old_sha256") or "")
                        complete = bool(
                            previous and previous.complete and previous.sha256 == old_digest
                        )
                        seen[path] = (
                            _seen_whole(digest, size) if complete else SeenFile(digest, size)
                        )

    def _read_coverage(
        self, run_id: str, result: ToolResult, profile: BudgetProfile
    ) -> dict[str, Any] | None:
        """The cumulative byte-coverage view of the file a read just returned."""
        path = str((result.data or {}).get("path") or "")
        record = self._state_of(run_id).files.seen.get(path)
        if record is None:
            return None
        return {
            "size_bytes": record.size_bytes,
            "covered_bytes": _covered_bytes(record.covered),
            "complete": record.complete,
            "ranges": len(record.covered),
            "cap_bytes": profile.result_cap("read") - READ_OVERHEAD_BYTES,
            "profile": profile.name,
        }

    def _unchanged_read(
        self,
        run_id: str,
        request_id: str,
        arguments: dict[str, Any],
        result: ToolResult,
        text: str,
        coverage: dict[str, Any] | None = None,
        *,
        cap: int = STANDARD_CODING_PROFILE.read_result_bytes - READ_OVERHEAD_BYTES,
    ) -> str:
        """A one-line note when the same range, unchanged, is still in the live context."""
        state = self._state_of(run_id)
        reads = state.files.reads
        key = read_key(arguments, cap)
        digest = str(result.data.get("sha256") or "")
        earlier = reads.get(key)
        if (
            earlier
            and earlier[3] is not None
            and earlier[0] == digest
            and _still_live(state.live, earlier[1], earlier[2])
        ):
            return _unchanged_note(str(arguments.get("path")), earlier[1], earlier[3])
        view = _read_view(arguments, result.data or {}, coverage)
        reads[key] = (digest, request_id, text, view)
        return text


def _still_live(messages: list[Message], tool_call_id: str, text: str) -> bool:
    return any(
        item.get("role") == "tool"
        and item.get("tool_call_id") == tool_call_id
        and item.get("content") == text
        for item in messages
    )


def _fill_expected_hash(
    arguments: dict[str, Any],
    seen: dict[str, SeenFile],
    *,
    tool: str,
) -> None:
    """Fill ``expected_sha256`` from the hash the agent last saw for the path.

    A replace destroys the whole file, so it is confirmed only after the agent covered every
    byte (in one read or several contiguous chunks). An append never removes unseen content,
    and an exact edit is itself a confirmation, so either needs only a known hash.
    """
    if arguments.get("expected_sha256") is not None:
        return
    path = arguments.get("path")
    known = seen.get(path) if isinstance(path, str) else None
    if known is None:
        return
    mode = arguments.get("mode", "replace") if tool == "write" else None
    if tool == "write" and mode != "append" and not known.complete:
        return
    arguments["expected_sha256"] = known.sha256


def read_key(arguments: dict[str, Any], cap: int) -> tuple[Any, ...]:
    """Canonical identity of a read: an omitted or larger max_bytes is the effective cap."""
    max_bytes = arguments.get("max_bytes")
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool):
        max_bytes = cap
    return (
        arguments.get("path"),
        arguments.get("start_line"),
        arguments.get("end_line"),
        arguments.get("offset"),
        min(max_bytes, cap),
    )


def _int_field(data: dict[str, Any], name: str) -> int:
    value = data.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _merge_coverage(
    covered: list[tuple[int, int]], start: int, end: int, size: int
) -> list[tuple[int, int]]:
    """Clip one byte range into the file and merge it with adjacent ranges.

    Line-range reads stop before a trailing newline and the next range starts after it, so a
    one-byte gap is contiguous coverage, not unread content.
    """
    if size <= 0:
        return []
    start = max(0, min(start, size))
    end = max(0, min(end, size))
    ranges = list(covered)
    if end > start:
        ranges.append((start, end))
    ranges.sort()
    merged: list[tuple[int, int]] = []
    for range_start, range_end in ranges:
        if merged and range_start <= merged[-1][1] + 1:
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, range_end))
        else:
            merged.append((range_start, range_end))
    return merged


def _covered_bytes(covered: list[tuple[int, int]]) -> int:
    return sum(end - start for start, end in covered)


def _coverage_complete(covered: list[tuple[int, int]], size: int) -> bool:
    if size <= 0:
        return True
    if not covered or covered[0][0] != 0:
        return False
    return _covered_bytes(covered) >= size


def _seen_whole(digest: str, size: int) -> SeenFile:
    return SeenFile(digest, size, [(0, size)] if size else [], True)


def _enrich_shrink_coverage(result: ToolResult, record: SeenFile | None) -> None:
    """Give a refused shrink the gateway's cumulative coverage, which the executor cannot know."""
    if record is None or not isinstance(result.data, dict):
        return
    covered = _covered_bytes(record.covered)
    result.data.update(
        {
            "size_bytes": record.size_bytes,
            "covered_bytes": covered,
            "coverage_ranges": len(record.covered),
            "remaining_bytes": max(0, record.size_bytes - covered),
            "complete": record.complete,
        }
    )


def _read_view(
    arguments: dict[str, Any],
    data: dict[str, Any],
    coverage: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """What an earlier read result covered, for the unchanged re-read note."""
    if coverage is None:
        return None
    if "offset" in arguments:
        kind = "bytes"
        start = _int_field(data, "byte_offset")
        end = start + _int_field(data, "consumed_bytes")
        total = _int_field(data, "size_bytes")
    else:
        kind = "lines"
        start = _int_field(data, "start_line") or 1
        end = _int_field(data, "end_line") or start
        total = _int_field(data, "line_count") or end
    next_hint = None
    if data.get("next_start_line"):
        next_hint = f"start_line={data['next_start_line']}"
    elif data.get("next_offset") is not None:
        next_hint = f"offset={data['next_offset']}"
    elif not coverage.get("complete") and kind == "lines" and end < total:
        next_hint = f"start_line={end + 1}"
    return {
        "kind": kind,
        "start": start,
        "end": end,
        "total": total,
        "complete": bool(coverage.get("complete")),
        "covered_bytes": int(coverage.get("covered_bytes") or 0),
        "size_bytes": int(coverage.get("size_bytes") or 0),
        "next": next_hint,
    }


def _unchanged_note(path: str, tool_call_id: str, view: dict[str, Any] | None) -> str:
    """Never a bare pointer: say whether the earlier result was the whole file."""
    prefix = f"read {path}: unchanged since tool call {tool_call_id};"
    if not view:
        return f"{prefix} use that result."
    if view.get("complete"):
        return f"{prefix} that result covered the whole file (full coverage)."
    share = coverage_percent(
        int(view.get("covered_bytes") or 0), int(view.get("size_bytes") or 0)
    )
    note = (
        f"{prefix} that result covered {view.get('kind')} {view.get('start')}–"
        f"{view.get('end')} of {view.get('total')} ({share}%), not the whole file."
    )
    if view.get("next"):
        note += f" Continue with {view['next']}, or use the earlier result for that range."
    else:
        note += " Use the earlier result for that range."
    return note
