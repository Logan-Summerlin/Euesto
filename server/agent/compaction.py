"""Context compaction: the high-water marks, the prompt estimate, and the handoff that
compacts a run's context back to the low-water mark."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

from server.openrouter.agent import AgentTurn, system_prefix_length, tool_schemas
from server.openrouter.errors import ProviderError
from shared.requests import AgentRunRequest
from shared.tools import (
    ToolRequest,
)

from .budgets import (
    BudgetProfile,
    RunBudget,
)
from .context import compact_agent_context, estimate_message_tokens
from .plan import plan_note
from .results import (
    bound_text,
    format_tool_result,
)
from .session_context import (
    HANDOFF_HEADER,
)
from .tool_calls import Message
from .turns import SUMMARY_MAX_TOKENS

# Compaction: the high-water mark is the smallest of the profile's working-set cap, this share
# of the window, and what the window can still hold after one full output turn and one large
# result; compaction returns to a third of it.
HIGH_WATER_WINDOW_SHARE = 0.75
LOW_WATER_SHARE = 1 / 3
HARD_CEILING_WINDOW_SHARE = 0.9
# Room for one turn's output plus one large result (the ``read`` cap in tokens) below the high
# water, so a single over-large turn can never fill the request budget.
TURN_GROWTH_RESERVE_TOKENS = 32_000
MIN_HIGH_WATER_TOKENS = 4_000
# The effective mark is never below what the fixed context needs: the leading system prefix,
# one newest exchange that ``recent_exchanges`` always keeps, and the hysteresis that keeps the
# compacted context below the trigger.
EXCHANGE_RESERVE_TOKENS = 2_000
COMPACTION_HYSTERESIS_TOKENS = 2_000
# Room for ``HANDOFF_REQUEST`` and provider framing in the summary call, so the summary request
# itself is sent below the effective mark.
COMPACTION_REQUEST_RESERVE_TOKENS = 1_000
# Covers the difference between the local estimate and the provider's own count.
PROMPT_ESTIMATE_MARGIN_TOKENS = 2_000
HANDOFF_REQUEST = (
    "COMPACTION REQUEST (application-generated): the context is about to be compacted and "
    "earlier turns will be removed. Do not call tools. Write a HANDOFF block for yourself, at "
    "most about 1,500 words, with these headings:\n"
    "Objective and constraints\nDecisions made\nFiles touched (from the fresh status below)\n"
    "Commands run and their results\nPlan state and open questions\nNext steps"
)
# The compaction handoff carries a fresh read-only status snapshot, bounded like other results.
STATUS_SNAPSHOT_BYTES = 4_000


class ContextFloorTooLarge(Exception):
    """The fixed session context cannot fit the request's prompt budget.

    Raised before an over-limit provider call: a window that cannot hold the static prefix, one
    exchange, and one output turn is a configuration error, not a prompt to send.
    """


@dataclass(frozen=True, slots=True)
class HighWater:
    """The compaction marks of one check: the request-derived mark, the fixed-context floor, the
    floor learned from a previous compaction, and the effective mark they produce."""

    requested: int
    floor: int
    learned: int
    effective: int
    binding: str


@dataclass(slots=True)
class ContextMeter:
    """Compaction accounting: the measured tool-schema overhead, the provider's framed-prompt
    overhead over the local estimate, the previous turn's actual prompt, and the floor learned
    from a compaction that could not reach the low-water mark."""

    schema_tokens: int | None = None
    prompt_overhead: int = 0
    last_prompt_tokens: int = 0
    last_prompt_message_count: int = 0
    compaction_floor: int = 0


class CompactionMixin:
    """``AgentRuntime``'s compaction steps; they use its run state, journal, and executor."""

    def _schema_overhead(self, run_id: str, request: AgentRunRequest) -> int:
        """The measured token cost of the offered tool schemas, computed once per run.

        The schemas are fixed for the session and the provider counts them on every call, but
        ``estimate_message_tokens`` serializes messages only; without this the local estimate
        understates every prompt by the size of the tool list.
        """
        state = self._get_state(run_id, request)
        if state.meter.schema_tokens is not None:
            return state.meter.schema_tokens
        schemas = tool_schemas(
            request.mode, state.offered, bash_description=state.bash_description
        )
        serialized = json.dumps(schemas, ensure_ascii=False, separators=(",", ":"))
        tokens = estimate_message_tokens([{"role": "system", "content": serialized}])
        state.meter.schema_tokens = tokens
        return tokens

    def _observe_prompt(
        self, run_id: str, request: AgentRunRequest, messages: list[Message], turn: AgentTurn
    ) -> None:
        """Record the provider's own prompt count as a lower bound for the next estimate."""
        prompt_tokens = int(turn.usage.get("prompt_tokens") or 0)
        if prompt_tokens <= 0:
            return
        schema_tokens = self._schema_overhead(run_id, request)
        overhead = max(0, prompt_tokens - estimate_message_tokens(messages) - schema_tokens)
        meter = self._get_state(run_id, request).meter
        meter.prompt_overhead = max(meter.prompt_overhead, overhead)
        meter.last_prompt_tokens = prompt_tokens
        meter.last_prompt_message_count = len(messages)

    def _prompt_estimate(
        self, run_id: str, request: AgentRunRequest, messages: list[Message]
    ) -> int:
        """The best estimate of the next prompt: local estimate plus framing and margin, or the
        previous actual prompt plus the messages added since
        (archived-doc/context-compaction-limits-plan.md §3.4). The previous actual count is a
        lower bound, so a provider that reports more than the local estimate is never ignored."""
        meter = self._get_state(run_id, request).meter
        local = (
            estimate_message_tokens(messages)
            + self._schema_overhead(run_id, request)
            + meter.prompt_overhead
            + PROMPT_ESTIMATE_MARGIN_TOKENS
        )
        if meter.last_prompt_tokens <= 0:
            return local
        index = min(meter.last_prompt_message_count, len(messages))
        return max(local, meter.last_prompt_tokens + estimate_message_tokens(messages[index:]))

    def _effective_high_water(
        self,
        run_id: str,
        request: AgentRunRequest,
        profile: BudgetProfile,
        messages: list[Message],
    ) -> HighWater:
        """The mark compaction actually works against, including any floor learned this run."""
        return effective_high_water(
            request,
            profile,
            messages,
            learned=self._get_state(run_id, request).meter.compaction_floor,
        )

    async def _fresh_status(self, run_id: str, request: AgentRunRequest) -> str:
        """Refresh staged status for the compaction handoff (the summary turn cannot call tools)."""
        request_id = str(uuid.uuid4())
        try:
            result = await self.executor.execute(
                ToolRequest(request_id, run_id, "status", request.mode, {})
            )
        except Exception as exc:
            return await self._status_unavailable(run_id, request_id, str(exc))
        if not result.ok:
            return await self._status_unavailable(
                run_id, request_id, result.output or result.error_code or "status failed"
            )
        text = format_tool_result("status", {}, result)
        bounded, _clipped = bound_text(text, STATUS_SNAPSHOT_BYTES)
        counts = result.data.get("counts")
        if not isinstance(counts, dict):
            counts = {}
        await self.append(
            run_id,
            "context.status_snapshot",
            {"ok": True, "counts": counts, "bytes": len(bounded.encode("utf-8"))},
        )
        return bounded

    async def _status_unavailable(self, run_id: str, request_id: str, message: str) -> str:
        text = "status unavailable; run status after compaction"
        await self.append(
            run_id,
            "context.status_snapshot",
            {"ok": False, "counts": None, "bytes": len(text.encode("utf-8"))},
        )
        await self.append(
            run_id,
            "context.status_unavailable",
            {"request_id": request_id, "message": " ".join(message.split())[:500]},
        )
        return text

    async def _maybe_compact(
        self,
        run_id: str,
        request: AgentRunRequest,
        api_key: str,
        messages: list[Message],
        budget: RunBudget,
        profile: BudgetProfile,
    ) -> list[Message]:
        """Compact at the effective high-water mark, back down to the low-water mark.

        The trigger sits one summary request below the effective mark, so the summary call
        itself is sent below the mark (archived-doc/context-compaction-limits-plan.md
        §3.3).
        """
        # The base mark ignores the learned floor, so the post-compaction check can tell whether
        # the requested mark is working again
        # (archived-doc/context-compaction-limits-plan.md §3.5).
        base = effective_high_water(request, profile, messages)
        mark = self._effective_high_water(run_id, request, profile, messages)
        trigger = _trigger_tokens(mark.effective)
        before = self._prompt_estimate(run_id, request, messages)
        if before < trigger:
            return messages
        low = max(1_000, int(mark.effective * LOW_WATER_SHARE))
        plan = plan_note(self._get_state(run_id, request).plan.render())
        status_text = await self._fresh_status(run_id, request)
        status_prompt_note = (
            '\n\nFresh staged status (application-generated; use this for "Files touched"):\n'
            f"{status_text}"
        )
        status_handoff_note = f"\n\nFresh staged status (application-generated):\n{status_text}"
        prefix_length = system_prefix_length(messages)
        prefix, history = messages[:prefix_length], messages[prefix_length:]
        summary_usage: dict[str, Any] = {}
        method = "summary"
        try:
            turn = await self._summary_turn(
                run_id,
                request,
                api_key,
                messages,
                f"{HANDOFF_REQUEST}{status_prompt_note}",
                budget,
            )
            summary_usage = dict(turn.usage)
            handoff = str(turn.content or "").strip()
            if not handoff:
                raise ValueError("empty handoff")
            handoff_message = {
                "role": "user",
                "content": f"{HANDOFF_HEADER} (written by you before earlier turns were "
                f"compacted away)\n{handoff[: SUMMARY_MAX_TOKENS * 6]}{plan}"
                f"{status_handoff_note}",
            }
            room = max(500, low - estimate_message_tokens([*prefix, handoff_message]))
            compacted = [*prefix, handoff_message, *recent_exchanges(history, room)]
        except (ProviderError, ValueError):
            method = "deterministic"
            body = compact_agent_context(
                history, max(500, low - estimate_message_tokens(prefix)), summary_role="user"
            )
            if plan or status_text:
                body = [
                    {
                        "role": "user",
                        "content": f"{HANDOFF_HEADER}{plan}{status_handoff_note}",
                    },
                    *body,
                ]
            compacted = [*prefix, *body]
        window = request.context_limit_tokens
        after_raw = estimate_message_tokens(compacted)
        if after_raw > int(window * HARD_CEILING_WINDOW_SHARE):
            body = compact_agent_context(
                compacted[prefix_length:],
                max(500, int(window * 0.8) - estimate_message_tokens(prefix)),
                summary_role="user",
            )
            compacted = [*prefix, *body]
            after_raw = estimate_message_tokens(compacted)
        # The next turn measures the compacted prompt from scratch, not against the index of the
        # pre-compaction list.
        meter = self._get_state(run_id, request).meter
        meter.last_prompt_tokens = 0
        meter.last_prompt_message_count = len(compacted)
        after = self._prompt_estimate(run_id, request, compacted)
        learned = after + COMPACTION_REQUEST_RESERVE_TOKENS + COMPACTION_HYSTERESIS_TOKENS
        fits = learned <= _mark_room(request, profile)
        if after >= _trigger_tokens(base.effective) and fits:
            # The fixed context keeps the compacted prompt at or above what the base mark
            # allows: raise the mark so the run does not pay for a summary turn every iteration
            # (D5). The trigger subtracts the request reserve, so adding it back here keeps the
            # compacted context one full hysteresis below the new trigger. A later compaction
            # that fits the base mark clears it again. A floor that would not fit the window is
            # never recorded: it could only fail the next check closed.
            meter.compaction_floor = learned
            await self.append(
                run_id,
                "context.compaction_floor",
                {
                    "compacted_tokens": after_raw,
                    "requested_high_water_tokens": mark.requested,
                    "effective_high_water_tokens": mark.effective,
                    "floor_tokens": meter.compaction_floor,
                    "trigger_tokens": trigger,
                },
            )
        else:
            meter.compaction_floor = 0
        self._get_state(run_id, request).expected_miss = "compaction"
        await self.append(
            run_id,
            "context.compacted",
            {
                "method": method,
                "tokens_before": before,
                "tokens_after": estimate_message_tokens(compacted),
                "tokens_after_estimated_prompt": after,
                "high_water_tokens": mark.requested,
                "effective_high_water_tokens": mark.effective,
                "trigger_tokens": trigger,
                "low_water_tokens": low,
                "summary_cost": summary_usage.get("cost"),
                "summary_usage": summary_usage,
            },
        )
        budget.check()
        return compacted


