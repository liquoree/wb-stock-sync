"""Локальная SQLite-история синхронизаций с версионируемой схемой."""

import sqlite3
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from wb_stock_sync.domain.csv_rules import RowIssue
from wb_stock_sync.domain.mapping import MappingIssue, StockOperation
from wb_stock_sync.safety import Redactor

SCHEMA_VERSION = 1
FINISHED_STATES = ("completed", "partial", "blocked", "failed", "dry_run")


class RepositoryError(RuntimeError):
    """Безопасная ошибка локального хранилища без текста SQLite."""


class ReadOnlyRepository:
    """SQLite-история для UI без создания БД, миграций или recovery."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            wal = Path(f"{path}-wal")
            mode = "mode=ro" if wal.is_file() else "mode=ro&immutable=1"
            self.connection = sqlite3.connect(
                path.resolve().as_uri() + f"?{mode}", uri=True, timeout=5.0
            )
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA query_only = ON")
            version = int(self.connection.execute("PRAGMA user_version").fetchone()[0])
            if version != SCHEMA_VERSION:
                raise RepositoryError("database_schema_unsupported")
        except RepositoryError:
            self._close_after_initialization_error()
            raise
        except (OSError, sqlite3.Error, ValueError):
            self._close_after_initialization_error()
            raise RepositoryError("database_unavailable") from None

    def _close_after_initialization_error(self) -> None:
        connection = getattr(self, "connection", None)
        if connection is not None:
            connection.close()

    def close(self) -> None:
        self.connection.close()

    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        if not 1 <= limit <= 100:
            raise ValueError("invalid_history_limit")
        try:
            rows = self.connection.execute(
                "SELECT * FROM sync_runs ORDER BY started_at DESC,id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error:
            raise RepositoryError("database_read_failed") from None

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        try:
            row = self.connection.execute(
                "SELECT * FROM sync_runs WHERE id=?", (run_id,)
            ).fetchone()
            return dict(row) if row is not None else None
        except sqlite3.Error:
            raise RepositoryError("database_read_failed") from None

    def latest_completed_run(self) -> dict[str, Any] | None:
        try:
            row = self.connection.execute(
                "SELECT * FROM sync_runs WHERE finished_at IS NOT NULL "
                "ORDER BY started_at DESC,id DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row is not None else None
        except sqlite3.Error:
            raise RepositoryError("database_read_failed") from None

    def issue_count(self, run_id: str) -> int:
        try:
            row = self.connection.execute(
                "SELECT count(*) FROM row_issues WHERE run_id=?", (run_id,)
            ).fetchone()
            return int(row[0])
        except sqlite3.Error:
            raise RepositoryError("database_read_failed") from None

    def api_error_count(self, run_id: str) -> int:
        try:
            row = self.connection.execute(
                "SELECT count(*) FROM http_events WHERE run_id=? "
                "AND (status_code >= 400 OR reason_code IS NOT NULL)",
                (run_id,),
            ).fetchone()
            return int(row[0])
        except sqlite3.Error:
            raise RepositoryError("database_read_failed") from None

    def issues_page(
        self, run_id: str, *, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("invalid_issue_page")
        try:
            rows = self.connection.execute(
                "SELECT line_number,raw_barcode,raw_quantity,reason_code,severity,raw_fields_json "
                "FROM row_issues WHERE run_id=? ORDER BY line_number,id LIMIT ? OFFSET ?",
                (run_id, limit, offset),
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error:
            raise RepositoryError("database_read_failed") from None


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class SyncRepository:
    def __init__(self, path: Path, *, redactor: Redactor | None = None) -> None:
        self.path = path
        self.redactor = redactor or Redactor()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(path, timeout=5.0)
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA foreign_keys = ON")
            self.connection.execute("PRAGMA journal_mode = WAL")
            self._migrate()
            self.recover_interrupted()
        except (OSError, sqlite3.Error):
            raise RepositoryError("database_unavailable") from None

    def close(self) -> None:
        self.connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            yield self.connection
            self.connection.commit()
        except sqlite3.Error:
            self.connection.rollback()
            raise RepositoryError("database_write_failed") from None
        except BaseException:
            self.connection.rollback()
            raise

    def _migrate(self) -> None:
        try:
            version = int(self.connection.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise RepositoryError("database_schema_newer")
            if version == SCHEMA_VERSION:
                return
            with self._transaction() as db:
                db.executescript(
                    """
                    BEGIN IMMEDIATE;
                    CREATE TABLE sync_runs (
                        id TEXT PRIMARY KEY,
                        mode TEXT NOT NULL CHECK(mode IN ('once','periodic')),
                        warehouse_id INTEGER,
                        source_sha256 TEXT,
                        source_mtime_ns INTEGER,
                        started_at TEXT NOT NULL,
                        finished_at TEXT,
                        status TEXT NOT NULL CHECK(status IN
                          ('running','completed','partial','blocked','failed','interrupted','dry_run')),
                        reason_code TEXT,
                        rows_read INTEGER NOT NULL DEFAULT 0,
                        unique_barcodes INTEGER NOT NULL DEFAULT 0,
                        valid_candidates INTEGER NOT NULL DEFAULT 0,
                        skipped_rows INTEGER NOT NULL DEFAULT 0,
                        duplicate_rows_collapsed INTEGER NOT NULL DEFAULT 0,
                        mapped_operations INTEGER NOT NULL DEFAULT 0,
                        sent_operations INTEGER NOT NULL DEFAULT 0,
                        confirmed_operations INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE row_issues (
                        id INTEGER PRIMARY KEY,
                        run_id TEXT NOT NULL REFERENCES sync_runs(id) ON DELETE CASCADE,
                        line_number INTEGER NOT NULL,
                        raw_barcode TEXT NOT NULL,
                        raw_quantity TEXT NOT NULL,
                        reason_code TEXT NOT NULL,
                        severity TEXT NOT NULL CHECK(severity IN ('error','warning')),
                        raw_fields_json TEXT NOT NULL
                    );
                    CREATE TABLE sync_items (
                        run_id TEXT NOT NULL REFERENCES sync_runs(id) ON DELETE CASCADE,
                        chrt_id INTEGER NOT NULL,
                        expected INTEGER NOT NULL,
                        observed INTEGER,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        state TEXT NOT NULL,
                        reason_code TEXT,
                        PRIMARY KEY(run_id, chrt_id)
                    );
                    CREATE TABLE item_rows (
                        run_id TEXT NOT NULL,
                        chrt_id INTEGER NOT NULL,
                        line_number INTEGER NOT NULL,
                        barcode TEXT NOT NULL,
                        PRIMARY KEY(run_id, chrt_id, line_number),
                        FOREIGN KEY(run_id, chrt_id) REFERENCES sync_items(run_id, chrt_id)
                          ON DELETE CASCADE
                    );
                    CREATE TABLE http_events (
                        id INTEGER PRIMARY KEY,
                        run_id TEXT NOT NULL REFERENCES sync_runs(id) ON DELETE CASCADE,
                        occurred_at TEXT NOT NULL,
                        api TEXT NOT NULL,
                        method TEXT NOT NULL,
                        safe_url TEXT NOT NULL,
                        status_code INTEGER,
                        duration_ms INTEGER NOT NULL,
                        reason_code TEXT,
                        safe_headers_json TEXT NOT NULL,
                        response_body TEXT NOT NULL,
                        body_truncated INTEGER NOT NULL CHECK(body_truncated IN (0,1))
                    );
                    CREATE INDEX idx_sync_runs_started ON sync_runs(started_at DESC);
                    CREATE INDEX idx_row_issues_run ON row_issues(run_id, line_number);
                    CREATE INDEX idx_http_events_run ON http_events(run_id, id);
                    PRAGMA user_version = 1;
                    COMMIT;
                    """
                )
        except RepositoryError:
            raise
        except sqlite3.Error:
            raise RepositoryError("database_migration_failed") from None

    def recover_interrupted(self) -> int:
        with self._transaction() as db:
            cursor = db.execute(
                "UPDATE sync_runs SET status='interrupted', finished_at=?, "
                "reason_code='process_interrupted' WHERE status='running'",
                (utc_now(),),
            )
            return cursor.rowcount

    def create_run(self, mode: str, warehouse_id: int | None) -> str:
        run_id = str(uuid.uuid4())
        with self._transaction() as db:
            db.execute(
                "INSERT INTO sync_runs(id,mode,warehouse_id,started_at,status) "
                "VALUES(?,?,?,?,'running')",
                (run_id, mode, warehouse_id, utc_now()),
            )
        return run_id

    def set_source(self, run_id: str, sha256: str, mtime_ns: int) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE sync_runs SET source_sha256=?,source_mtime_ns=? "
                "WHERE id=? AND status='running'",
                (sha256, mtime_ns, run_id),
            )

    def save_csv_report(self, run_id: str, report: Any) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE sync_runs SET rows_read=?,unique_barcodes=?,valid_candidates=?,"
                "skipped_rows=?,duplicate_rows_collapsed=? WHERE id=?",
                (
                    report.rows_read,
                    report.unique_barcodes,
                    len(report.candidates),
                    report.skipped_rows,
                    report.duplicate_rows_collapsed,
                    run_id,
                ),
            )
            self._save_row_issues(db, run_id, report.issues)

    def save_mapping_issues(self, run_id: str, issues: Sequence[MappingIssue]) -> None:
        with self._transaction() as db:
            skipped_lines: set[int] = set()
            for issue in issues:
                for line in issue.line_numbers:
                    skipped_lines.add(line)
                    barcode = self.redactor.text(issue.raw_barcode)
                    db.execute(
                        "INSERT INTO row_issues(run_id,line_number,raw_barcode,raw_quantity,"
                        "reason_code,severity,raw_fields_json) VALUES(?,?,?,?,?,'error','[]')",
                        (
                            run_id,
                            line,
                            barcode,
                            self.redactor.text(issue.raw_quantity),
                            issue.reason_code,
                        ),
                    )
            if skipped_lines:
                db.execute(
                    "UPDATE sync_runs SET skipped_rows=skipped_rows+? WHERE id=?",
                    (len(skipped_lines), run_id),
                )

    def _save_row_issues(
        self, db: sqlite3.Connection, run_id: str, issues: Sequence[RowIssue]
    ) -> None:
        db.executemany(
            "INSERT INTO row_issues(run_id,line_number,raw_barcode,raw_quantity,reason_code,"
            "severity,raw_fields_json) VALUES(?,?,?,?,?,?,?)",
            [
                (
                    run_id,
                    issue.line_number,
                    self.redactor.text(issue.raw_barcode),
                    self.redactor.text(issue.raw_quantity),
                    issue.reason_code,
                    issue.severity,
                    self.redactor.json(issue.raw_fields),
                )
                for issue in issues
            ],
        )

    def save_items(
        self, run_id: str, operations: Sequence[StockOperation], *, simulated: bool
    ) -> None:
        state = "simulated" if simulated else "pending"
        with self._transaction() as db:
            db.executemany(
                "INSERT INTO sync_items(run_id,chrt_id,expected,state,reason_code) "
                "VALUES(?,?,?,?,?)",
                [
                    (run_id, op.chrt_id, op.quantity, state, "dry_run" if simulated else None)
                    for op in operations
                ],
            )
            db.executemany(
                "INSERT INTO item_rows(run_id,chrt_id,line_number,barcode) VALUES(?,?,?,?)",
                [
                    (run_id, op.chrt_id, line, self.redactor.text(barcode))
                    for op in operations
                    for barcode, line in op.source_rows
                ],
            )
            db.execute(
                "UPDATE sync_runs SET mapped_operations=? WHERE id=?",
                (len(operations), run_id),
            )

    def record_send_attempt(self, run_id: str, chrt_ids: Sequence[int]) -> None:
        with self._transaction() as db:
            for chrt_id in chrt_ids:
                db.execute(
                    "UPDATE sync_items SET attempts=attempts+1,state='sending' "
                    "WHERE run_id=? AND chrt_id=?",
                    (run_id, chrt_id),
                )
            db.execute(
                "UPDATE sync_runs SET sent_operations=(SELECT count(*) FROM sync_items "
                "WHERE run_id=? AND attempts>0) WHERE id=?",
                (run_id, run_id),
            )

    def record_http_event(self, run_id: str, event: Mapping[str, Any]) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO http_events(run_id,occurred_at,api,method,safe_url,status_code,"
                "duration_ms,reason_code,safe_headers_json,response_body,body_truncated) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    self.redactor.text(str(event["occurred_at"])),
                    str(event["api"]),
                    str(event["method"]),
                    self.redactor.text(str(event["safe_url"])),
                    event.get("status_code"),
                    int(event["duration_ms"]),
                    event.get("reason_code"),
                    self.redactor.json(event.get("safe_headers", {})),
                    self.redactor.text(str(event.get("response_body", "")))[:1_000_000],
                    int(bool(event.get("body_truncated"))),
                ),
            )

    def save_delivery(self, run_id: str, report: Any) -> None:
        with self._transaction() as db:
            db.executemany(
                "UPDATE sync_items SET expected=?,observed=?,attempts=?,state=?,reason_code=? "
                "WHERE run_id=? AND chrt_id=?",
                [
                    (
                        item.expected,
                        item.observed,
                        item.attempts,
                        item.state,
                        item.reason_code,
                        run_id,
                        item.chrt_id,
                    )
                    for item in report.items
                ],
            )
            db.execute(
                "UPDATE sync_runs SET confirmed_operations=?,reason_code=? WHERE id=?",
                (report.confirmed_count, report.aborted_reason, run_id),
            )

    def finish_run(self, run_id: str, status: str, reason_code: str | None = None) -> None:
        if status not in FINISHED_STATES:
            raise ValueError("invalid_finished_status")
        with self._transaction() as db:
            if status in ("failed", "blocked", "interrupted"):
                db.execute(
                    "UPDATE sync_items SET state=CASE WHEN attempts>0 "
                    "THEN 'unknown' ELSE 'skipped' END, "
                    "reason_code=COALESCE(reason_code, ?) WHERE run_id=? "
                    "AND state IN ('pending','sending')",
                    (reason_code or status, run_id),
                )
            db.execute(
                "UPDATE sync_runs SET status=?,reason_code=?,finished_at=? "
                "WHERE id=? AND status='running'",
                (status, reason_code, utc_now(), run_id),
            )
        self.apply_retention()

    def apply_retention(self, keep: int = 100) -> int:
        if keep <= 0:
            raise ValueError("invalid_retention")
        with self._transaction() as db:
            stale = db.execute(
                "SELECT id FROM sync_runs WHERE status IN "
                "('completed','partial','blocked','failed','dry_run') "
                "ORDER BY started_at DESC LIMIT -1 OFFSET ?",
                (keep,),
            ).fetchall()
            db.executemany("DELETE FROM sync_runs WHERE id=?", [(row["id"],) for row in stale])
            return len(stale)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        try:
            row = self.connection.execute(
                "SELECT * FROM sync_runs WHERE id=?", (run_id,)
            ).fetchone()
            return dict(row) if row is not None else None
        except sqlite3.Error:
            raise RepositoryError("database_read_failed") from None

    def get_issues(self, run_id: str) -> list[dict[str, Any]]:
        try:
            rows = self.connection.execute(
                "SELECT line_number,raw_barcode,raw_quantity,reason_code,severity,raw_fields_json "
                "FROM row_issues WHERE run_id=? ORDER BY line_number,id",
                (run_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error:
            raise RepositoryError("database_read_failed") from None

    def get_items(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM sync_items WHERE run_id=? ORDER BY chrt_id", (run_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    def get_http_event_count(self, run_id: str) -> int:
        row = self.connection.execute(
            "SELECT count(*) FROM http_events WHERE run_id=?", (run_id,)
        ).fetchone()
        return int(row[0])

    def history(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM sync_runs ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(row) for row in rows]
