"""Операторская диагностика и восстановление без остановки основного процесса."""

import asyncio
import hashlib
import json
import sqlite3
import sys
from typing import Any

from wb_stock_sync.adapters.files import read_snapshot
from wb_stock_sync.adapters.logging import JsonEventLogger
from wb_stock_sync.adapters.process_lock import ProcessLock
from wb_stock_sync.adapters.wb import WBApi, WBApiError
from wb_stock_sync.application.round_two import (
    MARKED_ARTICLES,
    MarkedOrders,
    RoundTwoState,
    parse_codes,
)
from wb_stock_sync.domain.csv_rules import InputError
from wb_stock_sync.safety import Redactor
from wb_stock_sync.settings import Settings


def reconcile_logged_readbacks(history: sqlite3.Connection, run_id: str) -> int:
    expected = {
        r["chrt_id"]: r["expected"]
        for r in history.execute(
            "SELECT chrt_id,expected FROM sync_items WHERE run_id=? AND attempts>0", (run_id,)
        )
    }
    matches: dict[int, int] = {}
    for event in history.execute(
        "SELECT response_body FROM http_events WHERE run_id=? AND method='POST' "
        "AND safe_url LIKE '%/stocks/%' AND status_code=200 AND body_truncated=0 ORDER BY id",
        (run_id,),
    ):
        try:
            payload = json.loads(event["response_body"])
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("stocks"), list):
            continue
        observed: dict[int, int] = {}
        valid = True
        for item in payload["stocks"]:
            if (
                not isinstance(item, dict)
                or type(item.get("chrtId")) is not int
                or type(item.get("amount")) is not int
                or item["amount"] < 0
                or item["chrtId"] not in expected
                or (item["chrtId"] in observed and observed[item["chrtId"]] != item["amount"])
            ):
                valid = False
                break
            observed[item["chrtId"]] = item["amount"]
        if valid:
            matches.update({k: v for k, v in observed.items() if expected[k] == v})
    with history:
        for item_id, amount in matches.items():
            history.execute(
                "UPDATE sync_items SET observed=?,state='confirmed',reason_code=NULL "
                "WHERE run_id=? AND chrt_id=? AND attempts>0",
                (amount, run_id, item_id),
            )
        history.execute(
            "UPDATE sync_runs SET confirmed_operations=(SELECT count(*) FROM sync_items "
            "WHERE run_id=? AND state='confirmed') WHERE id=?",
            (run_id, run_id),
        )
    return int(
        history.execute(
            "SELECT confirmed_operations FROM sync_runs WHERE id=?", (run_id,)
        ).fetchone()[0]
    )


class MaintenanceApi(WBApi):
    async def list_supplies(self) -> list[dict[str, Any]]:
        # учебный контур вернул 405; при неизвестном POST повтор блокируется журналом
        return []

    async def _request(self, api: str, method: str, path: str, **kwargs: Any) -> Any:
        for attempt in range(3):
            try:
                return await super()._request(api, method, path, **kwargs)
            except WBApiError as error:
                if error.status_code != 429 or attempt == 2:
                    raise
                await self.sleep(max(5.0, error.retry_after_seconds or 5.0))
        raise WBApiError("maintenance", "attempts_exhausted")


