"""Strict, allowlisted Wildberries API contract over configured hosts."""

import asyncio
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, cast

import httpx

from wb_stock_sync.adapters.http import NetworkDisabledError, create_client
from wb_stock_sync.adapters.rate_limit import (
    AsyncRateLimiter,
    AsyncSleep,
    RateLimitDeadlineExceeded,
)
from wb_stock_sync.domain.csv_rules import Candidate
from wb_stock_sync.domain.mapping import (
    MAX_CHRT_ID,
    MappingReport,
    StockOperation,
    build_barcode_index,
    map_candidates,
)
from wb_stock_sync.safety import Redactor
from wb_stock_sync.settings import Settings

CATALOG_PAGE_SIZE = 100
MAX_CATALOG_PAGES = 10_000
MAX_WAREHOUSE_ID = 2**63 - 1


def parse_retry_after(value: str | None, *, now: float) -> float | None:
    """Parse Retry-After seconds or HTTP-date without retaining the header value."""
    if value is None:
        return None
    raw = value.strip()
    try:
        seconds = float(raw)
    except ValueError:
        try:
            target = parsedate_to_datetime(raw)
            if target.tzinfo is None:
                target = target.replace(tzinfo=UTC)
            seconds = target.timestamp() - now
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


class WBApiError(RuntimeError):
    """Safe API failure containing no request, response, header, or body data."""

    def __init__(
        self,
        operation: str,
        reason_code: str,
        status_code: int | None = None,
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        self.operation = operation
        self.reason_code = reason_code
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        suffix = f" HTTP {status_code}" if status_code is not None else ""
        super().__init__(f"WB API {operation}: {reason_code}{suffix}")


@dataclass(frozen=True, slots=True)
class Warehouse:
    id: int
    name: str
    office_id: int


@dataclass(frozen=True, slots=True)
class InventoryStock:
    chrt_id: int
    amount: int


class WBApi:
    """Allowlisted client. Live sockets require an explicit local opt-in."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.MockTransport | None = None,
        allow_network: bool = False,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep: AsyncSleep = asyncio.sleep,
        event_sink: Callable[[Mapping[str, object]], None] | None = None,
        redactor: Redactor | None = None,
    ) -> None:
        self.settings = settings
        self._clock = monotonic
        self.clock = monotonic
        self.wall_clock = wall_clock
        self.sleep = sleep
        self.event_sink = event_sink
        self.redactor = redactor or Redactor(settings.token)
        self._marketplace_limiter = AsyncRateLimiter(
            settings.marketplace_interval, clock=monotonic, sleep=sleep
        )
        self._content_limiter = AsyncRateLimiter(
            settings.content_interval, clock=monotonic, sleep=sleep
        )
        self._content = create_client(
            settings,
            base_url=settings.content_url,
            transport=transport,
            allow_network=allow_network,
        )
        self._marketplace = create_client(
            settings,
            base_url=settings.marketplace_url,
            transport=transport,
            allow_network=allow_network,
        )
        self._catalog_cache: tuple[float, Mapping[str, frozenset[int]]] | None = None
        self._verified_warehouse_id: int | None = None

    async def __aenter__(self) -> "WBApi":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._content.aclose()
        await self._marketplace.aclose()

    async def pause_marketplace_for(self, seconds: float) -> None:
        await self._marketplace_limiter.pause_for(seconds)

    async def verify_warehouse(self, *, deadline: float | None = None) -> Warehouse:
        self._verified_warehouse_id = None
        warehouse_id = self.settings.warehouse_id
        if warehouse_id is None:
            raise WBApiError("warehouses", "warehouse_id_required")
        warehouses = await self.list_warehouses(deadline=deadline)
        matches = [item for item in warehouses if item.id == warehouse_id]
        if len(matches) != 1:
            self._verified_warehouse_id = None
            raise WBApiError("warehouses", "configured_warehouse_not_found")
        self._verified_warehouse_id = warehouse_id
        return matches[0]

    async def list_warehouses(self, *, deadline: float | None = None) -> tuple[Warehouse, ...]:
        """Return the validated warehouses exposed by the read-only list endpoint."""
        payload = await self._request("marketplace", "GET", "/api/v3/warehouses", deadline=deadline)
        if not isinstance(payload, list):
            raise WBApiError("warehouses", "invalid_response_schema")
        warehouses: list[Warehouse] = []
        seen: set[int] = set()
        for item in payload:
            if not isinstance(item, dict):
                raise WBApiError("warehouses", "invalid_response_schema")
            item_id = item.get("id")
            name = item.get("name")
            office_id = item.get("officeId")
            if (
                type(item_id) is not int
                or not 1 <= item_id <= MAX_WAREHOUSE_ID
                or not isinstance(name, str)
                or not name.strip()
                or type(office_id) is not int
                or office_id <= 0
                or item_id in seen
            ):
                raise WBApiError("warehouses", "invalid_response_schema")
            seen.add(item_id)
            warehouses.append(Warehouse(item_id, name, office_id))
        return tuple(warehouses)

    async def list_new_orders(self) -> list[dict[str, Any]]:
        payload = await self._request("marketplace", "GET", "/api/v3/orders/new")
        if not isinstance(payload, dict) or not isinstance(payload.get("orders"), list):
            raise WBApiError("orders", "invalid_response_schema")
        orders = payload["orders"]
        if any(not isinstance(order, dict) or type(order.get("id")) is not int for order in orders):
            raise WBApiError("orders", "invalid_response_schema")
        return cast(list[dict[str, Any]], orders)

    async def list_supplies(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        cursor = 0
        seen: set[int] = set()
        for _ in range(1000):
            payload = await self._request(
                "marketplace", "GET", f"/api/v3/supplies?limit=1000&next={cursor}"
            )
            if not isinstance(payload, dict) or not isinstance(payload.get("supplies"), list):
                raise WBApiError("supplies", "invalid_response_schema")
            result.extend(payload["supplies"])
            next_cursor = payload.get("next", 0)
            if next_cursor == 0:
                return result
            if type(next_cursor) is not int or next_cursor in seen:
                raise WBApiError("supplies", "invalid_cursor")
            seen.add(next_cursor)
            cursor = next_cursor
        raise WBApiError("supplies", "page_limit_exceeded")

    async def create_supply(self, name: str) -> str:
        payload = await self._request(
            "marketplace", "POST", "/api/v3/supplies", json={"name": name}, expected_status=201
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
            raise WBApiError("supplies", "invalid_response_schema")
        return cast(str, payload["id"])

    async def supply_orders(self, supply_id: str) -> list[int]:
        try:
            payload = await self._request(
                "marketplace", "GET", f"/api/marketplace/v3/supplies/{supply_id}/order-ids"
            )
        except WBApiError as error:
            if error.status_code not in (404, 405):
                raise
            payload = await self._request(
                "marketplace", "GET", f"/api/v3/supplies/{supply_id}/orders"
            )
        rows = payload.get("orderIds", payload.get("orders")) if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise WBApiError("supplies", "invalid_response_schema")
        ids = [item.get("id") if isinstance(item, dict) else item for item in rows]
        if any(type(item) is not int for item in ids):
            raise WBApiError("supplies", "invalid_response_schema")
        return cast(list[int], ids)

    async def add_order(self, supply_id: str, order_id: int) -> None:
        try:
            await self._request(
                "marketplace",
                "PATCH",
                f"/api/marketplace/v3/supplies/{supply_id}/orders",
                json={"orders": [order_id]},
                expected_status=204,
            )

        except WBApiError as error:
            if error.status_code not in (404, 405):
                raise
            await self._request(
                "marketplace",
                "PATCH",
                f"/api/v3/supplies/{supply_id}/orders/{order_id}",
                expected_status=204,
            )

    async def order_status(self, order_id: int) -> str:
        payload = await self._request(
            "marketplace", "POST", "/api/v3/orders/status", json={"orders": [order_id]}
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("orders"), list):
            raise WBApiError("orders_status", "invalid_response_schema")
        matches = [o for o in payload["orders"] if isinstance(o, dict) and o.get("id") == order_id]
        if len(matches) != 1 or not isinstance(matches[0].get("supplierStatus"), str):
            raise WBApiError("orders_status", "invalid_response_schema")
        return cast(str, matches[0]["supplierStatus"])

    async def get_order_meta(self, order_id: int) -> dict[str, Any]:
        try:
            payload = await self._request(
                "marketplace",
                "POST",
                "/api/marketplace/v3/orders/meta",
                json={"orders": [order_id]},
            )
        except WBApiError as error:
            if error.status_code not in (404, 405):
                raise
            payload = await self._request("marketplace", "GET", f"/api/v3/orders/{order_id}/meta")
        if isinstance(payload, dict) and isinstance(payload.get("orders"), list):
            matches = [
                o for o in payload["orders"] if isinstance(o, dict) and o.get("id") == order_id
            ]
            if len(matches) != 1 or not isinstance(matches[0].get("metaDetails"), list):
                raise WBApiError("meta", "invalid_response_schema")
            details = [
                m
                for m in matches[0]["metaDetails"]
                if isinstance(m, dict) and m.get("key") == "sgtin"
            ]
            values: list[str] = []
            for detail in details:
                raw_value = detail.get("value")
                entries = raw_value if isinstance(raw_value, list) else [raw_value]
                values.extend(v for v in entries if isinstance(v, str) and v)
            return {"sgtin": {"value": values}}
        if not isinstance(payload, dict) or not isinstance(payload.get("meta"), dict):
            raise WBApiError("meta", "invalid_response_schema")
        return cast(dict[str, Any], payload["meta"])

    async def set_sgtin(self, order_id: int, code: str) -> None:
        await self._request(
            "marketplace",
            "PUT",
            f"/api/v3/orders/{order_id}/meta/sgtin",
            json={"sgtins": [code]},
            expected_status=204,
        )

    async def resolve_candidates(self, candidates: Sequence[Candidate]) -> MappingReport:
        if not candidates:
            return map_candidates((), {})
        catalog = self._cached_catalog()
        had_fresh_cache = catalog is not None
        if catalog is None:
            catalog = await self._load_catalog()
        report = map_candidates(candidates, catalog)
        if had_fresh_cache and any(
            issue.reason_code == "unknown_barcode" for issue in report.issues
        ):
            # A complete, still-fresh cache miss gets one full refresh for this resolve.
            catalog = await self._load_catalog(force=True)
            report = map_candidates(candidates, catalog)
        return report

    async def update_stocks(
        self,
        operations: Sequence[StockOperation],
        *,
        deadline: float | None = None,
        before_send: Callable[[], None] | None = None,
        on_send: Callable[[], None] | None = None,
    ) -> None:
        warehouse_id = self._require_verified_warehouse_id("update_stocks")
        self._validate_batch(operations, "update_stocks")
        seen: set[int] = set()
        stocks: list[dict[str, int]] = []
        for operation in operations:
            if (
                type(operation.chrt_id) is not int
                or not 1 <= operation.chrt_id <= MAX_CHRT_ID
                or type(operation.quantity) is not int
                or operation.quantity < 0
                or operation.chrt_id in seen
            ):
                raise WBApiError("update_stocks", "invalid_payload")
            seen.add(operation.chrt_id)
            stocks.append({"chrtId": operation.chrt_id, "amount": operation.quantity})
        await self._request(
            "marketplace",
            "PUT",
            f"/api/v3/stocks/{warehouse_id}",
            json={"stocks": stocks},
            expected_status=204,
            deadline=deadline,
            before_send=before_send,
            on_send=on_send,
        )

    async def read_stocks(
        self, chrt_ids: Sequence[int], *, deadline: float | None = None
    ) -> tuple[InventoryStock, ...]:
        warehouse_id = self._require_verified_warehouse_id("read_stocks")
        self._validate_batch(chrt_ids, "read_stocks")
        if any(type(chrt_id) is not int or not 1 <= chrt_id <= MAX_CHRT_ID for chrt_id in chrt_ids):
            raise WBApiError("read_stocks", "invalid_payload")
        if len(set(chrt_ids)) != len(chrt_ids):
            raise WBApiError("read_stocks", "duplicate_chrt_id")
        payload = await self._request(
            "marketplace",
            "POST",
            f"/api/v3/stocks/{warehouse_id}",
            json={"chrtIds": list(chrt_ids)},
            deadline=deadline,
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("stocks"), list):
            raise WBApiError("read_stocks", "invalid_response_schema")
        result: list[InventoryStock] = []
        requested = set(chrt_ids)
        returned: set[int] = set()
        for item in payload["stocks"]:
            if (
                not isinstance(item, dict)
                or type(item.get("chrtId")) is not int
                or not 1 <= item["chrtId"] <= MAX_CHRT_ID
                or type(item.get("amount")) is not int
                or item["amount"] < 0
            ):
                raise WBApiError("read_stocks", "invalid_response_schema")
            if item["chrtId"] not in requested:
                raise WBApiError("read_stocks", "invalid_response_schema")
            if item["chrtId"] in returned:
                previous = next(row for row in result if row.chrt_id == item["chrtId"])
                if not self.settings.round_two or previous.amount != item["amount"]:
                    raise WBApiError("read_stocks", "invalid_response_schema")
                continue
            returned.add(item["chrtId"])
            result.append(InventoryStock(item["chrtId"], item["amount"]))
        return tuple(result)

    def _require_warehouse_id(self) -> int:
        if self.settings.warehouse_id is None:
            raise WBApiError("stocks", "warehouse_id_required")
        return self.settings.warehouse_id

    def _require_verified_warehouse_id(self, operation: str) -> int:
        warehouse_id = self._require_warehouse_id()
        if self._verified_warehouse_id != warehouse_id:
            raise WBApiError(operation, "warehouse_not_verified")
        return warehouse_id

    def _validate_batch(self, items: Sequence[object], operation: str) -> None:
        if not 1 <= len(items) <= min(self.settings.batch_size, 1000):
            raise WBApiError(operation, "invalid_batch_size")

    def _cached_catalog(self) -> Mapping[str, frozenset[int]] | None:
        cached = self._catalog_cache
        if cached is None:
            return None
        loaded_at, index = cached
        if self._clock() - loaded_at >= self.settings.mapping_ttl:
            self._catalog_cache = None
            return None
        return index

    async def _load_catalog(self, *, force: bool = False) -> Mapping[str, frozenset[int]]:
        if not force:
            cached = self._cached_catalog()
            if cached is not None:
                return cached
        cards: list[object] = []
        cursor: dict[str, object] = {"limit": CATALOG_PAGE_SIZE}
        requested_cursors: set[tuple[str, int]] = set()
        returned_cursors: set[tuple[str, int]] = set()

        for _ in range(MAX_CATALOG_PAGES):
            body = {
                "settings": {
                    "sort": {"ascending": True},
                    "cursor": cursor,
                    "filter": {"withPhoto": -1},
                }
            }
            payload = await self._request(
                "content", "POST", "/content/v2/get/cards/list", json=body
            )
            if not isinstance(payload, dict):
                raise WBApiError("cards_list", "invalid_response_schema")
            page_cards = payload.get("cards")
            page_cursor = payload.get("cursor")
            if (
                not isinstance(page_cards, list)
                or not isinstance(page_cursor, dict)
                or type(page_cursor.get("total")) is not int
                or not 0 <= page_cursor["total"] <= CATALOG_PAGE_SIZE
                or page_cursor["total"] != len(page_cards)
            ):
                raise WBApiError("cards_list", "invalid_response_schema")
            cards.extend(page_cards)
            total = page_cursor["total"]
            if total < CATALOG_PAGE_SIZE:
                break
            updated_at = page_cursor.get("updatedAt")
            nm_id = page_cursor.get("nmID")
            if (
                not isinstance(updated_at, str)
                or not updated_at
                or type(nm_id) is not int
                or nm_id <= 0
            ):
                raise WBApiError("cards_list", "invalid_cursor")
            response_cursor = (updated_at, nm_id)
            request_updated_at = cursor.get("updatedAt")
            request_nm_id = cursor.get("nmID")
            request_cursor = (
                (request_updated_at, request_nm_id)
                if isinstance(request_updated_at, str) and type(request_nm_id) is int
                else None
            )
            if (
                response_cursor in returned_cursors
                or response_cursor in requested_cursors
                or response_cursor == request_cursor
            ):
                raise WBApiError("cards_list", "cursor_cycle")
            if request_cursor is not None:
                requested_cursors.add(request_cursor)
            returned_cursors.add(response_cursor)
            cursor = {"updatedAt": updated_at, "nmID": nm_id, "limit": CATALOG_PAGE_SIZE}
        else:
            raise WBApiError("cards_list", "page_limit_exceeded")

        try:
            index = build_barcode_index(cards)
        except ValueError:
            raise WBApiError("cards_list", "invalid_response_schema") from None
        self._catalog_cache = (self._clock(), index)
        return index

    async def _request(
        self,
        api: str,
        method: str,
        path: str,
        *,
        json: object | None = None,
        expected_status: int = 200,
        deadline: float | None = None,
        before_send: Callable[[], None] | None = None,
        on_send: Callable[[], None] | None = None,
    ) -> Any:
        self._assert_allowlisted(api, method, path, json)
        client = self._content if api == "content" else self._marketplace
        operation = "cards_list" if api == "content" else "marketplace"
        limiter = self._content_limiter if api == "content" else self._marketplace_limiter
        try:
            await limiter.acquire(deadline=deadline)
        except RateLimitDeadlineExceeded:
            raise WBApiError(operation, "deadline_exceeded") from None
        if deadline is not None and self._clock() >= deadline:
            raise WBApiError(operation, "deadline_exceeded")
        if before_send is not None:
            before_send()
        request_timeout: httpx.Timeout | None = None
        if deadline is not None:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise WBApiError(operation, "deadline_exceeded")
            request_timeout = httpx.Timeout(
                timeout=min(self.settings.request_timeout, remaining),
                connect=min(self.settings.connect_timeout, remaining),
                pool=min(self.settings.pool_timeout, remaining),
            )
        if on_send is not None:
            on_send()
        started = self._clock()
        try:
            if request_timeout is None:
                response = await client.request(method, path, json=json)
            else:
                response = await client.request(method, path, json=json, timeout=request_timeout)
        except httpx.RequestError:
            self._emit_http_event(api, method, path, started, None, "request_failed")
            raise WBApiError(operation, "request_failed") from None
        except NetworkDisabledError:
            self._emit_http_event(api, method, path, started, None, "network_disabled")
            raise WBApiError(operation, "network_disabled") from None
        self._emit_http_event(api, method, path, started, response, None)
        if response.status_code == 429:
            retry_after = parse_retry_after(
                response.headers.get("Retry-After"), now=self.wall_clock()
            )
            pause = retry_after
            if pause is None:
                pause = (
                    self.settings.content_interval
                    if api == "content"
                    else self.settings.marketplace_interval
                )
            await limiter.pause_for(pause)
            raise WBApiError(
                operation,
                "http_error",
                response.status_code,
                retry_after_seconds=retry_after,
            )
        if response.status_code != expected_status:
            raise WBApiError(operation, "http_error", response.status_code)
        if expected_status == 204:
            return None
        try:
            return response.json()
        except (ValueError, UnicodeDecodeError):
            raise WBApiError(operation, "invalid_json") from None

    def _emit_http_event(
        self,
        api: str,
        method: str,
        path: str,
        started: float,
        response: httpx.Response | None,
        reason_code: str | None,
    ) -> None:
        if self.event_sink is None:
            return
        private_response = self.settings.round_two and ("/orders" in path or "/supplies" in path)
        content = b"" if response is None or private_response else response.content
        limit = 1_000_000
        truncated = len(content) > limit
        text = content[:limit].decode("utf-8", errors="replace")
        if response is not None and text:
            text = self.redactor.text(text)
        headers: dict[str, object] = {}
        if response is not None:
            request_headers: dict[str, str] = {}
            try:
                request = response.request
            except RuntimeError:
                request = None
            if request is not None:
                for name, value in request.headers.items():
                    if name.lower() in {"accept", "content-type", "user-agent"}:
                        request_headers[name.lower().replace("-", "_")] = self.redactor.text(value)
            response_headers: dict[str, str | float] = {}
            for name in ("content-type", "date", "x-request-id"):
                value = response.headers.get(name)
                if value:
                    response_headers[name.replace("-", "_")] = self.redactor.text(value)
            retry_after = parse_retry_after(
                response.headers.get("Retry-After"), now=self.wall_clock()
            )
            if retry_after is not None:
                response_headers["retry_after_seconds"] = retry_after
            headers = {"request": request_headers, "response": response_headers}
        base = self.settings.content_url if api == "content" else self.settings.marketplace_url
        event: dict[str, object] = {
            "occurred_at": datetime.fromtimestamp(self.wall_clock(), UTC).isoformat(),
            "api": api,
            "method": method,
            "safe_url": base.rstrip("/") + path.split("?", 1)[0],
            "status_code": None if response is None else response.status_code,
            "duration_ms": max(0, round((self._clock() - started) * 1000)),
            "reason_code": reason_code,
            "safe_headers": headers,
            "response_body": text,
            "body_truncated": truncated,
        }
        cleaned = self.redactor.clean(event)
        if isinstance(cleaned, Mapping):
            self.event_sink(cleaned)

    def _assert_allowlisted(self, api: str, method: str, path: str, payload: object | None) -> None:
        warehouse_id = self.settings.warehouse_id
        allowed = (
            (
                self.settings.round_two
                and api == "marketplace"
                and self._round_two_allowed(method, path, payload)
            )
            or (api, method, path) == ("marketplace", "GET", "/api/v3/warehouses")
            or (api, method, path) == ("content", "POST", "/content/v2/get/cards/list")
            or (
                warehouse_id is not None
                and api == "marketplace"
                and method == "PUT"
                and path == f"/api/v3/stocks/{warehouse_id}"
                and isinstance(payload, dict)
                and set(payload) == {"stocks"}
                and isinstance(payload["stocks"], list)
                and 1 <= len(payload["stocks"]) <= 1000
                and all(
                    isinstance(item, dict)
                    and set(item) == {"chrtId", "amount"}
                    and type(item["chrtId"]) is int
                    and 1 <= item["chrtId"] <= MAX_CHRT_ID
                    and type(item["amount"]) is int
                    and item["amount"] >= 0
                    for item in payload["stocks"]
                )
                and len({item["chrtId"] for item in payload["stocks"]}) == len(payload["stocks"])
            )
            or (
                warehouse_id is not None
                and api == "marketplace"
                and method == "POST"
                and path == f"/api/v3/stocks/{warehouse_id}"
                and isinstance(payload, dict)
                and set(payload) == {"chrtIds"}
                and isinstance(payload["chrtIds"], list)
                and 1 <= len(payload["chrtIds"]) <= 1000
                and all(
                    type(chrt_id) is int and 1 <= chrt_id <= MAX_CHRT_ID
                    for chrt_id in payload["chrtIds"]
                )
                and len(set(payload["chrtIds"])) == len(payload["chrtIds"])
            )
        )
        if not allowed:
            raise WBApiError("request", "method_not_allowlisted")

    @staticmethod
    def _round_two_allowed(method: str, path: str, payload: object | None) -> bool:
        if method == "GET" and (
            path == "/api/v3/orders/new"
            or re.fullmatch(r"/api/v3/supplies\?limit=1000&next=[0-9]+", path)
            or re.fullmatch(r"/api/v3/supplies/[A-Za-z0-9-]+/orders", path)
            or re.fullmatch(r"/api/v3/orders/[1-9][0-9]*/meta", path)
            or re.fullmatch(r"/api/marketplace/v3/supplies/[A-Za-z0-9-]+/order-ids", path)
        ):
            return payload is None
        if method == "POST" and path == "/api/v3/supplies":
            return (
                isinstance(payload, dict)
                and set(payload) == {"name"}
                and isinstance(payload["name"], str)
                and 1 <= len(payload["name"]) <= 128
            )
        if (
            method == "POST"
            and path in ("/api/marketplace/v3/orders/meta", "/api/v3/orders/status")
        ) or (
            method == "PATCH"
            and re.fullmatch(r"/api/marketplace/v3/supplies/[A-Za-z0-9-]+/orders", path)
        ):
            return (
                isinstance(payload, dict)
                and set(payload) == {"orders"}
                and isinstance(payload["orders"], list)
                and len(payload["orders"]) == 1
                and type(payload["orders"][0]) is int
                and payload["orders"][0] > 0
            )
        if method == "PATCH" and re.fullmatch(
            r"/api/v3/supplies/[A-Za-z0-9-]+/orders/[1-9][0-9]*", path
        ):
            return payload is None
        if method == "PUT" and re.fullmatch(r"/api/v3/orders/[1-9][0-9]*/meta/sgtin", path):
            return (
                isinstance(payload, dict)
                and set(payload) == {"sgtins"}
                and isinstance(payload["sgtins"], list)
                and len(payload["sgtins"]) == 1
                and isinstance(payload["sgtins"][0], str)
                and 16 < len(payload["sgtins"][0]) <= 200
            )
        return False
