from __future__ import annotations

import asyncio
import json

import pytest

from server.agent.arguments import ArgumentError, validate_arguments
from server.agent.budgets import RunBudget
from server.agent.investigation_report import (
    MAX_FINDINGS,
    MAX_INSPECTED_PATHS,
    parse_inspected_paths,
    parse_investigation_report,
    reinspection_target,
)
from server.agent.runtime import AgentRuntime
from server.openrouter.agent import LOCAL_TOOL_SCHEMAS, AgentTurn
from shared.events import EventEnvelope
from shared.permissions import PermissionDecision, resolve_permission
from shared.requests import DEFAULT_INVESTIGATION_MODEL, AgentRunRequest
from shared.tools import MUTATION_TOOLS, READ_TOOLS, ToolRequest, ToolResult


def _investigation_schema() -> dict:
    return next(
        item
        for item in LOCAL_TOOL_SCHEMAS
        if item["function"]["name"] == "investigate_repository"
    )


def _request() -> AgentRunRequest:
    return AgentRunRequest(
        model="vendor/manager",
        messages=({"role": "user", "content": "Investigate this repository."},),
        mode="agent",
        workspace_id="workspace",
        investigation_model_id="xiaomi/mimo-v2.5",
    )


def _turn(content: str = "", calls: tuple[dict, ...] = ()) -> AgentTurn:
    return AgentTurn(
        content=content,
        tool_calls=calls,
        message={"role": "assistant", "content": content},
        usage={},
    )


def _call(call_id: str, name: str, arguments: dict) -> dict:
    return {"id": call_id, "function": {"name": name, "arguments": json.dumps(arguments)}}


class RecordingExecutor:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []

    async def execute(self, request):
        self.requests.append((request.tool, dict(request.arguments)))
        if request.tool == "grep":
            return ToolResult(
                request.request_id,
                True,
                output="src/app.py:12:def main():\nsrc/util.py:3:import os",
            )
        return ToolResult(
            request.request_id, True, output=f"contents of {request.arguments.get('path')}"
        )


def _run(monkeypatch, turns: list[AgentTurn], arguments: dict, executor=None):
    prompts: list[list[dict]] = []

    async def fake_agent_turn(model, messages, *args, **kwargs):
        prompts.append([dict(item) for item in messages])
        return turns.pop(0)

    events: list[tuple[str, dict]] = []

    async def append(_run_id, event_type, payload):
        events.append((event_type, payload))

    monkeypatch.setattr("server.agent.investigation.agent_turn", fake_agent_turn)
    executor = executor or RecordingExecutor()
    runtime = AgentRuntime(executor, object(), append)
    runtime._state_of("run").api_key = "test-key"
    messages: list[dict[str, object]] = []
    asyncio.run(
        runtime._investigate_repository(
            "run",
            _request(),
            "parent",
            arguments,
            messages,
            RunBudget(10, 120, 1.0, 10, "test"),
        )
    )
    return json.loads(str(messages[-1]["content"])), prompts, events, executor


def test_investigation_repository_schema_accepts_query_and_inspected_paths() -> None:
    schema = _investigation_schema()["function"]
    assert schema["parameters"]["required"] == ["query"]
    assert set(schema["parameters"]["properties"]) == {"query", "inspected_paths"}
    assert schema["parameters"]["additionalProperties"] is False
    inspected = schema["parameters"]["properties"]["inspected_paths"]
    assert inspected["type"] == "array" and inspected["maxItems"] == MAX_INSPECTED_PATHS
    assert "path_hint" not in schema["parameters"]["properties"]
    assert "findings" in schema["description"]


def test_repository_investigation_uses_the_request_as_the_child_prompt(monkeypatch) -> None:
    query = "Find the entry point and explain how requests reach the agent runtime."
    result, prompts, _events, _executor = _run(
        monkeypatch, [_turn("investigation complete")], {"query": query}
    )
    assert len(prompts) == 1
    assert query in prompts[0][-1]["content"]
    assert "already inspected" not in prompts[0][-1]["content"]
    assert '"findings"' in prompts[0][0]["content"]
    assert result["summary"] == "investigation complete"
    assert result["findings"] == [] and result["structured"] is False


def test_inspected_paths_are_not_reread_and_skips_are_logged(monkeypatch) -> None:
    turns = [
        _turn(
            calls=(
                _call("c1", "read", {"path": "src/app.py"}),
                _call("c2", "ls", {"path": "./src/"}),
                _call("c3", "read", {"path": "src/other.py"}),
                _call("c4", "grep", {"query": "main", "path": "src"}),
            )
        ),
        _turn('{"summary": "done", "findings": []}'),
    ]
    result, prompts, events, executor = _run(
        monkeypatch, turns, {"query": "q", "inspected_paths": ["src/app.py", "src"]}
    )

    # The executor never sees the already-inspected paths; new work still runs.
    assert executor.requests == [
        ("read", {"path": "src/other.py"}),
        ("grep", {"query": "main", "path": "src"}),
    ]
    assert "src/app.py, src" in prompts[0][-1]["content"]
    skipped_calls = [
        payload
        for kind, payload in events
        if kind == "subagent.tool_call" and payload.get("skipped")
    ]
    assert [item["request"]["arguments"]["path"] for item in skipped_calls] == [
        "src/app.py",
        "./src/",
    ]
    skipped_results = [
        payload["result"]
        for kind, payload in events
        if kind == "subagent.tool_result" and payload.get("skipped")
    ]
    assert {item["error_code"] for item in skipped_results} == {
        "investigation.already_inspected"
    }
    assert result["skipped_paths"] == ["src/app.py", "src"]
    assert result["files_examined"] == ["src", "src/other.py"]


