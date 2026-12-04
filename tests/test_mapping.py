import pytest

from wb_stock_sync.domain.csv_rules import Candidate
from wb_stock_sync.domain.mapping import build_barcode_index, map_candidates


def candidate(barcode: str, quantity: int, line: int) -> Candidate:
    return Candidate(barcode, quantity, (line,), f" {barcode} ", str(quantity))


def test_index_uses_string_skus_and_detects_ambiguity() -> None:
    index = build_barcode_index(
        [
            {"sizes": [{"chrtID": 10, "skus": ["00123", "alias"]}]},
            {"sizes": [{"chrtID": 10, "skus": ["alias"]}]},
            {"sizes": [{"chrtID": 11, "skus": ["ambiguous"]}]},
            {"sizes": [{"chrtID": 12, "skus": ["ambiguous"]}]},
        ]
    )
    report = map_candidates(
        [candidate("00123", 0, 2), candidate("alias", 0, 3), candidate("ambiguous", 1, 4)],
        index,
    )
    assert report.operations[0].chrt_id == 10
    assert report.operations[0].quantity == 0
    assert report.operations[0].barcodes == ("00123", "alias")
    assert report.operations[0].line_numbers == (2, 3)
    assert report.operations[0].source_rows == (("00123", 2), ("alias", 3))
    assert [(issue.barcode, issue.reason_code) for issue in report.issues] == [
        ("ambiguous", "ambiguous_barcode")
    ]


def test_unknown_barcode_is_reported_without_blocking_known_items() -> None:
    report = map_candidates(
        [candidate("known", 4, 2), candidate("missing", 7, 3)],
        {"known": frozenset({9})},
    )
    assert [operation.chrt_id for operation in report.operations] == [9]
    assert [(issue.barcode, issue.reason_code) for issue in report.issues] == [
        ("missing", "unknown_barcode")
    ]


def test_aliases_with_conflicting_quantities_are_all_excluded() -> None:
    report = map_candidates(
        [candidate("first", 4, 2), candidate("second", 5, 3)],
        {"first": frozenset({9}), "second": frozenset({9})},
    )
    assert report.operations == ()
    assert [issue.reason_code for issue in report.issues] == [
        "alias_quantity_conflict",
        "alias_quantity_conflict",
    ]
    assert [issue.line_numbers for issue in report.issues] == [(2,), (3,)]


@pytest.mark.parametrize(
    "cards",
    [
        [{}],
        [{"sizes": [{"chrtID": True, "skus": ["x"]}]}],
        [{"sizes": [{"chrtID": 1, "skus": [1]}]}],
        [{"sizes": [{"chrtID": 0, "skus": ["x"]}]}],
        [{"sizes": [{"chrtID": 1, "skus": [" padded "]}]}],
    ],
)
def test_incomplete_or_wrong_card_schema_is_rejected(cards: list[object]) -> None:
    with pytest.raises(ValueError, match="invalid_catalog_schema"):
        build_barcode_index(cards)
