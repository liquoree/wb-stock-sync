"""Async request pacing with a shared, extendable cooldown."""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable

AsyncSleep = Callable[[float], Awaitable[None]]


class RateLimitDeadlineExceeded(TimeoutError):
    """The next permitted request would start after its run deadline."""


class AsyncRateLimiter:
    """Serializes request start slots and lets responses pause all future callers."""

    def __init__(
        self,
        interval: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: AsyncSleep = asyncio.sleep,
    ) -> None:
        if not math.isfinite(interval) or interval < 0:
            raise ValueError("interval must be a finite non-negative number")
        self.interval = interval
        self._clock = clock
        self._sleep = sleep
        self._acquire_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._next_allowed = 0.0
        self._paused_until = 0.0

    async def acquire(self, *, deadline: float | None = None) -> None:
        """Reserve a paced start slot, rechecking pauses that arrive while waiting."""
        async with self._acquire_lock:
            while True:
                async with self._state_lock:
                    now = self._clock()
                    ready = max(self._next_allowed, self._paused_until)
                    if deadline is not None and max(now, ready) >= deadline:
                        raise RateLimitDeadlineExceeded
                    delay = max(0.0, ready - now)
                if delay > 0:
                    await self._sleep(delay)

                async with self._state_lock:
                    now = self._clock()
                    if deadline is not None and now >= deadline:
                        raise RateLimitDeadlineExceeded
                    if now < max(self._next_allowed, self._paused_until):
                        continue
                    self._next_allowed = now + self.interval
                    return

    async def pause_for(self, seconds: float) -> None:
        """Extend (never shorten) the shared cooldown."""
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("pause must be a finite non-negative number")
        async with self._state_lock:
            until = self._clock() + seconds
            self._paused_until = max(self._paused_until, until)
            self._next_allowed = max(self._next_allowed, self._paused_until)