def recent_exchanges(history: list[Message], budget_tokens: int) -> list[Message]:
    """The newest messages that fit ``budget_tokens``, cut at a valid tool-call boundary.

    A cut never starts at a tool message, so every tool result keeps its assistant call. At
    least the newest exchange is kept.
    """
    boundaries = [
        index for index, item in enumerate(history) if item.get("role") in {"user", "assistant"}
    ]
    if not boundaries:
        return []
    chosen = boundaries[-1]
    for index in reversed(boundaries):
        if estimate_message_tokens(history[index:]) > budget_tokens:
            break
        chosen = index
    return [dict(item) for item in history[chosen:]]


def _high_water(request: AgentRunRequest, profile: BudgetProfile) -> int:
    """The compaction high-water mark: every bound visible in one place.

    The smallest of the profile's working-set cap, ``HIGH_WATER_WINDOW_SHARE`` of the request's
    prompt budget, and the room the window has left after one full output turn and one large
    result (``TURN_GROWTH_RESERVE_TOKENS``). The capacity bound is what keeps a small window
    from being pushed past what it can actually hold; the floor keeps compaction meaningful on
    a tiny window.
    """
    capacity = (
        request.context_limit_tokens - profile.max_output_tokens - TURN_GROWTH_RESERVE_TOKENS
    )
    threshold = request.compaction_threshold_tokens
    high = min(
        profile.working_set_tokens if threshold is None else threshold,
        int(request.context_limit_tokens * HIGH_WATER_WINDOW_SHARE),
        capacity,
    )
    return max(MIN_HIGH_WATER_TOKENS, high)


