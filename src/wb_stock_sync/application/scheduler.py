"""Periodic scheduler: immediate first pass, fixed interval, no queued catch-up."""

import asyncio
import logging
from collections.abc import Awaitable, Callable


async def run_periodic(
    run_once: Callable[[], Awaitable[object]],
    interval: int,
    *,
    stop: asyncio.Event,
    clock: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    next_tick = clock() + interval

    async def safe_tick() -> None:
        try:
            await run_once()
        except Exception:
            logging.getLogger("wb_stock_sync.scheduler").error("periodic_run_failed")

    await safe_tick()
    while not stop.is_set():
        delay = next_tick - clock()
        if delay > 0:
            await sleep(delay)
        if stop.is_set():
            return
        now = clock()
        if now > next_tick:
            missed = int((now - next_tick) // interval) + 1
            next_tick += missed * interval
            continue
        await safe_tick()
        next_tick += interval
