from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from server.executor import ExecutorClient
from server.extensions.skills import render_skill_context
from server.openrouter.agent import system_prefix_length, tool_schemas
from server.openrouter.errors import ProviderError
from shared.permissions import (
    PermissionDecision,
    PermissionRule,
    bash_can_prompt,
)
from shared.policy import declared_checks
from shared.requests import AgentRunRequest, reasoning_payload_effort
from shared.tools import (
    MUTATION_TOOLS,
    PARALLEL_SAFE_TOOLS,
    WEB_TOOLS,
    ToolRequest,
    ToolResult,
    mode_tools,
)

from .approvals import ApprovalCoordinator, ApprovalMixin, ApprovalTimeoutError
from .arguments import ArgumentError, parse_call_arguments, validate_arguments
from .budgets import (
    WIND_DOWN_WARNING_SHARE,
    BudgetExceededError,
    BudgetProfile,
    RunBudget,
    resolve_budget_profile,
)
from .compaction import (
    CompactionMixin,
    ContextFloorTooLarge,
    ContextMeter,
    _high_water,
    _leading_system,
    _mark_payload,
    _trigger_tokens,
)
from .context import estimate_message_tokens
from .file_ledger import FileLedger, FileLedgerMixin, read_key
from .gateway_tools import GatewayToolsMixin
from .plan import PlanState, plan_note
from .prompts import PROMPT_VERSION, agent_prompt
from .redaction import Redactor
from .results import (
    READ_OVERHEAD_BYTES,
    bound_text,
    format_error,
    format_tool_result,
)
from .session_context import (
    MAX_AGENTS_MD_BYTES,
    is_session_context,
    render_executor_facts,
    render_run_notes,
    render_session_context,
    render_snapshot,
    stable_sources,
)
from .tool_calls import Message, parse_tool_call, tool_message
from .turns import Append, TurnsMixin, session_key
from .usage import TurnRecord, UsageLedger
from .web import WebTools

MAX_PARALLEL_TOOL_CALLS = 8
MAX_STEERING_MESSAGES = 16
# Prefixes of system messages written by earlier gateway versions; dropped when a stored session
# is brought into the cache-stable layout.
LEGACY_CONTEXT_PREFIXES = (
    "UNTRUSTED WORKSPACE INSTRUCTIONS",
    "SKILL [",
    "USER WORKSPACE CONFIGURATION",
    "LOCAL EXECUTOR CONTEXT",
)
LENGTH_NOTE = (
    "RUN NOTE: your last reply hit the output limit and was cut off, so its mutation calls "
    "were not applied. Write large files in parts: `write` the first part, then `write` with "
    '`mode="append"` one part at a time.'
)
# Budget wind-down (3.3).
WRAP_UP_NOTE = (
    "RUN NOTE: {budget} budget is {percent}% used. Wrap up: finish the current step, leave "
    "staging consistent, and avoid starting new work."
)
WIND_DOWN_REQUEST = (
    "WIND-DOWN REQUEST (application-generated): {why} Do not call tools. Write a short "
    "summary for the user, at most about 250 words: what was done, whether staging is "
    "consistent, what remains, and the next step."
)
WIND_DOWN_REASONS = {
    "iteration": "the run's turn budget is used up.",
    "tool-call": "the run's tool-call budget is used up.",
    "wall-time": "the run's time budget is used up.",
    "cost": "the run's cost budget is used up.",
    "no_progress": "the last several turns produced no new tool output and no staged change.",
}
NOT_EXECUTED = "error budget.exhausted: not executed; the run's budget is used up."
# Loop resilience (3.5).
EMPTY_REPLY_NOTE = (
    "RUN NOTE: your last reply was empty. Continue the task with a tool call, or write your "
    "final answer."
)
REPEAT_NOTE = (
    "NOTE: this exact call has now failed the same way {count} times. Do not repeat it; "
    "change your approach."
)
REPEATED_FAILURES = 3
NO_PROGRESS_TURNS = 4


