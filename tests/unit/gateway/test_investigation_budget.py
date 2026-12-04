from __future__ import annotations

import asyncio
import json

import pytest

from server.agent import budgets as budgets_module
from server.agent import investigation as investigation_module
from server.agent import turns as turns_module
from server.agent.budgets import (
    EXTENDED_CODING_PROFILE,
    LARGE_CODING_PROFILE,
    STANDARD_CODING_PROFILE,
    BudgetExceededError,
    RunBudget,
)
from server.agent.investigation_report import (
    INVESTIGATION_CALL_LIMIT,
    INVESTIGATION_FAILED,
    InvestigationResult,
)
from server.agent.runtime import AgentRuntime
from server.executor.client import ExecutorUnavailable
from server.openrouter.agent import AgentTurn
from shared.requests import AgentRunRequest
from shared.tools import ToolResult

ALLOWED = {"read", "grep", "find", "ls", "status"}
LISTINGS = {
    "find": ("file\t120\tsrc/app.py", {"count": 1}),
    "ls": ("directory\t-\tsrc", {"count": 1}),
    "status": ("M  docs/README.md", {"changes": [{"path": "docs/README.md"}]}),
}


class FakeExecutor:
    """Reads succeed with a short text; listings answer from ``LISTINGS``."""

    def __init__(self) -> None:
        self.executed: list[str] = []

    async def execute(self, request):
        self.executed.append(request.tool)
        if request.tool in LISTINGS:
            output, data = LISTINGS[request.tool]
            return ToolResult(request.request_id, True, output=output, data=data)
        return ToolResult(
            request.request_id, True, output=f"read {request.arguments.get('path', '')}"
        )

    async def status(self):
        return {
            "workspace_id": "workspace",
            "environment": {"workspace_root": "/work", "limits": {}},
        }


class FakeApprovals:
    async def wait(self, *args, **kwargs):
        raise AssertionError("approval should not be requested")


def make_request() -> AgentRunRequest:
    return AgentRunRequest(
        model="parent-model",
        messages=({"role": "user", "content": "investigate this"},),
        mode="agent",
        workspace_id="workspace",
        session_id="session-1",
    )


def recording_runtime(executor=None) -> tuple[AgentRuntime, list[tuple[str, dict]]]:
    events: list[tuple[str, dict]] = []

    async def append_event(_run_id, event_type, payload):
        events.append((event_type, payload))

    runtime = AgentRuntime(executor or FakeExecutor(), FakeApprovals(), append_event)
    runtime._state_of("run-1").api_key = "api-key"
    return runtime, events


def make_runtime(executor=None) -> AgentRuntime:
    return recording_runtime(executor)[0]


def _name_call(call_id: str, name: str, arguments: dict | str) -> dict:
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments)
    return {"id": call_id, "function": {"name": name, "arguments": arguments}}


def _read_call(call_id: str, path: str = "README.md") -> dict:
    return _name_call(call_id, "read", {"path": path})


def _tool_turn(*calls: dict) -> AgentTurn:
    return AgentTurn(
        content="",
        tool_calls=tuple(calls),
        message={"role": "assistant", "content": "", "tool_calls": list(calls)},
        usage={"total_tokens": 8},
    )


def _text_turn(text: str) -> AgentTurn:
    return AgentTurn(
        content=text,
        tool_calls=(),
        message={"role": "assistant", "content": text},
        usage={"total_tokens": 8},
    )


def _cost_turn(cost: float, text: str = "", *calls: dict) -> AgentTurn:
    message: dict = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = list(calls)
    return AgentTurn(
        content=text,
        tool_calls=tuple(calls),
        message=message,
        usage={"cost": cost, "total_tokens": 8},
    )


def _scripted(monkeypatch, *turns: AgentTurn) -> list[dict]:
    """Answer each child turn from ``turns`` in order and record what every turn was sent."""
    remaining = list(turns)
    calls: list[dict] = []

    async def fake_agent_turn(model, messages, *args, **kwargs):
        calls.append({"messages": [dict(item) for item in messages], **kwargs})
        return remaining.pop(0)

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    return calls


