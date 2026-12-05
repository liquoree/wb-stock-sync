"""Конфигурация из окружения без чтения .env и вывода входных значений."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

CONTENT_URL = "https://content-api.essentq.ru"
MARKETPLACE_URL = "https://marketplace-api.essentq.ru"
COMMON_URL = "https://common-api.essentq.ru"
MAX_INTEGER = 2**63 - 1


class ConfigurationError(ValueError):
    """Сообщение содержит только безопасное имя настройки и правило."""


class Mode(StrEnum):
    ONCE = "once"
    PERIODIC = "periodic"
    MONITOR = "monitor"


def positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, str(default))
    if not re.fullmatch(r"[0-9]+", raw):
        raise ConfigurationError(f"{name}: требуется положительное целое число")
    normalized = raw.lstrip("0") or "0"
    if len(normalized) > 19 or int(normalized) > MAX_INTEGER:
        raise ConfigurationError(f"{name}: значение должно быть не больше {MAX_INTEGER}")
    if int(normalized) <= 0:
        raise ConfigurationError(f"{name}: требуется положительное целое число")
    return int(normalized)


def _configured_path(env: Mapping[str, str], name: str, default: str) -> Path:
    raw = env.get(name, default)
    if not raw.strip() or "\0" in raw:
        raise ConfigurationError(f"{name}: требуется непустой путь без NUL")
    return Path(raw)


@dataclass(frozen=True, slots=True)
class Settings:
    mode: Mode = Mode.ONCE
    dry_run: bool = True
    token: str = field(default="", repr=False)
    warehouse_id: int | None = None
    content_url: str = CONTENT_URL
    marketplace_url: str = MARKETPLACE_URL
    common_url: str = COMMON_URL
    stocks_file: Path = Path("samples/stocks.csv")
    warehouse_label: str | None = None
    round_two: bool = False
    source_sha256: str | None = None
    marking_file: Path = Path("коды_маркировки.txt")
    sync_interval: int = 60
    stale_after: int = 3600
    max_concurrency: int = 20
    batch_size: int = 1000
    marketplace_interval: int = 1
    content_interval: int = 1
    max_attempts: int = 3
    run_deadline: int = 180
    connect_timeout: int = 5
    request_timeout: int = 20
    pool_timeout: int = 5
    mapping_ttl: int = 900
    data_dir: Path = Path("data")
    log_dir: Path = Path("logs")
    csv_encoding: str = "utf-8-sig"
    log_level: str = "INFO"
    _allow_warehouse_discovery: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        for name, actual, allowed in (
            ("WB_CONTENT_API_BASE_URL", self.content_url, CONTENT_URL),
            ("WB_MARKETPLACE_API_BASE_URL", self.marketplace_url, MARKETPLACE_URL),
            ("WB_COMMON_API_BASE_URL", self.common_url, COMMON_URL),
        ):
            if actual not in (allowed, allowed + "/"):
                raise ConfigurationError(f"{name}: разрешён только назначенный учебный HTTPS host")
        for name in (
            "sync_interval",
            "stale_after",
            "max_concurrency",
            "batch_size",
            "marketplace_interval",
            "content_interval",
            "max_attempts",
            "run_deadline",
            "connect_timeout",
            "request_timeout",
            "pool_timeout",
            "mapping_ttl",
        ):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ConfigurationError(f"{name}: требуется положительное целое число")
            if value > MAX_INTEGER:
                raise ConfigurationError(f"{name}: значение должно быть не больше {MAX_INTEGER}")
        for name, amount, maximum in (
            ("MAX_CONCURRENCY", self.max_concurrency, 20),
            ("BATCH_SIZE", self.batch_size, 1000),
            ("MAX_ATTEMPTS", self.max_attempts, 3),
        ):
            if amount > maximum:
                raise ConfigurationError(f"{name}: превышен допустимый предел {maximum}")
        if not isinstance(self.mode, Mode) or type(self.dry_run) is not bool:
            raise ConfigurationError("MODE/DRY_RUN: неверный тип настройки")
        if self.round_two and self.mode != Mode.MONITOR:
            if not self.source_sha256 or not re.fullmatch(r"[0-9a-f]{64}", self.source_sha256):
                raise ConfigurationError("ROUND_TWO_STOCKS_SHA256: требуется SHA-256 файла раунда")
        if self.csv_encoding not in ("utf-8", "utf-8-sig"):
            raise ConfigurationError("CSV_ENCODING: допустимы utf-8 или utf-8-sig")
        if self.log_level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            raise ConfigurationError("LOG_LEVEL: неверный уровень")
        if self.warehouse_id is not None and (
            type(self.warehouse_id) is not int or self.warehouse_id <= 0
        ):
            raise ConfigurationError("WB_WAREHOUSE_ID: требуется положительное целое число")
        if self.warehouse_id is not None and self.warehouse_id > MAX_INTEGER:
            raise ConfigurationError(
                f"WB_WAREHOUSE_ID: значение должно быть не больше {MAX_INTEGER}"
            )
        if not self.dry_run and self.mode != Mode.MONITOR:
            if not self.token.strip() or any(
                ord(char) < 33 or ord(char) > 126 for char in self.token
            ):
                raise ConfigurationError(
                    "WB_TOKEN: требуется непустой токен без пробелов/control chars"
                )
            if (
                self.warehouse_id is None
                and not self._allow_warehouse_discovery
                and not self.round_two
            ):
                raise ConfigurationError("WB_WAREHOUSE_ID: обязателен для сетевого режима")

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        allow_warehouse_discovery: bool = False,
    ) -> "Settings":
        source = os.environ if env is None else env
        try:
            mode = Mode(source.get("MODE", "once"))
        except ValueError:
            raise ConfigurationError("MODE: допустимы once, periodic, monitor") from None
        dry_run = source.get("DRY_RUN", "true").lower()
        if dry_run not in ("true", "false"):
            raise ConfigurationError("DRY_RUN: допустимы true или false")
        if source.get("ROUND_TWO", "false").lower() not in ("true", "false"):
            raise ConfigurationError("ROUND_TWO: допустимы true или false")
        return cls(
            mode=mode,
            dry_run=dry_run == "true",
            token=source.get("WB_TOKEN", ""),
            _allow_warehouse_discovery=allow_warehouse_discovery,
            warehouse_id=(
                positive_int(source, "WB_WAREHOUSE_ID", 1)
                if source.get("WB_WAREHOUSE_ID", "")
                else None
            ),
            content_url=source.get("WB_CONTENT_API_BASE_URL", CONTENT_URL),
            marketplace_url=source.get("WB_MARKETPLACE_API_BASE_URL", MARKETPLACE_URL),
            common_url=source.get("WB_COMMON_API_BASE_URL", COMMON_URL),
            stocks_file=_configured_path(source, "STOCKS_FILE_PATH", "samples/stocks.csv"),
            round_two=source.get("ROUND_TWO", "false").lower() == "true",
            source_sha256=source.get("ROUND_TWO_STOCKS_SHA256") or None,
            marking_file=_configured_path(source, "MARKING_FILE_PATH", "коды_маркировки.txt"),
            sync_interval=positive_int(source, "SYNC_INTERVAL_SECONDS", 60),
            stale_after=positive_int(source, "STALE_FILE_AFTER_SECONDS", 3600),
            max_concurrency=positive_int(source, "MAX_CONCURRENCY", 20),
            batch_size=positive_int(source, "BATCH_SIZE", 1000),
            marketplace_interval=positive_int(source, "MARKETPLACE_INTERVAL_SECONDS", 1),
            content_interval=positive_int(source, "CONTENT_INTERVAL_SECONDS", 1),
            max_attempts=positive_int(source, "MAX_ATTEMPTS", 3),
            run_deadline=positive_int(source, "RUN_DEADLINE_SECONDS", 180),
            connect_timeout=positive_int(source, "CONNECT_TIMEOUT_SECONDS", 5),
            request_timeout=positive_int(source, "REQUEST_TIMEOUT_SECONDS", 20),
            pool_timeout=positive_int(source, "POOL_TIMEOUT_SECONDS", 5),
            mapping_ttl=positive_int(source, "MAPPING_TTL_SECONDS", 900),
            data_dir=_configured_path(source, "DATA_DIR", "data"),
            log_dir=_configured_path(source, "LOG_DIR", "logs"),
            csv_encoding=source.get("CSV_ENCODING", "utf-8-sig"),
            log_level=source.get("LOG_LEVEL", "INFO"),
        )
