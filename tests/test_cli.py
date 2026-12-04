import io
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from wb_stock_sync.adapters.process_lock import ProcessLock
from wb_stock_sync.adapters.repository import SyncRepository
from wb_stock_sync.cli import main


def invoke(env: dict[str, str], args: list[str] | None = None) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    code = main([] if args is None else args, env=env, stdout=output, stderr=errors)
    return code, output.getvalue(), errors.getvalue()


def test_default_mode_is_a_persisted_offline_once(tmp_path: Path, monkeypatch) -> None:
    import wb_stock_sync.application.sync as sync_module

    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\n001;0\n", encoding="utf-8")
    original = sync_module.read_snapshot
    monkeypatch.setattr(
        sync_module,
        "read_snapshot",
        lambda source, *, stale_after: original(source, stale_after=stale_after, settle_seconds=0),
    )
    code, output, errors = invoke(
        {
            "STOCKS_FILE_PATH": str(path),
            "DATA_DIR": str(tmp_path / "data"),
            "LOG_DIR": str(tmp_path / "logs"),
        }
    )
    report = json.loads(output)
    assert code == 0 and not errors
    assert report["status"] == "dry_run"
    assert report["dry_run"] is True and report["network_enabled"] is False
    assert report["mapped_operations"] == 1
    assert report["sent_operations"] == report["confirmed_operations"] == 0


@pytest.mark.parametrize(
    "args",
    [["--token", "fixture-secret"], ["--mode", "fixture-secret"], ["--help", "fixture-secret"]],
)
def test_bad_arguments_are_not_echoed(args: list[str]) -> None:
    code, output, errors = invoke({}, args)
    assert code == 3 and not output and "fixture-secret" not in errors


def test_config_errors_and_unknown_exceptions_are_safe() -> None:
    code, _, errors = invoke({"MODE": "fixture-secret", "WB_TOKEN": "fixture-secret"})
    assert code == 3 and "fixture-secret" not in errors
    with patch("wb_stock_sync.cli.Settings.from_env", side_effect=RuntimeError("fixture-secret")):
        code, _, errors = invoke({"WB_TOKEN": "fixture-secret"})
    assert code == 4 and "fixture-secret" not in errors and "Traceback" not in errors


def test_live_mode_requires_a_real_file_before_any_api_call(tmp_path: Path) -> None:
    code, output, errors = invoke(
        {
            "DRY_RUN": "false",
            "WB_TOKEN": "fixture-secret",
            "WB_WAREHOUSE_ID": "7",
            "STOCKS_FILE_PATH": str(tmp_path / "missing.csv"),
            "DATA_DIR": str(tmp_path / "data"),
            "LOG_DIR": str(tmp_path / "logs"),
        }
    )
    report = json.loads(output)
    assert code == 3 and not errors
    assert report["status"] == "blocked" and report["reason_code"] == "missing_file"
    assert report["network_requests"] == 0
    assert "fixture-secret" not in output


def test_second_cli_does_not_mark_active_run_interrupted(tmp_path: Path) -> None:
    data = tmp_path / "data"
    repository = SyncRepository(data / "history.sqlite3")
    active_run = repository.create_run("periodic", None)
    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\n001;1\n", encoding="utf-8")
    try:
        with ProcessLock(data / "sync.lock"):
            code, output, errors = invoke(
                {
                    "STOCKS_FILE_PATH": str(path),
                    "DATA_DIR": str(data),
                    "LOG_DIR": str(tmp_path / "logs"),
                }
            )
        assert code == 3 and not errors
        assert json.loads(output) == {"status": "blocked", "reason_code": "already_running"}
        current = repository.get_run(active_run)
        assert current is not None and current["status"] == "running"
    finally:
        repository.close()


def test_periodic_cli_dispatch_persists_periodic_mode(tmp_path: Path, monkeypatch) -> None:
    import wb_stock_sync.application.sync as sync_module
    import wb_stock_sync.cli as cli_module

    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\n001;1\n", encoding="utf-8")
    original = sync_module.read_snapshot
    monkeypatch.setattr(
        sync_module,
        "read_snapshot",
        lambda source, *, stale_after: original(source, stale_after=stale_after, settle_seconds=0),
    )

    async def bounded_scheduler(run_once, interval, **kwargs):
        assert interval == 60
        await run_once()

    monkeypatch.setattr(cli_module, "run_periodic", bounded_scheduler)
    code, output, errors = invoke(
        {
            "STOCKS_FILE_PATH": str(path),
            "DATA_DIR": str(tmp_path / "data"),
            "LOG_DIR": str(tmp_path / "logs"),
        },
        ["--mode", "periodic"],
    )
    report = json.loads(output)
    assert code == 0 and not errors
    assert report["status"] == "dry_run" and report["mode"] == "periodic"
    with sqlite3.connect(tmp_path / "data" / "history.sqlite3") as connection:
        assert connection.execute("SELECT mode FROM sync_runs").fetchone()[0] == "periodic"