def _investigate(runtime: AgentRuntime, parent_budget: RunBudget | None = None) -> dict:
    messages: list[dict] = []
    asyncio.run(
        runtime._investigate_repository(
            "run-1",
            make_request(),
            "investigate-1",
            {"query": "find the relevant implementation"},
            messages,
            parent_budget or RunBudget(100, 600, 1.0, 100, "test"),
        )
    )
    assert messages[-1]["role"] == "tool" and messages[-1]["tool_call_id"] == "investigate-1"
    return json.loads(messages[-1]["content"])


def _assert_tool_calls_answered(messages: list[dict]) -> None:
    """Every assistant tool call must be followed by a tool result before the next model turn."""
    answered = {
        message["tool_call_id"] for message in messages if message.get("role") == "tool"
    }
    for message in messages:
        for call in message.get("tool_calls") or ():
            assert call["id"] in answered, f"dangling tool call {call['id']}"


def _tool_messages(messages: list[dict]) -> list[str]:
    return [message["content"] for message in messages if message.get("role") == "tool"]


def test_investigator_prompt_explains_plan_harness_budget_and_its_own_wall_time(monkeypatch):
    calls = _scripted(
        monkeypatch, _text_turn("The answer is supported by the inspected files.")
    )
    runtime, events = recording_runtime()

    _investigate(runtime, RunBudget(100, 1_500, 1.0, 100, "test"))

    system = calls[0]["messages"][0]["content"]
    assert "bounded plan-mode harness" in system
    assert "read, grep, find, ls, and status" in system
    assert "36 tool calls" in system
    assert "36 iterations" in system
    assert "stop researching once you have enough evidence" in system
    assert "final available tool call" in system
    assert calls[0]["allowed_tools"] == ALLOWED
    # The child's wall time is its own ceiling, not the parent's longer remaining time.
    started = next(payload for kind, payload in events if kind == "subagent.started")
    assert started["budget"]["max_wall_seconds"] == 300


def test_investigator_reserves_final_budget_for_synthesis(monkeypatch):
    monkeypatch.setattr(investigation_module, "INVESTIGATION_MAX_ITERATIONS", 2)
    monkeypatch.setattr(investigation_module, "INVESTIGATION_MAX_TOOL_CALLS", 2)
    calls = _scripted(
        monkeypatch,
        _tool_turn(_read_call("read-1")),
        _text_turn("README documents the behavior."),
    )

    result = _investigate(make_runtime())

    assert len(calls) == 2
    assert calls[0]["allowed_tools"] == ALLOWED
    assert calls[0]["offered_tools"] == calls[1]["offered_tools"]
    assert calls[1]["allowed_tools"] == set()
    assert any(
        message["role"] == "user" and "Stop repository exploration now" in message["content"]
        for message in calls[1]["messages"]
    )
    assert result["summary"] == "README documents the behavior."
    assert result["truncated"] is True


@pytest.mark.parametrize(
    ("invalid", "executed", "code"),
    [
        pytest.param(
            (_name_call("glob-1", "glob", {"pattern": "*.py"}), _read_call("read-1")),
            ["read"],
            "investigation.tool_not_permitted",
            id="unknown-tool",
        ),
        pytest.param(
            (
                _name_call("read-bad-1", "read", "{not-json"),
                _name_call("read-bad-2", "read", '["README.md"]'),
            ),
            [],
            "investigation.invalid_tool_arguments",
            id="bad-arguments",
        ),
    ],
)
def test_an_invalid_call_is_answered_with_its_error_and_the_child_recovers(
    monkeypatch, invalid: tuple[dict, dict], executed: list[str], code: str
):
    calls = _scripted(
        monkeypatch,
        _tool_turn(invalid[0]),
        _tool_turn(invalid[1]),
        _text_turn("Recovered after the invalid call."),
    )
    executor = FakeExecutor()
    runtime, events = recording_runtime(executor)

    result = _investigate(runtime)

    assert executor.executed == executed
    assert len(calls) == 3
    assert any(code in content for content in _tool_messages(calls[1]["messages"]))
    if not executed:
        assert any(code in content for content in _tool_messages(calls[2]["messages"]))
    kinds = [kind for kind, _payload in events]
    assert kinds.count("subagent.tool_call") == 2
    assert kinds.count("subagent.tool_result") == 2
    assert "subagent.failed" not in kinds
    assert result["summary"] == "Recovered after the invalid call."


