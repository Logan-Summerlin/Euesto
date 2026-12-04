"""Provider retries shared by the agent loop and the investigation loop."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from server.openrouter.errors import ProviderError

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
