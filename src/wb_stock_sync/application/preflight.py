"""Explicit read-only API preflight; it does not create sync history or deliver stocks."""

from collections import Counter
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from wb_stock_sync.adapters.files import read_snapshot
from wb_stock_sync.adapters.wb import WBApi
from wb_stock_sync.domain.csv_rules import parse_csv
from wb_stock_sync.settings import Settings


async def run_preflight(
    settings: Settings,
    *,
    transport: httpx.MockTransport | None = None,
    allow_network: bool = False,
    event_sink: Callable[[Mapping[str, object]], None] | None = None,
) -> dict[str, Any]:
    """Check token-authenticated read access, selected warehouse, and CSV barcode mapping."""
    snapshot = read_snapshot(settings.stocks_file, stale_after=settings.stale_after)
    csv_report = parse_csv(snapshot.data, encoding=settings.csv_encoding)
    async with WBApi(
        settings,
        transport=transport,
        allow_network=allow_network,
        event_sink=event_sink,
    ) as api:
        warehouses = await api.list_warehouses()
        selected = next(
            (warehouse for warehouse in warehouses if warehouse.id == settings.warehouse_id), None
        )
        if selected is None:
            return {
                "status": "blocked",
                "reason_code": "configured_warehouse_not_found",
                "api_available": True,
                "auth_accepted": True,
                "warehouse_found": False,
                "selected_warehouse": None,
                "available_warehouses": [
                    {
                        "id": item.id,
                        "name": item.name,
                        "type": "FBS",
                        "office_id": item.office_id,
                    }
                    for item in warehouses
                ],
                "valid_candidates": len(csv_report.candidates),
                "mapped_operations": 0,
                "mapping_issues": {},
                "mapping_issue_details": [],
                "csv_issues": [
                    {
                        "barcode": issue.raw_barcode,
                        "line_number": issue.line_number,
                        "reason_code": issue.reason_code,
                        "severity": issue.severity,
                    }
                    for issue in csv_report.issues
                ],
                "csv_issue_counts": dict(
                    sorted(Counter(issue.reason_code for issue in csv_report.issues).items())
                ),
                "read_only": True,
            }
        mapping = await api.resolve_candidates(csv_report.candidates)
        issue_counts = dict(sorted(Counter(issue.reason_code for issue in mapping.issues).items()))
        csv_issue_counts = dict(
            sorted(Counter(issue.reason_code for issue in csv_report.issues).items())
        )
        # Sync safely skips invalid/conflicting rows and unmapped/ambiguous barcodes,
        # while delivering only operations whose mappings are unambiguous.
        ready = bool(mapping.operations) and bool(csv_report.candidates)
        status = "ready" if ready else "blocked"
        reason_code = (
            "mapping_incomplete"
            if mapping.issues
            else "csv_issues"
            if csv_report.issues
            else None
            if ready
            else "no_candidates"
        )
        return {
            "status": status,
            "reason_code": ("no_candidates" if not csv_report.candidates else reason_code),
            "api_available": True,
            "auth_accepted": True,
            "warehouse_found": True,
            "selected_warehouse": {
                "id": selected.id,
                "name": selected.name,
                "type": "FBS",
                "office_id": selected.office_id,
            },
            "available_warehouses": [
                {
                    "id": item.id,
                    "name": item.name,
                    "type": "FBS",
                    "office_id": item.office_id,
                }
                for item in warehouses
            ],
            "valid_candidates": len(csv_report.candidates),
            "mapped_operations": len(mapping.operations),
            "mapping_issues": issue_counts,
            "mapping_issue_details": [
                {
                    "barcode": issue.barcode,
                    "line_numbers": list(issue.line_numbers),
                    "reason_code": issue.reason_code,
                }
                for issue in mapping.issues
            ],
            "csv_issues": [
                {
                    "barcode": issue.raw_barcode,
                    "line_number": issue.line_number,
                    "reason_code": issue.reason_code,
                    "severity": issue.severity,
                }
                for issue in csv_report.issues
            ],
            "csv_issue_counts": csv_issue_counts,
            "read_only": True,
        }
