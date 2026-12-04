"""Pure mapping from validated CSV barcodes to stock-size operations."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from wb_stock_sync.domain.csv_rules import Candidate

MAX_CHRT_ID = 2**64 - 1


@dataclass(frozen=True, slots=True)
class StockOperation:
    chrt_id: int
    quantity: int
    barcodes: tuple[str, ...]
    line_numbers: tuple[int, ...]
    source_rows: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class MappingIssue:
    barcode: str
    raw_barcode: str
    raw_quantity: str
    line_numbers: tuple[int, ...]
    reason_code: str


@dataclass(frozen=True, slots=True)
class MappingReport:
    operations: tuple[StockOperation, ...]
    issues: tuple[MappingIssue, ...]


def build_barcode_index(
    cards: Sequence[object],
) -> Mapping[str, frozenset[int]]:
    """Validate a complete parsed card collection and index size SKUs."""
    index: dict[str, set[int]] = defaultdict(set)
    for card in cards:
        if not isinstance(card, dict) or not isinstance(card.get("sizes"), list):
            raise ValueError("invalid_catalog_schema")
        for size in card["sizes"]:
            if not isinstance(size, dict):
                raise ValueError("invalid_catalog_schema")
            chrt_id = size.get("chrtID")
            skus = size.get("skus")
            if (
                type(chrt_id) is not int
                or not 1 <= chrt_id <= MAX_CHRT_ID
                or not isinstance(skus, list)
                or any(
                    not isinstance(sku, str) or not sku.strip() or sku != sku.strip() or "\0" in sku
                    for sku in skus
                )
            ):
                raise ValueError("invalid_catalog_schema")
            for sku in skus:
                index[sku].add(chrt_id)
    return MappingProxyType({barcode: frozenset(ids) for barcode, ids in index.items()})


def map_candidates(
    candidates: Sequence[Candidate], barcode_index: Mapping[str, frozenset[int]]
) -> MappingReport:
    """Resolve unambiguous barcodes, then collapse identical size aliases."""
    issues: list[MappingIssue] = []
    by_chrt: dict[int, list[Candidate]] = defaultdict(list)

    for candidate in candidates:
        ids = barcode_index.get(candidate.barcode, frozenset())
        if not ids:
            issues.append(_issue(candidate, "unknown_barcode"))
        elif len(ids) != 1:
            issues.append(_issue(candidate, "ambiguous_barcode"))
        else:
            by_chrt[next(iter(ids))].append(candidate)

    operations: list[StockOperation] = []
    for chrt_id, aliases in by_chrt.items():
        quantities = {candidate.quantity for candidate in aliases}
        if len(quantities) != 1:
            issues.extend(_issue(candidate, "alias_quantity_conflict") for candidate in aliases)
            continue
        operations.append(
            StockOperation(
                chrt_id=chrt_id,
                quantity=next(iter(quantities)),
                barcodes=tuple(sorted({candidate.barcode for candidate in aliases})),
                line_numbers=tuple(
                    sorted({line for candidate in aliases for line in candidate.line_numbers})
                ),
                source_rows=tuple(
                    sorted(
                        (candidate.barcode, line)
                        for candidate in aliases
                        for line in candidate.line_numbers
                    )
                ),
            )
        )

    operations.sort(key=lambda operation: operation.chrt_id)
    issues.sort(key=lambda issue: (issue.line_numbers, issue.reason_code, issue.barcode))
    return MappingReport(tuple(operations), tuple(issues))


def _issue(candidate: Candidate, reason_code: str) -> MappingIssue:
    return MappingIssue(
        barcode=candidate.barcode,
        raw_barcode=candidate.raw_barcode,
        raw_quantity=candidate.raw_quantity,
        line_numbers=candidate.line_numbers,
        reason_code=reason_code,
    )
