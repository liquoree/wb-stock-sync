import asyncio
import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from wb_stock_sync.adapters.files import assert_snapshot_current, read_snapshot
from wb_stock_sync.adapters.wb import WBApi, WBApiError
from wb_stock_sync.application.round_two import MarkedOrders, RoundTwoState, parse_codes
from wb_stock_sync.domain.csv_rules import InputError, parse_csv
from wb_stock_sync.settings import Settings

CODE_A = "010123456789012321serialA\x1d93abcd"
CODE_B = "010123456789012321serialB\x1d93efgh"


def snapshot(path: Path, data: bytes):
    path.write_bytes(data)
    return read_snapshot(path, trusted_sha256=hashlib.sha256(data).hexdigest(), settle_seconds=0)


def test_warehouses_have_independent_duplicates():
    data = "баркод;склад;остаток\nx;Основной;1\nx;Химки;5\nx;Химки;5\n".encode()
    assert parse_csv(data, warehouse="Основной").candidates[0].quantity == 1
    report = parse_csv(data, warehouse="Химки")
    assert report.candidates[0].quantity == 5
    assert report.candidates[0].line_numbers == (3, 4)
    assert report.duplicate_rows_collapsed == 1
    with pytest.raises(InputError, match="warehouse_selection_required"):
        parse_csv(data)
    with pytest.raises(InputError, match="unknown_warehouse"):
        parse_csv(data.replace("Химки".encode(), b"other"), warehouse="Основной")


def test_trusted_old_source_still_checks_content_and_existence(tmp_path):
    path = tmp_path / "stocks.csv"
    data = b"old source"
    path.write_bytes(data)
    os.utime(path, (1, 1))
    with pytest.raises(InputError, match="stale_file"):
        read_snapshot(path, settle_seconds=0)
    pinned = read_snapshot(path, trusted_sha256=hashlib.sha256(data).hexdigest(), settle_seconds=0)
    assert_snapshot_current(pinned)
    path.write_bytes(b"new source")
    os.utime(path, ns=(pinned.identity.mtime_ns, pinned.identity.mtime_ns))
    with pytest.raises(InputError, match="source_changed"):
        assert_snapshot_current(pinned)
    path.unlink()
    with pytest.raises(InputError, match="missing_file"):
        assert_snapshot_current(pinned)


def test_codes_preserve_gs_and_reject_duplicates():
    codes = parse_codes((CODE_A + "\r\n" + CODE_B + "\r\n").encode())
    assert codes["01234567890123"] == (CODE_A, CODE_B)
    with pytest.raises(InputError, match="duplicate_marking_code"):
        parse_codes((CODE_A + "\n" + CODE_A).encode())
    with pytest.raises(InputError, match="invalid_marking_code"):
        parse_codes(CODE_A.replace("\x1d", "").encode())


def test_reservations_survive_restart_and_never_reuse_code(tmp_path):
    path = tmp_path / "state.sqlite3"
    state = RoundTwoState(path)
    assert state.reserve(1, "supply", (CODE_A,)) is not None
    state.close()
    state = RoundTwoState(path)
    try:
        assert state.reserve(2, "supply", (CODE_A,)) is None
        assert state.reserve(1, "supply", (CODE_A,)) is not None
        assert state.reserve(2, "supply", (CODE_B,)) is not None
    finally:
        state.close()


@pytest.mark.parametrize("ambiguous", [False, True])
def test_order_supply_marking_readback_and_no_replay(tmp_path, ambiguous):
    source = snapshot(tmp_path / "stocks.csv", b"source")
    markings = snapshot(tmp_path / "codes.txt", CODE_A.encode())
    state = RoundTwoState(tmp_path / "state.sqlite3")
    members = []
    supplies = []
    attached = []
    writes = []
    events = []

    def handler(request):
        path = request.url.path
        method = request.method
        if method in ("PUT", "POST", "PATCH") and not path.endswith("/meta"):
            writes.append((method, path))
        if path == "/api/v3/orders/new":
            return httpx.Response(
                200,
                json={
                    "orders": [
                        {
                            "id": 42,
                            "article": "TS-0182",
                            "warehouseId": 7,
                            "skus": ["01234567890123"],
                        },
                        {
                            "id": 43,
                            "article": "OTHER",
                            "warehouseId": 7,
                            "skus": ["01234567890123"],
                        },
                    ]
                },
            )
        if path == "/api/v3/supplies":
            if method == "GET":
                return httpx.Response(200, json={"supplies": supplies, "next": 0})
            supplies.append({"id": "WB-GI-test", "name": json.loads(request.content)["name"]})
            return httpx.Response(201, json={"id": "WB-GI-test"})
        if path == "/api/v3/supplies/WB-GI-test/orders":
            return httpx.Response(200, json={"orders": [{"id": i} for i in members]})
        if path.endswith("/orders/42"):
            members.append(42)
            return httpx.Response(204)
        if path == "/api/v3/orders/42/meta":
            return httpx.Response(200, json={"meta": {"sgtin": {"value": attached}}})
        if path.endswith("/meta/sgtin"):
            attached.extend(json.loads(request.content)["sgtins"])
            if ambiguous:
                raise httpx.ReadTimeout("synthetic timeout")
            return httpx.Response(204)
        raise AssertionError((method, path))

    async def run():
        settings = Settings(
            dry_run=False, token="test", round_two=True, source_sha256=source.sha256
        )
        async with WBApi(
            settings,
            transport=httpx.MockTransport(handler),
            sleep=lambda _: asyncio.sleep(0),
            monotonic=lambda: 100000,
            event_sink=events.append,
        ) as api:
            processor = MarkedOrders(api, state, parse_codes(markings.data), {7}, source, markings)
            # время монотонно растёт независимо от реальных ожиданий в mock
            api._marketplace_limiter.interval = 0
            result = await processor.poll()
            assert [o["order_id"] for o in result["confirmed_orders"]] == [42]
            count = len(writes)
            await processor.poll()
            assert len(writes) == count
            assert attached == [CODE_A]
            assert CODE_A not in json.dumps(events)
            with pytest.raises(WBApiError, match="method_not_allowlisted"):
                await api._request("marketplace", "PATCH", "/api/v3/supplies/WB-GI-test/deliver")
        async with WBApi(
            replace(settings, round_two=False, warehouse_id=7),
            transport=httpx.MockTransport(handler),
        ) as api:
            with pytest.raises(WBApiError, match="method_not_allowlisted"):
                await api.list_new_orders()

    try:
        asyncio.run(run())
    finally:
        state.close()
