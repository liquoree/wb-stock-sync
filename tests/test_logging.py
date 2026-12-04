from wb_stock_sync.adapters.logging import JsonEventLogger
from wb_stock_sync.safety import Redactor


def test_json_event_log_rotates_with_five_megabyte_limit_and_redacts(tmp_path) -> None:
    secret = "rotating-test-secret"
    logger = JsonEventLogger(tmp_path, Redactor(secret))
    try:
        handler = logger._handler
        payload = {
            "method": "GET",
            "safe_url": "https://marketplace-api.essentq.ru/api/v3/warehouses",
            "response_body": "x" * 2_600_000,
            "token": secret,
        }
        logger.write(payload)
        logger.write(payload)
        current = tmp_path / "http-events.jsonl"
        backup = tmp_path / "http-events.jsonl.1"
        assert handler.maxBytes == 5_000_000 and handler.backupCount == 4
        assert current.exists() and backup.exists()
        assert len(list(tmp_path.glob("http-events.jsonl*"))) <= 5
        assert secret not in current.read_text(encoding="utf-8")
        assert secret not in backup.read_text(encoding="utf-8")
    finally:
        logger.close()
