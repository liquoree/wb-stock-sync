import asyncio
import time
from datetime import UTC, datetime
from email.utils import format_datetime

import httpx
import pytest

from wb_stock_sync.adapters.wb import WBApi, WBApiError, parse_retry_after
from wb_stock_sync.domain.csv_rules import Candidate
from wb_stock_sync.domain.mapping import StockOperation
from wb_stock_sync.settings import Settings

TOKEN = "synthetic-only-secret"


class FakeClock:
    def __init__(self) -> None:
        self.monotonic_value = 0.0
        self.wall_value = time.time()

    def monotonic(self) -> float:
        return self.monotonic_value

    def wall(self) -> float:
        return self.wall_value

    async def sleep(self, seconds: float) -> None:
        self.monotonic_value += seconds
        self.wall_value += seconds
        await asyncio.sleep(0)


def make_api(
    configured: Settings,
    *,
    transport: httpx.MockTransport,
    clock: FakeClock | None = None,
) -> WBApi:
    selected_clock = clock or FakeClock()
    return WBApi(
        configured,
        transport=transport,
        monotonic=selected_clock.monotonic,
        wall_clock=selected_clock.wall,
        sleep=selected_clock.sleep,
    )


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "dry_run": False,
        "token": TOKEN,
        "warehouse_id": 7,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def one_card(sku: str = "00123", chrt_id: int = 55) -> dict[str, object]:
    return {"sizes": [{"chrtID": chrt_id, "skus": [sku]}]}


def test_warehouse_and_stock_calls_use_exact_hosts_routes_and_json() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["Authorization"] == TOKEN
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            assert request.content == b'{"stocks":[{"chrtId":55,"amount":0}]}'
            return httpx.Response(204)
        assert request.method == "POST"
        assert request.content == b'{"chrtIds":[55]}'
        return httpx.Response(200, json={"stocks": [{"chrtId": 55, "amount": 0}]})

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler)) as api:
            with pytest.raises(WBApiError, match="warehouse_not_verified"):
                await api.update_stocks([StockOperation(55, 0, ("00123",), (2,))])
            warehouse = await api.verify_warehouse()
            assert (warehouse.id, warehouse.name) == (7, "FBS")
            await api.update_stocks([StockOperation(55, 0, ("00123",), (2,))])
            assert await api.read_stocks([55])

    asyncio.run(run())
    assert [request.method for request in requests] == ["GET", "PUT", "POST"]
    assert requests[0].url.host == "marketplace-api.essentq.ru"
    assert requests[1].url.path == "/api/v3/stocks/7"
    assert requests[2].url.path == "/api/v3/stocks/7"


def test_http_event_sink_redacts_secrets_and_marks_large_bodies_truncated() -> None:
    events: list[dict[str, object]] = []
    api = WBApi(settings(), event_sink=lambda event: events.append(dict(event)))
    response = httpx.Response(
        200,
        content=(b"token=synthetic-only-secret " + b"x" * 1_000_100),
        headers={"Content-Type": "text/plain"},
        request=httpx.Request(
            "GET",
            "https://marketplace-api.essentq.ru/api/v3/warehouses",
            headers={"Authorization": "synthetic-only-secret", "User-Agent": "test-agent"},
        ),
    )
    api._emit_http_event(
        "marketplace",
        "GET",
        "/api/v3/warehouses?token=must-not-be-recorded",
        api.clock(),
        response,
        None,
    )
    event = events[0]
    assert "?" not in str(event["safe_url"])
    assert event["body_truncated"] is True
    assert len(str(event["response_body"])) <= 1_000_000
    assert "synthetic-only-secret" not in str(event)
    assert event["safe_headers"] == {
        "request": {"user_agent": "test-agent"},
        "response": {"content_type": "text/plain"},
    }


def test_content_catalog_paginates_and_caches_complete_result() -> None:
    requests: list[httpx.Request] = []
    first_page = [one_card(f"sku-{n}", n + 1) for n in range(100)]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.host == "content-api.essentq.ru"
        assert request.url.path == "/content/v2/get/cards/list"
        body = request.read()
        if len(requests) == 1:
            assert b'"limit":100' in body and b'"withPhoto":-1' in body
            return httpx.Response(
                200,
                json={
                    "cards": first_page,
                    "cursor": {"updatedAt": "t1", "nmID": 100, "total": 100},
                },
            )
        assert b'"updatedAt":"t1"' in body and b'"nmID":100' in body
        return httpx.Response(
            200,
            json={
                "cards": [one_card("last", 101)],
                "cursor": {"updatedAt": "t2", "nmID": 101, "total": 1},
            },
        )

    candidate = Candidate("last", 4, (2,), "last", "4")

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler)) as api:
            report = await api.resolve_candidates([candidate])
            assert [(item.chrt_id, item.quantity) for item in report.operations] == [(101, 4)]
            cached = await api.resolve_candidates([candidate])
            assert cached == report

    asyncio.run(run())
    assert len(requests) == 2


