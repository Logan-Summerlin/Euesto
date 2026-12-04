"""Run budgets: the coding profiles, exhaustion order and remaining-budget reporting."""

from __future__ import annotations

import asyncio
import time

import pytest

from server.agent.budgets import (
    EXTENDED_CODING_PROFILE,
    LARGE_CODING_PROFILE,
    STANDARD_CODING_PROFILE,
    BudgetExceededError,
    RunBudget,
    requires_budget_approval,
    resolve_budget_profile,
)
from server.agent.runtime import AgentRuntime
from shared.permissions import PermissionDecision
from shared.requests import AgentRunRequest
from shared.tools import ToolResult


def test_standard_coding_profile_is_bounded() -> None:
    assert STANDARD_CODING_PROFILE.max_tool_calls > 100
    assert STANDARD_CODING_PROFILE.max_wall_seconds > 900
    assert STANDARD_CODING_PROFILE.max_cost == 2.0
    assert STANDARD_CODING_PROFILE.max_iterations != STANDARD_CODING_PROFILE.max_tool_calls


def test_only_the_large_profile_requires_one_time_session_approval() -> None:
    assert not requires_budget_approval(STANDARD_CODING_PROFILE)
    assert not requires_budget_approval(EXTENDED_CODING_PROFILE)
    assert requires_budget_approval(LARGE_CODING_PROFILE)


def test_the_tool_call_budget_exhausts_before_the_executor_is_called() -> None:
    budget = RunBudget(10, 60, 10.0, max_tool_calls=1)
    budget.consume_tool_call()
    with pytest.raises(BudgetExceededError, match="tool-call budget exhausted"):
        budget.consume_tool_call()


def test_each_budget_exhausts_and_the_snapshot_reports_what_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for expected, attribute, value in (
        ("iteration", "iterations", 3),
        ("tool-call", "tool_calls", 3),
        ("cost", "cost", 2.0),
    ):
        budget = RunBudget(2, 5, 1.0, max_tool_calls=2)
        setattr(budget, attribute, value)
        with pytest.raises(BudgetExceededError, match=expected):
            budget.check()
    budget = RunBudget(10, 5, 2.0, max_tool_calls=10)
    started = budget.started
    budget.iterations = 3
    budget.tool_calls = 4
    budget.cost = 0.75
    monkeypatch.setattr("server.agent.budgets.time.monotonic", lambda: started + 2)
    snapshot = budget.snapshot()
    assert snapshot["remaining_iterations"] == 7
    assert snapshot["remaining_tool_calls"] == 6
    assert snapshot["remaining_wall_seconds"] == pytest.approx(3)
    assert snapshot["remaining_cost"] == pytest.approx(1.25)
    monkeypatch.setattr("server.agent.budgets.time.monotonic", lambda: started + 6)
    with pytest.raises(BudgetExceededError, match="wall-time"):
        budget.check()


class _FakeExecutor:
    def __init__(self) -> None:
        self.request = None

    async def execute(self, request):
        self.request = request
        return ToolResult(
            request.request_id, True, "ok", {"workspace_status": {"staged": False}}
        )

    async def status(self):
        return {
            "workspace_id": "workspace",
            "environment": {"workspace_root": ".", "limits": {}},
        }


class _FakeApprovals:
    async def wait(self, *_args, **_kwargs):
        return PermissionDecision.ALLOW_RUN


async def _assert_bash_timeout_clamp() -> None:
    executor = _FakeExecutor()
    runtime = AgentRuntime(executor, _FakeApprovals(), lambda *_args: asyncio.sleep(0))
    request = AgentRunRequest(
        model="test-model",
        messages=({"role": "user", "content": "run bash"},),
        mode="agent",
        workspace_id="workspace",
        approval_policy="auto",
    )
    budget = RunBudget.from_profile("coding")
    budget.started = time.monotonic() - (budget.max_wall_seconds - 17)
    await runtime._execute_tool_call(
        "run",
        request,
        {
            "id": "call",
            "function": {
                "name": "bash",
                "arguments": '{"command":"true","timeout_seconds":300}',
            },
        },
        [],
        budget,
        resolve_budget_profile("coding"),
    )
    assert executor.request is not None
    assert 1 <= executor.request.arguments["timeout_seconds"] <= 17


def test_bash_timeout_is_clamped_to_remaining_gateway_wall_time() -> None:
    asyncio.run(_assert_bash_timeout_clamp())
