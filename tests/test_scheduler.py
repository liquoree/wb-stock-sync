import asyncio

from wb_stock_sync.application.scheduler import run_periodic


def test_periodic_starts_immediately_and_skips_missed_ticks() -> None:
    now = [0.0]
    calls = [0]
    slept: list[float] = []
    stop = asyncio.Event()

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    async def run_once() -> None:
        calls[0] += 1
        if calls[0] == 1:
            now[0] += 25
        else:
            stop.set()

    asyncio.run(run_periodic(run_once, 10, stop=stop, clock=lambda: now[0], sleep=sleep))
    assert calls[0] == 2
    assert slept == [5]
    assert now[0] == 30


def test_periodic_survives_a_failed_run_and_reaches_the_next_tick() -> None:
    now = [0.0]
    calls = [0]
    slept: list[float] = []
    stop = asyncio.Event()

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    async def run_once() -> None:
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("test-only")
        stop.set()

    asyncio.run(run_periodic(run_once, 60, stop=stop, clock=lambda: now[0], sleep=sleep))
    assert calls[0] == 2 and slept == [60]
