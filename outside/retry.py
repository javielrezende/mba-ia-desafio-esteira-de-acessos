"""Retry with exponential backoff for calls to the Nimbus systems (guarantee 3).

Retry lives here, per call, and not in the workflow node: ADK's node
`RetryConfig` re-runs the whole node and does not persist the attempt count
across a resume. Every client operation is written so that repeating it never
creates a second effect (see each client's docstring).
"""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from env import RETRY_INITIAL_DELAY_SECONDS, RETRY_MAX_ATTEMPTS, RETRY_MAX_DELAY_SECONDS

logger = logging.getLogger(__name__)

T = TypeVar("T")


class TransientError(Exception):
    """The system did not answer reliably (503, 504, timeout, connection error).

    The effect may or may not have been applied: the next attempt must check.
    """


class PermanentError(Exception):
    """Unexpected answer that repeating will not fix (e.g. 422)."""


class RetriesExhausted(Exception):
    """The system kept failing after every allowed attempt."""


def backoff_delay(attempt: int) -> float:
    """Delay before attempt `attempt + 1`: exponential, capped, with jitter."""
    base = min(RETRY_INITIAL_DELAY_SECONDS * (2 ** (attempt - 1)), RETRY_MAX_DELAY_SECONDS)
    return base * random.uniform(0.8, 1.2)


async def with_retry(operation: Callable[[int], Awaitable[T]], description: str) -> T:
    """Run `operation(attempt)` until it returns, retrying on TransientError.

    Args:
        operation: One attempt; receives the attempt number (1-based).
        description: Used in logs and in the final error.

    Raises:
        RetriesExhausted: every attempt raised TransientError.
        PermanentError: propagated at once, no retry.
    """
    for attempt in range(1, RETRY_MAX_ATTEMPTS + 1):
        try:
            return await operation(attempt)
        except TransientError as error:
            if attempt == RETRY_MAX_ATTEMPTS:
                raise RetriesExhausted(f"{description}: {error} after {attempt} attempts") from error
            delay = backoff_delay(attempt)
            logger.warning("%s failed (%s), attempt %d; retrying in %.1fs", description, error, attempt, delay)
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")
