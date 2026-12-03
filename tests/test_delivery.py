import asyncio
import json
import time
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path

import httpx

from wb_stock_sync.adapters.files import read_snapshot
from wb_stock_sync.adapters.wb import InventoryStock, WBApi
from wb_stock_sync.application.delivery import StockDelivery
from wb_stock_sync.domain.mapping import StockOperation
from wb_stock_sync.settings import Settings

TOKEN = "delivery-test-only-token"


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


def configured(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "dry_run": False,
        "token": TOKEN,
        "warehouse_id": 7,
        "batch_size": 2,
        "max_attempts": 3,
        "max_concurrency": 3,
        "run_deadline": 30,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def operation(chrt_id: int, amount: int) -> StockOperation:
    return StockOperation(chrt_id, amount, (str(chrt_id),), (2,))


def make_snapshot(tmp_path: Path):
    path = tmp_path / "stocks.csv"
    path.write_text("source-version-one", encoding="utf-8")
    return path, read_snapshot(path, settle_seconds=0)


def make_api(
    settings: Settings,
    handler: httpx.MockTransport,
    clock: FakeClock,
) -> WBApi:
    return WBApi(
        settings,
        transport=handler,
        monotonic=clock.monotonic,
        wall_clock=clock.wall,
        sleep=clock.sleep,
    )


def test_204_is_confirmed_only_when_readback_matches(tmp_path: Path) -> None:
    settings = configured()
    clock = FakeClock()
    stored: dict[int, int] = {}
    puts = 0
    reads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal puts, reads
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            puts += 1
            data = json.loads(request.content)
            for item in data["stocks"]:
                stored[item["chrtId"]] = item["amount"]
            return httpx.Response(204)
        reads += 1
        data = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "stocks": [
                    {
                        "chrtId": key,
                        "amount": 0 if reads == 1 else stored[key],
                    }
                    for key in data["chrtIds"]
                    if key in stored
                ]
            },
        )

    path, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver([operation(11, 9)], snapshot)
        assert report.state == "completed"
        assert report.items[0].state == "confirmed"
        assert report.items[0].observed == 9
        assert report.items[0].attempts == 1

    asyncio.run(run())
    assert puts == 1
    assert reads == 2
    assert path.read_text(encoding="utf-8") == "source-version-one"


def test_204_without_changed_quantity_is_unconfirmed_and_not_rewritten(tmp_path: Path) -> None:
    settings = configured()
    clock = FakeClock()
    puts = 0
    reads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal puts, reads
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            puts += 1
            return httpx.Response(204)
        reads += 1
        return httpx.Response(200, json={"stocks": []})

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver([operation(13, 7)], snapshot)
        assert report.items[0].state == "unconfirmed"
        assert report.items[0].reason_code == "readback_missing"
        assert report.items[0].attempts == 1

    asyncio.run(run())
    assert puts == 1
    assert reads == settings.max_attempts


def test_lost_put_response_is_read_back_before_any_retry(tmp_path: Path) -> None:
    settings = configured()
    clock = FakeClock()
    stored: dict[int, int] = {}
    puts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal puts
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            puts += 1
            for item in json.loads(request.content)["stocks"]:
                stored[item["chrtId"]] = item["amount"]
            return httpx.Response(503, text="synthetic response body")
        ids = json.loads(request.content)["chrtIds"]
        return httpx.Response(
            200,
            json={"stocks": [{"chrtId": key, "amount": stored[key]} for key in ids]},
        )

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver([operation(12, 4)], snapshot)
        assert report.items[0].state == "confirmed"
        assert report.items[0].attempts == 1

    asyncio.run(run())
    assert puts == 1


