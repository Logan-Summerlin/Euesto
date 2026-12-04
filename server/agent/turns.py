"""Provider retries shared by the agent loop and the investigation loop."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from server.openrouter.agent import AgentTurn, agent_turn
from server.openrouter.errors import REASONING_EFFORT_REJECTED, ProviderError
from shared.requests import AgentRunRequest, reasoning_fallback, reasoning_payload_effort

from .budgets import (
    RunBudget,
    resolve_budget_profile,
)
from .tool_calls import Message
from .usage import MAX_TRACKED_SESSIONS, TurnRecord, UsageLedger, classify_cache_miss

T = TypeVar("T")

PROVIDER_ATTEMPTS = 3
RETRY_BASE_DELAY = 1.0
RETRY_MULTIPLIER = 3.0


async def with_provider_retries(
    attempt: Callable[[], Awaitable[T]],
    *,
    step_down: Callable[[ProviderError], Awaitable[bool]] | None = None,
    can_wait: Callable[[float], bool] | None = None,
    on_retry: Callable[[int, ProviderError, float], Awaitable[None]] | None = None,
) -> T:
    """Run ``attempt`` up to ``PROVIDER_ATTEMPTS`` times, retrying retryable provider errors.

    Waits are jittered and grow by ``RETRY_MULTIPLIER``; a retry resends the same request.
    ``step_down`` may answer an error by changing the request, which is retried at once and
    still counts as an attempt. ``can_wait`` refuses a wait the caller's time cannot afford, and
    ``on_retry(attempt, error, wait)`` journals a retry before the wait.
    """
    delay = RETRY_BASE_DELAY
    for number in range(1, PROVIDER_ATTEMPTS + 1):
        try:
            return await attempt()
        except ProviderError as exc:
            last = number == PROVIDER_ATTEMPTS
            if not last and step_down is not None and await step_down(exc):
                continue
            wait = delay * random.uniform(0.5, 1.5)
            if not exc.retryable or last or (can_wait is not None and not can_wait(wait)):
                raise
            if on_retry is not None:
                await on_retry(number, exc, wait)
            await asyncio.sleep(wait)
            delay *= RETRY_MULTIPLIER
    raise AssertionError("unreachable")


Append = Callable[[str, str, dict[str, Any]], Awaitable[Any]]
SUMMARY_MAX_TOKENS = 2_500
# Streamed text is journaled as ``model.stream`` at a bounded rate (3.1).
STREAM_FLUSH_SECONDS = 0.5
STREAM_FLUSH_CHARS = 4_000
STREAM_MAX_CHARS = 64_000


class _DeltaJournal:
    """Journal streamed text as ``model.stream`` events, coalesced and capped per turn."""

    def __init__(self, append: Append, run_id: str, turn: int):
        self.append = append
        self.run_id = run_id
        self.turn = turn
        self.buffer: list[str] = []
        self.pending = 0
        self.sent = 0
        self.last = time.monotonic()

    async def __call__(self, text: str) -> None:
        if self.sent >= STREAM_MAX_CHARS:
            return
        self.buffer.append(text)
        self.pending += len(text)
        now = time.monotonic()
        if self.pending >= STREAM_FLUSH_CHARS or now - self.last >= STREAM_FLUSH_SECONDS:
            await self.flush()

    async def flush(self) -> None:
        if not self.buffer:
            return
        text = "".join(self.buffer)[: max(0, STREAM_MAX_CHARS - self.sent)]
        self.buffer.clear()
        self.pending = 0
        self.last = time.monotonic()
        if not text:
            return
        self.sent += len(text)
        await self.append(
            self.run_id,
            "model.stream",
            {"turn": self.turn, "text": text, "capped": self.sent >= STREAM_MAX_CHARS},
        )


class TurnsMixin:
    """``AgentRuntime``'s model turns: provider calls with retries, and their usage records."""

    async def _summary_turn(
        self,
        run_id: str,
        request: AgentRunRequest,
        api_key: str,
        messages: list[Message],
        prompt: str,
        budget: RunBudget,
        *,
        turn_timeout: float | None = None,
    ) -> AgentTurn:
        """One tool-free turn after ``messages`` that answers ``prompt`` (a wind-down summary
        or a compaction handoff). Its usage is charged without a check: the response is paid
        for, and the caller enforces the limits before its next step."""
        turn = await self._model_turn(
            run_id,
            request,
            api_key,
            [*messages, {"role": "user", "content": prompt}],
            allowed_tools=set(),
            max_tokens=SUMMARY_MAX_TOKENS,
            reasoning_effort="low" if request.reasoning_effort else None,
            turn_timeout=turn_timeout,
        )
        budget.add_usage(turn.usage, check=False)
        return turn

    async def _model_turn(
        self,
        run_id: str,
        request: AgentRunRequest,
        api_key: str,
        messages: list[Message],
        *,
        allowed_tools: set[str] | None = None,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
        stream: bool = False,
        turn_timeout: float | None = None,
    ) -> AgentTurn:
        """One provider call with jittered retries; a retry resends the identical payload.

        Every call offers the session's tool shape (``RunState``), so summary and handoff
        turns extend the same cached prefix. ``stream`` journals the text as it arrives.
        """
        state = self._get_state(run_id, request)
        profile = resolve_budget_profile(request.budget_profile)
        ceiling = float(profile.turn_ceiling_seconds)
        if turn_timeout is not None:
            ceiling = min(ceiling, turn_timeout)
        if stream:
            state.streamed_turns += 1
        stepped = False

        async def attempt() -> AgentTurn:
            deltas = (
                _DeltaJournal(self.append, run_id, state.streamed_turns) if stream else None
            )
            turn = await agent_turn(
                request.model,
                messages,
                api_key,
                request.mode,
                request.provider_preferences,
                allowed_tools,
                offered_tools=state.offered,
                bash_description=state.bash_description,
                idle_timeout=float(profile.turn_idle_seconds),
                turn_timeout=ceiling,
                session_id=request.session_id or run_id,
                max_tokens=max_tokens,
                reasoning_effort=reasoning_effort,
                on_delta=deltas,
            )
            if deltas is not None:
                await deltas.flush()
            return turn

        async def step_down(exc: ProviderError) -> bool:
            # Retry once a level down; the lower level holds for the rest of the run.
            nonlocal reasoning_effort, stepped
            lower = reasoning_fallback(reasoning_effort)
            if exc.code != REASONING_EFFORT_REJECTED or lower is None or stepped:
                return False
            stepped = True
            await self.append(
                run_id,
                "reasoning.effort_clamped",
                {
                    "requested": reasoning_payload_effort(reasoning_effort),
                    "sent": reasoning_payload_effort(lower),
                    "selection": lower,
                    "message": str(exc)[:500],
                },
            )
            reasoning_effort = state.effort = lower
            return True

        async def on_retry(number: int, exc: ProviderError, wait: float) -> None:
            await self.append(
                run_id,
                "model.retry",
                {
                    "attempt": number,
                    "max_attempts": PROVIDER_ATTEMPTS,
                    "code": exc.code,
                    "message": str(exc)[:500],
                    "delay_seconds": round(wait, 3),
                },
            )

        return await with_provider_retries(attempt, step_down=step_down, on_retry=on_retry)

    async def _record_turn(
        self, run_id: str, request: AgentRunRequest, turn: AgentTurn, budget: RunBudget
    ) -> None:
        """Journal one turn's usage and classify any prompt-cache miss."""
        key = session_key(request, run_id)
        previous = self._last_turn.get(key)
        now = time.monotonic()
        model_and_mode = f"{request.model}|{request.mode}"
        state = self._get_state(run_id, request)
        expected, state.expected_miss = state.expected_miss, None
        cause = classify_cache_miss(
            previous,
            turn.usage,
            provider=turn.provider,
            model_and_mode=model_and_mode,
            now=now,
            expected=expected,
        )
        ledger = self._session_ledger(request, run_id)
        ledger.add(turn.usage)
        payload = {
            "turn": budget.turns,
            "prompt_tokens": turn.usage.get("prompt_tokens"),
            "cached_tokens": turn.usage.get("cached_tokens"),
            "cache_write_tokens": turn.usage.get("cache_write_tokens"),
            "completion_tokens": turn.usage.get("completion_tokens"),
            "reasoning_tokens": turn.usage.get("reasoning_tokens"),
            "cost": turn.usage.get("cost"),
            "provider": turn.provider,
            "model": turn.model or request.model,
            "finish_reason": turn.finish_reason,
            "miss_cause": cause,
            "previous_prompt_tokens": previous.prompt_tokens if previous else None,
            "run": budget.usage(),
            "session": ledger.summary(),
        }
        await self.append(run_id, "usage.turn", payload)
        if cause == "unexpected":
            await self.append(
                run_id,
                "cache.unexpected_miss",
                {
                    "turn": budget.turns,
                    "provider": turn.provider,
                    "prompt_tokens": turn.usage.get("prompt_tokens"),
                    "cached_tokens": turn.usage.get("cached_tokens"),
                    "previous_prompt_tokens": previous.prompt_tokens if previous else None,
                },
            )
        prompt_tokens = int(turn.usage.get("prompt_tokens") or 0)
        self._last_turn[key] = TurnRecord(
            prompt_tokens,
            turn.provider or (previous.provider if previous else None),
            model_and_mode,
            now,
        )
        self._last_turn.move_to_end(key)
        while len(self._last_turn) > MAX_TRACKED_SESSIONS:
            self._last_turn.popitem(last=False)

    def _session_ledger(self, request: AgentRunRequest, run_id: str) -> UsageLedger:
        key = session_key(request, run_id)
        ledger = self._session_usage.get(key)
        if ledger is None:
            ledger = self._session_usage[key] = UsageLedger()
        self._session_usage.move_to_end(key)
        while len(self._session_usage) > MAX_TRACKED_SESSIONS:
            self._session_usage.popitem(last=False)
        return ledger


def session_key(request: AgentRunRequest, run_id: str) -> str:
    """The key of a run's session: its session id, or the run itself for a one-off run."""
    return request.session_id or f"run:{run_id}"