def _mark_room(request: AgentRunRequest, profile: BudgetProfile) -> int:
    """The largest mark the request can carry: the 90% clamp and the capacity bound."""
    limit = request.context_limit_tokens
    ceiling = int(limit * HARD_CEILING_WINDOW_SHARE)
    capacity = limit - profile.max_output_tokens - TURN_GROWTH_RESERVE_TOKENS
    return min(ceiling, capacity)


def effective_high_water(
    request: AgentRunRequest,
    profile: BudgetProfile,
    messages: list[Message],
    *,
    learned: int = 0,
) -> HighWater:
    """The mark compaction actually works against.

    The request-derived mark is unchanged (``_high_water``). The effective mark also honours the
    fixed context -- the rendered leading system prefix, one exchange, and the hysteresis that
    keeps a compacted context below the trigger -- and any floor learned from a compaction that
    could not reach the low-water mark. A floor that cannot fit the prompt budget fails closed
    rather than sending a prompt the window cannot hold.
    """
    requested = _high_water(request, profile)
    limit = request.context_limit_tokens
    prefix = estimate_message_tokens(_leading_system(messages))
    floor = prefix + EXCHANGE_RESERVE_TOKENS + COMPACTION_HYSTERESIS_TOKENS
    learned = max(0, learned)
    effective = max(requested, floor, learned)
    if effective > _mark_room(request, profile):
        raise ContextFloorTooLarge(
            "the fixed session context does not fit this model's prompt budget: "
            f"prefix {prefix:,} tokens, requested mark {requested:,} tokens, effective "
            f"mark {effective:,} tokens, prompt budget {limit:,} tokens with a "
            f"{profile.max_output_tokens:,}-token output turn and a "
            f"{TURN_GROWTH_RESERVE_TOKENS:,}-token growth reserve. Choose a larger model "
            "window or a higher compaction threshold."
        )
    return HighWater(
        requested,
        floor,
        learned,
        effective,
        _mark_binding(request, profile, requested, floor, learned, effective),
    )