def test_investigation_returns_structured_findings(monkeypatch) -> None:
    report = {
        "summary": "Requests enter through main().",
        "findings": [
            {"file": "src/app.py", "line": 12, "justification": "defines main()"},
            {"file": "src/util.py", "line": "3", "justification": "imports os"},
            {"file": "docs/never_read.md", "line": None, "justification": "from memory"},
            {"file": "../escape.py", "line": 1, "justification": "invalid path is dropped"},
            "not an object",
        ],
    }
    turns = [
        _turn(
            calls=(
                _call("c1", "read", {"path": "src/app.py"}),
                _call("c2", "grep", {"query": "import"}),
            )
        ),
        _turn("Here is my report.\n```json\n" + json.dumps(report) + "\n```"),
    ]
    result, _prompts, events, _executor = _run(
        monkeypatch, turns, {"query": "where do requests enter?"}
    )

    assert result["structured"] is True
    assert result["summary"] == "Requests enter through main()."
    assert result["findings"] == [
        {"file": "src/app.py", "line": 12, "justification": "defines main()", "observed": True},
        {"file": "src/util.py", "line": 3, "justification": "imports os", "observed": True},
        {
            "file": "docs/never_read.md",
            "line": None,
            "justification": "from memory",
            "observed": False,
        },
    ]
    completed = next(payload for kind, payload in events if kind == "subagent.completed")
    assert completed["findings"] == result["findings"]


def test_forced_synthesis_also_requests_structured_report(monkeypatch) -> None:
    monkeypatch.setattr("server.agent.investigation.INVESTIGATION_MAX_TOOL_CALLS", 2)
    turns = [
        _turn(calls=(_call("c1", "read", {"path": "a.py"}),)),
        _turn(
            '{"summary": "a.py holds it", "findings": [{"file": "a.py", "line": 2, "justification": "x"}]}'
        ),
    ]
    result, prompts, _events, _executor = _run(monkeypatch, turns, {"query": "q"})
    assert result["truncated"] is True and result["structured"] is True
    assert result["findings"][0]["observed"] is True
    assert '"findings"' in prompts[-1][-1]["content"]


@pytest.mark.parametrize(
    "arguments, message",
    [
        ({"query": "q", "inspected_paths": "src"}, "must be an array"),
        (
            {
                "query": "q",
                "inspected_paths": [f"f{i}" for i in range(MAX_INSPECTED_PATHS + 1)],
            },
            "at most",
        ),
        ({"query": "q", "path_hint": ["src"]}, "unknown field"),
    ],
)
def test_the_schema_refuses_malformed_investigation_arguments(arguments, message) -> None:
    schema = _investigation_schema()["function"]["parameters"]
    with pytest.raises(ArgumentError, match=message):
        validate_arguments("investigate_repository", schema, arguments)


@pytest.mark.parametrize("path", ["/etc/passwd", "../outside"])
def test_inspected_paths_outside_the_workspace_fail_closed(monkeypatch, path) -> None:
    arguments = {"query": "q", "inspected_paths": [path]}
    result, prompts, _events, executor = _run(monkeypatch, [], arguments)
    assert prompts == [] and executor.requests == []
    assert "relative" in result["error"]
    assert result["fallback"]


def test_report_parser_handles_prose_bare_json_and_bounds() -> None:
    assert parse_investigation_report("Just prose.") == ("Just prose.", (), False)
    summary, findings, structured = parse_investigation_report(
        'Preamble {"findings": [{"file": "a.py", "justification": "j"}]} tail'
    )
    assert structured and summary == "Preamble  tail" and findings[0].line is None
    many = {
        "summary": "s",
        "findings": [
            {"file": f"f{i}.py", "line": i + 1, "justification": "j"}
            for i in range(MAX_FINDINGS + 10)
        ],
    }
    assert len(parse_investigation_report(json.dumps(many))[1]) == MAX_FINDINGS


