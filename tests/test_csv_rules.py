from pathlib import Path

import pytest

from wb_stock_sync.domain.csv_rules import MAX_CSV_BYTES, MAX_CSV_ROWS, InputError, parse_csv

HEADER = "баркод;остаток\n"


def parse(body: str):
    return parse_csv((HEADER + body).encode("utf-8"))


def test_original_csv_golden_and_problem_lines() -> None:
    path = Path(__file__).resolve().parents[1] / "samples" / "stocks.csv"
    data = path.read_bytes()
    report = parse_csv(data)
    assert (report.rows_read, report.unique_barcodes, len(report.candidates)) == (3038, 3035, 3029)
    assert report.skipped_rows == 7 and report.duplicate_rows_collapsed == 2
    errors = {issue.line_number for issue in report.issues if issue.severity == "error"}
    assert errors == {375, 985, 1054, 1126, 2402, 1408, 2657}
    assert sum(candidate.quantity == 0 for candidate in report.candidates) == 257
    assert {issue.line_number for issue in report.issues if issue.severity == "warning"} == {
        1809,
        1867,
    }
    assert data == path.read_bytes()


@pytest.mark.parametrize("quantity", ["-1", "", "н/д", "12,5", "1.0", "+1", "1e2", "１２"])
def test_invalid_quantity_does_not_block_good_rows(quantity: str) -> None:
    report = parse(f"bad;{quantity}\n00123;0\n")
    assert [(candidate.barcode, candidate.quantity) for candidate in report.candidates] == [
        ("00123", 0)
    ]
    assert report.skipped_rows == 1
    assert report.issues[0].raw_quantity == quantity and report.issues[0].line_number == 2


def test_trim_preserves_raw_and_identical_duplicates_are_not_summed() -> None:
    report = parse(" 001 ; 05 \n001;5\n")
    (candidate,) = report.candidates
    assert (candidate.barcode, candidate.quantity, candidate.line_numbers) == ("001", 5, (2, 3))
    assert (candidate.raw_barcode, candidate.raw_quantity) == (" 001 ", " 05 ")
    assert report.skipped_rows == 0 and report.duplicate_rows_collapsed == 1
    assert report.issues[0].reason_code == "identical_duplicate"
    bad = parse(" 002 ; -1 \n").issues[0]
    assert (bad.raw_barcode, bad.raw_quantity) == (" 002 ", " -1 ")


@pytest.mark.parametrize("quantities", [("1", "2"), ("1", "bad"), ("", "bad"), ("bad", "-1")])
def test_all_conflicting_rows_are_excluded(quantities: tuple[str, str]) -> None:
    report = parse(f"same;{quantities[0]}\nsame;{quantities[1]}\nother;3\n")
    assert [candidate.barcode for candidate in report.candidates] == ["other"]
    assert report.skipped_rows == 2
    assert {
        issue.line_number for issue in report.issues if issue.reason_code == "conflicting_duplicate"
    } == {2, 3}


def test_identical_invalid_rows_remain_errors_and_are_not_collapsed() -> None:
    report = parse("same;-1\nsame;-1\n")
    assert (
        not report.candidates and report.skipped_rows == 2 and not report.duplicate_rows_collapsed
    )


def test_column_errors_and_blank_rows_are_local() -> None:
    report = parse("noquantity\nextra;2;third\n;3\n\nvalid;4\n")
    assert [candidate.barcode for candidate in report.candidates] == ["valid"]
    assert report.rows_read == 5 and report.skipped_rows == 4
    assert {issue.reason_code for issue in report.issues} >= {
        "invalid_columns",
        "empty_barcode",
        "invalid_quantity",
    }
    assert next(issue for issue in report.issues if issue.line_number == 3).raw_fields == (
        "extra",
        "2",
        "third",
    )


def test_multiline_field_preserves_physical_start_line() -> None:
    report = parse('"multi\nline";0\nbad;-1\n')
    assert report.candidates[0].line_numbers == (2,)
    assert report.issues[0].line_number == 4


@pytest.mark.parametrize("payload", [b"", b"wrong;header\n", b"a,b\n", b"\xff", b"\x00"])
def test_invalid_file_is_blocked(payload: bytes) -> None:
    with pytest.raises(InputError):
        parse_csv(payload)


@pytest.mark.parametrize("body", ['good;1\n"unclosed;2', 'good;1\n"bad"x;2\n'])
def test_unreliable_framing_discards_entire_file(body: str) -> None:
    with pytest.raises(InputError, match="invalid_csv"):
        parse(body)


def test_bom_crlf_and_empty_export() -> None:
    assert (
        parse_csv((HEADER + "001;0\n").replace("\n", "\r\n").encode("utf-8-sig"))
        .candidates[0]
        .barcode
        == "001"
    )
    report = parse("")
    assert report.rows_read == 0 and not report.candidates


def test_resource_limits_and_very_long_quantity_do_not_crash_other_rows() -> None:
    with pytest.raises(InputError, match="file_too_large"):
        parse_csv(b"x" * (MAX_CSV_BYTES + 1))
    with pytest.raises(InputError, match="too_many_rows"):
        parse("001;0\n" * (MAX_CSV_ROWS + 1))
    report = parse("large;" + "9" * 5000 + "\nnormal;4\n")
    assert [candidate.barcode for candidate in report.candidates] == ["normal"]
    assert report.issues[0].reason_code == "quantity_resource_limit"
    assert parse("zeros;" + "0" * 5000 + "1\n").candidates[0].quantity == 1


def test_exact_row_limit_is_accepted() -> None:
    report = parse("001;0\n" * MAX_CSV_ROWS)
    assert report.rows_read == MAX_CSV_ROWS and len(report.candidates) == 1
    assert report.duplicate_rows_collapsed == MAX_CSV_ROWS - 1


def test_nul_in_one_row_does_not_discard_other_rows() -> None:
    report = parse("bad;\0\ninvalid\0barcode;1\ngood;0\n")
    assert [candidate.barcode for candidate in report.candidates] == ["good"]
    assert report.skipped_rows == 2
