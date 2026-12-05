"""Два склада и непрерывная сборка маркированных заданий второго раунда."""

import asyncio
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import httpx

from wb_stock_sync.adapters.files import Snapshot, assert_snapshot_current, read_snapshot
from wb_stock_sync.adapters.logging import JsonEventLogger
from wb_stock_sync.adapters.repository import SyncRepository
from wb_stock_sync.adapters.wb import WBApi, WBApiError
from wb_stock_sync.application.sync import SyncService
from wb_stock_sync.domain.csv_rules import InputError, parse_csv
from wb_stock_sync.settings import Settings

WAREHOUSE_NAMES = {"Основной": "Основной склад", "Химки": "Склад Химки"}
MARKED_ARTICLES = {"TS-0182", "TS-0450"}


def parse_codes(data: bytes) -> dict[str, tuple[str, ...]]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError:
        raise InputError("invalid_marking_encoding") from None
    result: dict[str, list[str]] = {}
    seen: set[str] = set()
    for line in text.split("\n"):
        code = line.removesuffix("\r")
        if not code:
            continue
        if not re.fullmatch(r"01[0-9]{14}21[^\x00-\x20]{1,30}\x1d93[^\x00-\x20]{4,90}", code):
            raise InputError("invalid_marking_code")
        if code in seen:
            raise InputError("duplicate_marking_code")
        seen.add(code)
        result.setdefault(code[2:16], []).append(code)
    if not result:
        raise InputError("empty_marking_file")
    return {gtin: tuple(codes) for gtin, codes in result.items()}


