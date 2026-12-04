import asyncio
import json

import httpx

from wb_stock_sync.adapters.logging import JsonEventLogger
from wb_stock_sync.adapters.repository import RepositoryError, SyncRepository
from wb_stock_sync.application.sync import SyncService
from wb_stock_sync.safety import Redactor
from wb_stock_sync.settings import Settings


def _service(tmp_path, stocks, *, dry_run=True, transport=None, **options):
    path = tmp_path / "stocks.csv"
    path.write_text(stocks, encoding="utf-8")
    settings = Settings(
        dry_run=dry_run,
        token="sync-test-token" if not dry_run else "",
        warehouse_id=7 if not dry_run else None,
        stocks_file=path,
        stale_after=3600,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        batch_size=options.get("batch_size", 1000),
        marketplace_interval=1,
        content_interval=1,
    )
    redactor = Redactor(settings.token)
    repository = SyncRepository(settings.data_dir / "history.sqlite3", redactor=redactor)
    logger = JsonEventLogger(settings.log_dir, redactor)
    service = SyncService(settings, repository, logger, transport=transport)
    return service, repository, logger


def test_dry_run_persists_one_simulated_run_and_never_calls_api(tmp_path, monkeypatch) -> None:
    import wb_stock_sync.application.sync as sync_module

    original = sync_module.read_snapshot
    monkeypatch.setattr(
        sync_module,
        "read_snapshot",
        lambda path, *, stale_after: original(path, stale_after=stale_after, settle_seconds=0),
    )
    service, repository, logger = _service(tmp_path, "баркод;остаток\n001;0\nbad;-1\n001;0\n")
    try:
        result = asyncio.run(service.run_once())
        assert result["status"] == "dry_run"
        assert result["mapped_operations"] == 1
        assert result["sent_operations"] == result["confirmed_operations"] == 0
        assert result["rows_read"] == 3 and result["skipped_rows"] == 1
        assert repository.get_items(result["id"])[0]["state"] == "simulated"
        source_row = repository.connection.execute(
            "SELECT barcode,line_number FROM item_rows WHERE run_id=?", (result["id"],)
        ).fetchone()
        assert tuple(source_row) == ("001", 2)
        issues = repository.get_issues(result["id"])
        assert len(issues) == 2
        assert sum(issue["severity"] == "error" for issue in issues) == 1
        assert repository.connection.execute("SELECT count(*) FROM http_events").fetchone()[0] == 0
    finally:
        logger.close()
        repository.close()


def test_dry_run_persists_all_3038_input_rows_without_network(tmp_path, monkeypatch) -> None:
    import wb_stock_sync.application.sync as sync_module

    original = sync_module.read_snapshot
    monkeypatch.setattr(
        sync_module,
        "read_snapshot",
        lambda path, *, stale_after: original(path, stale_after=stale_after, settle_seconds=0),
    )
    rows = "баркод;остаток\n" + "".join(f"sku-{n};{n % 10}\n" for n in range(3038))
    service, repository, logger = _service(tmp_path, rows)
    try:
        result = asyncio.run(service.run_once())
        assert result["status"] == "dry_run"
        assert result["rows_read"] == result["valid_candidates"] == 3038
        assert result["mapped_operations"] == 3038
        assert result["sent_operations"] == result["confirmed_operations"] == 0
        assert (
            repository.connection.execute(
                "SELECT count(*) FROM sync_items WHERE run_id=?", (result["id"],)
            ).fetchone()[0]
            == 3038
        )
    finally:
        logger.close()
        repository.close()


def test_empty_dry_run_is_still_marked_as_simulation(tmp_path, monkeypatch) -> None:
    import wb_stock_sync.application.sync as sync_module

    original = sync_module.read_snapshot
    monkeypatch.setattr(
        sync_module,
        "read_snapshot",
        lambda path, *, stale_after: original(path, stale_after=stale_after, settle_seconds=0),
    )
    service, repository, logger = _service(tmp_path, "баркод;остаток\n")
    try:
        result = asyncio.run(service.run_once())
        assert result["status"] == "dry_run" and result["reason_code"] == "no_candidates"
        assert result["confirmed_operations"] == result["sent_operations"] == 0
    finally:
        logger.close()
        repository.close()


def test_database_failure_before_later_put_stops_new_puts(tmp_path, monkeypatch) -> None:
    import wb_stock_sync.application.sync as sync_module

    original_snapshot = sync_module.read_snapshot
    monkeypatch.setattr(
        sync_module,
        "read_snapshot",
        lambda path, *, stale_after: original_snapshot(
            path, stale_after=stale_after, settle_seconds=0
        ),
    )
    stored: dict[int, int] = {}
    puts = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 1}])
        if request.url.path == "/content/v2/get/cards/list":
            return httpx.Response(
                200,
                json={
                    "cards": [
                        {"sizes": [{"chrtID": 44, "skus": ["001"]}]},
                        {"sizes": [{"chrtID": 45, "skus": ["002"]}]},
                    ],
                    "cursor": {"total": 2},
                },
            )
        if request.method == "PUT":
            puts[0] += 1
            stocks = json.loads(request.content)["stocks"]
            for item in stocks:
                stored[item["chrtId"]] = item["amount"]
            return httpx.Response(204)
        ids = json.loads(request.content)["chrtIds"]
        return httpx.Response(
            200,
            json={"stocks": [{"chrtId": value, "amount": stored[value]} for value in ids]},
        )

    service, repository, logger = _service(
        tmp_path,
        "баркод;остаток\n001;8\n002;5\n",
        dry_run=False,
        transport=httpx.MockTransport(handler),
        batch_size=1,
    )
    original_record = repository.record_send_attempt
    sends = [0]

    def fail_second(run_id, chrt_ids):
        sends[0] += 1
        if sends[0] == 2:
            raise RepositoryError("database_write_failed")
        original_record(run_id, chrt_ids)

    monkeypatch.setattr(repository, "record_send_attempt", fail_second)
    try:
        result = asyncio.run(service.run_once())
        assert puts[0] == 1
        assert result["sent_operations"] == 1
        assert result["status"] == "failed"
        assert result["reason_code"] == "database_write_failed"
    finally:
        logger.close()
        repository.close()