def test_investigation_budget_exhaustion_returns_partial_success(monkeypatch):
    async def fake_agent_turn(*args, **kwargs):
        return _tool_turn(_read_call("read-1"))

    def fail_investigation_tool_call(self):
        if self.profile_name == "investigation":
            raise BudgetExceededError("tool-call", 37, 36, "tool calls")
        self.tool_calls += 1
        self.check()

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    monkeypatch.setattr(
        investigation_module.RunBudget, "consume_tool_call", fail_investigation_tool_call
    )

    result = _investigate(make_runtime())

    assert result["truncated"] is True
    assert result["budget_exhausted"] is True
    assert "partial repository analysis" in result["error"]
    # The digest names the limit that actually stopped exploration, not a generic budget.
    assert result["stop_cause"] == "tool_calls"
    assert "tool-call limit" in result["summary"]
    assert "Next step:" in result["summary"]


def test_coding_profiles_and_the_investigation_have_their_documented_limits():
    limits = {
        profile.name: (profile.max_iterations, profile.max_tool_calls)
        for profile in (STANDARD_CODING_PROFILE, EXTENDED_CODING_PROFILE, LARGE_CODING_PROFILE)
    }
    assert list(limits.values()) == [(600, 900), (1_200, 1_800), (1_800, 2_700)]
    assert (
        investigation_module.INVESTIGATION_MAX_ITERATIONS,
        investigation_module.INVESTIGATION_MAX_TOOL_CALLS,
    ) == (36, 36)


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [
        (0, 10),
        (5, 10),
        (10, 10),
        (299, 299),
        (300, 300),
        (301, 300),
        (1_500, 300),
        (5_400, 300),
    ],
)
def test_child_wall_time_stays_between_its_floor_and_ceiling(
    monkeypatch, remaining: int, expected: int
):
    monkeypatch.setattr(budgets_module.time, "monotonic", lambda: 1_000.0)
    parent = RunBudget(100, remaining, 1.0, 100, "test")
    assert investigation_module.investigation_wall_seconds(parent) == expected


def _investigate_calls(turn: int, count: int) -> tuple[dict, ...]:
    return tuple(
        _name_call(
            f"inv-{turn}-{index}", "investigate_repository", {"query": f"question {index}"}
        )
        for index in range(count)
    )


def test_investigation_call_budget_resets_each_turn(monkeypatch):
    parent_turns = iter(
        (_tool_turn(*_investigate_calls(1, 5)), _tool_turn(*_investigate_calls(2, 4)))
    )
    final_messages = []

    async def fake_agent_turn(model, messages, api_key, mode, *args, **kwargs):
        if model != "parent-model":
            return _text_turn("Found it.")
        turn = next(parent_turns, None)
        if turn is None:
            final_messages.extend(messages)
            return _text_turn("All done.")
        return turn

    events = []

    async def append_event(run_id, event_type, payload):
        events.append((event_type, payload))

    monkeypatch.setattr(turns_module, "agent_turn", fake_agent_turn)
    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    runtime = AgentRuntime(FakeExecutor(), FakeApprovals(), append_event)
    asyncio.run(runtime.run("run-1", make_request(), "api-key"))

    assert "run.failed" not in [kind for kind, _ in events]
    results = {
        message["tool_call_id"]: json.loads(message["content"])
        for message in final_messages
        if message.get("role") == "tool"
    }
    turn_one = [results[f"inv-1-{index}"] for index in range(5)]
    turn_two = [results[f"inv-2-{index}"] for index in range(4)]
    assert all(item.get("summary") == "Found it." for item in turn_one[:4])
    assert "Investigation call budget exhausted (4 calls per turn)." == turn_one[4]["error"]
    assert all(item.get("summary") == "Found it." for item in turn_two)
    assert runtime._state == {}