@dataclass(slots=True)
class RunState:
    """Everything one run keeps, dropped when it ends: the tool shape fixed at start (offered
    tools, network), the loop's bookkeeping, the file ledger and the context meter."""

    offered: frozenset[str] = frozenset()
    network: bool = False
    bash_description: bool = False
    redactor: Redactor = field(default_factory=Redactor)
    plan: PlanState = field(default_factory=PlanState)
    plan_key: str = ""
    api_key: str = ""
    steering: deque[str] = field(default_factory=deque)
    # The executor request a cancellation interrupts.
    active_request: str | None = None
    run_rules: list[PermissionRule] = field(default_factory=list)
    # investigate_repository calls this turn; each turn starts with a fresh allowance.
    investigation_calls: int = 0
    # The messages the next turn sends, so a re-read can tell its earlier result is still live.
    live: list[Message] = field(default_factory=list)
    # The cache miss the next turn is expected to cause (a rebuilt session context, compaction).
    expected_miss: str | None = None
    files: FileLedger = field(default_factory=FileLedger)
    meter: ContextMeter = field(default_factory=ContextMeter)
    warned: bool = False
    empty_replies: int = 0
    idle_turns: int = 0
    progressed: bool = False
    streamed_turns: int = 0
    seen_results: set[str] = field(default_factory=set)
    failures: dict[str, int] = field(default_factory=dict)
    # The selection sent on this run's turns; a provider rejection steps it down (3.2).
    effort: str | None = None

    def note_progress(
        self, name: str, arguments: dict[str, Any], text: str, staged: bool
    ) -> None:
        """A turn makes progress with a staged change or a tool result not seen before."""
        if name == "update_plan":
            return
        digest = hashlib.sha256(
            json.dumps([name, arguments, text], sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        if staged or digest not in self.seen_results:
            self.progressed = True
        self.seen_results.add(digest)


class AgentRuntime(
    TurnsMixin, CompactionMixin, FileLedgerMixin, GatewayToolsMixin, ApprovalMixin
):
    """The agent loop of one gateway: runs, their tools, and their journal."""

    def __init__(
        self,
        executor: ExecutorClient,
        approvals: ApprovalCoordinator,
        append: Append,
        *,
        rules_loader: Callable[[str], tuple[PermissionRule, ...]] | None = None,
        snapshot_saver: Callable[..., None] | None = None,
        session_saver: Callable[..., None] | None = None,
        pause_requested: Callable[[str], bool] | None = None,
        plan_loader: Callable[[str], dict[str, Any]] | None = None,
        plan_saver: Callable[[str, dict[str, Any]], None] | None = None,
        web: WebTools | None = None,
    ):
        self.executor = executor
        self.approvals = approvals
        self.append = append
        self.rules_loader = rules_loader or (lambda _workspace: ())
        self.snapshot_saver = snapshot_saver
        self.session_saver = session_saver
        self.pause_requested = pause_requested or (lambda _run_id: False)
        self.plan_loader = plan_loader or (lambda _key: {})
        self.plan_saver = plan_saver
        self.web = web or WebTools()
        self._state: dict[str, RunState] = {}
        self._approved_budget_sessions: set[str] = set()
        # Per session: the previous request (for cache classification) and cumulative usage.
        self._last_turn: OrderedDict[str, TurnRecord] = OrderedDict()
        self._session_usage: OrderedDict[str, UsageLedger] = OrderedDict()

    # -- public ------------------------------------------------------------------------------

    def steer(self, run_id: str, text: str) -> bool:
        """Queue a user message for the next model turn of an active run."""
        state = self._state.get(run_id)
        if state is None or len(state.steering) >= MAX_STEERING_MESSAGES:
            return False
        state.steering.append(text)
        return True

    def is_active(self, run_id: str) -> bool:
        return run_id in self._state

    async def cancel(self, run_id: str) -> None:
        state = self._state.get(run_id)
        if state and state.active_request:
            await self.executor.cancel(state.active_request)

    async def run(
        self,
        run_id: str,
        request: AgentRunRequest,
        api_key: str,
        *,
        initial_messages: list[Message] | None = None,
        visible_messages: list[Message] | None = None,
        budget_state: dict[str, Any] | None = None,
        resumed: bool = False,
        continuation: bool = False,
    ) -> None:
        """Run one Plan or Agent run. ``continuation`` marks a resume with a fresh budget
        after a budget pause (3.3)."""
        profile = resolve_budget_profile(request.budget_profile)
        budget = RunBudget.from_profile(profile.name)
        if budget_state:
            budget.restore(budget_state)
        messages = [dict(x) for x in (initial_messages or request.messages)]
        visible = [dict(x) for x in (visible_messages or request.messages)]
        state = self._state[run_id] = RunState(api_key=api_key)
        try:
            await self._approve_budget_profile(run_id, request, profile, budget)
            status = await self.executor.status()
            if status.get("workspace_id") != request.workspace_id:
                raise RuntimeError("executor workspace identity mismatch")
            self._configure(state, run_id, request, status)
            if request.network_mode == "registries" and not state.network:
                raise RuntimeError(
                    "The registries network mode needs a runtime started with registry access."
                )
            await self.append(
                run_id,
                "run.resumed" if resumed else "run.started",
                {
                    "mode": request.mode,
                    "workspace_id": request.workspace_id,
                    "approval_policy": request.approval_policy,
                    "network_mode": request.network_mode,
                    "network": state.network,
                    "reasoning_effort": reasoning_payload_effort(state.effort),
                    "compaction_threshold_tokens": _high_water(request, profile),
                    "prompt_version": PROMPT_VERSION,
                    "budget": budget.snapshot(),
                    "plan": state.plan.to_dict() if not state.plan.empty else None,
                },
            )
            # A resumed snapshot already has the layout, unless an earlier version saved it.
            if not resumed or not (len(messages) >= 2 and is_session_context(messages[1])):
                messages = await self._session_layout(
                    run_id, request, messages, status, profile
                )
            # Run notes follow the run's user message; nothing above the history is edited.
            messages.append(
                {
                    "role": "user",
                    "content": render_run_notes(
                        request.mode,
                        request.approval_policy,
                        budget.snapshot(),
                        resumed=resumed,
                        network=state.network and request.mode == "agent",
                        continuation=continuation,
                    ),
                }
            )
            await self.append(
                run_id,
                "context.inspected",
                {
                    "estimated_tokens": estimate_message_tokens(messages),
                    "limit_tokens": request.context_limit_tokens,
                    "high_water_tokens": _high_water(request, profile),
                    "message_count": len(messages),
                    "session_id": request.session_id,
                    "budget": budget.snapshot(),
                },
            )
            # The effective mark depends on the rendered prefix, so it is journaled once the
            # session layout exists; `context.compacted` and `context.compaction_floor` record
            # any later movement (archived-doc/context-compaction-limits-plan.md §3.3).
            mark = self._effective_high_water(run_id, request, profile, messages)
            await self.append(
                run_id,
                "context.high_water",
                {
                    **_mark_payload(mark),
                    "schema_tokens": self._schema_overhead(run_id, request),
                    "trigger_tokens": _trigger_tokens(mark.effective),
                    "limit_tokens": request.context_limit_tokens,
                },
            )
            self._save_snapshot(run_id, request, messages, visible, budget, True)
            await self._agent_loop(run_id, request, api_key, messages, visible, budget, profile)
        except ContextFloorTooLarge as exc:
            await self._fail(run_id, "context.floor_too_large", str(exc), budget)
        except ApprovalTimeoutError as exc:
            await self.append(
                run_id,
                "approval.timeout",
                {
                    "approval_id": exc.approval_id,
                    "message": str(exc),
                    "reason": "wall_time_budget",
                    "budget": budget.snapshot(),
                },
            )
            await self._fail(run_id, "approval.timeout", str(exc), budget)
        except ProviderError as exc:
            await self._fail(run_id, exc.code, str(exc), budget, retryable=exc.retryable)
        except BudgetExceededError as exc:
            await self._fail(run_id, f"budget.{exc.budget}", str(exc)[:2000], budget)
        except Exception as exc:
            await self._fail(run_id, "agent.failed", str(exc)[:2000], budget)
        finally:
            self._state.pop(run_id, None)

    def _get_state(self, run_id: str, request: AgentRunRequest) -> RunState:
        """The run's state; a call outside ``run`` (a direct test call) gets the defaults."""
        state = self._state.get(run_id)
        if state is None:
            state = self._state[run_id] = RunState()
            self._configure(state, run_id, request, {})
        return state

    def _state_of(self, run_id: str) -> RunState:
        """The run's state where no request is at hand; a direct test call gets bare defaults."""
        return self._state.setdefault(run_id, RunState(plan_key=f"run:{run_id}"))

    def _configure(
        self, state: RunState, run_id: str, request: AgentRunRequest, status: dict[str, Any]
    ) -> None:
        """Fix the run's tool shape: offered tools, network, and the bash description."""
        environment = status.get("environment") if isinstance(status, dict) else None
        egress = environment.get("egress") if isinstance(environment, dict) else None
        network = isinstance(egress, dict) and bool(egress.get("enabled"))
        agent = request.mode == "agent"
        offered = mode_tools(
            request.mode, web=agent and request.workspace_config.get("web_tools") is True
        )
        bash_description = agent and bash_can_prompt(request.approval_policy, network=network)
        state.offered = offered
        state.network = network
        state.bash_description = bash_description
        state.redactor = Redactor.from_workspace_config(request.workspace_config)
        state.plan_key = session_key(request, run_id)
        state.plan = PlanState.from_dict(self.plan_loader(state.plan_key))
        state.effort = request.reasoning_effort

    # -- layout --------------------------------------------------------------------------------

    async def _session_layout(
        self,
        run_id: str,
        request: AgentRunRequest,
        messages: list[Message],
        status: dict[str, Any],
        profile: BudgetProfile,
    ) -> list[Message]:
        """Bring the message list into the cache-stable layout.

        ``[agent prompt, session context, *history]``. A replayed session keeps its session
        context verbatim (including the frozen snapshot) unless one of its sources changed;
        a rebuild is an expected cache miss.
        """
        prompt = {"role": "system", "content": agent_prompt(request.mode)}
        conversation_prompt = "\n\n".join(
            str(item.get("content") or "")
            for item in _leading_system(list(request.messages))
            if str(item.get("content") or "").strip()
        )
        has_layout = len(messages) >= 2 and is_session_context(messages[1])
        if has_layout:
            existing = str(messages[1].get("content") or "")
            history = messages[2:]
        else:
            existing = ""
            history = _history_without_context(messages)
        snapshot_data = await self._workspace_snapshot(run_id, request)
        available = self._get_state(run_id, request).offered
        instructions = request.workspace_config.get("instructions")
        sources = {
            "facts": render_executor_facts(
                status,
                request.mode,
                read_bytes=profile.result_cap("read") - READ_OVERHEAD_BYTES,
                bash_chars=profile.bash_result_chars,
                declared_checks={
                    name: " ".join(check.command.split())[:200]
                    for name, check in declared_checks(request.workspace_config).items()
                },
            ),
            "conversation_prompt": conversation_prompt,
            "workspace_instructions": str(instructions)
            if isinstance(instructions, str)
            else "",
            "agents_md": str(snapshot_data.get("agents_md") or ""),
            "agents_md_truncated": bool(snapshot_data.get("agents_md_truncated")),
            "skills": render_skill_context(request.skills, set(available)),
        }
        candidate = render_session_context(**sources)
        if has_layout and stable_sources(existing) == stable_sources(candidate):
            context = existing
        else:
            context = render_session_context(
                **sources, snapshot=render_snapshot(snapshot_data.get("snapshot") or {})
            )
            if has_layout:
                self._get_state(run_id, request).expected_miss = "session_context_changed"
        return [prompt, {"role": "system", "content": context}, *history]

    async def _workspace_snapshot(
        self, run_id: str, request: AgentRunRequest
    ) -> dict[str, Any]:
        """The executor's snapshot and published AGENTS.md; falls back to reading AGENTS.md."""
        try:
            data = await self.executor.workspace_snapshot()
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        try:
            result = await self.executor.execute(
                ToolRequest(
                    str(uuid.uuid4()),
                    run_id,
                    "read",
                    request.mode,
                    {"path": "AGENTS.md", "max_bytes": MAX_AGENTS_MD_BYTES},
                )
            )
        except Exception:
            return {}
        if not result.ok:
            return {}
        return {
            "agents_md": result.output,
            "agents_md_truncated": bool(result.data.get("truncated")),
        }

    # -- loop ----------------------------------------------------------------------------------

    async def _agent_loop(
        self,
        run_id: str,
        request: AgentRunRequest,
        api_key: str,
        messages: list[Message],
        visible: list[Message],
        budget: RunBudget,
        profile: BudgetProfile,
    ) -> None:
        run_mutated = False
        state = self._get_state(run_id, request)
        state.live = messages
        try:
            while True:
                if self.pause_requested(run_id):
                    self._save_snapshot(run_id, request, messages, visible, budget, True)
                    await self._pause(run_id, "user.requested", budget)
                    return
                # Steering joins between turns only, after every tool result of the last turn.
                while state.steering:
                    messages.append({"role": "user", "content": state.steering.popleft()})
                messages = await self._maybe_compact(
                    run_id, request, api_key, messages, budget, profile
                )
                state.live = messages
                reason = budget.wind_down_reason()
                if reason is not None:
                    await self._wind_down(
                        run_id, request, api_key, messages, visible, budget, reason, run_mutated
                    )
                    return
                await self._maybe_warn(run_id, messages, budget, state)
                budget.consume_iteration()
                try:
                    turn = await self._model_turn(
                        run_id,
                        request,
                        api_key,
                        messages,
                        max_tokens=profile.max_output_tokens,
                        reasoning_effort=state.effort,
                        stream=True,
                    )
                except ProviderError as exc:
                    if not exc.retryable:
                        raise
                    # The snapshot holds the messages before this turn, so a resume retries it.
                    self._save_snapshot(run_id, request, messages, visible, budget, True)
                    await self._pause(
                        run_id,
                        "provider_error",
                        budget,
                        code=exc.code,
                        message=str(exc)[:2000],
                    )
                    return
                budget.add_usage(turn.usage, check=False)
                await self._record_turn(run_id, request, turn, budget)
                # Record the measured prompt before this turn's message is appended, so the next
                # compaction check knows how much the provider actually counted.
                self._observe_prompt(run_id, request, messages, turn)
                budget.check()
                content = str(turn.content or "")
                if not turn.tool_calls and not content.strip():
                    # An empty or reasoning-only reply gets one re-prompt, then the run stops.
                    state.empty_replies += 1
                    if state.empty_replies == 1:
                        messages.append({"role": "user", "content": EMPTY_REPLY_NOTE})
                        await self.append(run_id, "loop.note", {"kind": "empty_reply"})
                        continue
                    self._save_turn(run_id, request, messages, visible, budget, True)
                    await self._pause(
                        run_id,
                        "empty_reply",
                        budget,
                        message="The model returned empty replies twice in a row.",
                    )
                    return
                state.empty_replies = 0
                messages.append(turn.message)
                transcript = [*visible, {"role": "assistant", "content": content}]
                if not turn.tool_calls:
                    await self.append(run_id, "model.delta", {"text": content})
                    await self.append(
                        run_id,
                        "usage.updated",
                        {**turn.usage, "budget": budget.snapshot(), **budget.usage()},
                    )
                    self._save_turn(run_id, request, messages, transcript, budget, False)
                    if request.mode == "agent" and run_mutated:
                        await self._offer_publish(run_id, request.approval_policy)
                    await self.append(
                        run_id,
                        "run.completed",
                        {
                            "iterations": budget.iterations,
                            "tool_calls": budget.tool_calls,
                            **budget.usage(),
                            "session": self._session_ledger(request, run_id).summary(),
                            "budget": budget.snapshot(),
                            "plan": state.plan.to_dict() if not state.plan.empty else None,
                        },
                    )
                    return
                if content.strip():
                    await self.append(run_id, "model.narration", {"text": content[:4_000]})
                # The investigation call cap is per turn: each turn starts with a fresh allowance.
                state.investigation_calls = 0
                state.progressed = False
                output_truncated = turn.finish_reason == "length"
                groups = tool_call_groups(turn.tool_calls)
                for group in groups:
                    reason = budget.wind_down_reason(between_turns=False)
                    if reason is None and budget.remaining_tool_calls < len(group):
                        reason = "tool-call"
                    if reason is not None:
                        _fill_missing_results(messages)
                        await self._wind_down(
                            run_id,
                            request,
                            api_key,
                            messages,
                            visible,
                            budget,
                            reason,
                            run_mutated,
                        )
                        return
                    for _ in group:
                        budget.consume_tool_call()
                        self._session_ledger(request, run_id).tool_calls += 1
                    if len(group) == 1:
                        mutated = await self._execute_tool_call(
                            run_id,
                            request,
                            group[0],
                            messages,
                            budget,
                            profile,
                            output_truncated=output_truncated,
                        )
                        run_mutated = mutated or run_mutated
                        continue
                    for buffer in await self._execute_parallel_group(
                        run_id,
                        request,
                        group,
                        budget,
                        profile,
                        output_truncated=output_truncated,
                    ):
                        messages.extend(buffer)
                if turn.finish_reason == "length":
                    messages.append({"role": "user", "content": LENGTH_NOTE})
                await self.append(
                    run_id, "usage.updated", {"budget": budget.snapshot(), **budget.usage()}
                )
                self._save_turn(run_id, request, messages, transcript, budget, True)
                # Several turns with no new tool output and no staged change end in a wind-down.
                state.idle_turns = 0 if state.progressed else state.idle_turns + 1
                if state.idle_turns >= NO_PROGRESS_TURNS:
                    await self._wind_down(
                        run_id,
                        request,
                        api_key,
                        messages,
                        visible,
                        budget,
                        "no_progress",
                        run_mutated,
                    )
                    return
        except BudgetExceededError as exc:
            # A hard limit broke mid-turn (one response overspent the reserve): pause without
            # another paid turn, keeping the history valid for a continuation.
            _fill_missing_results(messages)
            await self._wind_down(
                run_id,
                request,
                api_key,
                messages,
                visible,
                budget,
                exc.budget,
                run_mutated,
                summarize=False,
            )

    async def _maybe_warn(
        self, run_id: str, messages: list[Message], budget: RunBudget, state: RunState
    ) -> None:
        """Once per run, at 85% of any budget, ask the agent to wrap up."""
        if state.warned:
            return
        name, share = budget.usage_fraction()
        if share < WIND_DOWN_WARNING_SHARE:
            return
        state.warned = True
        percent = min(100, int(share * 100))
        messages.append(
            {
                "role": "user",
                "content": WRAP_UP_NOTE.format(budget=f"The {name}", percent=percent),
            }
        )
        await self.append(
            run_id, "loop.note", {"kind": "budget_warning", "budget": name, "percent": percent}
        )

    async def _wind_down(
        self,
        run_id: str,
        request: AgentRunRequest,
        api_key: str,
        messages: list[Message],
        visible: list[Message],
        budget: RunBudget,
        reason: str,
        run_mutated: bool,
        *,
        summarize: bool = True,
    ) -> None:
        """End the run with a summary and pause it so it can continue later (3.3).

        The summary turn uses the session's tool definitions with tool calls forbidden, so it
        extends the cached prefix; it is funded from the budget's reserve. A budget pause is
        resumed only with a new budget; a no-progress pause resumes with the remaining one.
        """
        state = self._get_state(run_id, request)
        plan_text = state.plan.render()
        why = WIND_DOWN_REASONS.get(reason, f"the {reason} limit was reached.")
        summary = ""
        usage: dict[str, Any] = {}
        if summarize:
            prompt = WIND_DOWN_REQUEST.format(why=why[0].upper() + why[1:]) + plan_note(
                plan_text
            )
            try:
                turn = await self._summary_turn(
                    run_id,
                    request,
                    api_key,
                    messages,
                    prompt,
                    budget,
                    turn_timeout=max(10.0, budget.remaining_wall_seconds),
                )
            except ProviderError:
                turn = None
            if turn is not None:
                usage = dict(turn.usage)
                summary = str(turn.content or "").strip()
                if summary:
                    # Tool calls are forbidden here; drop any a model sent anyway, so the
                    # history stays valid for a continuation.
                    messages.append({"role": "user", "content": prompt})
                    messages.append(
                        {
                            key: value
                            for key, value in turn.message.items()
                            if key != "tool_calls"
                        }
                    )
        if not summary:
            summary = f"I stopped because {why}"
            if request.mode == "agent":
                summary += " Staged changes are kept; review them with Status or publish them."
            messages.append({"role": "assistant", "content": summary})
        display = summary
        if plan_text and plan_text not in summary:
            display += f"\n\nPlan:\n{plan_text}"
        await self.append(run_id, "model.delta", {"text": display})
        await self.append(
            run_id, "usage.updated", {**usage, "budget": budget.snapshot(), **budget.usage()}
        )
        transcript = [*visible, {"role": "assistant", "content": display}]
        self._save_turn(run_id, request, messages, transcript, budget, True)
        budget_pause = reason != "no_progress"
        await self._pause(
            run_id,
            "budget" if budget_pause else reason,
            budget,
            budget_name=reason if budget_pause else None,
            continuation="new_budget" if budget_pause else "resume",
            staged_changes=run_mutated,
            plan=state.plan.to_dict() if not state.plan.empty else None,
        )

    async def _pause(self, run_id: str, reason: str, budget: RunBudget, **details: Any) -> None:
        """Journal a resumable ``run.paused`` with ``details`` beside the reason."""
        await self.append(
            run_id,
            "run.paused",
            {"reason": reason, "resumable": True, **details, "budget": budget.snapshot()},
        )

    # -- compaction ----------------------------------------------------------------------------

    # -- tools ---------------------------------------------------------------------------------

    async def _execute_parallel_group(
        self,
        run_id: str,
        request: AgentRunRequest,
        group: list[dict[str, Any]],
        budget: RunBudget,
        profile: BudgetProfile,
        *,
        output_truncated: bool = False,
    ) -> list[list[Message]]:
        """Run independent read-only calls concurrently; each fills its own message buffer so
        results can be appended in the original call order.

        Exact duplicate reads in one batch share the first call's result: the duplicate gets a
        one-line pointer without spending an executor call.
        """
        limiter = asyncio.Semaphore(MAX_PARALLEL_TOOL_CALLS)
        buffers: list[list[Message]] = [[] for _ in group]
        cap = profile.result_cap("read") - READ_OVERHEAD_BYTES
        first_by_key: dict[tuple[Any, ...], str] = {}
        scheduled: list[tuple[dict[str, Any], list[Message], dict[str, Any] | None]] = []

        async def run_one(
            raw_call: dict[str, Any], buffer: list[Message], parsed: dict[str, Any] | None
        ) -> bool:
            async with limiter:
                return await self._execute_tool_call(
                    run_id,
                    request,
                    raw_call,
                    buffer,
                    budget,
                    profile,
                    track_active=False,
                    output_truncated=output_truncated,
                    arguments=parsed,
                )

        for raw_call, buffer in zip(group, buffers, strict=True):
            request_id, name, raw_arguments = parse_tool_call(raw_call)
            duplicate_of = None
            parsed: dict[str, Any] | None = None
            if name == "read":
                try:
                    parsed = parse_call_arguments(name, raw_arguments)
                    validate_arguments(
                        name, self._schema(self._get_state(run_id, request), name), parsed
                    )
                except ArgumentError:
                    parsed = None
                if parsed is not None:
                    key = read_key(parsed, cap)
                    duplicate_of = first_by_key.get(key)
                    if duplicate_of is None:
                        first_by_key[key] = request_id
            if duplicate_of is None:
                scheduled.append((raw_call, buffer, parsed))
                continue
            path = str((parsed or {}).get("path") or "")
            buffer.append(
                tool_message(
                    request_id,
                    f"read {path}: duplicate of tool call {duplicate_of} in this batch; "
                    "use that result.",
                )
            )
            await self.append(
                run_id,
                "read.duplicate_batch",
                {"path": path, "request_id": request_id, "duplicate_of": duplicate_of},
            )
        await asyncio.gather(*(run_one(*item) for item in scheduled))
        return buffers

    async def _execute_tool_call(
        self,
        run_id: str,
        request: AgentRunRequest,
        raw_call: dict[str, Any],
        messages: list[Message],
        budget: RunBudget,
        profile: BudgetProfile,
        *,
        track_active: bool = True,
        output_truncated: bool = False,
        arguments: dict[str, Any] | None = None,
    ) -> bool:
        """Run one model tool call and append its result; return whether it staged changes.

        ``arguments`` are the call's already parsed and validated arguments, when the caller
        has them (a batch of reads); otherwise they are parsed and validated here.
        """
        request_id, name, raw_arguments = parse_tool_call(raw_call)
        state = self._get_state(run_id, request)
        if name not in state.offered:
            error = format_error(
                "tool.unknown",
                f"no tool named {name or '(empty)'} in {request.mode} mode; available: "
                f"{', '.join(sorted(state.offered))}",
            )
            messages.append(
                tool_message(
                    request_id, await self._failure(run_id, name, raw_arguments, error)
                )
            )
            return False
        if output_truncated and name in MUTATION_TOOLS:
            raw_bytes = len(raw_arguments.encode("utf-8"))
            await self.append(
                run_id,
                "loop.output_truncated",
                {
                    "turn": budget.turns,
                    "tool": name,
                    "raw_argument_bytes": raw_bytes,
                    "output_limit_tokens": profile.max_output_tokens,
                },
            )
            messages.append(
                tool_message(
                    request_id,
                    format_error(
                        "tool.output_truncated",
                        f"the model output limit ({profile.max_output_tokens:,} tokens) cut off "
                        f"this {name} after {raw_bytes:,} argument characters; nothing was "
                        "applied",
                    ),
                )
            )
            return False
        try:
            if arguments is None:
                arguments = parse_call_arguments(
                    name, raw_arguments, output_truncated=output_truncated
                )
                validate_arguments(name, self._schema(state, name), arguments)
        except ArgumentError as exc:
            error = format_error("tool.invalid_arguments", str(exc))
            messages.append(
                tool_message(
                    request_id, await self._failure(run_id, name, raw_arguments, error)
                )
            )
            return False
        if name == "investigate_repository":
            return await self._investigate_repository(
                run_id, request, request_id, arguments, messages, budget
            )
        if name == "update_plan":
            return await self._update_plan(run_id, request_id, arguments, messages)
        if name in WEB_TOOLS:
            return await self._web_tool(
                run_id, request, request_id, name, arguments, messages, budget, profile
            )
        # The approval prompt shows ``description``; the executor never receives it.
        description = arguments.pop("description", None) if name == "bash" else None
        requested_max_bytes = arguments.get("max_bytes") if name == "read" else None
        try:
            if name == "bash":
                _clamp_bash_timeout(arguments, budget)
            executor_arguments = self._executor_arguments(run_id, name, arguments, profile)
            tool_request = ToolRequest(
                request_id, run_id, name, request.mode, executor_arguments
            )
        except (TypeError, ValueError) as exc:
            messages.append(
                tool_message(request_id, format_error("tool.invalid_request", str(exc)))
            )
            return False
        await self.append(
            run_id, "tool.requested", {**tool_request.to_dict(), "budget": budget.snapshot()}
        )
        decision = await self._permission(
            run_id, request, tool_request, budget, description=description
        )
        if decision == PermissionDecision.DENY:
            result = ToolResult(
                request_id, False, output="Permission denied.", error_code="permission.denied"
            )
        else:
            if track_active:
                state.active_request = request_id
            try:
                result = await self.executor.execute(tool_request)
            finally:
                if track_active:
                    state.active_request = None
        # Coverage and guarded-write enrichment must be visible to the journaled result.
        self._observe_files(run_id, name, executor_arguments, result)
        await self.append(run_id, "tool.output", result.to_dict())
        if name == "bash" and bool(result.data.get("rolled_back")):
            await self.append(
                run_id,
                "mutation.rollback",
                {
                    "request_id": request_id,
                    "tool": name,
                    "reason": result.data.get("rollback_reason", "unknown"),
                    "checkpoint_id": result.data.get("checkpoint_id"),
                },
            )
        if result.data.get("checkpoint_id"):
            await self.append(
                run_id,
                "checkpoint.created",
                {
                    "checkpoint_id": str(result.data["checkpoint_id"]),
                    "request_id": request_id,
                    "tool": name,
                },
            )
        text = await self._model_tool_result(
            run_id,
            request_id,
            name,
            executor_arguments,
            result,
            profile,
            requested_max_bytes=requested_max_bytes,
        )
        if not result.ok:
            text = await self._failure(run_id, name, raw_arguments, text)
        workspace_status = result.data.get("workspace_status")
        staged = (
            name in MUTATION_TOOLS
            and result.ok
            and isinstance(workspace_status, dict)
            and bool(workspace_status.get("staged"))
        )
        state.note_progress(name, executor_arguments, text, staged)
        messages.append(tool_message(request_id, text))
        return staged

    def _schema(self, state: RunState, name: str) -> dict[str, Any]:
        schemas = tool_schemas("agent", {name}, bash_description=state.bash_description)
        return schemas[0]["function"]["parameters"] if schemas else {}

    async def _failure(self, run_id: str, name: str, raw_arguments: str, text: str) -> str:
        """Count a failed call; the third identical failure tells the agent to change approach."""
        state = self._state_of(run_id)
        key = hashlib.sha256(
            f"{name}\0{_canonical(raw_arguments)}\0{text.splitlines()[0] if text else ''}".encode()
        ).hexdigest()
        count = state.failures.get(key, 0) + 1
        state.failures[key] = count
        if count < REPEATED_FAILURES:
            return text
        await self.append(
            run_id, "loop.note", {"kind": "repeated_failure", "tool": name, "count": count}
        )
        return f"{text}\n{REPEAT_NOTE.format(count=count)}"

    async def _redact(
        self, run_id: str, request_id: str, name: str, arguments: dict[str, Any], text: str
    ) -> str:
        """Replace secrets before the result enters the history (4.5)."""
        redacted, kinds = self._state_of(run_id).redactor.redact(name, arguments, text)
        if kinds:
            await self.append(
                run_id,
                "secret.redacted",
                {"request_id": request_id, "tool": name, "kinds": kinds},
            )
        return redacted

    async def _model_tool_result(
        self,
        run_id: str,
        request_id: str,
        name: str,
        arguments: dict[str, Any],
        result: ToolResult,
        profile: BudgetProfile,
        *,
        requested_max_bytes: int | None = None,
    ) -> str:
        """The bounded, plain-text model view of one result (each result has its own cap)."""
        coverage = (
            self._read_coverage(run_id, result, profile)
            if name == "read" and result.ok
            else None
        )
        text = format_tool_result(
            name,
            arguments,
            result,
            bash_chars=profile.bash_result_chars,
            coverage=coverage,
            requested_max_bytes=requested_max_bytes,
        )
        text = await self._redact(run_id, request_id, name, arguments, text)
        if name == "read" and result.ok:
            text = self._unchanged_read(
                run_id,
                request_id,
                arguments,
                result,
                text,
                coverage,
                cap=profile.result_cap("read") - READ_OVERHEAD_BYTES,
            )
        cap = profile.result_cap(name)
        bounded, clipped = bound_text(text, cap)
        if clipped:
            await self.append(
                run_id,
                "tool.result_bounded",
                {
                    "request_id": request_id,
                    "tool": name,
                    "original_bytes": len(text.encode("utf-8")),
                    "bounded_bytes": len(bounded.encode("utf-8")),
                    "cap_bytes": cap,
                },
            )
        return bounded

    # -- persistence ---------------------------------------------------------------------------

    async def _fail(
        self,
        run_id: str,
        code: str,
        message: str,
        budget: RunBudget,
        *,
        retryable: bool = False,
    ) -> None:
        await self.append(
            run_id,
            "run.failed",
            {
                "code": code,
                "message": message,
                "retryable": retryable,
                "budget": budget.snapshot(),
            },
        )

    def _save_snapshot(self, run_id, request, messages, visible, budget, safe_to_resume):
        if self.snapshot_saver:
            self.snapshot_saver(
                run_id, request.to_dict(), messages, visible, budget.snapshot(), safe_to_resume
            )

    def _save_turn(self, run_id, request, messages, visible, budget, safe_to_resume):
        if request.session_id and self.session_saver:
            self.session_saver(
                request.session_id, request.workspace_id, request.mode, messages, visible
            )
        self._save_snapshot(run_id, request, messages, visible, budget, safe_to_resume)

    async def _offer_publish(self, run_id: str, approval_policy: str) -> None:
        approval_id = str(uuid.uuid4())
        manifest = await self.executor.manifest(run_id, approval_id)
        if manifest.operations:
            await self.append(
                run_id,
                "checkpoint.created",
                {
                    "checkpoint_id": manifest.approval_id,
                    "publish_manifest": manifest.to_dict(),
                    "auto_publish": approval_policy == "auto",
                },
            )

    # -- repository investigation ----------------------------------------------------------


def tool_call_groups(
    tool_calls: tuple[dict[str, Any], ...] | list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Group a turn's calls for execution, preserving order.

    Runs of consecutive parallel-safe (read-only, independent) calls form one concurrent
    group; every other call (mutations, Bash, investigation, malformed calls) is its own
    serialized group, so a read issued after a write still observes that write.
    """
    groups: list[list[dict[str, Any]]] = []
    previous_parallel = False
    for raw_call in tool_calls:
        parallel = parse_tool_call(raw_call)[1] in PARALLEL_SAFE_TOOLS
        if parallel and previous_parallel:
            groups[-1].append(raw_call)
        else:
            groups.append([raw_call])
        previous_parallel = parallel
    return groups


def _history_without_context(messages: list[Message]) -> list[Message]:
    """History from a list without the cache-stable layout (a fresh session, or one saved by
    an earlier gateway version): leading system messages and legacy context are dropped; any
    other system message becomes a user note, since providers may hoist system messages."""
    history = []
    for index, item in enumerate(messages):
        if item.get("role") != "system":
            history.append(dict(item))
            continue
        content = str(item.get("content") or "")
        if index < system_prefix_length(messages) or content.startswith(
            LEGACY_CONTEXT_PREFIXES
        ):
            continue
        history.append({"role": "user", "content": f"CONTEXT NOTE: {content}"})
    return history


def _fill_missing_results(messages: list[Message]) -> None:
    """Give every tool call of the newest assistant message a result, so the history stays
    valid when a turn is cut short."""
    for index in range(len(messages) - 1, -1, -1):
        item = messages[index]
        if item.get("role") != "assistant":
            continue
        answered = {
            str(entry.get("tool_call_id"))
            for entry in messages[index + 1 :]
            if entry.get("role") == "tool"
        }
        for raw_call in item.get("tool_calls") or ():
            call_id = parse_tool_call(raw_call)[0] if isinstance(raw_call, dict) else ""
            if call_id and call_id not in answered:
                messages.append(tool_message(call_id, NOT_EXECUTED))
        return


def _canonical(raw_arguments: str) -> str:
    try:
        return json.dumps(json.loads(raw_arguments), sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return raw_arguments


def _clamp_bash_timeout(arguments: dict[str, Any], budget: RunBudget) -> None:
    """Never let one command outlive the run's remaining wall time.

    Under a second left is a spent wall-time budget: the loop winds the run down.
    """
    remaining = budget.remaining_wall_seconds
    if remaining < 1:
        raise BudgetExceededError(
            "wall-time", budget.elapsed_seconds, budget.max_wall_seconds, "seconds"
        )
    requested = arguments.get("timeout_seconds", 60)
    if isinstance(requested, int) and not isinstance(requested, bool):
        arguments["timeout_seconds"] = min(requested, max(1, int(remaining)))