def code_hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class RoundTwoState:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS supplies (
                name TEXT PRIMARY KEY, supply_id TEXT, attempted INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS marked_orders (
                order_id INTEGER PRIMARY KEY, supply_name TEXT NOT NULL,
                code_hash TEXT NOT NULL UNIQUE, stage TEXT NOT NULL DEFAULT 'reserved'
            );
            CREATE TABLE IF NOT EXISTS stock_starts (
                warehouse_id INTEGER NOT NULL, source_sha TEXT NOT NULL,
                PRIMARY KEY (warehouse_id, source_sha)
            );
        """)

    def close(self) -> None:
        self.db.close()

    def reserve(self, order_id: int, name: str, codes: tuple[str, ...]) -> sqlite3.Row | None:
        existing = self.db.execute(
            "SELECT * FROM marked_orders WHERE order_id=?", (order_id,)
        ).fetchone()
        if existing is not None:
            return cast(sqlite3.Row, existing)
        with self.db:
            for code in codes:
                try:
                    self.db.execute(
                        "INSERT INTO marked_orders(order_id,supply_name,code_hash) VALUES(?,?,?)",
                        (order_id, name, code_hash(code)),
                    )
                    return cast(
                        sqlite3.Row,
                        self.db.execute(
                            "SELECT * FROM marked_orders WHERE order_id=?", (order_id,)
                        ).fetchone(),
                    )
                except sqlite3.IntegrityError:
                    continue
        return None

    def stage(self, order_id: int, stage: str) -> None:
        with self.db:
            self.db.execute("UPDATE marked_orders SET stage=? WHERE order_id=?", (stage, order_id))


class MarkedOrders:
    def __init__(
        self,
        api: WBApi,
        state: RoundTwoState,
        codes: dict[str, tuple[str, ...]],
        warehouse_ids: set[int],
        source: Snapshot,
        markings: Snapshot,
    ) -> None:
        self.api = api
        self.state = state
        self.codes = codes
        self.by_hash = {code_hash(c): c for values in codes.values() for c in values}
        self.warehouse_ids = warehouse_ids
        self.source = source
        self.markings = markings

    def check_inputs(self) -> None:
        assert_snapshot_current(self.source)
        assert_snapshot_current(self.markings)

    async def supply(self, name: str) -> str:
        row = self.state.db.execute("SELECT * FROM supplies WHERE name=?", (name,)).fetchone()
        if row is not None and row["supply_id"]:
            return str(row["supply_id"])
        try:
            supplies = await self.api.list_supplies()
        except WBApiError as error:
            if error.status_code != 405:
                raise
            supplies = []
        matches = [s for s in supplies if s.get("name") == name]
        if len(matches) > 1 or any(s.get("done") for s in matches):
            raise InputError("supply_name_conflict")
        if matches:
            supply_id = matches[0].get("id")
            if not isinstance(supply_id, str):
                raise InputError("invalid_supply_id")
        else:
            if row is not None and row["attempted"]:
                raise InputError("supply_creation_unknown")
            with self.state.db:
                self.state.db.execute(
                    "INSERT OR REPLACE INTO supplies(name,attempted) VALUES(?,1)", (name,)
                )
            self.check_inputs()
            try:
                supply_id = await self.api.create_supply(name)
            except WBApiError as error:
                if error.status_code in (400, 401, 403, 405, 429):
                    with self.state.db:
                        self.state.db.execute(
                            "UPDATE supplies SET attempted=0 WHERE name=?", (name,)
                        )
                raise
        with self.state.db:
            self.state.db.execute(
                "INSERT OR REPLACE INTO supplies(name,supply_id,attempted) VALUES(?,?,1)",
                (name, supply_id),
            )
        return supply_id

    async def reserve_new(self) -> tuple[int, list[dict[str, Any]]]:
        self.check_inputs()
        orders = await self.api.list_new_orders()
        issues: list[dict[str, Any]] = []
        for order in orders:
            product = order.get("product", order)
            if not isinstance(product, dict) or product.get("article") not in MARKED_ARTICLES:
                continue
            order_id = order["id"]
            if order.get("warehouseId") not in self.warehouse_ids:
                issues.append({"order_id": order_id, "reason_code": "order_warehouse_not_owned"})
                continue
            skus = product.get("skus", [])
            if not isinstance(skus, list) or not all(isinstance(s, str) for s in skus):
                issues.append({"order_id": order_id, "reason_code": "invalid_order_skus"})
                continue
            gtins = {s.zfill(14) for s in skus if s.isascii() and s.isdigit()}
            available = tuple(c for gtin in sorted(gtins) for c in self.codes.get(gtin, ()))
            if not available:
                index = await self.api._load_catalog()
                order_ids = {i for sku in skus for i in index.get(sku, ())}
                if len(order_ids) == 1:
                    available = tuple(
                        code
                        for gtin, values in self.codes.items()
                        if set(index.get(gtin, ())) == order_ids
                        or (gtin.startswith("0") and set(index.get(gtin[1:], ())) == order_ids)
                        for code in values
                    )
            group = json.dumps(
                [
                    order["warehouseId"],
                    order.get("cargoType"),
                    order.get("crossBorderType"),
                    order.get("options", {}).get("isB2B", False),
                ],
                sort_keys=True,
            )
            suffix = hashlib.sha256(group.encode()).hexdigest()[:12]
            name = f"WB-Stock-Sync-R2-{self.source.sha256[:8]}-{suffix}"
            reserved = self.state.reserve(order_id, name, available)
            if reserved is None:
                issues.append(
                    {
                        "order_id": order_id,
                        "reason_code": "no_matching_unused_code",
                        "order_skus": skus,
                        "code_gtins": list(self.codes),
                    }
                )
        return len(orders), issues

    async def poll(self) -> dict[str, Any]:
        order_count, issues = await self.reserve_new()

        pending = self.state.db.execute(
            "SELECT * FROM marked_orders WHERE stage != 'confirmed' ORDER BY order_id"
        ).fetchall()
        for row in pending:
            order_id = row["order_id"]
            try:
                await self.process(row)
            except (WBApiError, InputError) as error:
                reason = error.reason_code if isinstance(error, WBApiError) else error.code
                issues.append(
                    {
                        "order_id": order_id,
                        "reason_code": reason,
                        "http_status": getattr(error, "status_code", None),
                    }
                )
        confirmed = self.state.db.execute(
            "SELECT order_id,supply_name FROM marked_orders "
            "WHERE stage='confirmed' ORDER BY order_id"
        ).fetchall()
        return {
            "status": "partial" if issues else "completed",
            "event": "marked_orders",
            "new_orders": order_count,
            "confirmed_orders": [dict(r) for r in confirmed],
            "supplies": [
                dict(r)
                for r in self.state.db.execute(
                    "SELECT name,supply_id FROM supplies WHERE supply_id IS NOT NULL"
                )
            ],
            "issues": issues,
        }

    async def process(self, row: sqlite3.Row) -> None:
        order_id = int(row["order_id"])
        code = self.by_hash.get(row["code_hash"])
        if code is None:
            raise InputError("reserved_code_missing")
        supply_id = await self.supply(row["supply_name"])
        if row["stage"] == "adding":
            if order_id not in await self.api.supply_orders(supply_id):
                raise InputError("order_assignment_unknown")
            self.state.stage(order_id, "assigned")
        if row["stage"] == "reserved":
            self.check_inputs()
            self.state.stage(order_id, "adding")
            try:
                await self.api.add_order(supply_id, order_id)
            except WBApiError as error:
                if error.status_code in (400, 401, 403, 404, 405, 429):
                    self.state.stage(order_id, "reserved")
                    raise
                if order_id not in await self.api.supply_orders(supply_id):
                    raise
            self.state.stage(order_id, "assigned")
        if await self.api.order_status(order_id) != "confirm":
            raise InputError("order_assignment_unconfirmed")
        meta = await self.api.get_order_meta(order_id)
        sgtin = meta.get("sgtin")
        if not isinstance(sgtin, dict):
            raise InputError("sgtin_not_available")
        current = sgtin.get("value", [])
        if current == [code]:
            self.state.stage(order_id, "confirmed")
            return
        if current:
            raise InputError("order_has_other_marking")
        if row["stage"] == "marking":
            raise InputError("marking_result_unknown")
        self.check_inputs()
        self.state.stage(order_id, "marking")
        try:
            await self.api.set_sgtin(order_id, code)
        except WBApiError as error:
            if error.status_code in (400, 401, 403, 404, 405, 429):
                self.state.stage(order_id, "assigned")
                raise
            meta = await self.api.get_order_meta(order_id)
            if meta.get("sgtin", {}).get("value") != [code]:
                raise
        meta = await self.api.get_order_meta(order_id)
        if meta.get("sgtin", {}).get("value") != [code]:
            raise InputError("marking_unconfirmed")
        self.state.stage(order_id, "confirmed")


async def run_round_two(
    settings: Settings,
    repository: SyncRepository,
    logger: JsonEventLogger,
    display: Callable[[Mapping[str, object]], object],
    *,
    transport: httpx.MockTransport | None = None,
    allow_network: bool = False,
) -> None:
    source = read_snapshot(settings.stocks_file, trusted_sha256=settings.source_sha256)
    for label in WAREHOUSE_NAMES:
        parse_csv(source.data, warehouse=label)
    try:
        with settings.marking_file.open("rb") as stream:
            code_data = stream.read(10_000_001)
    except OSError:
        raise InputError("unreadable_marking_file") from None
    if len(code_data) > 10_000_000:
        raise InputError("file_too_large")
    markings = read_snapshot(
        settings.marking_file, trusted_sha256=hashlib.sha256(code_data).hexdigest()
    )
    codes = parse_codes(markings.data)
    if settings.dry_run:
        display(
            {
                "status": "dry_run",
                "event": "round_two",
                "network_enabled": False,
                "warehouses": {
                    label: len(parse_csv(source.data, warehouse=label).candidates)
                    for label in WAREHOUSE_NAMES
                },
                "marking_codes": sum(map(len, codes.values())),
            }
        )
        return
    state = RoundTwoState(settings.data_dir / "round-two.sqlite3")
    try:
        async with WBApi(
            settings, transport=transport, allow_network=allow_network, event_sink=logger.write
        ) as api:
            warehouses = await api.list_warehouses()
            selected: dict[str, int] = {}
            for label, name in WAREHOUSE_NAMES.items():
                matches = [w for w in warehouses if w.name == name]
                if len(matches) != 1:
                    raise InputError("warehouse_name_not_unique_or_missing")
                selected[label] = matches[0].id
            display({"status": "ready", "event": "warehouse_selection", "warehouses": selected})
            for label, warehouse_id in selected.items():
                started = state.db.execute(
                    "SELECT 1 FROM stock_starts WHERE warehouse_id=? AND source_sha=?",
                    (warehouse_id, source.sha256),
                ).fetchone()
                if started:
                    display(
                        {
                            "status": "skipped",
                            "event": "stock_replay_prevented",
                            "warehouse_id": warehouse_id,
                        }
                    )
                    continue
                with state.db:
                    state.db.execute(
                        "INSERT INTO stock_starts VALUES(?,?)", (warehouse_id, source.sha256)
                    )
                service = SyncService(
                    replace(settings, warehouse_id=warehouse_id, warehouse_label=label),
                    repository,
                    logger,
                    transport=transport,
                    allow_network=allow_network,
                )
                result = await service.run_once(mode="periodic")
                display({**result, "event": "stocks", "warehouse_label": label})
                await asyncio.sleep(settings.marketplace_interval)
            processor = MarkedOrders(api, state, codes, set(selected.values()), source, markings)
            while True:
                try:
                    display(await processor.poll())
                except (WBApiError, InputError) as error:
                    display(
                        {
                            "status": "blocked",
                            "event": "marked_orders",
                            "reason_code": error.reason_code
                            if isinstance(error, WBApiError)
                            else error.code,
                        }
                    )
                except Exception:
                    display(
                        {
                            "status": "failed",
                            "event": "marked_orders",
                            "reason_code": "internal_or_storage_error",
                        }
                    )
                await asyncio.sleep(5)
    finally:
        state.close()
