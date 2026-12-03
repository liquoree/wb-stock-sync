import hashlib
import os
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from wb_stock_sync.adapters.files import assert_snapshot_current, read_snapshot
from wb_stock_sync.domain.csv_rules import MAX_CSV_BYTES, InputError


def source(tmp_path: Path, *, mtime: float = 10_000) -> Path:
    path = tmp_path / "stocks.csv"
    path.write_bytes("баркод;остаток\n001;0\n".encode())
    os.utime(path, (mtime, mtime))
    return path


def test_stable_snapshot_is_immutable_and_guarded(tmp_path: Path) -> None:
    path = source(tmp_path)
    waits = []
    snapshot = read_snapshot(path, now=lambda: 10_000, sleep=waits.append)
    assert waits == [2.0]
    assert snapshot.data == path.read_bytes()
    assert snapshot.sha256 == hashlib.sha256(snapshot.data).hexdigest()
    assert_snapshot_current(snapshot, now=lambda: 10_000)
    with pytest.raises(FrozenInstanceError):
        snapshot.sha256 = "different"  # type: ignore[misc]
    assert "баркод" not in repr(snapshot)


@pytest.mark.parametrize(
    "age,reason", [(3600, None), (3600.001, "stale_file"), (-5, None), (-5.001, "future_timestamp")]
)
def test_freshness_boundary(tmp_path: Path, age: float, reason: str | None) -> None:
    path = source(tmp_path, mtime=10_000 - age)
    if reason:
        with pytest.raises(InputError, match=reason):
            read_snapshot(path, now=lambda: 10_000, sleep=lambda _: None)
    else:
        read_snapshot(path, now=lambda: 10_000, sleep=lambda _: None)


def test_missing_directory_and_oversized_file(tmp_path: Path) -> None:
    with pytest.raises(InputError, match="missing_file"):
        read_snapshot(tmp_path / "missing.csv")
    with pytest.raises(InputError, match="not_regular_file"):
        read_snapshot(tmp_path)
    path = source(tmp_path)
    with path.open("wb") as stream:
        stream.truncate(MAX_CSV_BYTES + 1)
    with pytest.raises(InputError, match="file_too_large"):
        read_snapshot(path)


@pytest.mark.parametrize("action", ["write", "remove", "replace"])
def test_mutation_during_settle_is_blocked(tmp_path: Path, action: str) -> None:
    path = source(tmp_path)

    def mutate(_: float) -> None:
        if action == "write":
            path.write_bytes(b"new incomplete")
        elif action == "remove":
            path.unlink()
        else:
            replacement = tmp_path / "next.csv"
            replacement.write_bytes(path.read_bytes())
            os.utime(replacement, (10_000, 10_000))
            replacement.replace(path)

    with pytest.raises(InputError, match="unstable_file|missing_file"):
        read_snapshot(path, now=lambda: 10_000, sleep=mutate)


def test_freshness_is_rechecked_after_wait_and_before_future_write(tmp_path: Path) -> None:
    path = source(tmp_path)
    times = iter([13_600.0, 13_600.001])
    with pytest.raises(InputError, match="stale_file"):
        read_snapshot(path, now=lambda: next(times), sleep=lambda _: None)
    snapshot = read_snapshot(path, now=lambda: 10_000, sleep=lambda _: None)
    with pytest.raises(InputError, match="stale_file"):
        assert_snapshot_current(snapshot, now=lambda: 13_600.001)
    path.write_bytes(b"different")
    with pytest.raises(InputError, match="source_changed"):
        assert_snapshot_current(snapshot, now=lambda: 10_000)


def test_change_between_stat_and_open_is_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = source(tmp_path)
    original = Path.open

    def changed_open(file: Path, *args, **kwargs):
        with original(file, "wb") as stream:
            stream.write(b"new")
        return original(file, *args, **kwargs)

    monkeypatch.setattr(Path, "open", changed_open)
    with pytest.raises(InputError, match="unstable_file"):
        read_snapshot(path, now=lambda: 10_000, sleep=lambda _: None)


def test_change_during_read_is_detected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = source(tmp_path)
    original = os.fstat
    calls = 0

    def changed_fstat(fd: int):
        nonlocal calls
        calls += 1
        if calls == 2:
            path.write_bytes(b"changed while reading")
        return original(fd)

    monkeypatch.setattr(os, "fstat", changed_fstat)
    with pytest.raises(InputError, match="unstable_file"):
        read_snapshot(path, now=lambda: 10_000, sleep=lambda _: None)


def test_os_errors_are_sanitized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(path: Path):
        raise PermissionError("fixture-secret must not be echoed")

    monkeypatch.setattr(Path, "stat", denied)
    with pytest.raises(InputError, match="unreadable_file") as error:
        read_snapshot(tmp_path / "stocks.csv")
    assert "fixture-secret" not in str(error.value)


def test_staleness_after_read_and_missing_source_before_write(tmp_path: Path) -> None:
    path = source(tmp_path)
    times = iter([10_000.0, 10_000.0, 13_600.001])
    with pytest.raises(InputError, match="stale_file"):
        read_snapshot(path, now=lambda: next(times), sleep=lambda _: None)
    snapshot = read_snapshot(path, now=lambda: 10_000, sleep=lambda _: None)
    path.unlink()
    with pytest.raises(InputError, match="missing_file"):
        assert_snapshot_current(snapshot, now=lambda: 10_000)
