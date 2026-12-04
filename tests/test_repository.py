import sqlite3

import pytest

from wb_stock_sync.adapters.repository import RepositoryError, SyncRepository


def test_schema_foreign_keys_and_interrupted_run_recovery(tmp_path) -> None:
    database = tmp_path / "history.sqlite3"
    repository = SyncRepository(database)
    run_id = repository.create_run("once", None)
    assert repository.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert repository.connection.execute("PRAGMA user_version").fetchone()[0] == 1
    repository.close()

    recovered = SyncRepository(database)
    run = recovered.get_run(run_id)
    assert run is not None
    assert run["status"] == "interrupted"
    assert run["reason_code"] == "process_interrupted"
    assert run["finished_at"] is not None
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    recovered.close()


def test_retention_keeps_100_finished_runs_and_never_removes_incomplete(tmp_path) -> None:
    repository = SyncRepository(tmp_path / "history.sqlite3")
    for _ in range(103):
        run_id = repository.create_run("once", None)
        with repository._transaction() as db:
            db.execute(
                "UPDATE sync_runs SET status='dry_run',finished_at=started_at WHERE id=?",
                (run_id,),
            )
    active = repository.create_run("once", None)
    interrupted = repository.create_run("once", None)
    with repository._transaction() as db:
        db.execute("UPDATE sync_runs SET status='interrupted' WHERE id=?", (interrupted,))

    deleted = repository.apply_retention(100)
    assert deleted == 3
    rows = repository.history(200)
    ids = {row["id"] for row in rows}
    assert len([row for row in rows if row["status"] == "dry_run"]) == 100
    assert active in ids and interrupted in ids
    repository.close()


def test_http_events_are_redacted_before_database_storage(tmp_path) -> None:
    secret = "repository-test-secret"
    repository = SyncRepository(
        tmp_path / "history.sqlite3",
        redactor=__import__("wb_stock_sync.safety", fromlist=["Redactor"]).Redactor(secret),
    )
    run_id = repository.create_run("once", None)
    repository.record_http_event(
        run_id,
        {
            "occurred_at": "2026-12-04T00:00:00+00:00",
            "api": "marketplace",
            "method": "GET",
            "safe_url": "https://marketplace-api.essentq.ru/api/v3/warehouses",
            "status_code": 200,
            "duration_ms": 4,
            "reason_code": None,
            "safe_headers": {"content_type": "application/json"},
            "response_body": f'{{"token":"{secret}"}}',
            "body_truncated": False,
        },
    )
    event = repository.connection.execute(
        "SELECT response_body FROM http_events WHERE run_id=?", (run_id,)
    ).fetchone()
    assert secret not in event[0]
    assert "[REDACTED]" in event[0]
    repository.close()


def test_sent_counter_is_unique_while_attempts_count_retries(tmp_path) -> None:
    from wb_stock_sync.domain.mapping import StockOperation

    repository = SyncRepository(tmp_path / "history.sqlite3")
    run_id = repository.create_run("once", 7)
    repository.save_items(
        run_id,
        [StockOperation(44, 8, ("00044",), (2,))],
        simulated=False,
    )
    repository.record_send_attempt(run_id, [44])
    repository.record_send_attempt(run_id, [44])
    run = repository.get_run(run_id)
    assert run is not None and run["sent_operations"] == 1
    assert repository.get_items(run_id)[0]["attempts"] == 2
    repository.close()


def test_database_with_newer_schema_is_rejected(tmp_path) -> None:
    database = tmp_path / "future.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA user_version=9")
    with pytest.raises(RepositoryError, match="database_schema_newer"):
        SyncRepository(database)
