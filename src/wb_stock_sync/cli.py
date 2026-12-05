"""Проверка конфигурации и явный offline-разбор CSV без синхронизации."""

import argparse
import asyncio
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from typing import TextIO

import uvicorn

from wb_stock_sync.adapters.files import read_snapshot
from wb_stock_sync.adapters.logging import JsonEventLogger
from wb_stock_sync.adapters.process_lock import AlreadyRunningError, ProcessLock
from wb_stock_sync.adapters.repository import RepositoryError, SyncRepository
from wb_stock_sync.adapters.wb import WBApiError
from wb_stock_sync.application.preflight import run_preflight
from wb_stock_sync.application.round_two import run_round_two
from wb_stock_sync.application.scheduler import run_periodic
from wb_stock_sync.application.sync import SyncService
from wb_stock_sync.domain.csv_rules import InputError, parse_csv
from wb_stock_sync.safety import Redactor
from wb_stock_sync.settings import ConfigurationError, Mode, Settings
from wb_stock_sync.web import create_monitor_app

_REASONS = {
    "missing_file": "Файл отсутствует",
    "stale_file": "Файл старше допустимого порога",
    "future_timestamp": "Время изменения файла более чем на 5 секунд в будущем",
    "not_regular_file": "Ожидается обычный файл",
    "unstable_file": "Файл изменился во время подготовки или чтения",
    "unreadable_file": "Файл недоступен для чтения",
    "file_too_large": "Размер файла превышает 10 000 000 байт",
    "too_many_rows": "В файле больше 100000 записей",
    "invalid_header": "Ожидается заголовок баркод;остаток",
    "invalid_encoding": "Файл должен иметь кодировку UTF-8",
    "invalid_csv": "Невозможно надёжно разобрать структуру CSV",
    "no_candidates": "Нет допустимых кандидатов",
    "empty_barcode": "Баркод не заполнен",
    "invalid_barcode": "Баркод содержит недопустимый NUL",
    "invalid_columns": "В строке должно быть ровно два поля",
    "invalid_quantity": "Остаток должен состоять из цифр и быть целым неотрицательным",
    "quantity_resource_limit": "Количество превышает безопасный предел преобразования Python",
    "conflicting_duplicate": "У баркода конфликтующие остатки: все его строки пропущены",
    "identical_duplicate": "Одинаковый дубль объединён в одну операцию",
}


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    source = os.environ if env is None else env
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    redactor = Redactor(source.get("WB_TOKEN", ""))
    parser = argparse.ArgumentParser(
        description="WB Stock Sync: синхронизация, безопасная проверка и локальный монитор"
    )
    parser.add_argument("--mode", choices=[mode.value for mode in Mode])
    parser.add_argument("--check-csv", action="store_true", help="проверить CSV один раз без сети")
    parser.add_argument(
        "--preflight", action="store_true", help="явно проверить API и сопоставление без записи"
    )
    parser.add_argument(
        "--history", action="store_true", help="показать до 100 сохранённых проходов"
    )
    # Не используем argparse.error: он может включить неизвестный аргумент с секретом.
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["--help"], ["-h"]):
        output.write(redactor.text(parser.format_help()))
        return 0
    check_csv = arguments.count("--check-csv") == 1
    if check_csv:
        arguments.remove("--check-csv")
    show_history = arguments.count("--history") == 1
    if show_history:
        arguments.remove("--history")
    preflight = arguments.count("--preflight") == 1
    if preflight:
        arguments.remove("--preflight")
    selected_modes = sum((check_csv, show_history, preflight))
    if selected_modes > 1:
        errors.write("Используйте отдельно --check-csv, --history или --preflight\n")
        return 3
    if arguments and (
        len(arguments) != 2
        or arguments[0] != "--mode"
        or arguments[1] not in [mode.value for mode in Mode]
    ):
        errors.write("Ошибка аргументов: используйте --help\n")
        return 3
    configured = dict(source)
    if arguments:
        configured["MODE"] = arguments[1]
    if show_history:
        configured["DRY_RUN"] = "true"
    try:
        settings = Settings.from_env(configured, allow_warehouse_discovery=preflight)
        if preflight:
            if settings.mode != Mode.ONCE:
                errors.write("Для --preflight требуется MODE=once\n")
                return 3
            # This explicit branch opts into networking but exposes only WBApi read methods.
            network_settings = replace(settings, dry_run=False)
            preflight_logger: JsonEventLogger | None = None
            try:
                preflight_logger = JsonEventLogger(settings.log_dir, redactor)
                result = asyncio.run(
                    run_preflight(
                        network_settings,
                        allow_network=True,
                        event_sink=preflight_logger.write,
                    )
                )
                output.write(redactor.json(result) + "\n")
                return {"ready": 0, "partial": 2, "blocked": 3}.get(str(result["status"]), 4)
            except InputError as error:
                output.write(
                    redactor.json(
                        {
                            "status": "blocked",
                            "reason_code": error.code,
                            "read_only": True,
                        }
                    )
                    + "\n"
                )
                return 3
            except WBApiError as error:
                authorization_error = error.status_code in (401, 403)
                output.write(
                    redactor.json(
                        {
                            "status": "blocked",
                            "reason_code": (
                                "authorization_error" if authorization_error else error.reason_code
                            ),
                            "api_available": error.status_code is not None,
                            "auth_accepted": False if authorization_error else None,
                            "read_only": True,
                        }
                    )
                    + "\n"
                )
                return 3 if authorization_error else 4
            except Exception:
                errors.write(
                    "Ошибка preflight. Выполнение остановлено без вывода секретных данных.\n"
                )
                return 4
            finally:
                if preflight_logger is not None:
                    preflight_logger.close()
        if show_history:
            try:
                with ProcessLock(settings.data_dir / "sync.lock"):
                    repository = SyncRepository(
                        settings.data_dir / "history.sqlite3", redactor=redactor
                    )
                    try:
                        runs = repository.history(100)
                        output.write(
                            redactor.json({"status": "history", "count": len(runs), "runs": runs})
                            + "\n"
                        )
                        return 0
                    finally:
                        repository.close()
            except AlreadyRunningError:
                output.write(
                    redactor.json({"status": "blocked", "reason_code": "already_running"}) + "\n"
                )
                return 3
        if check_csv:
            if settings.mode != Mode.ONCE:
                errors.write("Для --check-csv требуется MODE=once\n")
                return 3
            if not settings.dry_run:
                errors.write("Для --check-csv требуется DRY_RUN=true\n")
                return 3
            snapshot = read_snapshot(settings.stocks_file, stale_after=settings.stale_after)
            report = parse_csv(snapshot.data, encoding=settings.csv_encoding)
            output.write(
                redactor.json(
                    {
                        "status": "dry_run" if report.candidates else "blocked",
                        "reason_code": None if report.candidates else "no_candidates",
                        "reason": None if report.candidates else _REASONS["no_candidates"],
                        "dry_run": True,
                        "network_enabled": False,
                        "synchronization_implemented": False,
                        "source_sha256": snapshot.sha256,
                        "rows_read": report.rows_read,
                        "unique_barcodes": report.unique_barcodes,
                        "valid_candidates": len(report.candidates),
                        "skipped_rows": report.skipped_rows,
                        "duplicate_rows_collapsed": report.duplicate_rows_collapsed,
                        "mapped_operations": 0,
                        "sent_operations": 0,
                        "confirmed_operations": 0,
                        "candidates": [asdict(candidate) for candidate in report.candidates],
                        "issues": [
                            {**asdict(issue), "reason": _REASONS[issue.reason_code]}
                            for issue in report.issues
                        ],
                    }
                )
                + "\n"
            )
            return (2 if report.skipped_rows else 0) if report.candidates else 3
        if settings.mode == Mode.MONITOR:
            try:
                uvicorn.run(
                    create_monitor_app(
                        settings.data_dir,
                        settings.stocks_file,
                        settings.stale_after,
                        **(
                            {"trusted_sha256": settings.source_sha256} if settings.round_two else {}
                        ),
                    ),
                    host="127.0.0.1",
                    port=8000,
                    access_log=False,
                    log_level=settings.log_level.lower(),
                )
                return 0
            except KeyboardInterrupt:
                return 0
        try:
            with ProcessLock(settings.data_dir / "sync.lock"):
                repository = SyncRepository(
                    settings.data_dir / "history.sqlite3", redactor=redactor
                )
                event_logger: JsonEventLogger | None = None
                try:
                    event_logger = JsonEventLogger(settings.log_dir, redactor)
                    service = SyncService(
                        settings, repository, event_logger, allow_network=not settings.dry_run
                    )

                    if settings.round_two:
                        if settings.mode != Mode.PERIODIC and not settings.dry_run:
                            raise ConfigurationError(
                                "ROUND_TWO: реальный запуск требует MODE=periodic"
                            )

                        def round_two_display(result: Mapping[str, object]) -> None:
                            output.write(redactor.json(result) + "\n")
                            output.flush()

                        asyncio.run(
                            run_round_two(
                                settings,
                                repository,
                                event_logger,
                                round_two_display,
                                allow_network=not settings.dry_run,
                            )
                        )
                        return 0

                    def display(result: Mapping[str, object]) -> int:
                        run_id = result.get("id")
                        issues = repository.get_issues(str(run_id)) if run_id else []
                        items = repository.get_items(str(run_id)) if run_id else []
                        event_count = repository.get_http_event_count(str(run_id)) if run_id else 0
                        issue_limit = 100
                        output.write(
                            redactor.json(
                                {
                                    "run_id": run_id,
                                    "mode": result.get("mode"),
                                    "status": result.get("status"),
                                    "reason_code": result.get("reason_code"),
                                    "dry_run": settings.dry_run,
                                    "mapping_source": (
                                        "simulation" if settings.dry_run else "wildberries"
                                    ),
                                    "network_enabled": not settings.dry_run,
                                    "network_requests": event_count,
                                    "rows_read": result.get("rows_read"),
                                    "unique_barcodes": result.get("unique_barcodes"),
                                    "valid_candidates": result.get("valid_candidates"),
                                    "skipped_rows": result.get("skipped_rows"),
                                    "duplicate_rows_collapsed": result.get(
                                        "duplicate_rows_collapsed"
                                    ),
                                    "mapped_operations": result.get("mapped_operations"),
                                    "sent_operations": result.get("sent_operations"),
                                    "confirmed_operations": result.get("confirmed_operations"),
                                    "issues_total": len(issues),
                                    "issues": issues[:issue_limit],
                                    "issues_truncated": len(issues) > issue_limit,
                                    "items_total": len(items),
                                }
                            )
                            + "\n"
                        )
                        skipped_rows = result.get("skipped_rows")
                        reason_code = result.get("reason_code")
                        return {
                            "completed": 0,
                            "dry_run": (
                                3
                                if reason_code == "no_candidates"
                                else (
                                    2 if isinstance(skipped_rows, int) and skipped_rows > 0 else 0
                                )
                            ),
                            "partial": 2,
                            "blocked": 3,
                            "failed": 4,
                            "interrupted": 4,
                        }.get(str(result.get("status")), 4)

                    if settings.mode == Mode.ONCE:
                        return display(asyncio.run(service.run_once()))

                    async def periodic() -> None:
                        async def periodic_run() -> object:
                            return display(await service.run_once(mode="periodic"))

                        await run_periodic(
                            periodic_run,
                            settings.sync_interval,
                            stop=asyncio.Event(),
                            clock=asyncio.get_running_loop().time,
                            sleep=asyncio.sleep,
                        )

                    asyncio.run(periodic())
                    return 0
                except KeyboardInterrupt:
                    return 0
                finally:
                    if event_logger is not None:
                        event_logger.close()
                    repository.close()
        except AlreadyRunningError:
            output.write(
                redactor.json({"status": "blocked", "reason_code": "already_running"}) + "\n"
            )
            return 3
    except InputError as exc:
        output.write(
            redactor.json(
                {
                    "status": "blocked",
                    "reason_code": exc.code,
                    "reason": _REASONS.get(exc.code, "Не удалось безопасно обработать файл"),
                    "dry_run": True,
                    "synchronization_implemented": False,
                    "source_sha256": None,
                    "rows_read": None,
                    "unique_barcodes": None,
                    "valid_candidates": 0,
                    "skipped_rows": None,
                    "duplicate_rows_collapsed": None,
                    "mapped_operations": 0,
                    "network_enabled": False,
                    "sent_operations": 0,
                    "confirmed_operations": 0,
                    "candidates": [],
                    "issues": [],
                }
            )
            + "\n"
        )
        return 3
    except ConfigurationError as exc:
        errors.write(redactor.text(f"Ошибка конфигурации: {exc}\n"))
        return 3
    except RepositoryError as exc:
        errors.write(f"Ошибка хранилища: {exc}\n")
        return 4
    except Exception:
        errors.write("Внутренняя ошибка. Выполнение остановлено без вывода секретных данных.\n")
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