async def maintain(settings: Settings, action: str) -> dict[str, object]:
    source = read_snapshot(settings.stocks_file, trusted_sha256=settings.source_sha256)
    with settings.marking_file.open("rb") as stream:
        data = stream.read(10_000_001)
    if len(data) > 10_000_000:
        raise InputError("file_too_large")
    markings = read_snapshot(settings.marking_file, trusted_sha256=hashlib.sha256(data).hexdigest())
    codes = parse_codes(markings.data)
    state = RoundTwoState(settings.data_dir / "round-two.sqlite3")
    logger = JsonEventLogger(settings.log_dir / "maintenance", Redactor(settings.token))
    try:
        async with MaintenanceApi(settings, allow_network=True, event_sink=logger.write) as api:
            ids = {r[0] for r in state.db.execute("SELECT DISTINCT warehouse_id FROM stock_starts")}
            processor = MarkedOrders(api, state, codes, ids, source, markings)
            if action in ("fulfill", "watch"):
                while True:
                    try:
                        poll_result = await processor.poll()
                    except (WBApiError, InputError) as error:
                        if action == "fulfill":
                            raise
                        poll_result = {
                            "status": "blocked",
                            "event": "marked_orders",
                            "reason_code": error.reason_code
                            if isinstance(error, WBApiError)
                            else error.code,
                        }
                    if action == "fulfill":
                        return poll_result
                    print(Redactor(settings.token).json(poll_result), flush=True)
                    await asyncio.sleep(10)
            if action == "diagnose":
                orders = await api.list_new_orders()
                targets = [o for o in orders if o.get("article") in MARKED_ARTICLES]
                return {
                    "read_only": True,
                    "orders": [
                        {
                            k: o.get(k)
                            for k in (
                                "id",
                                "article",
                                "skus",
                                "chrtId",
                                "warehouseId",
                                "requiredMeta",
                                "optionalMeta",
                            )
                        }
                        for o in targets
                    ],
                    "code_gtins": list(codes),
                    "code_counts": {g: len(v) for g, v in codes.items()},
                }
            if action == "prepare":
                names = [
                    r[0]
                    for r in state.db.execute(
                        "SELECT DISTINCT supply_name FROM marked_orders WHERE stage='reserved'"
                    )
                ]
                result = []
                for name in names:
                    supply_id = await processor.supply(name)
                    result.append({"name": name, "supply_id": supply_id})
                count, issues = await processor.reserve_new()
                more_names = [
                    r[0]
                    for r in state.db.execute(
                        "SELECT DISTINCT o.supply_name FROM marked_orders o LEFT JOIN supplies s "
                        "ON s.name=o.supply_name WHERE s.supply_id IS NULL"
                    )
                ]
                for name in more_names:
                    supply_id = await processor.supply(name)
                    result.append({"name": name, "supply_id": supply_id})
                return {
                    "event": "supplies_prepared",
                    "new_orders": count,
                    "supplies": result,
                    "issues": issues,
                }
            if action != "reconcile":
                raise InputError("unknown_maintenance_action")
        history = sqlite3.connect(settings.data_dir / "history.sqlite3")
        history.row_factory = sqlite3.Row
        results = []
        try:
            runs = history.execute(
                "SELECT id,warehouse_id FROM sync_runs WHERE source_sha256=? AND mode='periodic'",
                (source.sha256,),
            ).fetchall()
            for run in runs:
                count = reconcile_logged_readbacks(history, run["id"])
                results.append(
                    {
                        "run_id": run["id"],
                        "warehouse_id": run["warehouse_id"],
                        "confirmed_operations": count,
                    }
                )
            return {"event": "readback_reconciled", "stock_writes": 0, "runs": results}
        finally:
            history.close()
    finally:
        logger.close()
        state.close()


def main() -> int:
    try:
        action = sys.argv[1] if len(sys.argv) == 2 else ""
        if action not in ("diagnose", "prepare", "reconcile", "fulfill", "watch"):
            raise InputError("unknown_maintenance_action")
        settings = Settings.from_env()
        if not settings.round_two or settings.dry_run:
            raise InputError("maintenance_requires_round_two_network_settings")
        with ProcessLock(settings.data_dir / "maintenance.lock"):
            result = asyncio.run(maintain(settings, action))
        print(Redactor(settings.token).json(result))
        return 0
    except (WBApiError, InputError) as error:
        reason = error.reason_code if isinstance(error, WBApiError) else error.code
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "reason_code": reason,
                    "http_status": getattr(error, "status_code", None),
                }
            )
        )
        return 3
    except Exception:
        print('{"status":"failed","reason_code":"maintenance_error"}')
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
