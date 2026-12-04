import asyncio
from pathlib import Path

import httpx
import pytest

from wb_stock_sync.adapters.wb import WBApiError
from wb_stock_sync.application.preflight import run_preflight
from wb_stock_sync.settings import Settings


def make_settings(path: Path) -> Settings:
    path.write_text("баркод;остаток\n00123;4\n", encoding="utf-8")
    return Settings(
        dry_run=False,
        token="mock-only-token",
        warehouse_id=7,
        stocks_file=path,
        stale_after=3600,
        marketplace_interval=1,
        content_interval=1,
    )


def test_preflight_uses_only_read_methods_and_reports_mapping(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        assert request.headers["Authorization"] == "mock-only-token"
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "Тестовый склад", "officeId": 15}])
        assert request.url.path == "/content/v2/get/cards/list"
        return httpx.Response(
            200,
            json={
                "cards": [{"sizes": [{"chrtID": 55, "skus": ["00123"]}]}],
                "cursor": {"total": 1},
            },
        )

    result = asyncio.run(
        run_preflight(
            make_settings(tmp_path / "stocks.csv"),
            transport=httpx.MockTransport(handler),
        )
    )

    assert result["status"] == "ready"
    assert result["read_only"] is True
    assert result["auth_accepted"] is True
    assert result["selected_warehouse"] == {
        "id": 7,
        "name": "Тестовый склад",
        "type": "FBS",
        "office_id": 15,
    }
    assert result["mapped_operations"] == 1
    assert calls == [
        ("GET", "/api/v3/warehouses"),
        ("POST", "/content/v2/get/cards/list"),
    ]
    assert all(method != "PUT" for method, _ in calls)


def test_preflight_without_warehouse_lists_only_warehouses_and_redacts_token(
    tmp_path: Path,
) -> None:
    token = "mock-only-token"
    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\n00123;4\n", encoding="utf-8")
    settings = Settings.from_env(
        {
            "MODE": "once",
            "DRY_RUN": "false",
            "WB_TOKEN": token,
            "STOCKS_FILE_PATH": str(path),
        },
        allow_warehouse_discovery=True,
    )
    calls: list[tuple[str, str]] = []
    events: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        assert request.headers["Authorization"] == token
        assert request.method == "GET"
        assert request.url.path == "/api/v3/warehouses"
        return httpx.Response(
            200,
            json=[{"id": 7, "name": "Тестовый склад", "officeId": 15}],
        )

    result = asyncio.run(
        run_preflight(
            settings,
            transport=httpx.MockTransport(handler),
            event_sink=events.append,
        )
    )

    assert result["reason_code"] == "configured_warehouse_not_found"
    assert result["status"] == "blocked"
    assert result["warehouse_found"] is False
    assert result["available_warehouses"] == [
        {"id": 7, "name": "Тестовый склад", "type": "FBS", "office_id": 15}
    ]
    assert calls == [("GET", "/api/v3/warehouses")]
    assert token not in repr(events)


def test_preflight_checks_warehouse_but_skips_catalog_without_candidates(tmp_path: Path) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\ninvalid;bad\n", encoding="utf-8")
    settings = Settings(
        dry_run=False,
        token="mock-only-token",
        warehouse_id=7,
        stocks_file=path,
        stale_after=3600,
        marketplace_interval=1,
        content_interval=1,
    )
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json=[{"id": 7, "name": "Тестовый склад", "officeId": 15}])

    result = asyncio.run(run_preflight(settings, transport=httpx.MockTransport(handler)))
    assert result["reason_code"] == "no_candidates"
    assert calls == ["/api/v3/warehouses"]


def test_preflight_allows_mapped_operations_and_reports_skips(tmp_path: Path) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\n00123;4\nmissing;3\nbad;н/д\n", encoding="utf-8")
    settings = Settings(
        dry_run=False,
        token="mock-only-token",
        warehouse_id=7,
        stocks_file=path,
        stale_after=3600,
        marketplace_interval=1,
        content_interval=1,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "Тестовый склад", "officeId": 15}])
        return httpx.Response(
            200,
            json={
                "cards": [{"sizes": [{"chrtID": 55, "skus": ["00123"]}]}],
                "cursor": {"total": 1},
            },
        )

    result = asyncio.run(run_preflight(settings, transport=httpx.MockTransport(handler)))

    assert result["status"] == "ready"
    assert result["reason_code"] == "mapping_incomplete"
    assert result["mapped_operations"] == 1
    assert result["mapping_issue_details"] == [
        {"barcode": "missing", "line_numbers": [3], "reason_code": "unknown_barcode"}
    ]
    assert result["csv_issues"] == [
        {
            "barcode": "bad",
            "line_number": 4,
            "reason_code": "invalid_quantity",
            "severity": "error",
        }
    ]


@pytest.mark.parametrize(
    ("response", "status_code"),
    [
        (httpx.Response(401, json={"error": "unauthorized"}), 401),
        (httpx.Response(200, json={"unexpected": []}), None),
    ],
)
def test_preflight_rejects_authentication_and_invalid_warehouse_schema(
    tmp_path: Path, response: httpx.Response, status_code: int | None
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v3/warehouses"
        return response

    with pytest.raises(WBApiError) as error:
        asyncio.run(
            run_preflight(
                make_settings(tmp_path / "stocks.csv"),
                transport=httpx.MockTransport(handler),
            )
        )
    assert error.value.status_code == status_code
    assert "mock-only-token" not in str(error.value)