def test_history_command_reads_saved_runs_without_starting_sync(tmp_path: Path) -> None:
    data = tmp_path / "data"
    repository = SyncRepository(data / "history.sqlite3")
    run_id = repository.create_run("once", None)
    repository.finish_run(run_id, "dry_run")
    repository.close()

    code, output, errors = invoke(
        {"DATA_DIR": str(data), "LOG_DIR": str(tmp_path / "logs")}, ["--history"]
    )
    result = json.loads(output)
    assert code == 0 and not errors
    assert result["status"] == "history" and result["count"] == 1
    assert result["runs"][0]["id"] == run_id


def test_help_and_mode() -> None:
    assert invoke({}, ["--help"])[0] == 0
    assert invoke({}, ["--mode", "unknown"])[0] == 3


def test_real_once_still_requires_warehouse_id(tmp_path: Path) -> None:
    code, output, errors = invoke(
        {
            "MODE": "once",
            "DRY_RUN": "false",
            "WB_TOKEN": "mock-only-token",
            "DATA_DIR": str(tmp_path / "data"),
            "LOG_DIR": str(tmp_path / "logs"),
        }
    )

    assert code == 3 and not output
    assert "WB_WAREHOUSE_ID: обязателен для сетевого режима" in errors


def test_preflight_dispatch_is_separate_from_sync_history(tmp_path: Path, monkeypatch) -> None:
    import wb_stock_sync.cli as cli_module

    observed: dict[str, object] = {}

    async def preflight(*args: object, **kwargs: object) -> dict[str, object]:
        return {"status": "ready"}

    def fake_run(coroutine):
        observed.update(coroutine.cr_frame.f_locals)
        coroutine.close()
        return {"status": "ready"}

    monkeypatch.setattr(cli_module, "run_preflight", preflight)
    monkeypatch.setattr(cli_module.asyncio, "run", fake_run)
    code, output, errors = invoke(
        {
            "MODE": "once",
            "DRY_RUN": "false",
            "WB_TOKEN": "mock-only-token",
            "DATA_DIR": str(tmp_path / "data"),
            "LOG_DIR": str(tmp_path / "logs"),
        },
        ["--preflight"],
    )

    assert code == 0 and not errors
    assert '"status": "ready"' in output
    call_options = observed["kwargs"]
    assert isinstance(call_options, dict)
    assert call_options["allow_network"] is True
    assert "transport" not in call_options
    settings = observed["args"][0]
    assert settings.warehouse_id is None and settings.dry_run is False
    assert not (tmp_path / "data" / "history.sqlite3").exists()


def test_preflight_cli_returns_blocked_exit_code(tmp_path: Path, monkeypatch) -> None:
    import wb_stock_sync.cli as cli_module

    async def preflight(*args: object, **kwargs: object) -> dict[str, object]:
        return {"status": "blocked", "reason_code": "configured_warehouse_not_found"}

    def fake_run(coroutine):
        coroutine.close()
        return {"status": "blocked", "reason_code": "configured_warehouse_not_found"}

    monkeypatch.setattr(cli_module, "run_preflight", preflight)
    monkeypatch.setattr(cli_module.asyncio, "run", fake_run)
    code, output, errors = invoke(
        {
            "MODE": "once",
            "DRY_RUN": "true",
            "WB_TOKEN": "mock-only-token",
            "WB_WAREHOUSE_ID": "7",
            "DATA_DIR": str(tmp_path / "data"),
            "LOG_DIR": str(tmp_path / "logs"),
        },
        ["--preflight"],
    )

    assert code == 3 and not errors
    assert json.loads(output)["reason_code"] == "configured_warehouse_not_found"
    assert not (tmp_path / "data" / "history.sqlite3").exists()


def test_preflight_cli_returns_partial_exit_code(tmp_path: Path, monkeypatch) -> None:
    import wb_stock_sync.cli as cli_module

    async def preflight(*args: object, **kwargs: object) -> dict[str, object]:
        return {"status": "partial"}

    def fake_run(coroutine):
        coroutine.close()
        return {"status": "partial"}

    monkeypatch.setattr(cli_module, "run_preflight", preflight)
    monkeypatch.setattr(cli_module.asyncio, "run", fake_run)
    code, output, errors = invoke(
        {
            "MODE": "once",
            "DRY_RUN": "true",
            "WB_TOKEN": "mock-only-token",
            "WB_WAREHOUSE_ID": "7",
            "DATA_DIR": str(tmp_path / "data"),
            "LOG_DIR": str(tmp_path / "logs"),
        },
        ["--preflight"],
    )

    assert code == 2 and not errors
    assert json.loads(output)["status"] == "partial"
    assert not (tmp_path / "data" / "history.sqlite3").exists()


