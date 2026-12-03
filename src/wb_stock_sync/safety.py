"""Очистка текста и структур до вывода; не сохраняет необработанные данные."""

import json
import logging
import re
from collections.abc import Mapping
from urllib.parse import quote, quote_plus

MASK = "[REDACTED]"
SENSITIVE = re.compile(r"authorization|cookie|token|secret|apikey|password", re.I)
HEADER = re.compile(
    r"""(?im)["']?\b(authorization|proxy-authorization|cookie|set-cookie)["']?\s*[:=][^\r\n]*"""
)
ASSIGNMENT = re.compile(
    r"""(?i)(["']?(?:[\w-]*(?:token|secret|password)[\w-]*|api[-_]?key)["']?\s*[:=]\s*)"""
    r"""("[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}&]+)"""
)


class Redactor:
    def __init__(self, *secrets: str) -> None:
        self._secrets = sorted(
            {
                variant
                for secret in secrets
                if secret
                for variant in (secret, quote(secret, safe=""), quote_plus(secret))
            },
            key=len,
            reverse=True,
        )

    def text(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, MASK)
        value = HEADER.sub(lambda match: f"{match.group(1)}: {MASK}", value)
        return ASSIGNMENT.sub(lambda match: f"{match.group(1)}{MASK}", value)

    def clean(self, value: object) -> object:
        if isinstance(value, Mapping):
            return {
                self.text(str(key)): MASK
                if SENSITIVE.search(re.sub(r"[^a-z0-9]", "", str(key).lower()))
                else self.clean(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.clean(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return self.text(str(value))

    def json(self, value: object) -> str:
        return json.dumps(self.clean(value), ensure_ascii=False)


class RedactingFormatter(logging.Formatter):
    def __init__(self, redactor: Redactor) -> None:
        super().__init__("%(levelname)s %(message)s")
        self.redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self.redactor.text(super().format(record))
