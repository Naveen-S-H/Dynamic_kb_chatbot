import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass
import math
import time
from typing import Protocol


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    """Outcome of a single rate-limit check."""

    allowed: bool
    remaining: int
    retry_after: int


class RateLimiter(Protocol):
    """Abstract rate-limiter interface so in-memory can be swapped for Redis later."""

    async def check(self, key: str, limit: int, window_sec: int) -> RateLimitResult:
        """Record/evaluate a request for `key` under `(limit, window_sec)`."""
        ...


class InMemorySlidingWindowRateLimiter:
    """Async sliding-window rate limiter keyed by caller IP + route prefix."""

    def __init__(self) -> None:
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def check(self, key: str, limit: int, window_sec: int) -> RateLimitResult:
        """Evaluate whether `key` is within `limit` requests over `window_sec`."""
        now = time.monotonic()
        cutoff = now - window_sec

        async with self._lock:
            timestamps = self._events[key]
            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()

            if len(timestamps) >= limit:
                oldest = timestamps[0]
                retry_after = max(1, math.ceil(window_sec - (now - oldest)))
                return RateLimitResult(allowed=False, remaining=0, retry_after=retry_after)

            timestamps.append(now)
            remaining = max(0, limit - len(timestamps))
            return RateLimitResult(allowed=True, remaining=remaining, retry_after=0)