def test_preflight_cli_masks_auth_error_and_rejects_token(tmp_path: Path, monkeypatch) -> None:
    import wb_stock_sync.cli as cli_module
    from wb_stock_sync.adapters.wb import WBApiError

    async def preflight(*args: object, **kwargs: object) -> dict[str, object]:
        return {"status": "blocked"}

    def fake_run(coroutine):
        coroutine.close()
        raise WBApiError("warehouses", "http_error", 401)

    monkeypatch.setattr(cli_module, "run_preflight", preflight)
    monkeypatch.setattr(cli_module.asyncio, "run", fake_run)
    token = "mock-only-token"
    code, output, errors = invoke(
        {
            "MODE": "once",
            "DRY_RUN": "true",
            "WB_TOKEN": token,
            "WB_WAREHOUSE_ID": "7",
            "DATA_DIR": str(tmp_path / "data"),
            "LOG_DIR": str(tmp_path / "logs"),
        },
        ["--preflight"],
    )

    result = json.loads(output)
    assert code == 3 and not errors
    assert result["reason_code"] == "authorization_error"
    assert result["auth_accepted"] is False and result["read_only"] is True
    assert token not in output


@pytest.mark.parametrize(
    ("args", "env"),
    [
        (["--preflight", "--history"], {}),
        (["--preflight", "unexpected"], {}),
        (["--preflight"], {"MODE": "periodic"}),
    ],
)
def test_preflight_rejects_ambiguous_or_periodic_cli_modes(
    args: list[str], env: dict[str, str]
) -> None:
    code, output, errors = invoke(env, args)
    assert code == 3 and not output
    assert errors


def test_module_and_legacy_entry_point_do_not_read_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Только искусственный .env в pytest tmpdir; пользовательский файл не открывается.
    (tmp_path / ".env").write_text("DRY_RUN=false\nMODE=invalid\n", encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    # Сбросить настройки приложения из родительского процесса; dotenv не читается.
    config_keys = {
        "WB_CONTENT_API_BASE_URL",
        "WB_MARKETPLACE_API_BASE_URL",
        "WB_COMMON_API_BASE_URL",
        "WB_TOKEN",
        "WB_WAREHOUSE_ID",
        "STOCKS_FILE_PATH",
        "SYNC_INTERVAL_SECONDS",
        "STALE_FILE_AFTER_SECONDS",
        "MAX_CONCURRENCY",
        "BATCH_SIZE",
        "MARKETPLACE_INTERVAL_SECONDS",
        "CONTENT_INTERVAL_SECONDS",
        "MAX_ATTEMPTS",
        "RUN_DEADLINE_SECONDS",
        "CONNECT_TIMEOUT_SECONDS",
        "REQUEST_TIMEOUT_SECONDS",
        "POOL_TIMEOUT_SECONDS",
        "MAPPING_TTL_SECONDS",
        "DATA_DIR",
        "LOG_DIR",
        "MODE",
        "DRY_RUN",
        "CSV_ENCODING",
        "LOG_LEVEL",
    }
    monkeypatch.setenv("LOG_LEVEL", "fixture-invalid")
    monkeypatch.setenv("MAX_CONCURRENCY", "fixture-invalid")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("WB_") and key not in config_keys
    }
    env.update(
        {
            "DRY_RUN": "true",
            "MODE": "once",
            "STOCKS_FILE_PATH": str(tmp_path / "stocks.csv"),
            "DATA_DIR": str(tmp_path / "data"),
            "LOG_DIR": str(tmp_path / "logs"),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONPATH": str(root / "tests" / "subprocess_guard"),
        }
    )
    stocks = tmp_path / "stocks.csv"
    stocks.write_text("баркод;остаток\n001;0\n", encoding="utf-8")
    env["STOCKS_FILE_PATH"] = str(stocks)
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import socket; "
            "assert socket.getaddrinfo.__module__ == 'sitecustomize'; "
            "socket.getaddrinfo('example.invalid', 443)",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert probe.returncode != 0 and "subprocess-network-disabled" in probe.stderr
    console = Path(sys.executable).with_name(
        "wb-stock-sync.exe" if os.name == "nt" else "wb-stock-sync"
    )
    assert console.is_file(), "Документированная console-команда должна быть установлена"
    for expected_runs, command in enumerate(
        (
            [sys.executable, "-m", "wb_stock_sync"],
            [sys.executable, str(root / "main.py")],
            [str(console)],
        ),
        start=1,
    ):
        result = subprocess.run(
            command,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
        assert result.returncode == 0
        assert json.loads(result.stdout)["network_enabled"] is False
        assert json.loads(result.stdout)["status"] == "dry_run"
        assert not result.stderr
        with sqlite3.connect(tmp_path / "data" / "history.sqlite3") as connection:
            assert (
                connection.execute("SELECT count(*) FROM sync_runs").fetchone()[0] == expected_runs
            )


def test_monitor_mode_starts_only_on_loopback_without_creating_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import wb_stock_sync.cli as cli_module

    calls: list[dict[str, object]] = []

    def fake_run(app, **kwargs) -> None:
        assert app is not None
        calls.append(kwargs)

    monkeypatch.setattr(cli_module.uvicorn, "run", fake_run)
    data_dir = tmp_path / "not-created"
    code, output, errors = invoke(
        {"MODE": "monitor", "DATA_DIR": str(data_dir), "DRY_RUN": "false"}
    )
    assert code == 0 and not output and not errors
    assert calls == [{"host": "127.0.0.1", "port": 8000, "access_log": False, "log_level": "info"}]
    assert not data_dir.exists()
