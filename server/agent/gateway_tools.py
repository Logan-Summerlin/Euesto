"""The gateway-local tools: ``update_plan``, ``web_search``, ``fetch_url``, and
``investigate_repository``. None of them reaches the executor's mutation path."""

from __future__ import annotations

import json
from typing import Any

from shared.requests import AgentRunRequest

from .budgets import (
    BudgetProfile,
    RunBudget,
)
from .investigation import RepositoryInvestigation
from .investigation_report import INVESTIGATION_CALL_LIMIT, InvestigationResult
from .plan import PlanError
from .results import (
    bound_text,
    format_error,
)
from .tool_calls import Message, tool_message
from .web import WebToolError, check_url


class GatewayToolsMixin:
    """``AgentRuntime``'s gateway tools; they use its run state, journal, and approvals."""

    async def _update_plan(
        self,
        run_id: str,
        request_id: str,
        arguments: dict[str, Any],
        messages: list[Message],
    ) -> bool:
        """Record the session plan (3.2): gateway-local, never prompts, one-line result."""
        state = self._state_of(run_id)
        try:
            line = state.plan.apply(arguments)
        except PlanError as exc:
            messages.append(
                tool_message(
                    request_id, format_error("tool.invalid_arguments", f"update_plan: {exc}")
                )
            )
            return False
        if self.plan_saver:
            self.plan_saver(state.plan_key, state.plan.to_dict())
        await self.append(
            run_id,
            "plan.updated",
            {"request_id": request_id, "summary": line, "plan": state.plan.to_dict()},
        )
        messages.append(tool_message(request_id, line))
        return False

    async def _web_tool(
        self,
        run_id: str,
        request: AgentRunRequest,
        request_id: str,
        name: str,
        arguments: dict[str, Any],
        messages: list[Message],
        budget: RunBudget,
        profile: BudgetProfile,
    ) -> bool:
        """``web_search`` and ``fetch_url`` (5.4): gateway-side, never the executor."""
        try:
            if name == "web_search":
                query = " ".join(str(arguments["query"]).split())
                await self.append(
                    run_id,
                    "web.requested",
                    {"request_id": request_id, "tool": name, "query": query},
                )
                results = await self.web.search(
                    self._get_state(run_id, request).api_key,
                    request.model,
                    query,
                    int(arguments.get("max_results") or 5),
                    request.provider_preferences,
                )
                budget.charge(results.usage)
                text = results.model_text()
            else:
                check = check_url(arguments["url"])
                approved = None
                if check.needs_approval:
                    if not await self._url_approval(run_id, request_id, check, budget):
                        text = format_error(
                            "permission.denied", f"the user declined to fetch {check.url}"
                        )
                        messages.append(tool_message(request_id, text))
                        return False
                    approved = check.url
                await self.append(
                    run_id,
                    "web.requested",
                    {
                        "request_id": request_id,
                        "tool": name,
                        "url": check.url,
                        "approved": approved is not None,
                    },
                )
                page = await self.web.fetch(check.url, approved_url=approved)
                text = page.model_text()
        except WebToolError as exc:
            text = format_error(exc.code, str(exc))
        text = await self._redact(run_id, request_id, name, arguments, text)
        text, _ = bound_text(text, profile.result_cap(name))
        self._get_state(run_id, request).note_progress(name, arguments, text, False)
        messages.append(tool_message(request_id, text))
        return False

    async def _investigate_repository(
        self,
        run_id: str,
        request: AgentRunRequest,
        request_id: str,
        arguments: dict[str, Any],
        messages: list[Message],
        parent_budget: RunBudget,
    ) -> bool:
        """Run one ``investigate_repository`` call within the per-turn call cap."""
        state = self._get_state(run_id, request)
        count = state.investigation_calls
        state.investigation_calls = count + 1
        limit = request.investigation_call_budget
        if count >= limit:
            # A structured refusal, not a bare error dict: the parent branches on ``error_code``
            # and still has a summary telling it how to continue.
            content = json.dumps(
                InvestigationResult.failed(
                    INVESTIGATION_CALL_LIMIT,
                    f"Investigation call budget exhausted ({limit} calls per turn).",
                    summary=(
                        f"No investigation ran: this turn already used its {limit} "
                        "investigate_repository calls. Continue with read, grep, find, and ls "
                        "directly, or ask again next turn."
                    ),
                    extra={"used": count, "limit": limit, "remaining": 0},
                ).to_dict()
            )
        else:
            investigation = RepositoryInvestigation(
                self.executor,
                self.append,
                state.api_key,
                run_id,
                request,
                request_id,
                parent_budget,
                redactor=state.redactor,
            )
            content = await investigation.run(arguments)
        state.note_progress("investigate_repository", {}, content, False)
        messages.append(tool_message(request_id, content))
        return False
