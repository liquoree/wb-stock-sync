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
    snapshot = (
        read_snapshot(settings.stocks_file, trusted_sha256=settings.source_sha256)
        if settings.round_two
        else read_snapshot(settings.stocks_file, stale_after=settings.stale_after)
    )
    if settings.round_two:
        from wb_stock_sync.application.round_two import WAREHOUSE_NAMES

        async with WBApi(
            settings,
            transport=transport,
            allow_network=allow_network,
            event_sink=event_sink,
        ) as api:
            warehouses = await api.list_warehouses()
            reports = []
            for label, name in WAREHOUSE_NAMES.items():
                matches = [w for w in warehouses if w.name == name]
                csv_report = parse_csv(snapshot.data, warehouse=label)
                mapping = await api.resolve_candidates(csv_report.candidates)
                reports.append(
                    {
                        "csv_warehouse": label,
                        "api_name": name,
                        "warehouse_id": matches[0].id if len(matches) == 1 else None,
                        "valid_candidates": len(csv_report.candidates),
                        "mapped_operations": len(mapping.operations),
                        "csv_issues": dict(Counter(i.reason_code for i in csv_report.issues)),
                        "mapping_issues": dict(Counter(i.reason_code for i in mapping.issues)),
                    }
                )
            orders = await api.list_new_orders()
            return {
                "status": "ready" if all(r["warehouse_id"] for r in reports) else "blocked",
                "read_only": True,
                "warehouses": reports,
                "available_warehouses": [{"id": w.id, "name": w.name} for w in warehouses],
                "new_orders": len(orders),
                "marked_orders": [
                    {"id": o["id"], "warehouse_id": o.get("warehouseId")}
                    for o in orders
                    if o.get("article") in ("TS-0182", "TS-0450")
                ],
            }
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