def test_budget_boundary_mid_turn_answers_every_tool_call_before_synthesis(monkeypatch):
    # Regression: stopping partway through a multi-call turn left tool calls without results,
    # which providers reject, so the synthesis request failed and no summary was returned.
    monkeypatch.setattr(investigation_module, "INVESTIGATION_MAX_TOOL_CALLS", 3)
    calls = []

    async def fake_agent_turn(model, messages, *args, **kwargs):
        calls.append(
            {
                "messages": [dict(item) for item in messages],
                "allowed_tools": kwargs["allowed_tools"],
            }
        )
        if kwargs["allowed_tools"]:
            return _tool_turn(
                *(_read_call(f"read-{index}", f"file{index}.py") for index in range(5))
            )
        return _text_turn("Synthesized from partial evidence.")

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    result = _investigate(make_runtime())

    assert len(calls) == 2
    assert calls[1]["allowed_tools"] == set()
    _assert_tool_calls_answered(calls[1]["messages"])
    reserved = [
        m
        for m in calls[1]["messages"]
        if m.get("role") == "tool" and "investigation.budget_reserved" in m["content"]
    ]
    assert len(reserved) == 3
    assert result["summary"] == "Synthesized from partial evidence."
    assert result["truncated"] is True
    assert result["stop_reason"] == "budget"
    assert result["files_examined"] == ["file0.py", "file1.py"]


def test_wall_time_reserve_stops_exploration_and_still_returns_summary(monkeypatch):
    monkeypatch.setattr(investigation_module, "INVESTIGATION_SYNTHESIS_RESERVE_SECONDS", 60)
    clock = {"now": 1_000.0}
    monkeypatch.setattr(budgets_module.time, "monotonic", lambda: clock["now"])
    calls = []

    async def fake_agent_turn(model, messages, *args, **kwargs):
        calls.append(kwargs)
        if kwargs["allowed_tools"]:
            clock["now"] += 120  # a slow reasoning turn
            return _tool_turn(_read_call(f"read-{len(calls)}"))
        return _text_turn("Answer within the wall-time reserve.")

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    result = _investigate(make_runtime())

    assert result["summary"] == "Answer within the wall-time reserve."
    assert result["budget_exhausted"] is True
    assert calls[-1]["allowed_tools"] == set()
    assert calls[-1]["turn_timeout"] >= 60
    assert all(
        call["turn_timeout"] <= investigation_module.INVESTIGATION_MAX_TURN_SECONDS
        for call in calls
    )


def test_empty_final_answer_requests_an_explicit_synthesis(monkeypatch):
    calls = []

    async def fake_agent_turn(model, messages, *args, **kwargs):
        calls.append(kwargs["allowed_tools"])
        if len(calls) == 1:
            return _tool_turn(_read_call("read-1"))
        if len(calls) == 2:
            return _text_turn("")
        return _text_turn("Explicit summary.")

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    result = _investigate(make_runtime())

    assert calls[-1] == set()
    assert result["summary"] == "Explicit summary."
    assert result["stop_reason"] == "empty_answer"


def test_missing_synthesis_text_falls_back_to_harness_summary(monkeypatch):
    async def fake_agent_turn(model, messages, *args, **kwargs):
        if kwargs["allowed_tools"]:
            return _tool_turn(_read_call("read-1", "src/app.py"))
        return _tool_turn(_read_call("read-late"))  # ignores tool_choice "none"

    monkeypatch.setattr(investigation_module, "INVESTIGATION_MAX_ITERATIONS", 2)
    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    result = _investigate(make_runtime())

    assert result["summary"]
    assert "src/app.py" in result["summary"]
    assert result["truncated"] is True


