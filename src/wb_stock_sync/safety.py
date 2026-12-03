"""Очистка текста и структур до вывода; не сохраняет необработанные данные."""

import json
import logging
import re
from collections.abc import Mapping
from urllib.parse import quote, quote_plus

MASK = "[REDACTED]"
SENSITIVE = re.compile(r"authorization|cookie|token|secret|apikey|password", re.I)
HEADER = re.compile(r"(?im)\b(authorization|proxy-authorization|cookie|set-cookie)\s*[:=][^\r\n]*")
ASSIGNMENT = re.compile(r"""(?<![\w-])(?P<label>["']?(?P<key>[\w-]+)["']?\s*[:=]\s*)""")
VALUE = re.compile(r""""(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|[^\s,;}&]+""")


class Redactor:
    def __init__(self, *secrets: str) -> None:
        self._structured_secrets: set[str] = set()
        self._json_string_secrets: set[str] = set()
        for secret in secrets:
            try:
                parsed = json.loads(secret)
                if isinstance(parsed, (dict, list)):
                    self._structured_secrets.add(json.dumps(parsed, ensure_ascii=False))
                elif isinstance(parsed, str):
                    self._json_string_secrets.add(parsed)
            except (ValueError, RecursionError):
                pass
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
        if value in self._json_string_secrets:
            return MASK
        value = self._replace_known(value)
        # JSON разбирается до regex: сохраняем безопасные поля и корректное экранирование.
        # Глубокие CSV-поля оставляем текстом; секреты всё равно маскируются.
        if value.count("[") + value.count("{") <= 64:
            try:
                parsed = json.loads(value)
                if isinstance(parsed, (dict, list)):
                    return self.json(parsed)
            except (ValueError, RecursionError):
                pass
        value = HEADER.sub(lambda match: f"{match.group(1)}: {MASK}", value)
        return self._assignments(value)

    @staticmethod
    def _assignments(value: str) -> str:
        pieces: list[str] = []
        cursor = 0
        for match in ASSIGNMENT.finditer(value):
            if match.start() < cursor:
                continue
            key = re.sub(r"[^a-z0-9]", "", match.group("key").lower())
            if not SENSITIVE.search(key):
                continue
            field = VALUE.match(value, match.end())
            if field is None:
                continue
            original = field.group()
            quote_char = original[0] if original.startswith(('"', "'")) else ""
            pieces.append(value[cursor : match.end()] + quote_char + MASK + quote_char)
            cursor = field.end()
        pieces.append(value[cursor:])
        return "".join(pieces)

    def clean(self, value: object) -> object:
        if self._structured_secrets and isinstance(value, (Mapping, list, tuple)):
            try:
                if json.dumps(value, ensure_ascii=False) in self._structured_secrets:
                    return MASK
            except (TypeError, ValueError, RecursionError):
                pass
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
            literal = json.dumps(value)
            cleaned = self._replace_known(literal)
            return value if literal == cleaned else cleaned
        return self.text(str(value))

    def json(self, value: object) -> str:
        return json.dumps(self.clean(value), ensure_ascii=False)


class RedactingFormatter(logging.Formatter):
    def __init__(self, redactor: Redactor) -> None:
        super().__init__("%(levelname)s %(message)s")
        self.redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self.redactor.text(super().format(record))