def _trigger_tokens(effective: int) -> int:
    """Compact one summary request below the effective mark, never below the protocol floor."""
    return max(MIN_HIGH_WATER_TOKENS, effective - COMPACTION_REQUEST_RESERVE_TOKENS)


def _request_binding(request: AgentRunRequest, profile: BudgetProfile) -> str:
    """Which bound produced the request-derived mark: ``capacity`` or the user/profile request."""
    limit = request.context_limit_tokens
    capacity = limit - profile.max_output_tokens - TURN_GROWTH_RESERVE_TOKENS
    threshold = request.compaction_threshold_tokens
    requested_bound = profile.working_set_tokens if threshold is None else threshold
    if capacity <= min(requested_bound, int(limit * HIGH_WATER_WINDOW_SHARE)):
        return "capacity"
    return "requested"


def _mark_binding(
    request: AgentRunRequest,
    profile: BudgetProfile,
    requested: int,
    floor: int,
    learned: int,
    effective: int,
) -> str:
    """Name the term that set the effective mark: ``learned``, ``prefix``, ``capacity``, or
    ``requested``. A tie prefers the request-derived mark, so the reason stays the one a reader
    would expect."""
    if effective == requested:
        return _request_binding(request, profile)
    if effective == learned:
        return "learned"
    if effective == floor:
        return "prefix"
    return "requested"


def _mark_payload(mark: HighWater) -> dict[str, Any]:
    return {
        "requested_tokens": mark.requested,
        "effective_tokens": mark.effective,
        "floor_tokens": mark.floor,
        "learned_tokens": mark.learned,
        "binding": mark.binding,
    }


def _leading_system(messages: list[Message]) -> list[Message]:
    return messages[: system_prefix_length(messages)]
