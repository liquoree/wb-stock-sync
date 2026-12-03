"""Проверка конфигурации и явный offline-разбор CSV без синхронизации."""

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import TextIO

from wb_stock_sync.adapters.files import read_snapshot
from wb_stock_sync.domain.csv_rules import InputError, parse_csv
from wb_stock_sync.safety import Redactor
from wb_stock_sync.settings import ConfigurationError, Mode, Settings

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
        description="WB Stock Sync: проверка конфигурации и CSV без сети"
    )
    parser.add_argument("--mode", choices=[mode.value for mode in Mode])
    parser.add_argument("--check-csv", action="store_true", help="проверить CSV один раз без сети")
    # Не используем argparse.error: он может включить неизвестный аргумент с секретом.
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["--help"], ["-h"]):
        output.write(redactor.text(parser.format_help()))
        return 0
    check_csv = arguments.count("--check-csv") == 1
    if check_csv:
        arguments.remove("--check-csv")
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
    try:
        settings = Settings.from_env(configured)
        if not settings.dry_run:
            errors.write("Сетевой режим пока не реализован. Запросов к WB не было.\n")
            return 3
        if check_csv:
            if settings.mode != Mode.ONCE:
                errors.write("Для --check-csv требуется MODE=once\n")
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
        output.write(
            redactor.json(
                {
                    "status": "configuration_ok",
                    "dry_run": True,
                    "mode": settings.mode.value,
                    "network_enabled": False,
                    "synchronization_implemented": False,
                }
            )
            + "\n"
        )
        return 0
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
    except Exception:
        errors.write("Внутренняя ошибка. Выполнение остановлено без вывода секретных данных.\n")
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
