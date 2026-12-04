"""Read-only monitor web page tests using the in-process ASGI test client."""

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from wb_stock_sync.adapters.repository import ReadOnlyRepository, SyncRepository
from wb_stock_sync.web import _file_state, create_monitor_app


def _client(data_dir: Path, stocks_file: Path) -> TestClient:
    return TestClient(create_monitor_app(data_dir, stocks_file, 3600))


def _seed_run(database: Path, issues: int = 0, *, barcode: str = "001", api_errors: int = 0) -> str:
    repository = SyncRepository(database)
    run_id = repository.create_run("once", None)
    for column, value in {
        "rows_read": 1,
        "unique_barcodes": 1,
        "valid_candidates": 1,
        "skipped_rows": issues,
        "mapped_operations": 1,
        "sent_operations": 2,
        "confirmed_operations": 1,
    }.items():
        repository.connection.execute(
            f"UPDATE sync_runs SET {column}=? WHERE id=?", (value, run_id)
        )
    repository.connection.executemany(
        "INSERT INTO row_issues(run_id,line_number,raw_barcode,raw_quantity,reason_code,"
        "severity,raw_fields_json) VALUES(?,?,?,?,?,?,?)",
        [
            (
                run_id,
                line,
                barcode if line == 1 else f"{line:03}",
                "<script>alert(1)</script>" if line == 1 else "bad",
                "invalid_quantity",
                "error",
                json.dumps([barcode, "<script>alert(1)</script>"]),
            )
            for line in range(1, issues + 1)
        ],
    )
    repository.connection.executemany(
        "INSERT INTO http_events(run_id,occurred_at,api,method,safe_url,status_code,duration_ms,"
        "reason_code,safe_headers_json,response_body,body_truncated) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                run_id,
                "2026-12-04T00:00:00+00:00",
                "marketplace",
                "GET",
                "https://marketplace-api.essentq.ru/api/v3/warehouses",
                503 if index % 2 == 0 else None,
                1,
                None if index % 2 == 0 else "network_error",
                "{}",
                "",
                0,
            )
            for index in range(api_errors)
        ]
        + [
            (
                run_id,
                "2026-12-04T00:00:00+00:00",
                "marketplace",
                "GET",
                "https://marketplace-api.essentq.ru/api/v3/warehouses",
                200,
                1,
                None,
                "{}",
                "",
                0,
            )
        ],
    )
    repository.connection.commit()
    repository.finish_run(run_id, "partial" if issues else "completed")
    repository.close()
    return run_id