def test_transient_provider_errors_are_retried(monkeypatch):
    attempts = []

    async def fake_agent_turn(*args, **kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise investigation_module.ProviderError(
                "provider.agent_error", "OpenRouter agent request failed (502).", retryable=True
            )
        return _text_turn("Recovered after retries.")

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    monkeypatch.setattr("server.agent.turns.asyncio.sleep", no_sleep)
    result = _investigate(make_runtime())

    assert len(attempts) == 3
    assert result["summary"] == "Recovered after retries."


def test_investigation_results_keep_their_own_per_result_bound(monkeypatch):
    class LargeExecutor(FakeExecutor):
        async def execute(self, request):
            return ToolResult(request.request_id, True, output="x" * 200_000)

    seen = []

    async def fake_agent_turn(model, messages, *args, **kwargs):
        seen.append([dict(item) for item in messages])
        if len(seen) == 1:
            return _tool_turn(_read_call("read-1", "big.txt"))
        return _text_turn("Done.")

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    _investigate(make_runtime(LargeExecutor()))

    tool_message = next(m for m in seen[1] if m.get("role") == "tool")
    payload = json.loads(tool_message["content"])
    assert not payload["data"].get("truncated")  # not starved by the parent's ledger
    assert payload["truncated"] is True  # but bounded per result
    assert len(payload["output"]) <= investigation_module.INVESTIGATION_MAX_OUTPUT_CHARS + 100


def test_parent_budget_crossed_during_synthesis_keeps_the_paid_summary(monkeypatch):
    # Regression: charging the parent after a paid synthesis raised, so the finished summary
    # was replaced by a canned budget stub. The summary must survive; the parent's own limit
    # stops the run at its next step.
    costs = iter((0.04, 0.08))

    async def fake_agent_turn(model, messages, *args, **kwargs):
        cost = next(costs)
        if kwargs["allowed_tools"]:
            return _cost_turn(cost, "", _read_call("read-1", "src/app.py"))
        return _cost_turn(cost, "The summary already paid for.")

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    runtime, events = recording_runtime()

    result = _investigate(runtime, RunBudget(100, 600, 0.10, 100, "test"))

    assert result["summary"] == "The summary already paid for."
    assert result["parent_budget_exceeded"] is True
    assert result["degraded"] is True
    assert "subagent.failed" not in [kind for kind, _payload in events]
    assert events[-1][0] == "subagent.completed"


def test_an_executor_failure_mid_loop_still_returns_a_usable_payload(monkeypatch):
    class FailingExecutor(FakeExecutor):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def execute(self, request):
            self.calls += 1
            if self.calls == 2:
                raise ExecutorUnavailable("executor socket is gone")
            return await super().execute(request)

    turns = []

    async def fake_agent_turn(model, messages, *args, **kwargs):
        turns.append(kwargs["allowed_tools"])
        if len(turns) == 1:
            return _tool_turn(
                _read_call("read-1", "README.md"),
                _read_call("read-2", "docs/HARNESS.md"),
            )
        return _text_turn("Summary despite the lost executor.")

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    runtime, events = recording_runtime(FailingExecutor())

    result = _investigate(runtime)

    assert result["summary"] == "Summary despite the lost executor."
    assert set(result["files_examined"]) == {"README.md", "docs/HARNESS.md"}
    assert result["error_code"] == "investigation.executor_unavailable"
    assert result["degraded"] is True
    kinds = [kind for kind, _payload in events]
    assert kinds.count("subagent.executor_error") == 1
    assert "subagent.failed" not in kinds
    assert kinds[-1] == "subagent.completed"


def test_retries_and_synthesis_stay_within_the_child_wall_budget(monkeypatch):
    clock = {"now": 1_000.0}
    monkeypatch.setattr(budgets_module.time, "monotonic", lambda: clock["now"])
    attempts = []

    async def fake_agent_turn(model, messages, *args, **kwargs):
        attempts.append(kwargs["allowed_tools"])
        clock["now"] += 60
        if kwargs["allowed_tools"]:
            return _tool_turn(_read_call("read-1", "src/app.py"))
        raise investigation_module.ProviderError(
            "provider.agent_error", "OpenRouter agent request failed (503).", retryable=True
        )

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    monkeypatch.setattr("server.agent.turns.asyncio.sleep", no_sleep)
    parent_budget = RunBudget(100, 600, 1.0, 100, "test")
    wall = investigation_module.investigation_wall_seconds(parent_budget)

    result = _investigate(make_runtime(), parent_budget)

    elapsed = clock["now"] - 1_000.0
    assert elapsed <= wall + investigation_module.INVESTIGATION_MAX_TURN_SECONDS
    assert set() in attempts
    assert result["summary"]
    assert result["truncated"] is True


def test_a_wall_time_stop_digest_names_wall_time_not_the_budget(monkeypatch):
    clock = {"now": 1_000.0}
    monkeypatch.setattr(budgets_module.time, "monotonic", lambda: clock["now"])

    async def fake_agent_turn(model, messages, *args, **kwargs):
        if kwargs["allowed_tools"]:
            clock["now"] += 150
            return _tool_turn(_read_call("read-1", "src/app.py"))
        return _text_turn("")

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)

    result = _investigate(make_runtime())

    assert result["stop_cause"] == "wall_time"
    assert result["stop_reason"] == "budget"
    assert "wall-time limit" in result["summary"]
    assert "cost limit" not in result["summary"]
    assert "src/app.py" in result["summary"]


