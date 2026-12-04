from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any

from shared.permissions import (
    PermissionDecision,
    apply_approval_policy,
    resolve_permission,
    rule_from_request,
)
from shared.requests import AgentRunRequest
from shared.tools import (
    MUTATION_TOOLS,
    ToolRequest,
)

from .budgets import (
    BudgetProfile,
    RunBudget,
    requires_budget_approval,
)
from .turns import session_key


class ApprovalTimeoutError(TimeoutError):
    """Raised when an approval outlives the run's permitted waiting window."""

    def __init__(self, message: str, approval_id: str) -> None:
        super().__init__(message)
        self.approval_id = approval_id


@dataclass(slots=True)
class PendingApproval:
    approval_id: str
    future: asyncio.Future[PermissionDecision]
    request: ToolRequest | None = None
    workspace_id: str | None = None


class ApprovalCoordinator:
    def __init__(self) -> None:
        self.pending: dict[tuple[str, str], PendingApproval] = {}

    async def wait(
        self,
        run_id: str,
        approval_id: str,
        request: ToolRequest | None = None,
        workspace_id: str | None = None,
        timeout: float | None = None,
    ) -> PermissionDecision:
        future = asyncio.get_running_loop().create_future()
        self.pending[(run_id, approval_id)] = PendingApproval(
            approval_id, future, request, workspace_id
        )
        try:
            if timeout is not None and timeout <= 0:
                raise ApprovalTimeoutError("Approval deadline has expired.", approval_id)
            try:
                return await asyncio.wait_for(future, timeout=timeout)
            except TimeoutError as exc:
                raise ApprovalTimeoutError(
                    "Approval deadline expired before a decision was received.", approval_id
                ) from exc
        finally:
            self.pending.pop((run_id, approval_id), None)

    def resolve(self, run_id: str, approval_id: str, decision: PermissionDecision) -> bool:
        pending = self.pending.get((run_id, approval_id))
        if not pending or pending.future.done():
            return False
        pending.future.set_result(decision)
        return True

    def get(self, run_id: str, approval_id: str) -> PendingApproval | None:
        return self.pending.get((run_id, approval_id))


class ApprovalMixin:
    """``AgentRuntime``'s questions to the user: the budget profile, an off-allowlist URL,
    and a tool call no rule or approval tier settles."""

    async def _approve_budget_profile(
        self, run_id: str, request: AgentRunRequest, profile: BudgetProfile, budget: RunBudget
    ) -> None:
        """Ask once per session before running a profile well above the standard budget."""
        key = session_key(request, run_id)
        if not requires_budget_approval(profile) or key in self._approved_budget_sessions:
            return
        decision = await self._ask(
            run_id,
            budget,
            {
                "kind": "budget",
                "budget_profile": profile.name,
                "standard_profile": "coding",
                "budgets": {
                    "max_iterations": profile.max_iterations,
                    "max_tool_calls": profile.max_tool_calls,
                    "max_wall_seconds": profile.max_wall_seconds,
                    "max_cost": profile.max_cost,
                },
                "approval_reason": (
                    "This profile exceeds the standard coding profile by more than 2x on at least "
                    "one approved resource budget."
                ),
                "available_decisions": ["deny", "allow_run"],
            },
        )
        if decision != PermissionDecision.ALLOW_RUN:
            raise RuntimeError(
                f"Budget profile '{profile.name}' requires explicit user approval before the "
                "session can run."
            )
        self._approved_budget_sessions.add(key)

    async def _ask(
        self,
        run_id: str,
        budget: RunBudget,
        payload: dict[str, Any],
        tool_request: ToolRequest | None = None,
        workspace_id: str | None = None,
    ) -> PermissionDecision:
        """Journal ``approval.required`` and wait for the user's decision, bounded by the run's
        remaining wall time. A tool request makes the approval eligible for a saved rule."""
        approval_id = str(uuid.uuid4())
        await self.append(run_id, "approval.required", {"approval_id": approval_id, **payload})
        return await self.approvals.wait(
            run_id,
            approval_id,
            tool_request,
            workspace_id,
            timeout=budget.remaining_wall_seconds,
        )

    async def _url_approval(
        self, run_id: str, request_id: str, check: Any, budget: RunBudget
    ) -> bool:
        """Ask for one URL off the documentation allowlist or with a query string. No saved
        rule or approval tier answers this prompt, and the answer covers this URL only."""
        decision = await self._ask(
            run_id,
            budget,
            {
                "kind": "url",
                "tool": "fetch_url",
                "request_id": request_id,
                "url": check.url,
                "host": check.host,
                "approval_reason": "off the documentation allowlist"
                if not check.allowlisted
                else "the URL has a query string",
                "available_decisions": ["deny", "allow_once"],
            },
        )
        return decision in {PermissionDecision.ALLOW_ONCE, PermissionDecision.ALLOW_RUN}

    async def _permission(
        self,
        run_id: str,
        request: AgentRunRequest,
        tool_request: ToolRequest,
        budget: RunBudget,
        *,
        description: object = None,
    ) -> PermissionDecision:
        """Resolve rules and the approval policy, asking the user when they leave it open."""
        state = self._get_state(run_id, request)
        rules = (*self.rules_loader(request.workspace_id), *state.run_rules)
        decision = apply_approval_policy(
            resolve_permission(tool_request, request.workspace_id, rules),
            tool_request,
            request.approval_policy,
            network=state.network,
        )
        if decision != PermissionDecision.ASK:
            return decision
        payload: dict[str, Any] = {
            "kind": "tool",
            "tool": tool_request.tool,
            "arguments": tool_request.arguments,
            "mutation": tool_request.tool in MUTATION_TOOLS,
            "available_decisions": ["deny", "allow_once", "allow_run", "allow_rule"],
        }
        if tool_request.tool == "bash":
            # 4.7: everything needed to judge the command, beside the command itself.
            payload.update(
                {
                    "description": " ".join(str(description).split())[:200]
                    if isinstance(description, str)
                    else None,
                    "working_directory": str(
                        tool_request.arguments.get("working_directory") or "."
                    ),
                    "timeout_seconds": tool_request.arguments.get("timeout_seconds", 60),
                    "network": "registries" if state.network else "none",
                }
            )
        decision = await self._ask(run_id, budget, payload, tool_request, request.workspace_id)
        if decision == PermissionDecision.ALLOW_RUN:
            rule = rule_from_request(
                tool_request,
                request.workspace_id,
                PermissionDecision.ALLOW_RUN,
                f"run-{tool_request.run_id}-{tool_request.request_id}",
            )
            state.run_rules.append(rule)
        return decision