def test_reinspection_target_only_covers_read_and_ls() -> None:
    inspected = parse_inspected_paths(["src\\app.py", ".", "./docs/"])
    assert inspected == ("src/app.py", ".", "docs")
    assert reinspection_target("read", {"path": "./src/app.py"}, inspected) == "src/app.py"
    assert reinspection_target("ls", {}, inspected) == "."
    assert reinspection_target("ls", {"path": "docs"}, inspected) == "docs"
    assert reinspection_target("grep", {"query": "x", "path": "docs"}, inspected) is None
    assert reinspection_target("find", {"path": "docs"}, inspected) is None
    assert reinspection_target("read", {"path": "docs/guide.md"}, inspected) is None


def test_investigation_is_read_only_and_auto_safe() -> None:
    request = ToolRequest(
        "r", "run", "investigate_repository", "agent", {"query": "find architecture"}
    )
    assert request.tool in READ_TOOLS
    assert request.tool not in MUTATION_TOOLS
    assert resolve_permission(request, "workspace") == PermissionDecision.ALLOW_RUN


def test_nested_event_family_is_replayable() -> None:
    for event_type in (
        "subagent.started",
        "subagent.tool_call",
        "subagent.tool_result",
        "subagent.completed",
        "subagent.failed",
    ):
        event = EventEnvelope(
            1, "run", event_type, "2025-01-01T00:00:00Z", {"parent_tool_call_id": "call"}
        )
        assert EventEnvelope.from_dict(event.to_dict()).type == event_type


@pytest.mark.parametrize("supplied", [{}, {"investigation_model_id": ""}])
def test_agent_requests_default_a_missing_or_blank_investigation_model(supplied: dict) -> None:
    request = AgentRunRequest.from_dict(
        {
            "model": "vendor/model",
            "mode": "agent",
            "workspace_id": "workspace",
            "messages": [{"role": "user", "content": "inspect the repository"}],
            **supplied,
        }
    )
    assert request.investigation_model_id == DEFAULT_INVESTIGATION_MODEL


def test_a_blank_report_summary_is_derived_from_its_findings(monkeypatch) -> None:
    report = json.dumps(
        {
            "summary": "",
            "findings": [
                {"file": "src/app.py", "line": 12, "justification": "defines the entry point"}
            ],
        }
    )
    result, _prompts, _events, _executor = _run(
        monkeypatch, [_turn(report)], {"query": "how does this work"}
    )

    assert result["summary"]
    assert "src/app.py:12" in result["summary"]
    assert "defines the entry point" in result["summary"]


def test_a_natural_completion_carries_the_status_fields(monkeypatch) -> None:
    turns = [_turn(calls=(_call("read-1", "read", {"path": "README.md"}),)), _turn("Answer.")]
    result, _prompts, _events, _executor = _run(
        monkeypatch, turns, {"query": "how does this work"}
    )

    assert result["summary"] == "Answer."
    assert result["stop_reason"] == "complete"
    assert result["stop_cause"] is None
    assert result["budget_exhausted"] is False
    assert result["degraded"] is False
    assert result["parent_budget_exceeded"] is False


def test_a_rejected_nested_bash_call_shows_the_model_why(monkeypatch) -> None:
    turns = [
        _turn(calls=(_call("sub-1", "bash", {"command": "ls"}),)),
        _turn('{"summary": "Done.", "findings": []}'),
    ]
    _payload, prompts, _events, executor = _run(monkeypatch, turns, {"query": "Look around."})
    assert executor.requests == []
    [result] = [item for item in prompts[1] if item.get("role") == "tool"]
    shown = json.loads(str(result["content"]))
    assert shown["error_code"] == "investigation.tool_not_permitted"
    assert "Tool 'bash' is not permitted in repository investigation" in shown["output"]


def test_a_nested_call_that_breaks_its_schema_never_reaches_the_executor(monkeypatch) -> None:
    turns = [
        _turn(calls=(_call("sub-1", "read", {"path": "a.py", "colour": "red"}),)),
        _turn('{"summary": "Done.", "findings": []}'),
    ]
    _payload, prompts, _events, executor = _run(monkeypatch, turns, {"query": "Look around."})
    assert executor.requests == []
    [result] = [item for item in prompts[1] if item.get("role") == "tool"]
    shown = json.loads(str(result["content"]))
    assert shown["error_code"] == "investigation.invalid_tool_arguments"
    assert "unknown field colour" in shown["output"]


def test_repository_investigation_uses_the_requested_investigation_model(monkeypatch) -> None:
    seen_models: list[str] = []

    async def fake_agent_turn(model, *args, **kwargs):
        seen_models.append(model)
        return _turn("investigation complete")

    async def append(*_args, **_kwargs):
        return None

    monkeypatch.setattr("server.agent.investigation.agent_turn", fake_agent_turn)
    runtime = AgentRuntime(RecordingExecutor(), object(), append)
    runtime._state_of("run").api_key = "test-key"
    result = asyncio.run(
        runtime._investigate_repository(
            "run",
            _request(),
            "parent",
            {"query": "find the entry point"},
            [],
            RunBudget(10, 120, 1.0, 10, "test"),
        )
    )
    assert result is False
    assert seen_models == ["xiaomi/mimo-v2.5"]