def test_fresh_cache_miss_refreshes_once_and_expired_cache_is_reloaded() -> None:
    clock = FakeClock()
    calls = [0]

    def handler(_: httpx.Request) -> httpx.Response:
        calls[0] += 1
        sku = "known" if calls[0] == 1 else "new"
        return httpx.Response(
            200,
            json={"cards": [one_card(sku, calls[0])], "cursor": {"total": 1}},
        )

    fresh = Candidate("new", 3, (2,), "new", "3")

    async def run() -> None:
        async with make_api(
            settings(mapping_ttl=10),
            transport=httpx.MockTransport(handler),
            clock=clock,
        ) as api:
            # First resolve populates an initially empty cache; it fetches once.
            report = await api.resolve_candidates([fresh])
            assert report.issues[0].reason_code == "unknown_barcode"
            assert calls[0] == 1
            # A miss in the still-fresh cache performs one full refresh.
            report = await api.resolve_candidates([fresh])
            assert [item.chrt_id for item in report.operations] == [2]
            assert calls[0] == 2
            clock.monotonic_value = 11
            await api.resolve_candidates([fresh])
            assert calls[0] == 3

    asyncio.run(run())


@pytest.mark.parametrize(
    "payload",
    [
        {"cards": [{}], "cursor": {"total": 1}},
        {"cards": [one_card()], "cursor": {"total": 2}},
    ],
)
def test_invalid_or_incomplete_catalog_never_becomes_cache(payload: dict[str, object]) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler)) as api:
            with pytest.raises(WBApiError) as error:
                await api.resolve_candidates([Candidate("00123", 1, (2,), "00123", "1")])
            assert error.value.reason_code == "invalid_response_schema"
            assert api._catalog_cache is None

    asyncio.run(run())


def test_cursor_cycle_and_bad_warehouse_are_blocked() -> None:
    page = [one_card(f"sku-{n}", n + 1) for n in range(100)]
    calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(
                200,
                json=[
                    {"id": 7, "name": "one", "officeId": 15},
                    {"id": 7, "name": "duplicate", "officeId": 15},
                ],
            )
        calls[0] += 1
        return httpx.Response(
            200, json={"cards": page, "cursor": {"updatedAt": "repeat", "nmID": 1, "total": 100}}
        )

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler)) as api:
            with pytest.raises(WBApiError, match="invalid_response_schema"):
                await api.verify_warehouse()
            with pytest.raises(WBApiError, match="cursor_cycle"):
                await api.resolve_candidates([Candidate("sku-0", 1, (2,), "sku-0", "1")])
            assert api._catalog_cache is None
            with pytest.raises(WBApiError, match="method_not_allowlisted"):
                await api._request("marketplace", "DELETE", "/api/v3/warehouses/7")

    asyncio.run(run())
    assert calls[0] == 2


def test_missing_warehouse_is_blocked() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler)) as api:
            with pytest.raises(WBApiError, match="configured_warehouse_not_found"):
                await api.verify_warehouse()

    asyncio.run(run())


@pytest.mark.parametrize(
    "stocks",
    [
        [{"chrtId": 55, "amount": 0}, {"chrtId": 55, "amount": 1}],
        [{"chrtId": 56, "amount": 0}],
    ],
)
def test_readback_rejects_duplicate_or_unrequested_ids(stocks: list[dict[str, int]]) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        if _.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        return httpx.Response(200, json={"stocks": stocks})

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler)) as api:
            await api.verify_warehouse()
            with pytest.raises(WBApiError, match="invalid_response_schema"):
                await api.read_stocks([55])

    asyncio.run(run())


def test_internal_allowlist_rejects_invalid_nested_stock_payload() -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(204)

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler)) as api:
            with pytest.raises(WBApiError, match="method_not_allowlisted"):
                await api._request(
                    "marketplace", "PUT", "/api/v3/stocks/7", json={"stocks": "invalid"}
                )

    asyncio.run(run())
    assert requests == []


def test_batch_boundaries_and_errors_hide_token() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            return httpx.Response(204)
        return httpx.Response(500, text=TOKEN)

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler)) as api:
            await api.verify_warehouse()
            one_thousand = [StockOperation(n + 1, 0, (str(n),), (n + 2,)) for n in range(1000)]
            await api.update_stocks(one_thousand)
            operations = [StockOperation(n + 1, 0, (str(n),), (n + 2,)) for n in range(1001)]
            with pytest.raises(WBApiError) as error:
                await api.update_stocks(operations)
            assert error.value.reason_code == "invalid_batch_size"
            with pytest.raises(WBApiError) as error:
                await api.read_stocks([])
            assert error.value.reason_code == "invalid_batch_size"
            with pytest.raises(WBApiError) as error:
                await api.read_stocks([1])
            assert TOKEN not in str(error.value)

    asyncio.run(run())
    assert len(calls) == 3


