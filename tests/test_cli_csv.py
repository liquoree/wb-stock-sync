import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from wb_stock_sync.adapters.files import read_snapshot
from wb_stock_sync.cli import main
from wb_stock_sync.domain.csv_rules import InputError


def invoke(env: dict[str, str], args: list[str] | None = None):
    output, errors = io.StringIO(), io.StringIO()
    code = main(["--check-csv"] if args is None else args, env=env, stdout=output, stderr=errors)
    return code, output.getvalue(), errors.getvalue()


@pytest.fixture
def fast_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    def fast(path: Path, *, stale_after: int):
        return read_snapshot(path, stale_after=stale_after, sleep=lambda _: None)

    monkeypatch.setattr("wb_stock_sync.cli.read_snapshot", fast)


def test_csv_cli_returns_candidates_and_problem_details(
    tmp_path: Path, fast_snapshot: None
) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\n001;0\nbad;-1\n001;0\n", encoding="utf-8")
    code, output, errors = invoke({"STOCKS_FILE_PATH": str(path)})
    report = json.loads(output)
    assert code == 2 and not errors
    assert report["status"] == "dry_run" and not report["network_enabled"]
    assert report["valid_candidates"] == 1 and report["skipped_rows"] == 1
    assert report["duplicate_rows_collapsed"] == 1
    assert report["candidates"] == [
        {
            "barcode": "001",
            "quantity": 0,
            "line_numbers": [2, 4],
            "raw_barcode": "001",
            "raw_quantity": "0",
        }
    ]
    assert report["issues"][0]["line_number"] == 3
    assert report["issues"][0]["raw_quantity"] == "-1"
    assert report["confirmed_operations"] == report["sent_operations"] == 0


@pytest.mark.parametrize(
    "reason", ["missing_file", "stale_file", "unstable_file", "unreadable_file"]
)
def test_file_guard_failure_produces_blocked_offline_report(reason: str) -> None:
    with patch("wb_stock_sync.cli.read_snapshot", side_effect=InputError(reason)):
        code, output, errors = invoke({})
    report = json.loads(output)
    assert code == 3 and not errors
    assert report["status"] == "blocked" and report["reason_code"] == reason
    assert report["sent_operations"] == 0 and not report["candidates"]
    assert report["mapped_operations"] == 0 and report["dry_run"] is True
    assert report["synchronization_implemented"] is False and report["issues"] == []
    assert report["rows_read"] is None and report["unique_barcodes"] is None


@pytest.mark.parametrize("content", ["баркод;остаток\n", 'баркод;остаток\ngood;0\n"broken;1'])
def test_empty_or_broken_input_never_returns_partial_candidates(
    tmp_path: Path, fast_snapshot: None, content: str
) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text(content, encoding="utf-8")
    code, output, _ = invoke({"STOCKS_FILE_PATH": str(path)})
    assert code == 3 and json.loads(output)["candidates"] == []


def test_problem_fields_are_secret_safe(tmp_path: Path, fast_snapshot: None) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\nfixture-secret;bad\nnormal;0\n", encoding="utf-8")
    code, output, _ = invoke({"STOCKS_FILE_PATH": str(path), "WB_TOKEN": "fixture-secret"})
    assert code == 2 and "fixture-secret" not in output and "[REDACTED]" in output


def test_unsupported_modes_and_live_requests_do_not_even_read_file() -> None:
    with patch("wb_stock_sync.cli.read_snapshot") as read:
        assert invoke({"MODE": "periodic"})[0] == 3
        assert invoke({"MODE": "monitor"})[0] == 3
        assert (
            invoke({"DRY_RUN": "false", "WB_TOKEN": "fixture-only", "WB_WAREHOUSE_ID": "7"})[0] == 3
        )
        assert not read.called


def test_check_csv_flag_order_and_repeated_flags(tmp_path: Path, fast_snapshot: None) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\n001;0\n", encoding="utf-8")
    for args in (["--check-csv", "--mode", "once"], ["--mode", "once", "--check-csv"]):
        assert invoke({"STOCKS_FILE_PATH": str(path)}, args)[0] == 0
    assert invoke({}, ["--check-csv", "--check-csv"])[0] == 3


def test_numeric_secret_leaves_a_valid_json_report(tmp_path: Path, fast_snapshot: None) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\nx;12345\n", encoding="utf-8")
    code, output, errors = invoke({"STOCKS_FILE_PATH": str(path), "WB_TOKEN": "12345"})
    assert code == 0 and not errors and "12345" not in output
    assert json.loads(output)["candidates"][0]["quantity"] == "[REDACTED]"


@pytest.mark.parametrize(
    "barcode", ["[" * 1100 + "0" + "]" * 1100, "x" * 100_000, "token" * 20_000]
)
def test_deep_or_long_fields_cannot_break_or_hang_report(tmp_path: Path, barcode: str) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text(f"баркод;остаток\n{barcode};0\nnormal;1\n", encoding="utf-8")
    env = dict(os.environ)
    env.update(
        {"PYTHONPATH": str(Path(__file__).parent / "subprocess_guard"), "PYTHONIOENCODING": "utf-8"}
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from wb_stock_sync.cli import main; "
            "raise SystemExit(main(['--check-csv'],env={'STOCKS_FILE_PATH':sys.argv[1]}))",
            str(path),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=12,
        check=False,
    )
    assert result.returncode == 0 and not result.stderr
    report = json.loads(result.stdout)
    assert report["valid_candidates"] == 2 and report["candidates"][1]["barcode"] == "normal"
