"""Bounded stock delivery with readback-based per-size outcomes."""

import asyncio
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from wb_stock_sync.adapters.files import Snapshot, assert_snapshot_current
from wb_stock_sync.adapters.wb import InventoryStock, WBApi, WBApiError
from wb_stock_sync.domain.csv_rules import InputError
from wb_stock_sync.domain.mapping import StockOperation
from wb_stock_sync.settings import Settings

ItemState = Literal["confirmed", "unconfirmed", "rejected", "unknown", "skipped"]
RunState = Literal["completed", "partial", "failed", "blocked", "dry_run"]


@dataclass(frozen=True, slots=True)
class DeliveryItemResult:
    chrt_id: int
    expected: int
    observed: int | None
    attempts: int
    state: ItemState
    reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class DeliveryReport:
    items: tuple[DeliveryItemResult, ...]
    state: RunState
    aborted_reason: str | None = None

    @property
    def attempted_count(self) -> int:
        return sum(item.attempts > 0 for item in self.items)

    @property
    def confirmed_count(self) -> int:
        return sum(item.state == "confirmed" for item in self.items)


class _DeliveryStopped(Exception):
    pass


class DeliveryPersistenceError(Exception):
    """Storage failed before a write; stop all workers without sending more PUTs."""


class StockDelivery:
    """Deliver bounded batches; never infer confirmation from a PUT response."""

    def __init__(
        self,
        api: WBApi,
        settings: Settings,
        *,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self.api = api
        self.settings = settings
        self._clock = api.clock
        self._wall_clock = api.wall_clock
        self._sleep = api.sleep
        self._jitter = jitter

    async def deliver(
        self,
        operations: Sequence[StockOperation],
        snapshot: Snapshot,
        *,
        on_send: Callable[[Sequence[StockOperation]], None] | None = None,
    ) -> DeliveryReport:
        if not operations:
            return DeliveryReport((), "blocked", "no_operations")
        if len({item.chrt_id for item in operations}) != len(operations):
            raise ValueError("delivery requires unique chrtId operations")
        if self.settings.dry_run:
            return self._report(
                operations,
                {},
                state_override="dry_run",
                default_state="skipped",
                default_reason="dry_run",
            )

        deadline = self._clock() + self.settings.run_deadline
        try:
            assert_snapshot_current(
                snapshot, stale_after=self.settings.stale_after, now=self._wall_clock
            )
            await self._verify_warehouse(deadline)
        except InputError as error:
            return self._report(
                operations,
                {},
                state_override="blocked",
                default_state="skipped",
                default_reason=error.code,
            )
        except WBApiError as error:
            reason = "authorization_error" if error.status_code in (401, 403) else error.reason_code
            return self._report(
                operations,
                {},
                state_override="blocked",
                default_state="skipped",
                default_reason=reason,
            )

        batches = self._batches(operations)
        semaphore = asyncio.Semaphore(self.settings.max_concurrency)
        stop_writes = asyncio.Event()
        stop_reason: list[str | None] = [None]

        async def process(batch: tuple[StockOperation, ...]) -> dict[int, DeliveryItemResult]:
            async with semaphore:
                if stop_writes.is_set():
                    return self._results_for(
                        batch, {}, state="skipped", reason=stop_reason[0] or "stopped"
                    )
                return await self._deliver_batch(
                    batch, snapshot, deadline, stop_writes, stop_reason, on_send
                )

        tasks = [asyncio.create_task(process(batch)) for batch in batches]
        try:
            batch_results = await asyncio.gather(*tasks)
        except BaseException:
            stop_writes.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        results = {item_id: result for group in batch_results for item_id, result in group.items()}
        if stop_reason[0] == "authorization_error":
            state: RunState = (
                "partial" if any(x.state == "confirmed" for x in results.values()) else "failed"
            )
        elif all(item.state == "confirmed" for item in results.values()):
            state = "completed"
        elif any(item.state == "confirmed" for item in results.values()):
            state = "partial"
        elif all(item.state == "skipped" for item in results.values()):
            state = "blocked"
        else:
            state = "failed"
        return DeliveryReport(
            tuple(results[item.chrt_id] for item in operations), state, stop_reason[0]
        )

    async def _deliver_batch(
        self,
        batch: tuple[StockOperation, ...],
        snapshot: Snapshot,
        deadline: float,
        stop_writes: asyncio.Event,
        stop_reason: list[str | None],
        on_send_callback: Callable[[Sequence[StockOperation]], None] | None,
    ) -> dict[int, DeliveryItemResult]:
        attempts = {item.chrt_id: 0 for item in batch}
        resolved: dict[int, DeliveryItemResult] = {}
        pending = list(batch)

        for attempt_index in range(self.settings.max_attempts):
            if not pending:
                break
            if stop_writes.is_set():
                resolved.update(
                    self._results_for(
                        pending, attempts, state="skipped", reason=stop_reason[0] or "stopped"
                    )
                )
                break

            sent_ids: set[int] = set()
            active_pending = tuple(pending)

            def before_send(
                active: tuple[StockOperation, ...] = active_pending,
                sent: set[int] = sent_ids,
            ) -> None:
                if stop_writes.is_set():
                    raise _DeliveryStopped
                assert_snapshot_current(
                    snapshot, stale_after=self.settings.stale_after, now=self._wall_clock
                )

            def on_send(
                active: tuple[StockOperation, ...] = active_pending,
                sent: set[int] = sent_ids,
            ) -> None:
                if on_send_callback is not None:
                    try:
                        on_send_callback(active)
                    except Exception:
                        stop_writes.set()
                        stop_reason[0] = "database_write_failed"
                        raise DeliveryPersistenceError from None
                sent.update(item.chrt_id for item in active)
                for item in active:
                    attempts[item.chrt_id] += 1

            put_error: WBApiError | None = None
            try:
                await self.api.update_stocks(
                    active_pending,
                    deadline=deadline,
                    before_send=before_send,
                    on_send=on_send,
                )
            except InputError as error:
                resolved.update(
                    self._results_for(pending, attempts, state="skipped", reason=error.code)
                )
                break
            except _DeliveryStopped:
                resolved.update(
                    self._results_for(
                        pending, attempts, state="skipped", reason=stop_reason[0] or "stopped"
                    )
                )
                break
            except DeliveryPersistenceError:
                resolved.update(
                    self._results_for(
                        pending, attempts, state="skipped", reason="database_write_failed"
                    )
                )
                break
            except WBApiError as error:
                put_error = error
                if error.status_code in (401, 403):
                    stop_writes.set()
                    stop_reason[0] = "authorization_error"
                elif not self._retryable(error):
                    if not sent_ids:
                        resolved.update(
                            self._results_for(
                                pending, attempts, state="skipped", reason=error.reason_code
                            )
                        )
                        break

            if put_error is None:
                observed, read_error = await self._confirm_after_success(
                    pending, deadline, stop_writes, stop_reason
                )
            else:
                observed, read_error = await self._readback(
                    pending, deadline, stop_writes, stop_reason
                )
            for item in pending:
                amount = observed.get(item.chrt_id)
                if amount == item.quantity:
                    resolved[item.chrt_id] = DeliveryItemResult(
                        item.chrt_id, item.quantity, amount, attempts[item.chrt_id], "confirmed"
                    )

            pending = [item for item in pending if item.chrt_id not in resolved]
            if put_error is None:
                for item in pending:
                    amount = observed.get(item.chrt_id)
                    reason = (
                        read_error.reason_code
                        if read_error is not None
                        else ("readback_missing" if amount is None else "quantity_mismatch")
                    )
                    resolved[item.chrt_id] = DeliveryItemResult(
                        item.chrt_id,
                        item.quantity,
                        amount,
                        attempts[item.chrt_id],
                        "unknown" if read_error is not None else "unconfirmed",
                        reason,
                    )
                pending = []
                break

            if stop_writes.is_set():
                resolved.update(
                    self._results_for(
                        pending, attempts, state="unknown", reason=stop_reason[0] or "stopped"
                    )
                )
                pending = []
                break
            if read_error is not None and not self._retryable(read_error):
                resolved.update(
                    self._results_for(
                        pending,
                        attempts,
                        state="unknown",
                        reason=read_error.reason_code,
                    )
                )
                pending = []
                break
            if put_error is not None and not self._retryable(put_error):
                resolved.update(
                    self._results_for(
                        pending, attempts, state="rejected", reason=put_error.reason_code
                    )
                )
                pending = []
                break
            if attempt_index + 1 >= self.settings.max_attempts:
                for item in pending:
                    amount = observed.get(item.chrt_id)
                    resolved[item.chrt_id] = DeliveryItemResult(
                        item.chrt_id,
                        item.quantity,
                        amount,
                        attempts[item.chrt_id],
                        "unknown" if read_error is not None else "unconfirmed",
                        read_error.reason_code if read_error is not None else "quantity_mismatch",
                    )
                pending = []
                break

            retry_error = read_error or put_error
            assert retry_error is not None
            try:
                await self._wait_before_retry(retry_error, attempt_index, deadline)
            except WBApiError as error:
                resolved.update(
                    self._results_for(
                        pending,
                        attempts,
                        state="unknown",
                        reason=error.reason_code,
                    )
                )
                pending = []
                break

        for item in batch:
            if item.chrt_id not in resolved:
                resolved[item.chrt_id] = DeliveryItemResult(
                    item.chrt_id,
                    item.quantity,
                    None,
                    attempts[item.chrt_id],
                    "unknown" if attempts[item.chrt_id] else "skipped",
                    "deadline_exceeded" if self._clock() >= deadline else "not_processed",
                )
        return resolved

    async def _verify_warehouse(self, deadline: float) -> None:
        for attempt in range(self.settings.max_attempts):
            try:
                await self.api.verify_warehouse(deadline=deadline)
                return
            except WBApiError as error:
                if not self._retryable(error) or attempt + 1 >= self.settings.max_attempts:
                    raise
                await self._wait_before_retry(error, attempt, deadline)
        raise WBApiError("warehouses", "attempts_exhausted")

    async def _confirm_after_success(
        self,
        operations: Sequence[StockOperation],
        deadline: float,
        stop_writes: asyncio.Event,
        stop_reason: list[str | None],
    ) -> tuple[dict[int, int], WBApiError | None]:
        """Poll readback up to the configured attempt limit, never repeating a successful PUT."""
        unresolved = list(operations)
        confirmed: dict[int, int] = {}
        latest: dict[int, int] = {}
        for attempt in range(self.settings.max_attempts):
            try:
                rows = await self.api.read_stocks(
                    [item.chrt_id for item in unresolved], deadline=deadline
                )
                latest = {row.chrt_id: row.amount for row in rows}
                for item in unresolved:
                    amount = latest.get(item.chrt_id)
                    if amount == item.quantity:
                        confirmed[item.chrt_id] = amount
                unresolved = [item for item in unresolved if item.chrt_id not in confirmed]
                if not unresolved or attempt + 1 >= self.settings.max_attempts:
                    return {**latest, **confirmed}, None
            except WBApiError as error:
                if error.status_code in (401, 403):
                    stop_writes.set()
                    stop_reason[0] = "authorization_error"
                    return {**latest, **confirmed}, error
                if not self._retryable(error) or attempt + 1 >= self.settings.max_attempts:
                    return {**latest, **confirmed}, error
                try:
                    await self._wait_before_retry(error, attempt, deadline)
                except WBApiError as deadline_error:
                    return {**latest, **confirmed}, deadline_error
        return {**latest, **confirmed}, None

    async def _readback(
        self,
        operations: Sequence[StockOperation],
        deadline: float,
        stop_writes: asyncio.Event,
        stop_reason: list[str | None],
    ) -> tuple[dict[int, int], WBApiError | None]:
        for attempt in range(self.settings.max_attempts):
            try:
                rows: tuple[InventoryStock, ...] = await self.api.read_stocks(
                    [item.chrt_id for item in operations], deadline=deadline
                )
                return {row.chrt_id: row.amount for row in rows}, None
            except WBApiError as error:
                if error.status_code in (401, 403):
                    stop_writes.set()
                    stop_reason[0] = "authorization_error"
                    return {}, error
                if not self._retryable(error) or attempt + 1 >= self.settings.max_attempts:
                    return {}, error
                try:
                    await self._wait_before_retry(error, attempt, deadline)
                except WBApiError as deadline_error:
                    return {}, deadline_error
        return {}, WBApiError("read_stocks", "attempts_exhausted")

    async def _wait_before_retry(self, error: WBApiError, attempt: int, deadline: float) -> None:
        if self._clock() >= deadline:
            raise WBApiError("delivery", "deadline_exceeded")
        if error.status_code == 429:
            if error.retry_after_seconds is not None:
                # The shared limiter already owns the Retry-After pause.
                return
            delay = self._backoff(attempt)
            await self.api.pause_marketplace_for(delay)
            return
        delay = self._backoff(attempt)
        if self._clock() + delay >= deadline:
            raise WBApiError("delivery", "deadline_exceeded")
        await self._sleep(delay)
        if self._clock() >= deadline:
            raise WBApiError("delivery", "deadline_exceeded")

    def _backoff(self, attempt: int) -> float:
        base = float(2**attempt)
        return base * (0.5 + min(1.0, max(0.0, self._jitter())))

    @staticmethod
    def _retryable(error: WBApiError) -> bool:
        return (
            error.reason_code == "request_failed"
            or error.status_code in (408, 429)
            or (error.status_code is not None and 500 <= error.status_code <= 599)
        )

    def _batches(
        self, operations: Sequence[StockOperation]
    ) -> tuple[tuple[StockOperation, ...], ...]:
        size = min(self.settings.batch_size, 1000)
        return tuple(
            tuple(operations[index : index + size]) for index in range(0, len(operations), size)
        )

    @staticmethod
    def _results_for(
        operations: Sequence[StockOperation],
        attempts: dict[int, int],
        *,
        state: ItemState,
        reason: str,
    ) -> dict[int, DeliveryItemResult]:
        return {
            item.chrt_id: DeliveryItemResult(
                item.chrt_id,
                item.quantity,
                None,
                attempts.get(item.chrt_id, 0),
                state,
                reason,
            )
            for item in operations
        }

    @staticmethod
    def _report(
        operations: Sequence[StockOperation],
        attempts: dict[int, int],
        *,
        state_override: RunState,
        default_state: ItemState,
        default_reason: str,
    ) -> DeliveryReport:
        items = tuple(
            DeliveryItemResult(
                operation.chrt_id,
                operation.quantity,
                None,
                attempts.get(operation.chrt_id, 0),
                default_state,
                default_reason,
            )
            for operation in operations
        )
        return DeliveryReport(items, state_override, default_reason)
