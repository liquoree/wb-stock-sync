"""CLI первого этапа: проверяет настройки, не запускает синхронизацию."""

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from typing import TextIO

from wb_stock_sync.safety import Redactor
from wb_stock_sync.settings import ConfigurationError, Mode, Settings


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
    parser = argparse.ArgumentParser(description="WB Stock Sync: безопасная проверка конфигурации")
    parser.add_argument("--mode", choices=[mode.value for mode in Mode])
    # Не используем argparse.error: он может включить неизвестный аргумент с секретом.
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["--help"], ["-h"]):
        output.write(redactor.text(parser.format_help()))
        return 0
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
    except ConfigurationError as exc:
        errors.write(redactor.text(f"Ошибка конфигурации: {exc}\n"))
        return 3
    except Exception:
        errors.write("Внутренняя ошибка. Выполнение остановлено без вывода секретных данных.\n")
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