def test_temporary_warehouse_preflight_error_is_retried_with_shared_limiter(
    tmp_path: Path,
) -> None:
    settings = configured()
    clock = FakeClock()
    preflights = 0
    stored: dict[int, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal preflights
        if request.url.path == "/api/v3/warehouses":
            preflights += 1
            if preflights == 1:
                return httpx.Response(503)
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            for item in json.loads(request.content)["stocks"]:
                stored[item["chrtId"]] = item["amount"]
            return httpx.Response(204)
        ids = json.loads(request.content)["chrtIds"]
        return httpx.Response(
            200,
            json={"stocks": [{"chrtId": key, "amount": stored[key]} for key in ids]},
        )

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver([operation(15, 2)], snapshot)
        assert report.state == "completed"
        assert report.items[0].state == "confirmed"

    asyncio.run(run())
    assert preflights == 2


def test_warehouse_authorization_failure_is_exposed_as_abort_reason(tmp_path: Path) -> None:
    settings = configured()
    clock = FakeClock()
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        return httpx.Response(403)

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver([operation(15, 2)], snapshot)
        assert report.state == "blocked"
        assert report.aborted_reason == "authorization_error"
        assert report.items[0].reason_code == "authorization_error"

    asyncio.run(run())
    assert requests == ["GET"]


def test_network_timeout_after_apply_is_resolved_by_readback(tmp_path: Path) -> None:
    settings = configured()
    clock = FakeClock()
    stored: dict[int, int] = {}
    puts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal puts
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            puts += 1
            for item in json.loads(request.content)["stocks"]:
                stored[item["chrtId"]] = item["amount"]
            raise httpx.ReadTimeout("synthetic timeout after apply")
        ids = json.loads(request.content)["chrtIds"]
        return httpx.Response(
            200,
            json={"stocks": [{"chrtId": key, "amount": stored[key]} for key in ids]},
        )

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver([operation(14, 11)], snapshot)
        assert report.items[0].state == "confirmed"
        assert report.items[0].attempts == 1

    asyncio.run(run())
    assert puts == 1


def test_partial_batch_confirms_matches_and_retries_only_unmatched_items(tmp_path: Path) -> None:
    settings = configured(batch_size=2)
    clock = FakeClock()
    stored: dict[int, int] = {}
    put_payloads: list[list[dict[str, int]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            items = json.loads(request.content)["stocks"]
            put_payloads.append(items)
            if len(put_payloads) == 1:
                stored[items[0]["chrtId"]] = items[0]["amount"]
                return httpx.Response(503)
            for item in items:
                stored[item["chrtId"]] = item["amount"]
            return httpx.Response(204)
        ids = json.loads(request.content)["chrtIds"]
        return httpx.Response(
            200,
            json={
                "stocks": [{"chrtId": key, "amount": stored[key]} for key in ids if key in stored]
            },
        )

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver(
                [operation(21, 3), operation(22, 8)], snapshot
            )
        assert report.state == "completed"
        assert [item.state for item in report.items] == ["confirmed", "confirmed"]
        assert [item.attempts for item in report.items] == [1, 2]

    asyncio.run(run())
    assert put_payloads == [
        [{"chrtId": 21, "amount": 3}, {"chrtId": 22, "amount": 8}],
        [{"chrtId": 22, "amount": 8}],
    ]


def test_permanent_partial_batch_uses_readback_without_retrying_failed_items(
    tmp_path: Path,
) -> None:
    settings = configured(batch_size=2)
    clock = FakeClock()
    stored: dict[int, int] = {}
    puts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal puts
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            puts += 1
            data = json.loads(request.content)["stocks"]
            stored[data[0]["chrtId"]] = data[0]["amount"]
            return httpx.Response(400)
        ids = json.loads(request.content)["chrtIds"]
        return httpx.Response(
            200,
            json={
                "stocks": [{"chrtId": key, "amount": stored[key]} for key in ids if key in stored]
            },
        )

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver(
                [operation(23, 3), operation(24, 8)], snapshot
            )
        assert report.items[0].state == "confirmed"
        assert report.items[1].state == "rejected"
        assert report.items[1].reason_code == "http_error"

    asyncio.run(run())
    assert puts == 1


def test_429_retry_after_is_honored_and_retry_count_is_bounded(tmp_path: Path) -> None:
    settings = configured()
    clock = FakeClock()
    calls: list[tuple[str, float]] = []
    stored: dict[int, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, clock.monotonic()))
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            if sum(method == "PUT" for method, _ in calls) == 1:
                return httpx.Response(429, headers={"Retry-After": "5"})
            for item in json.loads(request.content)["stocks"]:
                stored[item["chrtId"]] = item["amount"]
            return httpx.Response(204)
        ids = json.loads(request.content)["chrtIds"]
        return httpx.Response(
            200,
            json={
                "stocks": [{"chrtId": key, "amount": stored[key]} for key in ids if key in stored]
            },
        )

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver([operation(25, 6)], snapshot)
        assert report.state == "completed"
        assert report.items[0].attempts == 2

    asyncio.run(run())
    put_times = [at for method, at in calls if method == "PUT"]
    assert put_times == [1, 7]


def test_delivery_retry_after_http_date_is_honored_before_readback_and_retry(
    tmp_path: Path,
) -> None:
    settings = configured()
    clock = FakeClock()
    calls: list[tuple[str, float]] = []
    put_count = 0
    stored: dict[int, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_count
        calls.append((request.method, clock.monotonic()))
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            put_count += 1
            if put_count == 1:
                retry_time = datetime.fromtimestamp(clock.wall() + 5, UTC)
                return httpx.Response(429, headers={"Retry-After": format_datetime(retry_time)})
            for item in json.loads(request.content)["stocks"]:
                stored[item["chrtId"]] = item["amount"]
            return httpx.Response(204)
        ids = json.loads(request.content)["chrtIds"]
        return httpx.Response(
            200,
            json={
                "stocks": [{"chrtId": key, "amount": stored[key]} for key in ids if key in stored]
            },
        )

    path, snapshot = make_snapshot(tmp_path)
    clock.wall_value = float(int(path.stat().st_mtime))

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver([operation(25, 6)], snapshot)
        assert report.state == "completed"
        assert report.items[0].attempts == 2

    asyncio.run(run())
    assert [at for method, at in calls if method == "PUT"] == [1, 7]
    assert [at for method, at in calls if method == "POST"] == [6, 8]


def test_transient_failures_stop_after_max_attempts(tmp_path: Path) -> None:
    settings = configured()
    clock = FakeClock()
    puts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal puts
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            puts += 1
            return httpx.Response(503)
        return httpx.Response(200, json={"stocks": []})

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver([operation(26, 6)], snapshot)
        assert report.items[0].state == "unconfirmed"
        assert report.items[0].attempts == settings.max_attempts

    asyncio.run(run())
    assert puts == settings.max_attempts


def test_delivery_workers_never_exceed_configured_concurrency(tmp_path: Path) -> None:
    settings = configured(batch_size=1, max_concurrency=3)
    _, snapshot = make_snapshot(tmp_path)

    class ConcurrentFakeApi:
        clock = staticmethod(time.monotonic)
        wall_clock = staticmethod(time.time)
        sleep = staticmethod(asyncio.sleep)

        def __init__(self) -> None:
            self.stored: dict[int, int] = {}
            self.active = 0
            self.max_active = 0
            self.release_workers = asyncio.Event()
            self.max_workers_started = asyncio.Event()

        async def verify_warehouse(self, *, deadline: float | None = None) -> None:
            return None

        async def update_stocks(
            self,
            operations: list[StockOperation] | tuple[StockOperation, ...],
            *,
            deadline: float | None = None,
            before_send: object = None,
            on_send: object = None,
        ) -> None:
            assert callable(before_send)
            assert callable(on_send)
            before_send()
            on_send()
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            if self.active == settings.max_concurrency:
                self.max_workers_started.set()
            await self.release_workers.wait()
            for item in operations:
                self.stored[item.chrt_id] = item.quantity
            self.active -= 1

        async def read_stocks(
            self, chrt_ids: list[int], *, deadline: float | None = None
        ) -> tuple[InventoryStock, ...]:
            return tuple(InventoryStock(key, self.stored[key]) for key in chrt_ids)

    async def run() -> None:
        api = ConcurrentFakeApi()
        delivery = asyncio.create_task(
            StockDelivery(api, settings).deliver(
                [operation(index, index) for index in range(60, 72)], snapshot
            )
        )
        await api.max_workers_started.wait()
        assert api.max_active == settings.max_concurrency
        api.release_workers.set()
        report = await delivery
        assert report.state == "completed"
        assert api.max_active == settings.max_concurrency

    asyncio.run(run())


def test_changed_snapshot_after_backoff_blocks_the_next_put(tmp_path: Path) -> None:
    settings = configured()
    clock = FakeClock()
    puts = 0
    path, snapshot = make_snapshot(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal puts
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            puts += 1
            return httpx.Response(503)
        return httpx.Response(200, json={"stocks": []})

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:

            async def mutate_after_sleep(seconds: float) -> None:
                await clock.sleep(seconds)
                path.write_text("source-version-two", encoding="utf-8")

            api.sleep = mutate_after_sleep
            report = await StockDelivery(api, settings, jitter=lambda: 0.5).deliver(
                [operation(31, 5)], snapshot
            )
        assert report.items[0].attempts == 1
        assert report.items[0].state == "skipped"
        assert report.items[0].reason_code == "source_changed"

    asyncio.run(run())
    assert puts == 1


def test_permanent_error_is_not_retried_and_authorization_stops_queued_writes(
    tmp_path: Path,
) -> None:
    settings = configured(batch_size=1, max_concurrency=1)
    clock = FakeClock()
    put_statuses = [400, 403]
    put_ids: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            put_ids.append(json.loads(request.content)["stocks"][0]["chrtId"])
            return httpx.Response(put_statuses.pop(0))
        return httpx.Response(200, json={"stocks": []})

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver(
                [operation(41, 1), operation(42, 2), operation(43, 3)], snapshot
            )
        assert report.state == "failed"
        assert report.items[0].state == "rejected"
        assert report.items[0].attempts == 1
        assert report.items[1].reason_code == "authorization_error"
        assert report.items[2].state == "skipped"

    asyncio.run(run())
    assert len(put_ids) == 2


def test_authorization_failure_readback_confirms_partial_put_and_stops_next_batch(
    tmp_path: Path,
) -> None:
    settings = configured(batch_size=1, max_concurrency=1)
    clock = FakeClock()
    put_ids: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])
        if request.method == "PUT":
            chrt_id = json.loads(request.content)["stocks"][0]["chrtId"]
            put_ids.append(chrt_id)
            return httpx.Response(403)
        ids = json.loads(request.content)["chrtIds"]
        return httpx.Response(
            200,
            json={"stocks": [{"chrtId": key, "amount": 1} for key in ids if key == 41]},
        )

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver(
                [operation(41, 1), operation(42, 2)], snapshot
            )
        assert report.state == "partial"
        assert report.aborted_reason == "authorization_error"
        assert report.items[0].state == "confirmed"
        assert report.items[1].state == "skipped"

    asyncio.run(run())
    assert put_ids == [41]


def test_delivery_deadline_prevents_a_late_write(tmp_path: Path) -> None:
    settings = configured(run_deadline=1)
    clock = FakeClock()
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        return httpx.Response(200, json=[{"id": 7, "name": "FBS", "officeId": 15}])

    _, snapshot = make_snapshot(tmp_path)

    async def run() -> None:
        async with make_api(settings, httpx.MockTransport(handler), clock) as api:
            report = await StockDelivery(api, settings).deliver([operation(51, 9)], snapshot)
        assert report.items[0].state == "skipped"
        assert report.items[0].reason_code == "deadline_exceeded"
        assert report.items[0].attempts == 0

    asyncio.run(run())
    assert requests == ["GET"]
