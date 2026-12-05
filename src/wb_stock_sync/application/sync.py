"""Единый проход синхронизации: snapshot, mapping, delivery и сохранённая история."""

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from wb_stock_sync.adapters.files import read_snapshot
from wb_stock_sync.adapters.logging import JsonEventLogger
from wb_stock_sync.adapters.repository import RepositoryError, SyncRepository
from wb_stock_sync.adapters.wb import WBApi, WBApiError
from wb_stock_sync.application.delivery import DeliveryPersistenceError, StockDelivery
from wb_stock_sync.domain.csv_rules import InputError, parse_csv
from wb_stock_sync.domain.mapping import StockOperation
from wb_stock_sync.settings import Settings


class SyncService:
    def __init__(
        self,
        settings: Settings,
        repository: SyncRepository,
        event_logger: JsonEventLogger,
        *,
        transport: httpx.MockTransport | None = None,
        allow_network: bool = False,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.event_logger = event_logger
        self.transport = transport
        self.allow_network = allow_network
        self._run_lock = asyncio.Lock()
        self._run_id: str | None = None
        self._storage_failed = False

    async def run_once(self, *, mode: str = "once") -> dict[str, Any]:
        if self._run_lock.locked():
            return {"status": "blocked", "reason_code": "already_running"}
        async with self._run_lock:
            run_id = self.repository.create_run(mode, self.settings.warehouse_id)
            self._run_id = run_id
            self._storage_failed = False
            status = "failed"
            reason: str | None = None
            try:
                if self.settings.round_two:
                    snapshot = read_snapshot(
                        self.settings.stocks_file,
                        stale_after=self.settings.stale_after,
                        trusted_sha256=self.settings.source_sha256,
                    )
                else:
                    snapshot = read_snapshot(
                        self.settings.stocks_file,
                        stale_after=self.settings.stale_after,
                    )
                self.repository.set_source(run_id, snapshot.sha256, snapshot.identity.mtime_ns)
                csv_report = parse_csv(
                    snapshot.data,
                    encoding=self.settings.csv_encoding,
                    warehouse=self.settings.warehouse_label,
                )
                self.repository.save_csv_report(run_id, csv_report)
                if self.settings.dry_run:
                    operations = tuple(
                        StockOperation(
                            index,
                            candidate.quantity,
                            (candidate.barcode,),
                            candidate.line_numbers,
                            tuple((candidate.barcode, line) for line in candidate.line_numbers),
                        )
                        for index, candidate in enumerate(csv_report.candidates, start=1)
                    )
                    self.repository.save_items(run_id, operations, simulated=True)
                    status = "dry_run"
                    reason = None if operations else "no_candidates"
                elif not csv_report.candidates:
                    status, reason = "blocked", "no_candidates"
                else:
                    async with WBApi(
                        self.settings,
                        transport=self.transport,
                        allow_network=self.allow_network,
                        event_sink=lambda event: self._record_event(run_id, event),
                        redactor=self.repository.redactor,
                    ) as api:
                        mapping = await api.resolve_candidates(csv_report.candidates)
                        self.repository.save_mapping_issues(run_id, mapping.issues)
                        self.repository.save_items(run_id, mapping.operations, simulated=False)
                        delivery = await StockDelivery(api, self.settings).deliver(
                            mapping.operations,
                            snapshot,
                            on_send=lambda operations: self._record_send(run_id, operations),
                        )
                        self.repository.save_delivery(run_id, delivery)
                        status = delivery.state
                        reason = delivery.aborted_reason
                        if (
                            self._storage_failed
                            or delivery.aborted_reason == "database_write_failed"
                        ):
                            status, reason = "failed", "database_write_failed"
                    if csv_report.skipped_rows or mapping.issues:
                        if status == "completed":
                            status = "partial"
                self.repository.finish_run(run_id, status, reason)
            except InputError as error:
                status, reason = "blocked", error.code
                self._finish_safely(run_id, status, reason)
            except WBApiError as error:
                status = "blocked" if error.status_code in (401, 403) else "failed"
                reason = (
                    "authorization_error" if error.status_code in (401, 403) else error.reason_code
                )
                self._finish_safely(run_id, status, reason)
            except (RepositoryError, DeliveryPersistenceError):
                status, reason = "failed", "database_write_failed"
                self._storage_failed = True
                self._finish_safely(run_id, status, reason)
            except Exception:
                status, reason = "failed", "internal_error"
                self._finish_safely(run_id, status, reason)
            finally:
                self._run_id = None
            result = self.repository.get_run(run_id)
            if result is None:
                return {"status": status, "reason_code": reason, "run_id": run_id}
            return result

    def _record_event(self, run_id: str, event: Mapping[str, object]) -> None:
        try:
            self.repository.record_http_event(run_id, event)
            self.event_logger.write(event)
        except (RepositoryError, OSError):
            self._storage_failed = True
            raise RepositoryError("database_write_failed") from None

    def _record_send(self, run_id: str, operations: Sequence[StockOperation]) -> None:
        if self._storage_failed:
            raise DeliveryPersistenceError
        try:
            self.repository.record_send_attempt(run_id, [item.chrt_id for item in operations])
        except (RepositoryError, OSError):
            self._storage_failed = True
            raise DeliveryPersistenceError from None

    def _finish_safely(self, run_id: str, status: str, reason: str) -> None:
        try:
            self.repository.finish_run(run_id, status, reason)
        except RepositoryError:
            pass
