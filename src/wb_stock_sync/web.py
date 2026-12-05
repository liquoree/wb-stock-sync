"""Локальная read-only страница мониторинга истории синхронизаций."""

from __future__ import annotations

import hashlib
import math
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.templating import Jinja2Templates

from wb_stock_sync.adapters.repository import ReadOnlyRepository, RepositoryError

_PAGE_SIZE = 100
_HISTORY_SIZE = 20
_STATUS_LABELS = {
    "running": "Выполняется",
    "completed": "Завершён",
    "partial": "Частично",
    "blocked": "Заблокирован",
    "failed": "Ошибка",
    "interrupted": "Прерван",
    "dry_run": "Пробный проход",
}
_REASON_LABELS = {
    "missing_file": "Файл отсутствует",
    "stale_file": "Файл устарел",
    "future_timestamp": "Время изменения файла в будущем",
    "unreadable_file": "Файл недоступен",
    "unstable_file": "Файл менялся при чтении",
    "file_too_large": "Файл слишком большой",
    "too_many_rows": "Слишком много строк",
    "invalid_header": "Некорректный заголовок CSV",
    "invalid_encoding": "Неподдерживаемая кодировка",
    "invalid_csv": "Некорректная структура CSV",
    "empty_barcode": "Пустой баркод",
    "invalid_barcode": "Некорректный баркод",
    "invalid_columns": "Неверное число столбцов",
    "invalid_quantity": "Некорректный остаток",
    "quantity_resource_limit": "Остаток превышает безопасный предел",
    "conflicting_duplicate": "Конфликтующие строки баркода",
    "identical_duplicate": "Одинаковый дубль объединён",
    "unknown_barcode": "Баркод не сопоставлен",
    "ambiguous_barcode": "Неоднозначный баркод",
    "alias_quantity_conflict": "Конфликт остатков одного товара",
    "no_candidates": "Нет допустимых товаров",
    "already_running": "Уже выполняется другой процесс",
    "process_interrupted": "Процесс был прерван",
}


def _file_state(
    path: Path, stale_after: int, now: float, trusted_sha256: str | None = None
) -> tuple[str, str]:
    try:
        info = path.stat()
    except FileNotFoundError:
        return "missing", "Входной CSV не найден"
    except OSError:
        return "unreadable", "Не удалось проверить входной CSV"
    if not path.is_file():
        return "unreadable", "Путь к входному CSV не является обычным файлом"
    try:
        with path.open("rb"):
            pass
    except OSError:
        return "unreadable", "Не удалось прочитать входной CSV"
    if trusted_sha256:
        try:
            with path.open("rb") as stream:
                data = stream.read(10_000_001)
            if hashlib.sha256(data).hexdigest() != trusted_sha256:
                return "stale", "CSV второго раунда изменён: SHA-256 не совпадает"
        except OSError:
            return "unreadable", "Не удалось прочитать входной CSV"
        return "ready", "Оригинал второго раунда: SHA-256 подтверждён, считается свежим"
    age = now - info.st_mtime
    if age < -5:
        return "stale", "Время изменения CSV находится в будущем"
    if age > stale_after:
        return "stale", f"CSV устарел: допустимый возраст — {stale_after} сек."
    return "ready", "Входной CSV доступен и актуален"


def _page_number(raw: str) -> int:
    try:
        value = int(raw)
    except (ValueError, TypeError):
        return 1
    return value if value > 0 else 1


def create_monitor_app(
    data_dir: Path,
    stocks_file: Path,
    stale_after: int,
    *,
    clock: Any = time.time,
    trusted_sha256: str | None = None,
) -> FastAPI:
    """Создаёт UI, который не создаёт БД и использует только SQLite mode=ro."""
    template_dir = Path(__file__).with_name("templates")
    environment = Environment(
        loader=FileSystemLoader(str(template_dir)),
        autoescape=select_autoescape(("html", "xml")),
    )
    templates = Jinja2Templates(env=environment)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/", response_class=HTMLResponse, name="monitor")
    def monitor(request: Request, run_id: str | None = None, page: str = "1") -> HTMLResponse:
        database_path = data_dir / "history.sqlite3"
        file_status, file_message = _file_state(stocks_file, stale_after, clock(), trusted_sha256)
        marked_orders: list[dict[str, Any]] = []
        marking_error = None
        marking_path = data_dir / "round-two.sqlite3"
        if marking_path.is_file():
            try:
                connection = sqlite3.connect(
                    marking_path.absolute().as_uri() + "?mode=ro", uri=True
                )
                connection.row_factory = sqlite3.Row
                try:
                    marked_orders = [
                        dict(row)
                        for row in connection.execute(
                            "SELECT o.order_id,o.stage,s.supply_id FROM marked_orders o "
                            "LEFT JOIN supplies s ON s.name=o.supply_name "
                            "ORDER BY o.order_id LIMIT 1000"
                        )
                    ]
                finally:
                    connection.close()
            except sqlite3.Error:
                marking_error = "История маркировки недоступна для чтения"
        history: list[dict[str, Any]] = []
        selected: dict[str, Any] | None = None
        last_completed: dict[str, Any] | None = None
        api_errors = 0
        run_not_found = False
        issues: list[dict[str, Any]] = []
        issues_total = 0
        page_count = 1
        page_number = _page_number(page)
        storage_error: str | None = None

        try:
            database_info = database_path.stat()
        except FileNotFoundError:
            database_info = None
        except OSError:
            database_info = None
            storage_error = "История недоступна для чтения"

        if database_info is not None:
            if not stat.S_ISREG(database_info.st_mode):
                storage_error = "История недоступна для чтения"
            else:
                try:
                    repository = ReadOnlyRepository(database_path)
                    try:
                        history = repository.history(_HISTORY_SIZE)
                        last_completed = repository.latest_completed_run()
                        selected = (
                            repository.get_run(run_id)
                            if run_id
                            else (history[0] if history else None)
                        )
                        run_not_found = bool(run_id and selected is None)
                        if selected is not None:
                            selected_id = str(selected["id"])
                            issues_total = repository.issue_count(selected_id)
                            api_errors = repository.api_error_count(selected_id)
                            page_count = max(1, math.ceil(issues_total / _PAGE_SIZE))
                            page_number = min(page_number, page_count)
                            issues = repository.issues_page(
                                selected_id,
                                limit=_PAGE_SIZE,
                                offset=(page_number - 1) * _PAGE_SIZE,
                            )
                    finally:
                        repository.close()
                except RepositoryError:
                    storage_error = "История недоступна для чтения"

        running = next((run for run in history if run.get("status") == "running"), None)
        view = {
            "request": request,
            "marked_orders": marked_orders,
            "marking_error": marking_error,
            "file_status": file_status,
            "file_message": file_message,
            "history": history,
            "running": running,
            "selected": selected,
            "last_completed": last_completed,
            "run_not_found": run_not_found,
            "api_errors": api_errors,
            "issues": issues,
            "issues_total": issues_total,
            "page": page_number,
            "page_count": page_count,
            "storage_error": storage_error,
            "status_labels": _STATUS_LABELS,
            "reason_labels": _REASON_LABELS,
        }
        response = templates.TemplateResponse(request, "monitor.html", view)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    return app
