"""Очистка текста и структур до вывода; не сохраняет необработанные данные."""

import json
import logging
import re
from collections.abc import Mapping
from urllib.parse import quote, quote_plus

MASK = "[REDACTED]"
SENSITIVE = re.compile(r"authorization|cookie|token|secret|apikey|password", re.I)
HEADER = re.compile(r"(?im)\b(authorization|proxy-authorization|cookie|set-cookie)\s*[:=][^\r\n]*")
ASSIGNMENT = re.compile(
    r"""(?i)(["']?(?:[\w-]*(?:token|secret|password)[\w-]*|api[-_]?key|"""
    r"""authorization|proxy-authorization|cookie|set-cookie)["']?\s*[:=]\s*)"""
    r"""("(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|[^\s,;}&]+)"""
)


class Redactor:
    def __init__(self, *secrets: str) -> None:
        self._secrets = sorted(
            {
                variant
                for secret in secrets
                if secret
                for variant in (
                    secret,
                    quote(secret, safe=""),
                    quote_plus(secret),
                    json.dumps(secret, ensure_ascii=True)[1:-1],
                    json.dumps(secret, ensure_ascii=False)[1:-1],
                )
            },
            key=len,
            reverse=True,
        )

    def _replace_known(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, MASK)
        return value

    def text(self, value: str) -> str:
        value = self._replace_known(value)
        # JSON разбирается до regex: сохраняем безопасные поля и корректное экранирование.
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            return self.json(parsed)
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
            if (
                len(value) == 2
                and isinstance(value[0], str)
                and SENSITIVE.search(re.sub(r"[^a-z0-9]", "", value[0].lower()))
            ):
                return [self.text(value[0]), MASK]
            return [self.clean(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return self.text(str(value))

    def json(self, value: object) -> str:
        return self._replace_known(json.dumps(self.clean(value), ensure_ascii=False))


class RedactingFormatter(logging.Formatter):
    def __init__(self, redactor: Redactor) -> None:
        super().__init__("%(levelname)s %(message)s")
        self.redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self.redactor.text(super().format(record))
