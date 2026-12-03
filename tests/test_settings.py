from dataclasses import replace

import pytest

from wb_stock_sync.settings import (
    COMMON_URL,
    CONTENT_URL,
    MARKETPLACE_URL,
    MAX_INTEGER,
    ConfigurationError,
    Mode,
    Settings,
)


def test_safe_defaults_and_secret_repr() -> None:
    settings = Settings.from_env({"WB_TOKEN": "synthetic-only-fixture"})
    assert settings.dry_run and settings.mode == Mode.ONCE
    assert settings.max_concurrency == 20 and settings.warehouse_id is None
    assert "synthetic-only-fixture" not in repr(settings)


@pytest.mark.parametrize(
    "name,url",
    [
        ("WB_CONTENT_API_BASE_URL", CONTENT_URL),
        ("WB_MARKETPLACE_API_BASE_URL", MARKETPLACE_URL),
        ("WB_COMMON_API_BASE_URL", COMMON_URL),
    ],
)
def test_only_assigned_host(name: str, url: str) -> None:
    Settings.from_env({name: url + "/"})
    for bad in (
        "https://marketplace-api.wildberries.ru",
        url.replace("https:", "http:"),
        url + ".example.org",
        url + ":443",
        url + "/path",
        url + "?token=hidden",
        url + "#fragment",
        url.replace("https://", "https://user:password@"),
        "",
    ):
        with pytest.raises(ConfigurationError) as error:
            Settings.from_env({name: bad})
        assert bad not in str(error.value) if bad else name in str(error.value)


@pytest.mark.parametrize(
    "name",
    [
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
        "WB_WAREHOUSE_ID",
    ],
)
@pytest.mark.parametrize("value", ["0", "-1", "1.5", "NaN", "inf", " 1", "+1", "text"])
def test_invalid_numbers_never_echo_values(name: str, value: str) -> None:
    with pytest.raises(ConfigurationError) as error:
        Settings.from_env({name: value})
    assert str(error.value).startswith(name + ":")


@pytest.mark.parametrize(
    "name,value",
    [
        ("MAX_CONCURRENCY", "21"),
        ("BATCH_SIZE", "1001"),
        ("MAX_ATTEMPTS", "4"),
        ("MODE", "unknown"),
        ("DRY_RUN", "yes"),
        ("CSV_ENCODING", "cp1251"),
        ("LOG_LEVEL", "token-value"),
    ],
)
def test_bounds_and_choices(name: str, value: str) -> None:
    with pytest.raises(ConfigurationError):
        Settings.from_env({name: value})


def test_live_settings_require_token_and_explicit_warehouse() -> None:
    for env in ({"DRY_RUN": "false"}, {"DRY_RUN": "false", "WB_TOKEN": "fake-only"}):
        with pytest.raises(ConfigurationError):
            Settings.from_env(env)
    assert not Settings.from_env(
        {"DRY_RUN": "false", "WB_TOKEN": "fake-only", "WB_WAREHOUSE_ID": "7"}
    ).dry_run
    Settings.from_env({"MODE": "monitor", "DRY_RUN": "false"})


@pytest.mark.parametrize("token", [" ", "contains space", "line\nbreak", "таблица"])
def test_live_header_control_characters_rejected(token: str) -> None:
    with pytest.raises(ConfigurationError):
        Settings.from_env({"DRY_RUN": "false", "WB_TOKEN": token, "WB_WAREHOUSE_ID": "7"})


def test_direct_construction_also_validates() -> None:
    with pytest.raises(ConfigurationError):
        replace(Settings(), max_concurrency=21)
    with pytest.raises(ConfigurationError):
        replace(Settings(), dry_run=False)


@pytest.mark.parametrize("name", ["STOCKS_FILE_PATH", "DATA_DIR", "LOG_DIR"])
@pytest.mark.parametrize("value", ["", "   ", "path\0name"])
def test_empty_or_invalid_path_is_rejected(name: str, value: str) -> None:
    with pytest.raises(ConfigurationError, match=name):
        Settings.from_env({name: value})


@pytest.mark.parametrize("warehouse", [1000000000, MAX_INTEGER])
def test_positive_int64_warehouse_is_consistent(warehouse: int) -> None:
    assert Settings.from_env({"WB_WAREHOUSE_ID": str(warehouse)}).warehouse_id == warehouse
    assert Settings(warehouse_id=warehouse).warehouse_id == warehouse


def test_out_of_range_warehouse_and_long_numeric_input_are_safe() -> None:
    with pytest.raises(ConfigurationError, match="не больше"):
        Settings.from_env({"WB_WAREHOUSE_ID": str(MAX_INTEGER + 1)})
    with pytest.raises(ConfigurationError, match="не больше"):
        Settings(warehouse_id=MAX_INTEGER + 1)
    with pytest.raises(ConfigurationError, match="не больше"):
        Settings.from_env({"SYNC_INTERVAL_SECONDS": "9" * 5000})
    assert Settings.from_env({"WB_WAREHOUSE_ID": "0" * 5000 + "1"}).warehouse_id == 1
