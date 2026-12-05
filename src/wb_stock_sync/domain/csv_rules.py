"""Проверка строк и дублей без исправления складских значений."""

import csv
import io
import re
from dataclasses import dataclass
from typing import Literal

MAX_CSV_BYTES = 10_000_000
MAX_CSV_ROWS = 100_000
# Поле не может превышать целый ограниченный снимок. Не используем float-конверсию CSV.
csv.field_size_limit(MAX_CSV_BYTES)


class InputError(ValueError):
    """Безопасный код блокировки файла без исходного текста/пути/исключения ОС."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class RowIssue:
    line_number: int
    raw_barcode: str
    raw_quantity: str
    reason_code: str
    severity: Literal["error", "warning"] = "error"
    raw_fields: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Candidate:
    barcode: str
    quantity: int
    line_numbers: tuple[int, ...]
    raw_barcode: str
    raw_quantity: str


@dataclass(frozen=True, slots=True)
class CsvReport:
    rows_read: int
    unique_barcodes: int
    candidates: tuple[Candidate, ...]
    issues: tuple[RowIssue, ...]
    skipped_rows: int
    duplicate_rows_collapsed: int


@dataclass(frozen=True, slots=True)
class _Row:
    line: int
    raw_barcode: str
    raw_quantity: str
    quantity: int | None
    errors: tuple[str, ...]
    raw_fields: tuple[str, ...]

    def issue(self, reason: str, severity: Literal["error", "warning"] = "error") -> RowIssue:
        return RowIssue(
            self.line, self.raw_barcode, self.raw_quantity, reason, severity, self.raw_fields
        )


def parse_csv(
    data: bytes, *, encoding: str = "utf-8-sig", warehouse: str | None = None
) -> CsvReport:
    if len(data) > MAX_CSV_BYTES:
        raise InputError("file_too_large")
    if encoding not in ("utf-8", "utf-8-sig"):
        raise InputError("unsupported_encoding")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError:
        raise InputError("invalid_encoding") from None
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=";", strict=True)
    groups: dict[str, list[_Row]] = {}
    issues: list[RowIssue] = []
    skipped: set[int] = set()
    rows_read = 0
    try:
        header = next(reader, None)
        multi = header == ["баркод", "склад", "остаток"]
        if header != ["баркод", "остаток"] and not multi:
            raise InputError("invalid_header")
        if multi and warehouse is None:
            raise InputError("warehouse_selection_required")
        while True:
            line = reader.line_num + 1
            fields = next(reader, None)
            if fields is None:
                break
            rows_read += 1
            if rows_read > MAX_CSV_ROWS:
                raise InputError("too_many_rows")
            if multi:
                if len(fields) != 3:
                    raise InputError("invalid_columns")
                if fields[1] not in ("Основной", "Химки"):
                    raise InputError("unknown_warehouse")
                if fields[1] != warehouse:
                    continue
                fields = [fields[0], fields[2]]
            barcode = fields[0] if fields else ""
            raw_quantity = fields[1] if len(fields) > 1 else ""
            errors: list[str] = []
            if len(fields) != 2:
                errors.append("invalid_columns")
            if not barcode.strip():
                errors.append("empty_barcode")
            elif "\0" in barcode:
                errors.append("invalid_barcode")
            quantity: int | None = None
            normalized = raw_quantity.strip()
            if not re.fullmatch(r"[0-9]+", normalized):
                errors.append("invalid_quantity")
            else:
                try:
                    quantity = int(normalized.lstrip("0") or "0")
                except ValueError:
                    # Лимит decimal-конверсии Python: ошибка одной строки, не всего файла.
                    errors.append("quantity_resource_limit")
            row = _Row(line, barcode, raw_quantity, quantity, tuple(errors), tuple(fields))
            for error in errors:
                issues.append(row.issue(error))
                skipped.add(line)
            if barcode.strip():
                groups.setdefault(barcode.strip(), []).append(row)
    except csv.Error:
        raise InputError("invalid_csv") from None

    candidates: list[Candidate] = []
    collapsed = 0
    for barcode, rows in groups.items():
        quantities = {
            ("valid", str(row.quantity))
            if row.quantity is not None
            else ("invalid", row.raw_quantity.strip())
            for row in rows
        }
        if len(quantities) > 1:
            for row in rows:
                issues.append(row.issue("conflicting_duplicate"))
                skipped.add(row.line)
            continue
        valid = [row for row in rows if not row.errors and row.quantity is not None]
        if not valid:
            continue
        first = valid[0]
        assert first.quantity is not None
        candidates.append(
            Candidate(
                barcode,
                first.quantity,
                tuple(row.line for row in valid),
                first.raw_barcode,
                first.raw_quantity,
            )
        )
        for duplicate in valid[1:]:
            issues.append(duplicate.issue("identical_duplicate", "warning"))
            collapsed += 1
    return CsvReport(
        rows_read,
        len(groups),
        tuple(candidates),
        tuple(sorted(issues, key=lambda issue: (issue.line_number, issue.reason_code))),
        len(skipped),
        collapsed,
    )