def test_redirect_is_not_followed() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(302, headers={"Location": "https://example.invalid/"})

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler)) as api:
            with pytest.raises(WBApiError) as error:
                await api.verify_warehouse()
            assert error.value.status_code == 302

    asyncio.run(run())
    assert len(calls) == 1


def test_retry_after_accepts_seconds_and_http_date_without_forwarding_header() -> None:
    now = datetime(2030, 1, 1, tzinfo=UTC).timestamp()
    assert parse_retry_after("2.5", now=now) == 2.5
    retry_date = format_datetime(datetime(2030, 1, 1, 0, 0, 4, tzinfo=UTC))
    assert parse_retry_after(retry_date, now=now) == 4
    assert parse_retry_after("yesterday", now=now) is None
    assert parse_retry_after("-1", now=now) is None
    assert parse_retry_after("NaN", now=now) is None


def test_marketplace_429_pause_is_shared_and_respects_retry_after() -> None:
    clock = FakeClock()
    calls: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        calls.append(clock.monotonic())
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "5"})
        return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler), clock=clock) as api:
            with pytest.raises(WBApiError) as error:
                await api.verify_warehouse()
            assert error.value.status_code == 429
            assert error.value.retry_after_seconds == 5
            assert "Retry-After" not in str(error.value)
            await api.verify_warehouse()

    asyncio.run(run())
    assert calls == [0, 5]


def test_marketplace_429_pauses_a_concurrent_request_already_waiting() -> None:
    clock = FakeClock()
    starts: list[float] = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_waiting = asyncio.Event()
    release_second = asyncio.Event()
    hold_next_sleep = True

    async def handler(_: httpx.Request) -> httpx.Response:
        starts.append(clock.monotonic())
        if len(starts) == 1:
            first_started.set()
            await release_first.wait()
            return httpx.Response(429, headers={"Retry-After": "5"})
        return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])

    async def controlled_sleep(seconds: float) -> None:
        nonlocal hold_next_sleep
        if hold_next_sleep:
            hold_next_sleep = False
            second_waiting.set()
            await release_second.wait()
        clock.monotonic_value += seconds
        clock.wall_value += seconds
        await asyncio.sleep(0)

    async def run() -> None:
        async with WBApi(
            settings(),
            transport=httpx.MockTransport(handler),
            monotonic=clock.monotonic,
            wall_clock=clock.wall,
            sleep=controlled_sleep,
        ) as api:
            first = asyncio.create_task(api.verify_warehouse())
            await first_started.wait()
            second = asyncio.create_task(api.verify_warehouse())
            await second_waiting.wait()
            release_first.set()
            first_result = await asyncio.gather(first, return_exceptions=True)
            assert isinstance(first_result[0], WBApiError)
            release_second.set()
            await second

    asyncio.run(run())
    assert starts == [0, 5]


def test_concurrent_marketplace_requests_share_start_interval() -> None:
    clock = FakeClock()
    starts: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        starts.append(clock.monotonic())
        return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler), clock=clock) as api:
            await asyncio.gather(*(api.verify_warehouse() for _ in range(3)))

    asyncio.run(run())
    assert starts == [0, 1, 2]


def test_deadline_after_pre_send_guard_does_not_count_or_send_put() -> None:
    clock = FakeClock()
    put_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            put_requests.append(request)
            return httpx.Response(204)
        return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler), clock=clock) as api:
            await api.verify_warehouse()
            sent: list[bool] = []

            def guard() -> None:
                clock.monotonic_value = 10

            with pytest.raises(WBApiError, match="deadline_exceeded"):
                await api.update_stocks(
                    [StockOperation(55, 1, ("00123",), (2,))],
                    deadline=10,
                    before_send=guard,
                    on_send=lambda: sent.append(True),
                )
            assert sent == []

    asyncio.run(run())
    assert put_requests == []


def test_marketplace_and_content_limiters_are_separate() -> None:
    clock = FakeClock()
    starts: list[tuple[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        starts.append((request.url.host, clock.monotonic()))
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        return httpx.Response(
            200,
            json={"cards": [one_card("sku", 55)], "cursor": {"total": 1}},
        )

    candidate = Candidate("sku", 2, (2,), "sku", "2")

    async def run() -> None:
        async with make_api(settings(), transport=httpx.MockTransport(handler), clock=clock) as api:
            await api.verify_warehouse()
            await api.resolve_candidates([candidate])
            await api.verify_warehouse()

    asyncio.run(run())
    assert starts == [
        ("marketplace-api.essentq.ru", 0),
        ("content-api.essentq.ru", 0),
        ("marketplace-api.essentq.ru", 1),
    ]