def test_missing_history_shows_empty_state_without_creating_database(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    csv_path = tmp_path / "stocks.csv"
    with _client(data_dir, csv_path) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert "Запусков пока нет" in response.text
    assert "Входной CSV не найден" in response.text
    assert not data_dir.exists()


def test_missing_stale_and_current_file_states_are_textual(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    csv_path = tmp_path / "stocks.csv"
    with _client(data_dir, csv_path) as client:
        missing = client.get("/")
        csv_path.write_text("баркод;остаток\n001;1\n", encoding="utf-8")
        old = time.time() - 7200
        os.utime(csv_path, (old, old))
        stale = client.get("/")
        os.utime(csv_path, None)
        current = client.get("/")
    assert "Входной CSV не найден" in missing.text
    assert "CSV устарел" in stale.text
    assert "Входной CSV доступен и актуален" in current.text


def test_monitor_reads_history_issues_and_bounds_pagination(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    database = data_dir / "history.sqlite3"
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text("баркод;остаток\n001;1\n", encoding="utf-8")
    run_id = _seed_run(database, issues=205, api_errors=2)
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    sidecars = set(data_dir.iterdir())

    with _client(data_dir, csv_path) as client:
        first = client.get("/")
        second = client.get("/", params={"run_id": run_id, "page": "2"})
        invalid_page = client.get("/", params={"run_id": run_id, "page": "-9"})
        post = client.post("/")

    assert first.status_code == second.status_code == invalid_page.status_code == 200
    assert '<span class="stat-label">Отправлено</span><strong>2</strong>' in first.text
    assert '<span class="stat-label">Подтверждено</span><strong>1</strong>' in first.text
    assert '<span class="stat-label">Ошибок API</span><strong>2</strong>' in first.text
    assert "Строка" in first.text and "205" in first.text
    assert "Страница 2 из 3" in second.text
    assert "Страница 1 из 3" in invalid_page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in first.text
    assert "<script>alert(1)</script>" not in first.text
    assert post.status_code == 405
    assert set(data_dir.iterdir()) == sidecars
    assert database.is_file()
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT count(*) FROM row_issues").fetchone()[0] == 205


def test_monitor_handles_empty_database_and_has_only_read_routes(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    database = data_dir / "history.sqlite3"
    repository = SyncRepository(database)
    repository.close()
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    app = create_monitor_app(data_dir, tmp_path / "missing.csv", 3600)
    methods = {method for route in app.routes for method in getattr(route, "methods", set())}

    with TestClient(app) as client:
        response = client.get("/")
        absent_route = client.get("/docs")

    assert "Запусков пока нет" in response.text
    assert absent_route.status_code == 404
    assert methods == {"GET"}
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    with pytest.raises(sqlite3.OperationalError):
        reader = ReadOnlyRepository(database)
        try:
            reader.connection.execute("DELETE FROM sync_runs")
        finally:
            reader.close()


def test_monitor_shows_latest_twenty_runs_and_active_run(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    database = data_dir / "history.sqlite3"
    for _ in range(22):
        _seed_run(database)
    repository = SyncRepository(database)
    active_run = repository.create_run("periodic", None)
    try:
        sidecars = set(data_dir.iterdir())
        with _client(data_dir, tmp_path / "stocks.csv") as client:
            response = client.get("/")
        assert set(data_dir.iterdir()) == sidecars
    finally:
        repository.close()

    assert response.status_code == 200
    assert "Текущий проход" in response.text
    assert "Выполняется" in response.text
    assert f"run_id={active_run}" in response.text
    assert response.text.count('href="/?run_id=') == 20


def test_last_completed_run_is_found_outside_recent_history_window(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    database = data_dir / "history.sqlite3"
    completed_id = _seed_run(database)
    repository = SyncRepository(database)
    repository.connection.execute(
        "UPDATE sync_runs SET started_at='2000-01-01T00:00:00+00:00', "
        "finished_at='2000-01-01T00:00:01+00:00' WHERE id=?",
        (completed_id,),
    )
    repository.connection.commit()
    for _ in range(20):
        repository.create_run("once", None)
    repository.connection.commit()
    repository.close()

    with _client(data_dir, tmp_path / "stocks.csv") as client:
        response = client.get("/")

    assert "2000-01-01T00:00:01+00:00 · Завершён" in response.text
    assert completed_id not in response.text


def test_unknown_run_id_shows_message_and_current_history_link(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_run(data_dir / "history.sqlite3")
    with _client(data_dir, tmp_path / "stocks.csv") as client:
        response = client.get("/", params={"run_id": "missing-run"})

    assert response.status_code == 200
    assert "Запуск не найден" in response.text
    assert 'href="/">Вернуться к актуальной истории' in response.text


def test_monitor_html_does_not_expose_process_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WB_TOKEN", "sentinel-monitor-token")
    with _client(tmp_path / "data", tmp_path / "stocks.csv") as client:
        response = client.get("/")
    assert "sentinel-monitor-token" not in response.text


def test_file_state_reports_unreadable_file_without_reading_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text("barcode;quantity\n001;1\n", encoding="utf-8")

    def deny_open(*args: object, **kwargs: object) -> object:
        raise PermissionError("do not expose this detail")

    monkeypatch.setattr(Path, "open", deny_open)
    status, message = _file_state(csv_path, 3600, time.time())
    assert status == "unreadable"
    assert message == "Не удалось прочитать входной CSV"


def test_monitor_reports_inaccessible_database_instead_of_empty_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_stat = Path.stat

    def deny_database_stat(path: Path, *args: object, **kwargs: object):
        if path.name == "history.sqlite3":
            raise PermissionError("do not expose this detail")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", deny_database_stat)
    with _client(tmp_path / "data", tmp_path / "stocks.csv") as client:
        response = client.get("/")

    assert "История недоступна для чтения" in response.text
    assert "Запусков пока нет" not in response.text
