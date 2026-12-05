"""Ограниченный снимок обычного файла и повторная проверка его метаданных."""

import hashlib
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from wb_stock_sync.domain.csv_rules import MAX_CSV_BYTES, InputError


@dataclass(frozen=True, slots=True)
class FileIdentity:
    device: int
    inode: int
    size: int
    mtime_ns: int

    @classmethod
    def from_stat(cls, info: os.stat_result) -> "FileIdentity":
        if not stat.S_ISREG(info.st_mode):
            raise InputError("not_regular_file")
        # ctime имеет разные платформенные смыслы; сравниваем согласованный контракт снимка.
        return cls(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


@dataclass(frozen=True, slots=True)
class Snapshot:
    path: Path
    identity: FileIdentity
    data: bytes = field(repr=False)
    sha256: str
    trusted_sha256: str | None = None


def _identity(path: Path) -> FileIdentity:
    try:
        return FileIdentity.from_stat(path.stat())
    except FileNotFoundError:
        raise InputError("missing_file") from None
    except OSError:
        raise InputError("unreadable_file") from None


def _fresh(identity: FileIdentity, now: float, stale_after: int) -> None:
    age_ns = int(now * 1_000_000_000) - identity.mtime_ns
    if age_ns < -5_000_000_000:
        raise InputError("future_timestamp")
    if age_ns > stale_after * 1_000_000_000:
        raise InputError("stale_file")


def assert_snapshot_current(
    snapshot: Snapshot,
    *,
    stale_after: int = 3600,
    now: Callable[[], float] = time.time,
) -> None:
    """Вызывать заново после ожиданий и перед каждой будущей записью WB."""
    current = _identity(snapshot.path)
    if current != snapshot.identity:
        raise InputError("source_changed")
    if snapshot.trusted_sha256 is not None:
        try:
            digest = hashlib.sha256(snapshot.path.read_bytes()).hexdigest()
        except OSError:
            raise InputError("unreadable_file") from None
        if digest != snapshot.trusted_sha256:
            raise InputError("source_changed")
    else:
        _fresh(current, now(), stale_after)


def read_snapshot(
    path: Path,
    *,
    stale_after: int = 3600,
    settle_seconds: float = 2.0,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    trusted_sha256: str | None = None,
) -> Snapshot:
    if stale_after <= 0 or settle_seconds < 0:
        raise InputError("invalid_snapshot_options")
    before = _identity(path)
    if trusted_sha256 is None:
        _fresh(before, now(), stale_after)
    if before.size > MAX_CSV_BYTES:
        raise InputError("file_too_large")
    sleep(settle_seconds)
    ready = _identity(path)
    if ready != before:
        raise InputError("unstable_file")
    if trusted_sha256 is None:
        _fresh(ready, now(), stale_after)
    try:
        with path.open("rb") as stream:
            opened = FileIdentity.from_stat(os.fstat(stream.fileno()))
            if opened != ready:
                raise InputError("unstable_file")
            data = stream.read(MAX_CSV_BYTES + 1)
            after = FileIdentity.from_stat(os.fstat(stream.fileno()))
    except FileNotFoundError:
        raise InputError("missing_file") from None
    except OSError:
        raise InputError("unreadable_file") from None
    if len(data) > MAX_CSV_BYTES:
        raise InputError("file_too_large")
    if after != ready or len(data) != ready.size or _identity(path) != ready:
        raise InputError("unstable_file")
    digest = hashlib.sha256(data).hexdigest()
    if trusted_sha256 is not None:
        if digest != trusted_sha256:
            raise InputError("source_hash_mismatch")
    else:
        _fresh(after, now(), stale_after)
    return Snapshot(path.absolute(), ready, data, digest, trusted_sha256)