def test_every_failure_payload_carries_a_summary_and_an_error_code():
    refused = InvestigationResult.failed(
        INVESTIGATION_FAILED, "too little budget", summary="A summary of the refusal."
    ).to_dict()
    assert refused["error_code"] == INVESTIGATION_FAILED
    assert refused["summary"] == "A summary of the refusal."
    assert refused["fallback"]
    # Even a caller that passes no summary gets a non-empty one.
    assert InvestigationResult.failed(INVESTIGATION_FAILED, "boom").to_dict()["summary"]

    runtime = make_runtime()
    request = make_request()
    runtime._state_of("run-1").investigation_calls = request.investigation_call_budget
    messages: list[dict] = []
    asyncio.run(
        runtime._investigate_repository(
            "run-1",
            request,
            "investigate-1",
            {"query": "find the relevant implementation"},
            messages,
            RunBudget(100, 600, 1.0, 100, "test"),
        )
    )
    capped = json.loads(messages[-1]["content"])
    assert capped["error_code"] == INVESTIGATION_CALL_LIMIT
    assert capped["summary"]
    assert capped["used"] == request.investigation_call_budget

    short = _investigate(make_runtime(), RunBudget(100, 600, 0.01, 100, "test"))
    assert short["error_code"] == INVESTIGATION_FAILED
    assert short["summary"].startswith("No investigation ran")


@pytest.mark.parametrize(
    ("explore", "synthesis", "error", "expected"),
    [
        pytest.param(
            (_read_call("read-1", "src/app.py"),),
            "Summary from gathered evidence.",
            "OpenRouter agent request failed (400): context too long.",
            {
                "summary": "Summary from gathered evidence.",
                "stop_reason": "provider_error",
                "provider_error": ("context too long",),
            },
            id="after-evidence",
        ),
        pytest.param(
            (),
            None,
            "OpenRouter agent request failed (401): bad key.",
            {"error": ("bad key",), "fallback": True},
            id="without-evidence",
        ),
        pytest.param(
            (
                _name_call("find-1", "find", {"glob": "*app*"}),
                _name_call("ls-1", "ls", {"path": "src"}),
                _name_call("status-1", "status", {}),
            ),
            None,
            "OpenRouter agent request failed (503).",
            {
                # A listing is evidence: the digest names what was found and never opened.
                "stop_cause": "provider_error",
                "summary": (
                    "failed before it could write a summary",
                    "Paths it listed but never read",
                    "src/app.py",
                    "docs/README.md",
                ),
            },
            id="listing-only",
        ),
    ],
)
def test_a_provider_failure_returns_what_the_gathered_evidence_supports(
    monkeypatch, explore: tuple[dict, ...], synthesis: str | None, error: str, expected: dict
):
    turns = []

    async def fake_agent_turn(model, messages, *args, **kwargs):
        turns.append(kwargs["allowed_tools"])
        if len(turns) == 1 and explore:
            return _tool_turn(*explore)
        if synthesis is not None and not kwargs["allowed_tools"]:
            return _text_turn(synthesis)
        raise investigation_module.ProviderError("provider.agent_error", error)

    monkeypatch.setattr(investigation_module, "agent_turn", fake_agent_turn)
    result = _investigate(make_runtime())

    for key, wanted in expected.items():
        if isinstance(wanted, tuple):
            assert all(part in result[key] for part in wanted), (key, result[key])
        elif wanted is True:
            assert result[key], key
        else:
            assert result[key] == wanted, key
