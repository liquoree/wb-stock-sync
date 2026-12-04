"""Ограниченный по размеру JSONL журнал безопасных HTTP событий."""

import json
import logging
from collections.abc import Mapping
from logging.handlers import RotatingFileHandler
from pathlib import Path

from wb_stock_sync.safety import Redactor


class JsonEventLogger:
    def __init__(self, directory: Path, redactor: Redactor) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._logger = logging.getLogger(f"wb_stock_sync.http.{id(self)}")
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        handler = RotatingFileHandler(
            directory / "http-events.jsonl",
            maxBytes=5_000_000,
            backupCount=4,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        self._logger.addHandler(handler)
        self._redactor = redactor
        self._handler = handler

    def write(self, event: Mapping[str, object]) -> None:
        self._logger.info(json.dumps(self._redactor.clean(event), ensure_ascii=False))

    def close(self) -> None:
        self._logger.removeHandler(self._handler)
        self._handler.close()
